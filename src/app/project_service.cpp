#include "project_service.hpp"

#include "project/filelist.hpp"
#include "project/module_scan.hpp"

#include <utility>

namespace live_schematic {
namespace fs = std::filesystem;

namespace {

struct LoadedProject {
    Filelist filelist;
    // Every analysed source: the ordinary ones followed by the `-v` library
    // ones, which this node still parses like any other. Publishing them keeps
    // a `-v` module queryable.
    std::vector<SourceSnapshot> sources;
    // The start-up module scan. It covers ordinary sources only: a library
    // file is indexed when a later node parses it on demand.
    std::vector<SourceDeclaration> declarations;
};

LoadedProject load_project(const fs::path& filelist) {
    auto options = load_project_filelist(filelist);
    LoadedProject project{std::move(options), {}, {}};
    auto& list = project.filelist;
    project.sources.reserve(list.sources.size() + list.library_sources.size());
    project.declarations.reserve(list.sources.size());
    for (const auto& source : list.sources) {
        project.sources.push_back(read_source_snapshot(source));
        project.declarations.push_back({source, module_declarations(project.sources.back().text)});
    }
    for (const auto& source : list.library_sources) project.sources.push_back(read_source_snapshot(source));
    return project;
}

}  // namespace

ProjectService::ProjectService(fs::path filelist, fs::path database) {
    // This node still parses the whole project at start-up and publishes every
    // module variant, so the analysis admits any header it reaches.
    auto project = load_project(filelist);
    auto analysis = analyze_project(project.sources, {}, project.filelist.include_dirs,
                                    project.filelist.defines, true);
    std::vector<SourceSnapshot> published = std::move(project.sources);
    published.insert(published.end(), analysis.headers.begin(), analysis.headers.end());
    storage_ = std::make_unique<Storage>(database);
    storage_->publish(published, project.declarations, std::move(analysis.modules));
}

nlohmann::json ProjectService::module(const std::string& name,
                                      const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    return storage_->module(name, parameters);
}

nlohmann::json ProjectService::module_source(const std::string& name) {
    std::lock_guard lock(mutex_);
    return storage_->module_source(name);
}

nlohmann::json ProjectService::instance_source(const std::string& module, const std::string& instance) {
    std::lock_guard lock(mutex_);
    return storage_->instance_source(module, instance);
}

nlohmann::json ProjectService::logic_blocks(const std::string& module,
                                            const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    return storage_->logic_blocks(module, parameters);
}

nlohmann::json ProjectService::create_logic_block(const std::string& module,
                                                  const std::map<std::string, std::string>& parameters,
                                                  const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    return storage_->create_logic_block(module, parameters, body);
}

void ProjectService::update_logic_block(const std::string& module,
                                        const std::map<std::string, std::string>& parameters,
                                        const std::string& block, const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    storage_->update_logic_block(module, parameters, block, body);
}

void ProjectService::delete_logic_block(const std::string& module,
                                        const std::map<std::string, std::string>& parameters,
                                        const std::string& block) {
    std::lock_guard lock(mutex_);
    storage_->delete_logic_block(module, parameters, block);
}

void ProjectService::set_logic_block_members(const std::string& module,
                                             const std::map<std::string, std::string>& parameters,
                                             const std::string& block, const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    storage_->set_logic_block_members(module, parameters, block, body);
}

nlohmann::json ProjectService::get_layout(const std::string& module,
                                          const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    return storage_->layout(module, parameters);
}

void ProjectService::put_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                                const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    // The variant is resolved before the body is looked at, so clearing with a
    // null body still rejects an unknown module or variant. Only then does a
    // non-null body have to be the document itself, i.e. a JSON object. The
    // lookup runs once; the writer part below only needs the variant again.
    if (!storage_->module_exists(module, parameters)) {
        throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    }
    if (body.is_null()) storage_->clear_layout(module, parameters);
    else storage_->write_layout(module, parameters, body);
}

}  // namespace live_schematic
