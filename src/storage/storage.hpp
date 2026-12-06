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

class Storage {
public:
    explicit Storage(const std::filesystem::path& database);
    void publish(const std::vector<SourceSnapshot>& sources, const std::vector<Module>& modules);
    nlohmann::json module(const std::string& name,
                          const std::map<std::string, std::string>& parameters = {}) const;
    nlohmann::json module_source(const std::string& name) const;
    nlohmann::json instance_source(const std::string& module, const std::string& instance) const;

private:
    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db_{nullptr, sqlite3_close};
};

}  // namespace live_schematic
