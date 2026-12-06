#include "slang_blocks.hpp"

#include <slang/ast/ASTVisitor.h>
#include <slang/ast/EvalContext.h>
#include <slang/ast/expressions/AssignmentExpressions.h>
#include <slang/ast/expressions/ConversionExpression.h>
#include <slang/ast/expressions/OperatorExpressions.h>
#include <slang/ast/expressions/SelectExpressions.h>
#include <slang/ast/symbols/BlockSymbols.h>
#include <slang/ast/symbols/ParameterSymbols.h>
#include <slang/syntax/AllSyntax.h>

#include <algorithm>
#include <cstdint>
#include <ranges>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace live_schematic {
namespace {

using namespace slang::ast;
using slang::syntax::SyntaxKind;
using slang::syntax::SyntaxNode;
using Names = std::unordered_map<const Symbol*, std::string>;
using Symbols = std::unordered_set<const Symbol*>;

const Expression& without_conversion(const Expression& expr) {
    const auto* value = &expr;
    while (const auto* converted = value->as_if<ConversionExpression>()) {
        value = &converted->operand();
    }
    return *value;
}

// Collects the assignments of a statement tree: a reset branch is judged by the
// targets it assigns, wherever those assignments sit.
class AssignmentCollector : public ASTVisitor<AssignmentCollector, VisitFlags::AllGood> {
public:
    std::vector<const AssignmentExpression*> assignments;

    void handle(const ValueExpressionBase&) {}

    void handle(const AssignmentExpression& expr) { assignments.push_back(&expr); }
};

// A conditional whose condition must not count as a data read. Only a
// synchronous reset or an enable is removed from the reads; an asynchronous
// reset keeps its condition in the block's reads, as it always has.
struct SkippedGuard {
    const ConditionalStatement* guard = nullptr;
};

struct AccessVisitor : ASTVisitor<AccessVisitor, VisitFlags::AllGood> {
    const Names& signals;
    const std::vector<SkippedGuard>& guards;
    const std::string& block;
    std::vector<BlockAccess>& accesses;
    Symbols reads, writes;
    std::unordered_set<const SubroutineSymbol*> called;

    AccessVisitor(const Names& signals, const std::vector<SkippedGuard>& guards,
                  const std::string& block, std::vector<BlockAccess>& accesses)
        : signals(signals), guards(guards), block(block), accesses(accesses) {}

    void record(const Symbol& symbol, bool write) {
        auto& seen = write ? writes : reads;
        const auto found = signals.find(&symbol);
        if (found != signals.end() && seen.insert(&symbol).second) {
            accesses.push_back({block, found->second, write ? "write" : "read"});
        }
    }

    void write_target(const Expression& expr) {
        const auto& target = without_conversion(expr);
        if (const auto* value = target.as_if<ValueExpressionBase>()) {
            record(value->symbol, true);
        } else if (const auto* element = target.as_if<ElementSelectExpression>()) {
            write_target(element->value());
            element->selector().visit(*this);
        } else if (const auto* range = target.as_if<RangeSelectExpression>()) {
            write_target(range->value());
            range->left().visit(*this);
            range->right().visit(*this);
        } else if (const auto* member = target.as_if<MemberAccessExpression>()) {
            write_target(member->value());
        } else if (const auto* concat = target.as_if<ConcatenationExpression>()) {
            for (const auto* operand : concat->operands()) write_target(*operand);
        } else if (const auto* stream = target.as_if<StreamingConcatenationExpression>()) {
            for (const auto& part : stream->streams()) {
                write_target(*part.operand);
                if (part.withExpr) part.withExpr->visit(*this);
            }
        }
    }

    void handle(const ValueExpressionBase& expr) { record(expr.symbol, false); }

    void handle(const AssignmentExpression& expr) {
        write_target(expr.left());
        if (expr.isCompound()) expr.left().visit(*this);
        expr.right().visit(*this);
    }

