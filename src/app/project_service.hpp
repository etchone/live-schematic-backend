#pragma once

#include "analysis/project.hpp"
#include "project/filelist.hpp"
#include "storage/storage.hpp"

#include <filesystem>
#include <map>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <vector>

namespace live_schematic {

class ReparseError : public std::runtime_error {
public:
    enum class Kind { not_found, invalid_source };

    ReparseError(Kind kind, const std::string& message) : std::runtime_error(message), kind(kind) {}
    const Kind kind;
};

class ProjectService {
public:
    ProjectService(std::filesystem::path filelist, std::filesystem::path database);

    nlohmann::json module(const std::string& name,
                          const std::map<std::string, std::string>& parameters = {});
    nlohmann::json module_source(const std::string& name);
    nlohmann::json instance_source(const std::string& module, const std::string& instance);
    nlohmann::json logic_blocks(const std::string& module,
                                const std::map<std::string, std::string>& parameters = {});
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
    // Writes the instance and net layouts named by the body in one transaction;
    // see Storage::write_layout.
    void write_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                      const nlohmann::json& body);
    void reparse();
    void reparse_file(const std::filesystem::path& file);

private:
    void publish(std::vector<Module> modules, const std::vector<SourceSnapshot>& headers);

    const std::filesystem::path filelist_;
    Filelist filelist_options_;
    std::vector<SourceSnapshot> sources_;
    std::vector<SourceSnapshot> headers_;
    std::unique_ptr<Storage> storage_;
    mutable std::mutex mutex_;
};

}  // namespace live_schematic
