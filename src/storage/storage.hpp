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
    void publish(const std::vector<SourceSnapshot>& sources, const std::vector<Module>& modules);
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

    // A layout is an opaque JSON object or null, stored per (module variant,
    // object name). Only the names present in the maps are written: this is a
    // merge, not a replacement. An unknown module variant or object name
    // rejects the whole request, so one transaction writes all or nothing.
    using LayoutMap = std::map<std::string, nlohmann::json>;
    // The request body's instances or nets member, or an empty map when it is
    // absent or null. Values must be objects or null; anything else is rejected.
    static LayoutMap layout_map(const nlohmann::json& body, const char* field);
    void write_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                      const LayoutMap& instances, const LayoutMap& nets);

private:
    using Id = sqlite3_int64;

    Id variant(const std::string& name, const std::map<std::string, std::string>& parameters) const;
    Id logic_block_id(Id module, const std::string& key) const;
    Id logic_block_by_name(Id module, const std::string& name) const;
    Id member_id(Id module, const std::string& kind, const std::string& name) const;
    void write_layouts(Id module, const char* table, const LayoutMap& layouts) const;
    Id parent_id(Id module, const nlohmann::json& value) const;
    // The member row naming this block is its only parent link.
    Id parent_of(Id block) const;
    void set_parent(Id block, Id parent);
    nlohmann::json logic_block_rows(Id module) const;

    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db_{nullptr, sqlite3_close};
};

}  // namespace live_schematic