    void handle(const UnaryExpression& expr) {
        switch (expr.op) {
            case UnaryOperator::Preincrement:
            case UnaryOperator::Predecrement:
            case UnaryOperator::Postincrement:
            case UnaryOperator::Postdecrement:
                write_target(expr.operand());
                break;
            default:
                break;
        }
        visitDefault(expr);
    }

    void handle(const CallExpression& call) {
        // Slang represents output actuals as assignments. Ref and inout can also read.
        if (call.isSystemCall()) {
            visitDefault(call);
            return;
        }
        call.visitExprsNoArgs(*this);
        const auto* subroutine = std::get<const SubroutineSymbol*>(call.subroutine);
        const auto formals = subroutine->getArguments();
        const auto actuals = call.arguments();
        for (std::size_t i = 0; i < actuals.size(); ++i) {
            const auto& arg = *actuals[i];
            if (i < formals.size()) {
                const auto& formal = *formals[i];
                if (formal.direction == ArgumentDirection::InOut) {
                    if (const auto* assign = without_conversion(arg).as_if<AssignmentExpression>()) {
                        assign->left().visit(*this);
                    } else {
                        write_target(arg);
                    }
                } else if (formal.direction == ArgumentDirection::Ref &&
                           !formal.flags.has(VariableFlags::Const)) {
                    write_target(arg);
                }
            }
            arg.visit(*this);
        }
        // Calls carry the body's module net accesses into this block once; the
        // set also breaks mutual recursion between functions and tasks.
        if (called.insert(subroutine).second) subroutine->getBody().visit(*this);
    }

    void handle(const ConditionalStatement& stmt) {
        for (const auto& skipped : guards) {
            if (skipped.guard == &stmt) {
                // The control condition is not a data read, but anything else
                // the statements mention still is.
                stmt.visitStmts(*this);
                return;
            }
        }
        stmt.visitExprs(*this);
        stmt.visitStmts(*this);
    }

    // Timing event references are represented by the clock domain.
    void handle(const TimedStatement& stmt) { stmt.stmt.visit(*this); }

    void handle(const VariableDeclStatement& stmt) {
        if (const auto* initializer = stmt.symbol.getInitializer()) initializer->visit(*this);
    }

