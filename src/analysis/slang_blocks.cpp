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
#include <slang/text/SourceManager.h>

#include <algorithm>
#include <cstdint>
#include <filesystem>
#include <optional>
#include <ranges>
#include <string>
#include <string_view>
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

struct BlockMember {
    std::string kind, name;
    std::size_t child = 0;
};

struct AutoBlock {
    std::string path, name;
    std::vector<BlockMember> members;
    std::vector<SourceRange> leaves;
};

struct Item {
    BlockMember member;
    std::string kind;
    std::vector<SourceRange> leaves;
    std::size_t start = 0, end = 0;
    bool direct = false;
};

// Offsets of a syntax range in its physical file, after macro expansion.
struct Span {
    std::filesystem::path file;
    std::size_t start = 0, end = 0;
};

Span source_span(slang::SourceRange range, const slang::SourceManager& sources) {
    auto start = range.start();
    auto end = range.end();
    if (sources.isMacroLoc(start)) start = sources.getFullyExpandedLoc(start);
    if (sources.isMacroLoc(end)) end = sources.getFullyExpandedLoc(end);
    if (start.buffer() != end.buffer()) {
        start = sources.getFullyExpandedLoc(start);
        end = sources.getFullyExpandedLoc(end);
    }
    if (!start || start == slang::SourceLocation::NoLocation) return {};
    std::error_code error;
    auto file = std::filesystem::weakly_canonical(sources.getFullPath(start.buffer()), error);
    if (error) file = sources.getFullPath(start.buffer());
    const bool same = end.buffer() == start.buffer();
    return {std::move(file), start.offset(), same ? end.offset() : start.offset()};
}

bool only_space_comments(std::string_view text) {
    for (std::size_t i = 0; i < text.size();) {
        const char c = text[i];
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n' || c == '\f' || c == '\v') {
            ++i;
        } else if (c == '/' && i + 1 < text.size() && text[i + 1] == '/') {
            while (i < text.size() && text[i] != '\n') ++i;
        } else if (c == '/' && i + 1 < text.size() && text[i + 1] == '*') {
            const auto close = text.find("*/", i + 2);
            if (close == std::string_view::npos) return false;
            i = close + 2;
        } else {
            return false;
        }
    }
    return true;
}

bool always_kind(std::string_view kind) {
    return kind == "always" || kind == "always_comb" || kind == "always_ff" || kind == "always_latch";
}

// Groups generate scopes bottom-up and adjacent top-level elements while
// naming functional blocks exactly as before.
class Grouper {
public:
    Grouper(const InstanceBodySymbol& body, const Names& instances, const Names& signals,
            const Symbols& inputs, const slang::SourceManager& sources, Module& module)
        : body_(body), instances_(instances), signals_(signals), inputs_(inputs), sources_(sources),
          module_(module) {
        for (const auto& instance : module_.instances) instance_ranges_.emplace(instance.name, instance.source);
        for (const auto id : sources_.getAllBuffers()) {
            std::error_code error;
            auto path = std::filesystem::weakly_canonical(sources_.getFullPath(id), error);
            if (error) path = sources_.getFullPath(id);
            file_texts_.try_emplace(path.generic_string(), sources_.getSourceText(id));
        }
    }

    void run() {
        auto top = collect(body_, true);
        for (std::size_t index = 0; index < top.size();) {
            const auto& item = top[index];
            const bool assign = item.direct && item.kind == "assign";
            if (!assign && !(item.direct && always_kind(item.kind))) {
                ++index;
                continue;
            }
            std::size_t end = index + 1;
            while (end < top.size() && top[end].direct && top[end].kind == item.kind &&
                   (assign ? adjacent_assign(top[end - 1], top[end])
                           : adjacent_always(top[end - 1], top[end]))) {
                ++end;
            }
            if (end - index >= 2) make_block(top, index, end, module_.name);
            index = end;
        }
        assign_names();
    }

private:
    std::vector<Item> collect(const Scope& scope, bool direct) {
        std::vector<Item> items;
        for (const Symbol& symbol : scope.members()) {
            if (symbol.kind == SymbolKind::GenerateBlock) {
                const auto& block = symbol.as<GenerateBlockSymbol>();
                if (block.isUninstantiated) continue;
                auto inner = collect(block, false);
                if (auto item = finish_scope(std::move(inner), local_name(block, body_))) {
                    items.push_back(std::move(*item));
                }
            } else if (symbol.kind == SymbolKind::GenerateBlockArray) {
                const auto& array = symbol.as<GenerateBlockArraySymbol>();
                auto inner = collect(array, false);
                if (auto item = finish_scope(std::move(inner), local_name(array, body_))) {
                    items.push_back(std::move(*item));
                }
            } else if (symbol.kind == SymbolKind::InstanceArray) {
                auto inner = collect(symbol.as<InstanceArraySymbol>(), direct);
                for (auto& item : inner) items.push_back(std::move(item));
            } else if (auto item = element(symbol, direct)) {
                items.push_back(std::move(*item));
            }
        }
        return items;
    }

    std::optional<Item> finish_scope(std::vector<Item> items, std::string path) {
        if (items.empty()) return std::nullopt;
        if (items.size() == 1) return std::move(items.front());
        return make_block(items, 0, items.size(), std::move(path));
    }

