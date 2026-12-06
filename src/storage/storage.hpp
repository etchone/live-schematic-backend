#pragma once

#include "analysis/project.hpp"

#include <map>
#include <memory>
#include <nlohmann/json.hpp>
#include <sqlite3.h>
#include <stdexcept>
#include <string>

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
    // Publishes the analysis incrementally, in one transaction. A source file is
    // upserted by path; each module variant in modules has its whole graph
    // replaced and no other module is touched. Layouts and the logic blocks of
    // the replaced variants are carried over by name. declarations is the
    // start-up module scan of the ordinary sources; it is written in the same
    // transaction and is only read back by the index, never by the analysis.
    void publish(const std::vector<SourceSnapshot>& sources,
                 const std::vector<SourceDeclaration>& declarations,
                 const std::vector<Module>& modules);
    nlohmann::json module(const std::string& name,
                          const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json module_source(const std::string& name) const;
    nlohmann::json instance_source(const std::string& module, const std::string& instance) const;

    // Logic blocks and their attribution are defined by REST only; RTL analysis
    // never produces them. Reparse rebinds them by module variant and name.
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
    bool module_exists(const std::string& module, const std::map<std::string, std::string>& parameters) const;
    // Whole-document replacement. Throws the same QueryError as a query for an
    // unknown parameter name, and RequestError::not_found for an unknown module
    // variant; the caller checks existence before clearing.
    void write_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                      const nlohmann::json& document);
    void clear_layout(const std::string& module, const std::map<std::string, std::string>& parameters);

private:
    using Id = sqlite3_int64;

    Id variant(const std::string& name, const std::map<std::string, std::string>& parameters) const;
    nlohmann::json layout_document(Id module) const;
    Id logic_block_id(Id module, const std::string& key) const;
    Id logic_block_by_name(Id module, const std::string& name) const;
    Id member_id(Id module, const std::string& kind, const std::string& name) const;
    Id parent_id(Id module, const nlohmann::json& value) const;
    // The member row naming this block is its only parent link.
    Id parent_of(Id block) const;
    void set_parent(Id block, Id parent);
    nlohmann::json logic_block_rows(Id module) const;

    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db_{nullptr, sqlite3_close};
};

}  // namespace live_schematic
