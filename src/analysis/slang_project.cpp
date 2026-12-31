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
#include <functional>
#include <limits>
#include <map>
#include <set>
#include <string_view>
#include <unordered_map>
#include <unordered_set>

namespace live_schematic {
namespace {

// The same path the publisher stores, so a module input can be looked up by it.
std::filesystem::path normalized(const std::filesystem::path& path) {
    std::error_code error;
    const auto canonical = std::filesystem::weakly_canonical(path, error);
    return error ? path : canonical;
}

}  // namespace

SourceRange source_range(slang::SourceRange range, const slang::SourceManager& sources) {
    auto start = range.start();
    auto end = range.end();
    // Tokens produced by a macro live in a virtual buffer with no full path.
    // Map them back to the real call site where the macro was expanded.
    if (sources.isMacroLoc(start)) start = sources.getFullyExpandedLoc(start);
    if (sources.isMacroLoc(end)) end = sources.getFullyExpandedLoc(end);
    // Keep the original file location for cross-buffer endpoints; expanding
    // macro arguments here would collapse their line ranges.
    if (start.buffer() != end.buffer()) {
        start = sources.getFullyExpandedLoc(start);
        end = sources.getFullyExpandedLoc(end);
    }
    if (end.offset() > start.offset() && start.buffer() == end.buffer()) end -= 1;
    if (!start || start == slang::SourceLocation::NoLocation) return {};
    const auto line = static_cast<int>(sources.getLineNumber(start));
    const auto last = end.buffer() == start.buffer() ? static_cast<int>(sources.getLineNumber(end)) : line;
    return {normalized(sources.getFullPath(start.buffer())), line, std::max(line, last)};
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

bool located(const SourceRange& range) {
    return !range.file.empty() && range.start_line >= 1 && range.end_line >= range.start_line;
}

std::optional<SourceRange> syntax_source(const slang::syntax::SyntaxNode* syntax,
                                         const slang::SourceManager& sources) {
    if (!syntax) return std::nullopt;
    auto range = source_range(syntax->sourceRange(), sources);
    return located(range) ? std::optional<SourceRange>(range) : std::nullopt;
}

std::optional<SourceRange> location_source(slang::SourceLocation location,
                                           const slang::SourceManager& sources) {
    if (!location || location == slang::SourceLocation::NoLocation) return std::nullopt;
    auto range = source_range({location, location}, sources);
    return located(range) ? std::optional<SourceRange>(range) : std::nullopt;
}

std::optional<SourceRange> symbol_source(const Symbol& symbol, const slang::SourceManager& sources) {
    if (auto range = syntax_source(symbol.getSyntax(), sources)) return range;
    return location_source(symbol.location, sources);
}

std::optional<SourceRange> port_source(const PortSymbol& port, const slang::SourceManager& sources) {
    if (port.internalSymbol) {
        if (auto range = syntax_source(port.internalSymbol->getSyntax(), sources)) return range;
    }
    if (auto range = syntax_source(port.getSyntax(), sources)) return range;
    return location_source(port.location, sources);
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

Net net(const ValueSymbol& symbol, std::string name, const slang::SourceManager& sources) {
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
    return {std::move(name), std::move(text), bit_width(type), symbol_source(symbol, sources)};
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
        module.nets.push_back(net(symbol.as<ValueSymbol>(), std::move(name), sources));
    });
    // Reset and enable candidates must be an input port, so the symbols behind
    // each input port are collected along with the net names: an internal
    // register used as a condition is never a control signal.
    std::unordered_set<const Symbol*> inputs;
    for (const auto* symbol : body.getPortList()) {
        if (symbol->kind != SymbolKind::Port || symbol->name.empty()) continue;
        const auto& port = symbol->as<PortSymbol>();
        const auto source = port_source(port, sources);
        module.ports.push_back({std::string(port.name), direction(port.direction), source});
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
            module.nets.push_back({std::string(port.name), port.getType().toString(), bit_width(port.getType()),
                                   std::move(source)});
        }
    }
    std::unordered_map<const Symbol*, std::string> instance_names;
    walk_scope(body, [&](const Symbol& symbol) {
        if (symbol.kind == SymbolKind::Instance) {
            const auto& child = symbol.as<InstanceSymbol>();
            if (!child.isModule()) return;
            auto name = local_name(child, body);
            instance_names.emplace(&symbol, name);
            module.instances.push_back({name, std::string(child.getDefinition().name),
                                        instance_range(child, sources), parameter_map(child.body)});
            connect(child, name, names, module);
        } else if (symbol.kind == SymbolKind::UninstantiatedDef) {
            const auto& child = symbol.as<UninstantiatedDefSymbol>();
            if (!child.isChecker()) {
                auto name = local_name(child, body);
                instance_names.emplace(&symbol, name);
                module.instances.push_back({name, std::string(child.definitionName),
                                            instance_range(child, sources), {}});
            }
        }
    });
    append_blocks(body, instance_names, names, inputs, sources, module);
    return module;
}

void check_errors(const slang::Diagnostics& diagnostics, const slang::SourceManager& sources) {
    for (const auto& diagnostic : diagnostics) {
        if (!diagnostic.isError()) continue;
        slang::DiagnosticEngine engine(sources);
        auto loc = source_range({diagnostic.location, diagnostic.location}, sources);
        auto message = engine.formatMessage(diagnostic);
        if (!loc.file.empty()) message = loc.file.string() + ':' + std::to_string(loc.start_line) + ": " + message;
        throw AnalysisError(message);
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
    if (error) throw AnalysisError(file.string() + ":1: cannot read include file");
    return mtime;
}

[[noreturn]] void duplicate_source(const std::filesystem::path& file, std::string_view cause) {
    throw AnalysisError(file.string() + ":1: duplicate RTL source buffer: " + std::string(cause));
}

}  // namespace

