#pragma once

#include "analysis/project.hpp"

#include <memory>
#include <nlohmann/json.hpp>
#include <sqlite3.h>

namespace live_schematic {

class Storage {
public:
    explicit Storage(const std::filesystem::path& database);
    void publish(const std::vector<std::filesystem::path>& sources, const std::vector<Module>& modules);
    nlohmann::json module(const std::string& name) const;
    nlohmann::json module_source(const std::string& name) const;
    nlohmann::json instance_source(const std::string& module, const std::string& instance) const;

private:
    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db_{nullptr, sqlite3_close};
};

}  // namespace live_schematic
