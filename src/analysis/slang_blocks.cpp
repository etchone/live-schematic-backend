#include "slang_blocks.hpp"

#include <slang/ast/ASTVisitor.h>
#include <slang/ast/symbols/BlockSymbols.h>
#include <slang/syntax/AllSyntax.h>

#include <cstdint>
#include <unordered_map>
#include <unordered_set>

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

struct AccessVisitor : ASTVisitor<AccessVisitor, VisitFlags::AllGood> {
    const Names& signals;
    const ConditionalStatement* reset_guard;
    const std::string& block;
    std::vector<BlockAccess>& accesses;
    Symbols reads, writes;
    std::unordered_set<const SubroutineSymbol*> called;

    AccessVisitor(const Names& signals, const ConditionalStatement* reset_guard,
                  const std::string& block, std::vector<BlockAccess>& accesses)
        : signals(signals), reset_guard(reset_guard), block(block), accesses(accesses) {}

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
        if (&stmt != reset_guard) stmt.visitExprs(*this);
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

struct Event {
    const Symbol* signal = nullptr;
    std::string_view edge;
};

const Symbol* simple_signal(const Expression& expr) {
    const auto* value = without_conversion(expr).as_if<ValueExpressionBase>();
    return value ? &value->symbol : nullptr;
}

Event edge_event(const TimingControl& timing, const Names& signals) {
    const auto* event = timing.as_if<SignalEventControl>();
    if (!event || event->iffCondition) return {};
    const auto* signal = simple_signal(event->expr);
    if (!signal || !signals.contains(signal)) return {};
    if (event->edge == EdgeKind::PosEdge) return {signal, "posedge"};
    if (event->edge == EdgeKind::NegEdge) return {signal, "negedge"};
    return {};
}

const ConditionalStatement* match_reset(const Statement& stmt, const Event& event) {
    const auto* guard = leading_statement(stmt).as_if<ConditionalStatement>();
    if (!guard || guard->conditions.size() != 1 || guard->conditions.front().pattern) return nullptr;
    const auto& pred = without_conversion(*guard->conditions.front().expr);
    if (event.edge == "negedge") {
        const auto* negation = pred.as_if<UnaryExpression>();
        return negation && negation->op == UnaryOperator::LogicalNot &&
                       simple_signal(negation->operand()) == event.signal ? guard : nullptr;
    }
    return simple_signal(pred) == event.signal ? guard : nullptr;
}

std::pair<ClockDomain, const ConditionalStatement*> domain_for(const Statement& stmt,
                                                               const Names& signals) {
    const auto* timed = leading_statement(stmt).as_if<TimedStatement>();
    if (!timed) return {};
    Event clock, reset;
    const ConditionalStatement* guard = nullptr;
    if (const auto* list = timed->timing.as_if<EventListControl>()) {
        if (list->events.size() != 2) return {};
        clock = edge_event(*list->events[0], signals);
        reset = edge_event(*list->events[1], signals);
        if (!clock.signal || !reset.signal || clock.signal == reset.signal) return {};
        guard = match_reset(timed->stmt, reset);
        if (!guard) {
            std::swap(clock, reset);
            guard = match_reset(timed->stmt, reset);
        }
        if (!guard) return {};
    } else {
        clock = edge_event(timed->timing, signals);
        if (!clock.signal) return {};
    }
    ClockDomain domain{{}, signals.at(clock.signal), std::string(clock.edge), {}, {}};
    domain.id = domain.clock + ':' + domain.edge;
    if (reset.signal) {
        domain.reset = signals.at(reset.signal);
        domain.reset_edge = reset.edge;
        domain.id += ':' + domain.reset + ':' + domain.reset_edge;
    }
    return {std::move(domain), guard};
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

void append_blocks(const InstanceBodySymbol& body, const Names& signals,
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

        auto [domain, guard] = process ? domain_for(process->getBody(), signals)
                                       : std::pair<ClockDomain, const ConditionalStatement*>{};
        if (!domain.id.empty() && domains.insert(domain.id).second) module.domains.push_back(domain);

        // Identical syntax in repeated generate iterations is told apart by
        // appearance order, in the same way as module-level blocks.
        auto name = std::string(kind) + '@' + std::to_string(token_hash(*syntax));
        if (const auto ordinal = ++names[name]; ordinal > 1) name += ':' + std::to_string(ordinal);
        module.blocks.push_back({name, std::string(kind), source_range(location->sourceRange(), sources),
                                 std::move(domain.id)});

        // This includes assertions inside an always block and actual arguments at call sites.
        AccessVisitor accesses(signals, guard, name, module.accesses);
        if (process) process->getBody().visit(accesses);
        else assignment->getAssignment().visit(accesses);
    });
}

}  // namespace live_schematic