AnalysisResult analyze_project(const std::vector<SourceSnapshot>& sources,
                               std::string_view top,
                               const std::vector<std::filesystem::path>& include_dirs,
                               const std::vector<std::string>& defines,
                               const std::vector<std::string>& undefines) {
    if (sources.empty()) throw AnalysisError("no RTL sources to analyze");
    slang::SourceManager manager;
    // Search +incdir/-I before the including file's directory, as VCS does.
    manager.setIncDirFirst(true);
    slang::Bag bag;
    slang::parsing::PreprocessorOptions preprocessor;
    preprocessor.additionalIncludePaths = include_dirs;
    preprocessor.predefines = defines;
    preprocessor.undefines = undefines;
    bag.set(preprocessor);

    // Every admitted source is parsed from its in-memory text, so the design
    // units are exactly the snapshots whose mtimes the publish records.
    std::set<std::filesystem::path> design_files;
    std::vector<std::shared_ptr<SyntaxTree>> trees;
    std::vector<slang::SourceBuffer> buffers;
    for (const auto& source : sources) {
        // Slang throws a generic runtime_error when the same path is assigned
        // twice, which would surface as a 500; name the conflict and its fix.
        if (design_files.contains(source.file)) {
            duplicate_source(source.file,
                             "the file is listed more than once in the file list; remove the repeated source entry");
        }
        design_files.insert(source.file);
        buffers.push_back(manager.assignText(source.file.generic_string(), source.text));
    }
    // The list is one compilation unit in order: a `define in one file is
    // visible to the files after it, but a `+define+`/`-D` predefine wins.
    trees.push_back(SyntaxTree::fromBuffers(buffers, manager, bag));
    check_errors(trees.back()->diagnostics(), manager);

    // Every include buffer the preprocessor opened is a real input of the graph.
    // It also joins the design as its own unit, because a module may be declared
    // in a header. Its include edges are kept so each variant can name the whole
    // closure it was computed from.
    std::vector<SourceSnapshot> headers;
    std::vector<slang::SourceBuffer> header_buffers;
    std::map<std::filesystem::path, std::vector<std::filesystem::path>> includes;
    for (const auto id : manager.getAllBuffers()) {
        if (manager.getBufferKind(id) != slang::SourceManager::BufferKind::IncludeFile) continue;
        const auto path = normalized(manager.getFullPath(id));
        const auto from = manager.getIncludedFrom(id);
        if (from) includes[normalized(manager.getFullPath(from.buffer()))].push_back(path);
        // A listed file the unit also includes reuses its assigned buffer; the
        // conflict is reported here for both listing orders.
        if (design_files.contains(path)) {
            duplicate_source(path, "the file is included by another source and also listed as a file list source; "
                                   "remove it from the file list or remove the include");
        }
        const auto text = manager.getSourceText(id);
        headers.push_back({path, std::string(text), current_mtime(path)});
        header_buffers.push_back({text, nullptr, id});
    }
    // Headers join as their own units with the unit's final macros, so a header
    // may use a `define its includer made. Re-assigning text duplicates buffers.
    const auto inherited = trees.front()->getDefinedMacros();
    for (const auto& buffer : header_buffers) {
        trees.push_back(SyntaxTree::fromBuffer(buffer, manager, bag, inherited));
        check_errors(trees.back()->diagnostics(), manager);
    }

    // Only the requested module is a top, so the variants that get published are
    // exactly the ones its closure produces; its own default variant is always
    // among them. Unknown instantiated modules are tolerated.
    CompilationOptions options;
    options.topModules.insert(top);
    options.flags |= CompilationFlags::IgnoreUnknownModules;
    bag.set(options);
    Compilation compilation(bag);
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

    // The files declared inside the variant: its own source and the include
    // closure it opened. The caller completes the record with the modules it
    // instantiates, because only the caller can resolve them against the library.
    std::map<std::filesystem::path, std::set<std::filesystem::path>> closures;
    const std::function<const std::set<std::filesystem::path>&(const std::filesystem::path&)> closure =
        [&](const std::filesystem::path& file) -> const std::set<std::filesystem::path>& {
        auto [entry, inserted] = closures.try_emplace(normalized(file));
        if (!inserted) return entry->second;
        entry->second.insert(entry->first);
        const auto children = includes.find(entry->first);
        if (children != includes.end()) {
            for (const auto& child : children->second) {
                const auto& nested = closure(child);
                if (&nested != &entry->second) entry->second.insert(nested.begin(), nested.end());
            }
        }
        return entry->second;
    };
    // Macros carry forward, so a variant also depends on every design source
    // before its own; a module declared in a header, on all of them.
    std::vector<std::filesystem::path> order;
    for (const auto& source : sources) order.push_back(normalized(source.file));
    for (auto& module : modules) {
        const auto& files = closure(module.source.file);
        module.inputs.assign(files.begin(), files.end());
        const auto own = std::find(order.begin(), order.end(), module.source.file);
        module.inputs.insert(module.inputs.end(), order.begin(), own);
    }

    std::sort(headers.begin(), headers.end(),
              [](const SourceSnapshot& a, const SourceSnapshot& b) { return a.file < b.file; });
    return {std::move(modules), std::move(headers)};
}

}  // namespace live_schematic
