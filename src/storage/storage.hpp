#pragma once

#include "analysis/project.hpp"

#include <filesystem>
#include <map>
#include <memory>
#include <nlohmann/json.hpp>
#include <set>
#include <sqlite3.h>
#include <stdexcept>
#include <string>
#include <vector>

namespace live_schematic {

// A module query whose parameter names or combination cannot select one variant.
class QueryError : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

// A rejected REST request: the caller supplied invalid data, the target is
// unknown, or the change conflicts with committed state.
class RequestError : public std::runtime_error {
public:
    enum class Kind { invalid, not_found, conflict };

    RequestError(Kind kind, const std::string& message) : std::runtime_error(message), kind(kind) {}
    const Kind kind;
};

class Storage {
public:
    explicit Storage(const std::filesystem::path& database);
    // Publishes in one transaction. A source file is upserted by path; each
    // declared module is upserted into the declaration index with its origin
    // flag; each module variant in `modules` has its whole graph replaced and no
    // other module is touched. Layouts and the logic blocks of the replaced
    // variants are carried over by name, and every written variant records its
    // input files and their mtimes. An empty `modules` list is the start-up
    // publish: only the schema, the source snapshots and the index are written,
    // so existing module rows and their freshness records stay untouched.
    void publish(const std::vector<SourceSnapshot>& sources,
                 const std::vector<SourceDeclaration>& declarations,
                 const std::vector<Module>& modules);

    // Whether a module variant can be served without a new analysis. current
    // means it is in the library and every file recorded in module_inputs still
    // has that mtime; a missing input file is stale, as the design requires.
    enum class VariantState { absent, current, stale };
    VariantState variant_state(const std::string& name,
                               const std::map<std::string, std::string>& parameters = {}) const;
    // Removes what a rescan proved to be gone, in one transaction. `ordinary`
    // is the rebuilt index: an entry for every ordinary file the file list
    // loaded, with the declarations its current text has, or with none when the
    // file no longer exists. `library` is every name a `-v` text declares and
    // `expired` the files whose text changed behind an unchanged mtime.
    //
    // A module is removed only when the ordinary index attributed it to the very
    // file that published it and no ordinary file declares the name any more, so
    // a module that only a header or a macro produced has no such row and is
    // never a candidate, a name that moved to another file keeps its data, and a
    // library text that still declares a name keeps it. Removal drops every
    // parameter variant and the cascade takes its instances, nets, ports,
    // endpoints, clock domains, blocks, logic blocks, members and module_inputs;
    // its layouts and source files stay. An instance that named a removed module
    // is nulled by its foreign key, and an owner whose instance names a
    // declaration no earlier index row had is expired, so its next request binds
    // what the earlier analysis could not. An ordinary file gets exactly the
    // index rows it declares now, including none; a `-v` row is never dropped,
    // because the library answer stands until a start reads that file again.
    // Each variant recorded against a file in `expired` loses its whole
    // module_inputs record, so it re-analyses on its next request.
    void rescan(const std::vector<SourceDeclaration>& ordinary,
                const std::set<std::string>& library,
                const std::set<std::filesystem::path>& expired);
    // Re-reads the project file list's effective state in one transaction.
    // `sources` holds the ordinary snapshots and `library` the `-v` snapshots
    // the reloaded list loaded; `declarations` holds their scanned declarations,
    // with from_library set for the `-v` files. The declaration index is rebuilt
    // exactly: ordinary rows come from `declarations`, and a `-v` file keeps its
    // rows only when it was admitted before and is still listed, with the names
    // its new text declares.
    // A module that the old index proved (some row declared its name) is removed
    // when no reloaded ordinary or `-v` text declares the name any more; its
    // analysis data cascades, while its layout and source files stay. Matching
    // by name keeps this true after a declaration moved between files, even when
    // the module row still names a file that has since left the list. A module
    // kept only by an unadmitted `-v` text adds no index row, so its proof is
    // carried in the connection's temp database across reloads until a real
    // declaration, admission or removal clears it. Modules that no index or
    // proof ever attributed (a header declaration) are never candidates.
    // `configuration` replaces analysis_config, and a differing
    // configuration clears every module_inputs record so each variant
    // re-analyses on its next request. Unreferenced source files that left the
    // project are dropped. A SQLite failure rolls the whole transaction back.
    void reload(const std::string& configuration,
                const std::vector<SourceSnapshot>& sources,
                const std::vector<SourceSnapshot>& library,
                const std::vector<SourceDeclaration>& declarations);
    // The source file the declaration index says declares this module, ordered
    // by path when a name is declared more than once; empty when no row exists.
    // A module declared in a header has no index row, because headers are never
    // scanned.
    std::filesystem::path declaration_file(const std::string& name) const;
    // The source file of the module's published row (its default variant first),
    // or empty. This is the last resort for locating a module whose declaration
    // is not in the index, e.g. one declared in a header that a closure published.
    std::filesystem::path published_source_file(const std::string& name) const;