    void handle(const ForLoopStatement& stmt) {
        for (const auto* variable : stmt.loopVars) {
            if (const auto* initializer = variable->getInitializer()) initializer->visit(*this);
        }
        visitDefault(stmt);
    }
};

std::string_view process_kind(ProceduralBlockKind kind) {
    switch (kind) {
        case ProceduralBlockKind::Always: return "always";
        case ProceduralBlockKind::AlwaysComb: return "always_comb";
        case ProceduralBlockKind::AlwaysFF: return "always_ff";
        case ProceduralBlockKind::AlwaysLatch: return "always_latch";
        default: return {};
    }
}

const Statement& leading_statement(const Statement& stmt) {
    if (const auto* block = stmt.as_if<BlockStatement>()) return leading_statement(block->body);
    if (const auto* list = stmt.as_if<StatementList>(); list && !list->list.empty()) {
        return leading_statement(*list->list.front());
    }
    return stmt;
}

// The conditional statement that opens a statement, or null when it does not
// start with one. A guard condition is always exactly one simple expression,
// never a pattern match; anything else is left to the ordinary reads.
const ConditionalStatement* guard_of(const Statement& stmt) {
    const auto* guard = stmt.as_if<ConditionalStatement>();
    if (!guard || guard->conditions.size() != 1 || guard->conditions.front().pattern) return nullptr;
    return guard;
}

// The first conditional statement a statement list holds, skipping any plain
// statements before it. A reset's else branch may do work before testing its
// enable, as in `else begin r <= 1'b1; if (en) ...` end.
const ConditionalStatement* first_conditional(const Statement& stmt) {
    if (const auto* guard = guard_of(stmt)) return guard;
    if (const auto* block = stmt.as_if<BlockStatement>()) return first_conditional(block->body);
    if (const auto* list = stmt.as_if<StatementList>()) {
        for (const auto* item : list->list) {
            if (const auto* guard = first_conditional(*item)) return guard;
        }
    }
    return nullptr;
}

const ConditionalStatement* leading_guard(const Statement& stmt) {
    return first_conditional(stmt);
}

const Expression& guard_condition(const ConditionalStatement& guard) {
    return without_conversion(*guard.conditions.front().expr);
}

// The expression is a single net or its logical negation. Anything wider, such
// as `a && b`, cannot be a reset or an enable.
const Symbol* simple_net(const Expression& expr, const Names& signals) {
    const auto& value = without_conversion(expr);
    const auto* negation = value.as_if<UnaryExpression>();
    const auto& operand = negation && negation->op == UnaryOperator::LogicalNot
                              ? without_conversion(negation->operand())
                              : value;
    const auto* reference = operand.as_if<ValueExpressionBase>();
    return reference && signals.contains(&reference->symbol) ? &reference->symbol : nullptr;
}

// A reset or an enable is a controlling input of the block, so an internal
// register or a wire used as a condition is never one.
const Symbol* control_signal(const ConditionalStatement& guard, const Names& signals,
                             const Symbols& inputs) {
    const auto* signal = simple_net(guard_condition(guard), signals);
    return signal && inputs.contains(signal) ? signal : nullptr;
}

struct Event {
    const Symbol* signal = nullptr;
    std::string_view edge;
};

// The edge event of one timing control, which must be a plain edge on a module
// net with no if-guard of its own.
Event edge_event(const TimingControl& timing, const Names& signals) {
    const auto* event = timing.as_if<SignalEventControl>();
    if (!event || event->iffCondition) return {};
    const auto* signal = simple_net(event->expr, signals);
    if (!signal) return {};
    if (event->edge == EdgeKind::PosEdge) return {signal, "posedge"};
    if (event->edge == EdgeKind::NegEdge) return {signal, "negedge"};
    return {};
}

// The asynchronous reset guard names the reset signal on its own or negated.
bool guard_matches(const ConditionalStatement* guard, const Event& event, const Names& signals) {
    return guard && guard->conditions.size() == 1 && !guard->conditions.front().pattern &&
           simple_net(guard_condition(*guard), signals) == event.signal;
}

// The value assigned by a branch that resets targets: an integer or fill
// literal ('0, '1, 'x, 'z), a parameter, or any other constant expression.
// A target's element or range bounds must be constant as well.
bool constant_value(const Expression& expr, const ASTContext& context) {
    const auto& value = without_conversion(expr);
    switch (value.kind) {
        case ExpressionKind::IntegerLiteral:
        case ExpressionKind::UnbasedUnsizedIntegerLiteral:
            return true;
        case ExpressionKind::ElementSelect: {
            const auto& select = value.as<ElementSelectExpression>();
            return constant_value(select.selector(), context) && constant_value(select.value(), context);
        }
        case ExpressionKind::RangeSelect: {
            const auto& select = value.as<RangeSelectExpression>();
            EvalContext eval(context);
            return select.left().eval(eval) && select.right().eval(eval) &&
                   constant_value(select.value(), context);
        }
        default:
            break;
    }
    EvalContext eval(context);
    const auto folded = value.eval(eval);
    return folded && folded.isInteger();
}

// A reset branch assigns a constant to every target it names, and names at
// least one. A compound assignment's right-hand side is the old target value,
// so it never resets.
bool constant_branch(const Statement& branch, const ASTContext& context) {
    AssignmentCollector collector;
    branch.visit(collector);
    return !collector.assignments.empty() &&
           std::ranges::all_of(collector.assignments, [&](const AssignmentExpression* assign) {
               return !assign->isCompound() && constant_value(assign->right(), context);
           });
}

// What one procedural block contributes besides its accesses: the clock domain
// with its reset kind, the enables in source order, and the guards whose
// conditions are control inputs rather than data reads.
struct Process {
    ClockDomain domain;
    std::vector<std::string> enables;
    std::vector<SkippedGuard> guards;

