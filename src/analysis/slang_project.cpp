#include "slang_blocks.hpp"

#include <slang/ast/Compilation.h>
#include <slang/ast/expressions/AssignmentExpressions.h>
#include <slang/ast/expressions/ConversionExpression.h>
#include <slang/ast/expressions/OperatorExpressions.h>
#include <slang/ast/expressions/SelectExpressions.h>
#include <slang/ast/symbols/BlockSymbols.h>
#include <slang/ast/symbols/CompilationUnitSymbols.h>
#include <slang/ast/symbols/InstanceSymbols.h>
#include <slang/ast/symbols/ParameterSymbols.h>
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
#include <map>
#include <stdexcept>
#include <unordered_map>
#include <unordered_set>

namespace live_schematic {

SourceRange source_range(slang::SourceRange range, const slang::SourceManager& sources) {
    auto start = range.start();
    auto end = range.end();
    // Prefer the original file location: expanded locations point at the
    // including file for macro arguments, which would confuse line ranges.
    if (start.buffer() != end.buffer()) {
        start = sources.getFullyExpandedLoc(start);
        end = sources.getFullyExpandedLoc(end);
    }
    if (end.offset() > start.offset() && start.buffer() == end.buffer()) end -= 1;
    if (!start || start == slang::SourceLocation::NoLocation) return {};
    const auto line = static_cast<int>(sources.getLineNumber(start));
    const auto last = end.buffer() == start.buffer() ? static_cast<int>(sources.getLineNumber(end)) : line;
    std::error_code error;
    const auto raw = sources.getFullPath(start.buffer());
    auto file = std::filesystem::weakly_canonical(raw, error);
    return {error ? raw : file, line, std::max(line, last)};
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

// Non-local parameter values exactly as Slang formats them after elaboration.
std::map<std::string, std::string> parameter_map(const InstanceBodySymbol& body, bool* is_default = nullptr) {
    std::map<std::string, std::string> result;
    for (const auto* parameter : body.getParameters()) {
        if (parameter->isLocalParam()) continue;
        const auto& symbol = parameter->symbol;
        const auto is_type = symbol.kind == SymbolKind::TypeParameter;
        result.emplace(std::string(symbol.name), is_type
            ? symbol.as<TypeParameterSymbol>().targetType.getType().toString()
            : symbol.as<ParameterSymbol>().getValue().toString());
        if (is_default && (is_type ? symbol.as<TypeParameterSymbol>().isOverridden()
                                   : symbol.as<ParameterSymbol>().isOverridden())) {
            *is_default = false;
        }
    }
    return result;
}

Net net(const ValueSymbol& symbol, std::string name) {
    const auto& type = symbol.getType();
    const auto* syntax = symbol.getDeclaredType()->getTypeSyntax();
    auto text = type.toString();
    if (syntax && syntax->kind == SyntaxKind::RegType && text.starts_with("logic")) {
        text.replace(0, 5, "reg");
    }
    if (symbol.kind == SymbolKind::Net) {
        const auto net_type = symbol.as<NetSymbol>().netType.name;
        if (!syntax || syntax->kind == SyntaxKind::ImplicitType) {
            if (text.starts_with("logic")) text.replace(0, 5, net_type);
        } else {
            text = std::string(net_type) + ' ' + text;
        }
    }
    return {std::move(name), std::move(text), bit_width(type)};
}

// A symbol's path relative to the elaborated module body. Generate blocks and
// arrays keep their index or Slang-synthesized name, e.g. g[0].u or arr[0].
std::string local_name(const Symbol& symbol, const InstanceBodySymbol& body) {
    const auto prefix = body.getHierarchicalPath() + '.';
    auto path = symbol.getHierarchicalPath();
    if (path.starts_with(prefix)) path.erase(0, prefix.size());
    return path;
}

// Visits body members and generate scopes in declaration order. Submodules are
// separate graphs and are never entered.
template <class Visit>
void walk_scope(const Scope& scope, Visit&& visit) {
    for (const auto& symbol : scope.members()) {
        if (symbol.kind == SymbolKind::GenerateBlock) {
            const auto& block = symbol.as<GenerateBlockSymbol>();
            if (!block.isUninstantiated) walk_scope(block, visit);
        } else if (symbol.kind == SymbolKind::GenerateBlockArray) {
            walk_scope(symbol.as<GenerateBlockArraySymbol>(), visit);
        } else if (symbol.kind == SymbolKind::InstanceArray) {
            walk_scope(symbol.as<InstanceArraySymbol>(), visit);
        } else {
            visit(symbol);
        }
    }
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

void connect(const InstanceSymbol& child, const std::string& instance,
             const std::unordered_map<const Symbol*, std::string>& names, Module& module) {
    for (const auto* conn : child.getPortConnections()) {
        if (conn->port.kind != SymbolKind::Port || conn->port.name.empty()) continue;
        const auto* expr = conn->getExpression();
        if (!expr) continue;
        const auto& port = conn->port.as<PortSymbol>();
        std::unordered_set<const Symbol*> reads, writes;
        auto add = [&](const Symbol& symbol, bool write) {
            const auto found = names.find(&symbol);
            if (found == names.end() || !(write ? writes : reads).insert(&symbol).second) return;
            module.endpoints.push_back({found->second, instance, std::string(port.name),
                                        write ? "driver" : "consumer"});
        };
        if (port.direction != ArgumentDirection::Out) read_connection(*expr, add);
        if (port.direction != ArgumentDirection::In) write_connection(*expr, add);
    }
}

Module build_module(const InstanceBodySymbol& body, const slang::SourceManager& sources) {
    const auto& def = body.getDefinition();
    Module module;
    module.name = def.name;
    module.parameters = parameter_map(body);
    module.source = source_range(def.getSyntax()->sourceRange(), sources);
    // Every net and variable in the body and its generate scopes is one module
    // net named by its flattened path; the map resolves connection endpoints.
    std::unordered_map<const Symbol*, std::string> names;
    std::unordered_set<std::string> nets;
    walk_scope(body, [&](const Symbol& symbol) {
        if (symbol.kind != SymbolKind::Net && symbol.kind != SymbolKind::Variable) return;
        auto name = local_name(symbol, body);
        nets.insert(name);
        names.emplace(&symbol, name);
        module.nets.push_back(net(symbol.as<ValueSymbol>(), std::move(name)));
    });
    // Reset and enable candidates must be an input port, so the symbols behind
    // each input port are collected along with the net names: an internal
    // register used as a condition is never a control signal.
    std::unordered_set<const Symbol*> inputs;
    for (const auto* symbol : body.getPortList()) {
        if (symbol->kind != SymbolKind::Port || symbol->name.empty()) continue;
        const auto& port = symbol->as<PortSymbol>();
        module.ports.push_back({std::string(port.name), direction(port.direction)});
        if (port.direction == ArgumentDirection::In) {
            // A simple port names its internal net directly; an expression port
            // contributes every net its expression references.
            if (port.internalSymbol) inputs.insert(port.internalSymbol);
            if (const auto* expr = port.getInternalExpr()) {
                expr->visitSymbolReferences(
                    [&](const Expression&, const Symbol& referenced) { inputs.insert(&referenced); });
            }
        }
        if (nets.insert(std::string(port.name)).second) {
            module.nets.push_back({std::string(port.name), port.getType().toString(), bit_width(port.getType())});
        }
    }
    walk_scope(body, [&](const Symbol& symbol) {
        if (symbol.kind == SymbolKind::Instance) {
            const auto& child = symbol.as<InstanceSymbol>();
            if (!child.isModule()) return;
            auto name = local_name(child, body);
            module.instances.push_back({name, std::string(child.getDefinition().name),
                                        instance_range(child, sources), parameter_map(child.body)});
            connect(child, name, names, module);
        } else if (symbol.kind == SymbolKind::UninstantiatedDef) {
            const auto& child = symbol.as<UninstantiatedDefSymbol>();
            if (!child.isChecker()) {
                module.instances.push_back({local_name(child, body), std::string(child.definitionName),
                                            instance_range(child, sources), {}});
            }
        }
    });
    append_blocks(body, names, inputs, sources, module);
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

struct BodyEntry {
    const InstanceBodySymbol* body = nullptr;
    bool is_default = false;
};

using BodyMap = std::map<std::pair<std::string, std::map<std::string, std::string>>, BodyEntry>;

// Bodies with equal parameter values are one published variant. A variant is
// the default when at least one reachable body uses no parameter overrides.
void add_body(BodyMap& bodies, const InstanceSymbol& instance) {
    bool is_default = true;
    auto parameters = parameter_map(instance.body, &is_default);
    auto& entry = bodies[{std::string(instance.getDefinition().name), std::move(parameters)}];
    if (!entry.body) entry.body = &instance.body;
    entry.is_default = entry.is_default || is_default;
}

void find_bodies(const Scope& scope, BodyMap& bodies, std::unordered_set<const InstanceBodySymbol*>& visited) {
    for (const auto& symbol : scope.members()) {
        if (symbol.kind == SymbolKind::Instance) {
            const auto& instance = symbol.as<InstanceSymbol>();
            if (instance.isModule()) add_body(bodies, instance);
            const auto* body = instance.getCanonicalBody();
            if (!body) body = &instance.body;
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

std::filesystem::file_time_type current_mtime(const std::filesystem::path& file) {
    std::error_code error;
    const auto mtime = std::filesystem::last_write_time(file, error);
    return error ? std::filesystem::file_time_type{} : mtime;
}

}  // namespace

AnalysisResult analyze_project(const std::vector<SourceSnapshot>& sources,
                               const std::vector<SourceSnapshot>& headers,
                               const std::vector<std::filesystem::path>& include_dirs,
                               const std::vector<std::string>& defines,
                               bool discover_headers) {
    slang::SourceManager manager;
    // Admitted snapshots are parsed as design files, so include lookup uses
    // their in-memory text and never reopens them from disk.
    std::unordered_set<std::filesystem::path> admitted;
    if (sources.empty()) throw std::runtime_error("no RTL sources to analyze");
    slang::Bag syntax_options;
    slang::parsing::PreprocessorOptions preprocessor;
    preprocessor.additionalIncludePaths = include_dirs;
    preprocessor.predefines = defines;
    syntax_options.set(preprocessor);

    // Parse the registered sources first. Registered headers are recovered
    // from the include buffers below instead of being registered twice.
    std::vector<std::shared_ptr<SyntaxTree>> trees;
    auto add_tree = [&](const std::filesystem::path& file, std::string_view text) {
        if (!admitted.insert(file).second) return;
        const auto buffer = manager.assignText(file.generic_string(), text);
        trees.push_back(SyntaxTree::fromBuffer(buffer, manager, syntax_options));
        check_errors(trees.back()->diagnostics(), manager);
    };
    // Parse the registered sources. Headers reach the design through their
    // include buffers below, so each path is registered in the source manager
    // exactly once and never duplicated.
    for (const auto& source : sources) add_tree(source.file, source.text);

    // Buffers opened by the preprocessor are the only headers that were really
    // used, including transitive and repeated includes. Each is captured once.
    std::vector<SourceSnapshot> discovered_headers;
    std::vector<slang::SourceBuffer> new_headers;
    for (const auto id : manager.getAllBuffers()) {
        if (manager.getBufferKind(id) != slang::SourceManager::BufferKind::IncludeFile) continue;
        const auto path = manager.getFullPath(id);
        if (path.empty() || admitted.contains(path)) continue;
        const auto registered = std::find_if(headers.begin(), headers.end(),
                                             [&](const SourceSnapshot& item) { return item.file == path; });
        if (!discover_headers && registered == headers.end()) {
            const auto from = manager.getIncludedFrom(id);
            const auto loc = source_range({from, from}, manager);
            throw std::runtime_error(loc.file.string() + ':' + std::to_string(loc.start_line) +
                                     ": include file is not registered in the project snapshot: " +
                                     path.string());
        }
        if (registered != headers.end()) continue;  // Registered and already a design unit.
        const auto text = manager.getSourceText(id);
        new_headers.push_back({text, nullptr, id});
        discovered_headers.push_back({path, std::string(text), current_mtime(path)});
    }
    // Every header this analysis used is reported back so the caller can
    // publish the exact snapshot set that produced the graph. Registered
    // headers that no source opened still join the design as their own unit.
    for (const auto& header : headers) {
        bool opened = false;
        for (const auto id : manager.getAllBuffers()) {
            if (manager.getFullPath(id) == header.file) opened = true;
        }
        if (!opened) add_tree(header.file, header.text);
        discovered_headers.push_back(header);
    }
    // Parse the discovered header buffers as separate units so their
    // definitions join the design. Re-assigning their text would duplicate the
    // buffer that the preprocessor already owns.
    for (const auto& buffer : new_headers) {
        trees.push_back(SyntaxTree::fromBuffer(buffer, manager, syntax_options));
        check_errors(trees.back()->diagnostics(), manager);
    }

    // Every module this design defines is elaborated as a top in its own right,
    // so each one is published with its default parameters and stays queryable
    // even when the design only ever instantiates it with overrides. Leaving the
    // top choice to Slang would drop such a module's default variant. A later
    // node replaces the whole project pass with one request-scoped elaboration
    // of the requested top.
    slang::Bag all_options;
    all_options.set(preprocessor);
    CompilationOptions options;
    {
        Compilation definitions(all_options);
        for (const auto& tree : trees) definitions.addSyntaxTree(tree);
        for (const auto* symbol : definitions.getDefinitions()) {
            if (symbol->kind != SymbolKind::Definition) continue;
            const auto& def = symbol->as<DefinitionSymbol>();
            // A module with a required parameter cannot be elaborated on its own,
            // so only a module that every parameter defaults can be this kind of
            // top; the others are still published through their instantiators.
            if (def.definitionKind == DefinitionKind::Module &&
                std::ranges::all_of(def.parameters, &DefinitionSymbol::ParameterDecl::hasDefault)) {
                options.topModules.insert(def.name);
            }
        }
    }
    // A design module that refers to a missing module still compiles, so the
    // rest of the graph is published.
    options.flags |= CompilationFlags::IgnoreUnknownModules;
    all_options.set(options);
    Compilation compilation(all_options);
    for (const auto& tree : trees) compilation.addSyntaxTree(tree);
    check_errors(compilation.getAllDiagnostics(), manager);

    BodyMap bodies;
    for (const auto* instance : compilation.getRoot().topInstances) {
        if (instance->isModule()) add_body(bodies, *instance);
    }
    std::unordered_set<const InstanceBodySymbol*> visited;
    for (const auto* instance : compilation.getRoot().topInstances) find_bodies(instance->body, bodies, visited);
    std::vector<Module> modules;
    for (const auto& [key, entry] : bodies) {
        Module module = build_module(*entry.body, manager);
        module.is_default = entry.is_default;
        modules.push_back(std::move(module));
    }
    check_errors(compilation.getAllDiagnostics(), manager);
    std::sort(discovered_headers.begin(), discovered_headers.end(),
              [](const SourceSnapshot& a, const SourceSnapshot& b) { return a.file < b.file; });
    return {std::move(modules), std::move(discovered_headers)};
}

}  // namespace live_schematic