    // Records the analysis configuration that produced the library: its include
    // environment and exact file sets, serialized in their original order by the
    // caller and compared byte for byte. When it differs from the stored text,
    // every recorded module input is cleared. The graphs may have been computed
    // under other macros, so their mtimes no longer mean anything; a variant
    // without inputs is stale and re-analyses on its next request. The module
    // rows themselves stay, because incremental publishing never prunes the
    // accumulated library (decision 12) and a rescan is the only thing allowed
    // to remove it.
    void set_configuration(const std::string& configuration);
    nlohmann::json module(const std::string& name,
                          const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json module_source(const std::string& name,
                                 const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json instance_source(const std::string& module, const std::string& instance,
                                   const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json port_source(const std::string& module, const std::string& port,
                               const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json net_source(const std::string& module, const std::string& net,
                              const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json block_source(const std::string& module, const std::string& block,
                                const std::map<std::string, std::string>& parameters = {}) const;

    // Logic blocks are authored through REST, and RTL analysis supplies automatic
    // candidates created only when a variant is first published. Reparse rebinds
    // them by module variant and name while keeping their ids. A member belongs
    // to at most one logic block.
    nlohmann::json logic_blocks(const std::string& module,
                                const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json create_logic_block(const std::string& module,
                                      const std::map<std::string, std::string>& parameters,
                                      const nlohmann::json& body);
    void update_logic_block(const std::string& module,
                            const std::map<std::string, std::string>& parameters,
                            const std::string& block, const nlohmann::json& body);
    void delete_logic_block(const std::string& module,
                            const std::map<std::string, std::string>& parameters,
                            const std::string& block);
    void set_logic_block_members(const std::string& module,
                                 const std::map<std::string, std::string>& parameters,
                                 const std::string& block, const nlohmann::json& body);

    // A layout is one opaque canvas document per (module, parameter variant).
    // The backend only requires it to be a JSON object and never interprets its
    // members. module_layouts has no foreign key, so reparse neither reads nor
    // writes it: a variant that disappears keeps its document, and the document
    // is served again unchanged once the variant is published once more.
    // module() also carries the document as its top-level "layout" member.
    // Both lookups return {module_name: json} instead of reporting "not found"
    // as json null, because a variant without a document is a normal state.
    nlohmann::json layout(const std::string& module,
                          const std::map<std::string, std::string>& parameters = {}) const;
    // Whole-document replacement. Throws the same QueryError as a query for an
    // unknown parameter name, and RequestError::not_found for an unknown module
    // variant; the caller checks existence before clearing.
    void write_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                      const nlohmann::json& document);
    void clear_layout(const std::string& module, const std::map<std::string, std::string>& parameters);

private:
    using Id = sqlite3_int64;

    Id variant(const std::string& name, const std::map<std::string, std::string>& parameters) const;
    bool inputs_current(Id module) const;
    nlohmann::json layout_document(Id module) const;
    Id logic_block_id(Id module, const std::string& key) const;
    Id logic_block_by_name(Id module, const std::string& name) const;
    Id member_id(Id module, const std::string& kind, const std::string& name) const;
    Id owner_of(const std::string& kind, Id member) const;
    Id parent_id(Id module, const nlohmann::json& value) const;
    // The member row naming this block is its only parent link.
    Id parent_of(Id block) const;
    void set_parent(Id block, Id parent);
    nlohmann::json logic_block_rows(Id module) const;

    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db_{nullptr, sqlite3_close};
};

}  // namespace live_schematic