    void skip(const ConditionalStatement& guard) { guards.push_back(SkippedGuard{&guard}); }

    // A block can be enabled by more than one condition, so the first
    // appearance keeps its place and repeats are dropped.
    void enable(const ConditionalStatement& guard, const Symbol* signal, const Names& signals) {
        skip(guard);
        auto name = signals.at(signal);
        if (std::ranges::find(enables, name) == enables.end()) enables.push_back(std::move(name));
    }
};

// A block with a reset is enabled by the leading conditional of the reset's else
// branch, which may be absent or do something else first. Consecutive enable
// guards nest, so the leading conditional of each one's if branch continues the
// chain: `else if (en) if (en2) ...` yields both, in source order.
void add_reset_enables(const ConditionalStatement& reset_guard, const Symbol* reset, const Names& signals,
                       const Symbols& inputs, Process& process) {
    const auto* enable = reset_guard.ifFalse ? leading_guard(*reset_guard.ifFalse) : nullptr;
    while (enable) {
        const auto* signal = control_signal(*enable, signals, inputs);
        if (!signal || signal == reset) return;
        process.enable(*enable, signal, signals);
        enable = leading_guard(enable->ifTrue);
    }
}

// A body that opens with a conditional on an input control signal whose then
// branch assigns only constants is a synchronous reset. It has no reliable edge
// polarity, so the domain records "sync" instead of an edge.
bool match_sync_reset(const Statement& body, const Scope& scope, const Names& signals,
                      const Symbols& inputs, Process& process) {
    const auto* guard = leading_guard(body);
    if (!guard) return false;
    const auto* signal = control_signal(*guard, signals, inputs);
    if (!signal) return false;
    const auto context = ASTContext(scope, LookupLocation::max);
    if (!constant_branch(guard->ifTrue, context)) return false;
    process.domain.reset = signals.at(signal);
    process.domain.reset_kind = "sync";
    process.skip(*guard);
    // A sync reset takes its enable from its else branch just like an
    // asynchronous one, at the same position.
    add_reset_enables(*guard, signal, signals, inputs, process);
    return true;
}

// The domain of one procedural body, or an empty one when it is not clocked.
// Combinational bodies never take part.
Process process_for(const Statement& stmt, const Scope& scope, const Names& signals,
                    const Symbols& inputs) {
    const auto* timed = leading_statement(stmt).as_if<TimedStatement>();
    Process process;
    if (!timed) return process;
    Event clock, reset;
    if (const auto* list = timed->timing.as_if<EventListControl>()) {
        // An asynchronous reset is a second edge event whose level guard wraps
        // the body; any other event count is not a clocked block.
        if (list->events.size() != 2) return {};
        clock = edge_event(*list->events[0], signals);
        reset = edge_event(*list->events[1], signals);
        if (!clock.signal || !reset.signal || clock.signal == reset.signal) return {};
        const auto* guard = leading_guard(timed->stmt);
        if (!guard_matches(guard, reset, signals)) {
            std::swap(clock, reset);
            if (!guard_matches(guard, reset, signals)) return {};
        }
        process.domain.reset = signals.at(reset.signal);
        process.domain.reset_edge = reset.edge;
        process.domain.reset_kind = "async";
        // The reset condition is a control input, not a data read, exactly as
        // before; the enable inside its else branch is removed the same way.
        process.skip(*guard);
        add_reset_enables(*guard, reset.signal, signals, inputs, process);
        process.domain.id = signals.at(clock.signal) + ':' + std::string(clock.edge) + ':' +
                            process.domain.reset + ':' + process.domain.reset_edge;
    } else {
        clock = edge_event(timed->timing, signals);
        if (!clock.signal) return {};
        // A sync reset comes first; a body without one may still open with an
        // enable, which is a control input but never a domain.
        if (!match_sync_reset(timed->stmt, scope, signals, inputs, process)) {
            const auto* enable = leading_guard(timed->stmt);
            const auto* signal = enable ? control_signal(*enable, signals, inputs) : nullptr;
            if (signal) process.enable(*enable, signal, signals);
        }
        process.domain.id = signals.at(clock.signal) + ':' + std::string(clock.edge);
        if (!process.domain.reset.empty()) {
            process.domain.id += ':' + process.domain.reset + ':' + process.domain.reset_kind;
        }
    }
    process.domain.clock = signals.at(clock.signal);
    process.domain.edge = std::string(clock.edge);
    return process;
}

std::uint64_t token_hash(const SyntaxNode& syntax) {
    std::uint64_t hash = 14695981039346656037ULL;
    constexpr auto prime = 1099511628211ULL;
    for (auto it = syntax.tokens_begin(); it != syntax.tokens_end(); ++it) {
        const auto token = *it;
        for (const unsigned char byte : token.rawText()) hash = (hash ^ byte) * prime;
        hash *= prime;
    }
    return hash;
}

// Visits body members and generate scopes in declaration order.
template <class Visit>
void walk_generate(const Scope& scope, Visit&& visit) {
    for (const auto& symbol : scope.members()) {
        if (symbol.kind == SymbolKind::GenerateBlock) {
            const auto& block = symbol.as<GenerateBlockSymbol>();
            if (!block.isUninstantiated) walk_generate(block, visit);
        } else if (symbol.kind == SymbolKind::GenerateBlockArray) {
            walk_generate(symbol.as<GenerateBlockArraySymbol>(), visit);
        } else {
            visit(symbol);
        }
    }
}

}  // namespace