    Item make_block(const std::vector<Item>& items, std::size_t begin, std::size_t end, std::string path) {
        AutoBlock block;
        block.path = std::move(path);
        for (std::size_t index = begin; index < end; ++index) {
            const auto& item = items[index];
            block.members.push_back(item.member);
            const auto& leaves =
                item.member.kind == "logic_block" ? blocks_[item.member.child].leaves : item.leaves;
            block.leaves.insert(block.leaves.end(), leaves.begin(), leaves.end());
        }
        blocks_.push_back(std::move(block));
        Item result;
        result.kind = "logic_block";
        result.member = {"logic_block", {}, blocks_.size() - 1};
        return result;
    }

    std::optional<Item> element(const Symbol& symbol, bool direct) {
        if (auto item = functional(symbol)) {
            item->direct = direct;
            return item;
        }
        const auto found = instances_.find(&symbol);
        if (found == instances_.end()) return std::nullopt;
        Item item;
        item.kind = "instance";
        item.member = {"instance", found->second, 0};
        item.leaves = {instance_ranges_.at(found->second)};
        item.direct = direct;
        return item;
    }

    std::optional<Item> functional(const Symbol& member) {
        const auto* syntax = member.getSyntax();
        if (!syntax) return std::nullopt;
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
        if (kind.empty()) return std::nullopt;

        Process controls;
        if (process) controls = process_for(process->getBody(), body_, signals_, inputs_);
        if (!controls.domain.id.empty() && domains_.insert(controls.domain.id).second) {
            module_.domains.push_back(controls.domain);
        }
        auto name = std::string(kind) + '@' + std::to_string(token_hash(*syntax));
        if (const auto ordinal = ++block_names_[name]; ordinal > 1) name += ':' + std::to_string(ordinal);
        const auto syntax_range = location->sourceRange();
        const auto range = source_range(syntax_range, sources_);
        const auto span = source_span(syntax_range, sources_);
        module_.blocks.push_back({name, std::string(kind), range, controls.domain.id, std::move(controls.enables)});

        AccessVisitor accesses(signals_, controls.guards, name, module_.accesses);
        if (process) process->getBody().visit(accesses);
        else assignment->getAssignment().visit(accesses);

        Item item;
        item.kind = std::string(kind);
        item.member = {"block", name, 0};
        item.leaves = {range};
        item.start = span.start;
        item.end = span.end;
        return item;
    }

    bool adjacent_assign(const Item& previous, const Item& next) {
        const auto& file = previous.leaves.front().file;
        if (file != next.leaves.front().file) return false;
        if (next.start < previous.end) return true;  // One statement, several assignments.
        const auto found = file_texts_.find(file.generic_string());
        if (found == file_texts_.end() || previous.end > found->second.size() ||
            next.start > found->second.size()) {
            return false;
        }
        return only_space_comments(found->second.substr(previous.end, next.start - previous.end));
    }

    static bool adjacent_always(const Item& previous, const Item& next) {
        const auto& before = previous.leaves.front();
        const auto& after = next.leaves.front();
        return before.file == after.file && after.start_line >= before.start_line &&
               after.start_line <= before.end_line + 1;
    }

    void assign_names() {
        std::unordered_set<std::string> used;
        for (auto& block : blocks_) {
            const auto& first = block.leaves.front();
            int start = first.start_line, end = first.end_line;
            for (const auto& leaf : block.leaves) {
                if (leaf.file != first.file) continue;
                start = std::min(start, leaf.start_line);
                end = std::max(end, leaf.end_line);
            }
            const auto base = block.path + " @ " + first.file.filename().generic_string() + ':' +
                              std::to_string(start) + '-' + std::to_string(end);
            auto name = base;
            for (int ordinal = 2; !used.insert(name).second; ++ordinal) {
                name = base + " #" + std::to_string(ordinal);
            }
            block.name = std::move(name);
        }
        for (const auto& block : blocks_) {
            LogicBlockCandidate candidate;
            candidate.name = block.name;
            for (const auto& member : block.members) {
                candidate.members.push_back(
                    {member.kind, member.kind == "logic_block" ? blocks_[member.child].name : member.name});
            }
            module_.logic_blocks.push_back(std::move(candidate));
        }
    }

    const InstanceBodySymbol& body_;
    const Names& instances_;
    const Names& signals_;
    const Symbols& inputs_;
    const slang::SourceManager& sources_;
    Module& module_;
    std::unordered_map<std::string, unsigned> block_names_;
    std::unordered_set<std::string> domains_;
    std::vector<AutoBlock> blocks_;
    std::unordered_map<std::string, SourceRange> instance_ranges_;
    std::unordered_map<std::string, std::string_view> file_texts_;
};

}  // namespace

std::string local_name(const Symbol& symbol, const InstanceBodySymbol& body) {
    const auto prefix = body.getHierarchicalPath() + '.';
    auto path = symbol.getHierarchicalPath();
    if (path.starts_with(prefix)) path.erase(0, prefix.size());
    return path;
}

void append_blocks(const InstanceBodySymbol& body, const Names& instances, const Names& signals,
                   const Symbols& inputs, const slang::SourceManager& sources, Module& module) {
    Grouper(body, instances, signals, inputs, sources, module).run();
}

}  // namespace live_schematic
