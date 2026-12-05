#include "slang_blocks.hpp"

#include <slang/ast/Compilation.h>
#include <slang/ast/expressions/AssignmentExpressions.h>
#include <slang/ast/expressions/ConversionExpression.h>
#include <slang/ast/expressions/OperatorExpressions.h>
#include <slang/ast/expressions/SelectExpressions.h>
#include <slang/ast/symbols/BlockSymbols.h>
#include <slang/ast/symbols/CompilationUnitSymbols.h>
#include <slang/ast/symbols/InstanceSymbols.h>
#include <slang/ast/symbols/PortSymbols.h>
#include <slang/ast/symbols/VariableSymbols.h>
#include <slang/ast/types/NetType.h>
#include <slang/ast/types/Type.h>
#include <slang/diagnostics/DiagnosticEngine.h>
#include <slang/syntax/AllSyntax.h>
#include <slang/syntax/SyntaxTree.h>
#include <slang/text/SourceManager.h>

#include <algorithm>
#include <limits>
#include <stdexcept>
#include <unordered_map>
#include <unordered_set>

namespace live_schematic {

SourceRange source_range(slang::SourceRange range, const slang::SourceManager& sources) {
    const auto start = sources.getFullyExpandedLoc(range.start());
    auto end = range.end();
    if (range.start().buffer() == end.buffer() && end.offset() > range.start().offset()) end -= 1;
    end = sources.getFullyExpandedLoc(end);
    if (!start || start == slang::SourceLocation::NoLocation) return {};
    const auto line = static_cast<int>(sources.getLineNumber(start));
    const auto last = end.buffer() == start.buffer() ? static_cast<int>(sources.getLineNumber(end)) : line;
    return {sources.getFullPath(start.buffer()), line, std::max(line, last)};
}

namespace {

using namespace slang::ast;
using slang::syntax::SyntaxKind;
using slang::syntax::SyntaxTree;

std::string direction(ArgumentDirection value) {
    if (value == ArgumentDirection::In) return "input";
    if (value == ArgumentDirection::Out) return "output";
    return "inout";
}

int bit_width(const Type& type) {
    const auto width = type.isIntegral() ? type.getBitWidth() : 0;
    return width <= static_cast<unsigned>(std::numeric_limits<int>::max()) ? static_cast<int>(width) : 0;
}

Net net(const ValueSymbol& symbol) {
    const auto& type = symbol.getType();
    const auto* syntax = symbol.getDeclaredType()->getTypeSyntax();
    auto text = type.toString();
    if (syntax && syntax->kind == SyntaxKind::RegType && text.starts_with("logic")) {
        text.replace(0, 5, "reg");
    }
    if (symbol.kind == SymbolKind::Net) {
        const auto name = symbol.as<NetSymbol>().netType.name;
        if (!syntax || syntax->kind == SyntaxKind::ImplicitType) {
            if (text.starts_with("logic")) text.replace(0, 5, name);
        } else {
            text = std::string(name) + ' ' + text;
        }
    }
    return {std::string(symbol.name), std::move(text), bit_width(type)};
}

SourceRange instance_range(const Symbol& symbol, const slang::SourceManager& sources) {
    const auto* syntax = symbol.getSyntax();
    if (!syntax) return source_range({symbol.location, symbol.location}, sources);
    if (syntax->parent && syntax->parent->kind == SyntaxKind::HierarchyInstantiation &&
        syntax->parent->as<slang::syntax::HierarchyInstantiationSyntax>().instances.size() == 1) {
        syntax = syntax->parent;
    }
    return source_range(syntax->sourceRange(), sources);
}

using AddEndpoint = slang::function_ref<void(const Symbol&, bool write)>;

void read_connection(const Expression& expr, AddEndpoint add) {
    expr.visitSymbolReferences([&](const Expression&, const Symbol& symbol) { add(symbol, false); });
}

void write_connection(const Expression& expr, AddEndpoint add) {
    switch (expr.kind) {
        case ExpressionKind::Assignment:
            write_connection(expr.as<AssignmentExpression>().left(), add);
            break;
        case ExpressionKind::Conversion:
            write_connection(expr.as<ConversionExpression>().operand(), add);
            break;
        case ExpressionKind::Concatenation:
            for (const auto* operand : expr.as<ConcatenationExpression>().operands()) write_connection(*operand, add);
            break;
        case ExpressionKind::ElementSelect: {
            const auto& select = expr.as<ElementSelectExpression>();
            write_connection(select.value(), add);
            read_connection(select.selector(), add);
            break;
        }
        case ExpressionKind::RangeSelect: {
            const auto& select = expr.as<RangeSelectExpression>();
            write_connection(select.value(), add);
            read_connection(select.left(), add);
            read_connection(select.right(), add);
            break;
        }
        case ExpressionKind::MemberAccess:
            write_connection(expr.as<MemberAccessExpression>().value(), add);
            break;
        default:
            if (const auto* symbol = expr.getSymbolReference()) add(*symbol, true);
            break;
    }
}

void connect(const InstanceSymbol& child, const InstanceBodySymbol& owner, Module& module) {
    for (const auto* conn : child.getPortConnections()) {
        if (conn->port.kind != SymbolKind::Port || conn->port.name.empty()) continue;
        const auto* expr = conn->getExpression();
        if (!expr) continue;
        const auto& port = conn->port.as<PortSymbol>();
        std::unordered_set<const Symbol*> reads, writes;
        auto add = [&](const Symbol& symbol, bool write) {
            if (symbol.getParentScope() != &owner ||
                (symbol.kind != SymbolKind::Net && symbol.kind != SymbolKind::Variable) ||
                !(write ? writes : reads).insert(&symbol).second) return;
            module.endpoints.push_back({std::string(symbol.name), std::string(child.name),
                                        std::string(port.name), write ? "driver" : "consumer"});
        };
        if (port.direction != ArgumentDirection::Out) read_connection(*expr, add);
        if (port.direction != ArgumentDirection::In) write_connection(*expr, add);
    }
}

Module build_module(const InstanceBodySymbol& body, const slang::SourceManager& sources) {
    const auto& def = body.getDefinition();
    Module module;
    module.name = def.name;
    module.source = source_range(def.getSyntax()->sourceRange(), sources);
    std::unordered_set<std::string_view> nets;
    for (const auto& symbol : body.members()) {
        if (symbol.kind == SymbolKind::Net || symbol.kind == SymbolKind::Variable) {
            module.nets.push_back(net(symbol.as<ValueSymbol>()));
            nets.insert(symbol.name);
        }
    }
    for (const auto* symbol : body.getPortList()) {
        if (symbol->kind != SymbolKind::Port || symbol->name.empty()) continue;
        const auto& port = symbol->as<PortSymbol>();
        module.ports.push_back({std::string(port.name), direction(port.direction)});
        if (nets.insert(port.name).second) {
            module.nets.push_back({std::string(port.name), port.getType().toString(), bit_width(port.getType())});
        }
    }
    for (const auto& symbol : body.members()) {
        if (symbol.kind == SymbolKind::Instance && symbol.as<InstanceSymbol>().isModule()) {
            const auto& child = symbol.as<InstanceSymbol>();
            module.instances.push_back({std::string(child.name), std::string(child.getDefinition().name),
                                        instance_range(child, sources)});
            connect(child, body, module);
        } else if (symbol.kind == SymbolKind::UninstantiatedDef) {
            const auto& child = symbol.as<UninstantiatedDefSymbol>();
            if (!child.isChecker()) {
                module.instances.push_back({std::string(child.name), std::string(child.definitionName),
                                            instance_range(child, sources)});
            }
        }
    }
    append_blocks(body, sources, module);
    return module;
}

void check_errors(const slang::Diagnostics& diagnostics, const slang::SourceManager& sources) {
    for (const auto& diagnostic : diagnostics) {
        if (!diagnostic.isError()) continue;
        slang::DiagnosticEngine engine(sources);
        auto loc = source_range({diagnostic.location, diagnostic.location}, sources);
        auto message = engine.formatMessage(diagnostic);
        if (!loc.file.empty()) message = loc.file.string() + ':' + std::to_string(loc.start_line) + ": " + message;
        throw std::runtime_error(message);
    }
}

void find_bodies(const Scope& scope, std::unordered_map<std::string_view, const InstanceBodySymbol*>& bodies,
                 std::unordered_set<const InstanceBodySymbol*>& visited) {
    for (const auto& symbol : scope.members()) {
        if (symbol.kind == SymbolKind::Instance) {
            const auto& instance = symbol.as<InstanceSymbol>();
            const auto* body = instance.getCanonicalBody();
            if (!body) body = &instance.body;
            if (instance.isModule()) bodies.try_emplace(instance.getDefinition().name, body);
            if (visited.insert(body).second) find_bodies(*body, bodies, visited);
        } else if (symbol.kind == SymbolKind::GenerateBlock) {
            const auto& block = symbol.as<GenerateBlockSymbol>();
            if (!block.isUninstantiated) find_bodies(block, bodies, visited);
        } else if (symbol.kind == SymbolKind::GenerateBlockArray) {
            find_bodies(symbol.as<GenerateBlockArraySymbol>(), bodies, visited);
        } else if (symbol.kind == SymbolKind::InstanceArray) {
            find_bodies(symbol.as<InstanceArraySymbol>(), bodies, visited);
        }
    }
}

}  // namespace

std::vector<Module> analyze(const std::vector<SourceSnapshot>& sources, bool allow_missing_modules) {
    slang::SourceManager manager;
    std::vector<slang::SourceBuffer> buffers;
    std::unordered_set<std::filesystem::path> files;
    for (const auto& source : sources) {
        if (files.insert(source.file).second) buffers.push_back(manager.assignText(source.file.generic_string(), source.text));
    }
    std::vector<std::shared_ptr<SyntaxTree>> trees;
    for (const auto& buffer : buffers) {
        trees.push_back(SyntaxTree::fromBuffer(buffer, manager));
        check_errors(trees.back()->diagnostics(), manager);
    }
    for (const auto id : manager.getAllBuffers()) {
        const auto& path = manager.getFullPath(id);
        if (manager.getIncludedFrom(id) && !path.empty() && !files.contains(path)) {
            const auto from = manager.getIncludedFrom(id);
            const auto loc = source_range({from, from}, manager);
            throw std::runtime_error(loc.file.string() + ':' + std::to_string(loc.start_line) +
                                     ": included file is outside the project snapshot: " + path.string());
        }
    }

    CompilationOptions options;
    // Elaborate one default view for every module that can be instantiated independently.
    {
        Compilation definitions;
        for (const auto& tree : trees) definitions.addSyntaxTree(tree);
        for (const auto* symbol : definitions.getDefinitions()) {
            if (symbol->kind != SymbolKind::Definition) continue;
            const auto& def = symbol->as<DefinitionSymbol>();
            if (def.definitionKind == DefinitionKind::Module &&
                std::ranges::all_of(def.parameters, &DefinitionSymbol::ParameterDecl::hasDefault)) {
                // These views refer to syntax data held by trees.
                options.topModules.insert(def.name);
            }
        }
    }
    if (allow_missing_modules) options.flags |= CompilationFlags::IgnoreUnknownModules;
    Compilation compilation(slang::Bag{options});
    for (const auto& tree : trees) compilation.addSyntaxTree(tree);
    check_errors(compilation.getAllDiagnostics(), manager);

    std::unordered_map<std::string_view, const InstanceBodySymbol*> bodies;
    for (const auto* instance : compilation.getRoot().topInstances) {
        if (instance->isModule()) bodies.emplace(instance->getDefinition().name, &instance->body);
    }
    std::unordered_set<const InstanceBodySymbol*> visited;
    for (const auto* instance : compilation.getRoot().topInstances) find_bodies(instance->body, bodies, visited);
    std::vector<Module> modules;
    for (const auto* def : compilation.getDefinitions()) {
        if (const auto it = bodies.find(def->name); it != bodies.end()) {
            modules.push_back(build_module(*it->second, manager));
            bodies.erase(it);
        }
    }
    check_errors(compilation.getAllDiagnostics(), manager);
    return modules;
}

}  // namespace live_schematic