void append_blocks(const InstanceBodySymbol& body, const Names& signals, const Symbols& inputs,
                   const slang::SourceManager& sources, Module& module) {
    std::unordered_map<std::string, unsigned> names;
    std::unordered_set<std::string> domains;
    walk_generate(body, [&](const Symbol& member) {
        const auto* syntax = member.getSyntax();
        if (!syntax) return;
        auto* location = syntax;
        const auto* process = member.as_if<ProceduralBlockSymbol>();
        const auto* assignment = member.as_if<ContinuousAssignSymbol>();
        std::string_view kind;
        if (process && !process->isFromAssertion) {
            kind = process_kind(process->procedureKind);
        } else if (assignment) {
            kind = "assign";
            if (syntax->parent && syntax->parent->kind == SyntaxKind::ContinuousAssign) {
                location = syntax->parent;
                const auto& declaration = location->as<slang::syntax::ContinuousAssignSyntax>();
                if (declaration.assignments.size() == 1) syntax = location;
            }
        }
        if (kind.empty()) return;

        Process controls;
        if (process) controls = process_for(process->getBody(), body, signals, inputs);
        if (!controls.domain.id.empty() && domains.insert(controls.domain.id).second) {
            module.domains.push_back(controls.domain);
        }

        // Identical syntax in repeated generate iterations is told apart by
        // appearance order, in the same way as module-level blocks.
        auto name = std::string(kind) + '@' + std::to_string(token_hash(*syntax));
        if (const auto ordinal = ++names[name]; ordinal > 1) name += ':' + std::to_string(ordinal);
        module.blocks.push_back({name, std::string(kind), source_range(location->sourceRange(), sources),
                                 controls.domain.id, std::move(controls.enables)});

        // This includes assertions inside an always block and actual arguments at call sites.
        AccessVisitor accesses(signals, controls.guards, name, module.accesses);
        if (process) process->getBody().visit(accesses);
        else assignment->getAssignment().visit(accesses);
    });
}

}  // namespace live_schematic
