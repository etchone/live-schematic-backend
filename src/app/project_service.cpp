#include "project_service.hpp"

#include "project/filelist.hpp"
#include "project/module_scan.hpp"

#include <algorithm>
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

template<class Operation>
auto read_input(Operation operation) {
    try {
        return operation();
    } catch (const ReparseError&) {
        throw;
    } catch (const std::runtime_error& error) {
        throw ReparseError(ReparseError::Kind::invalid_source, error.what());
    }
}

}  // namespace

ProjectService::ProjectService(fs::path filelist, fs::path database) : filelist_(std::move(filelist)) {
    auto project = load_project(filelist_);
    filelist_options_ = std::move(project.filelist);
    sources_ = std::move(project.sources);
    declarations_ = std::move(project.declarations);
    auto analysis = analyze_project(sources_, {}, filelist_options_.include_dirs,
                                    filelist_options_.defines, true, true);
    headers_ = std::move(analysis.headers);
    storage_ = std::make_unique<Storage>(database);
    publish(std::move(analysis.modules), headers_);
}

void ProjectService::publish(std::vector<Module> modules, const std::vector<SourceSnapshot>& headers) {
    std::vector<SourceSnapshot> published = sources_;
    published.insert(published.end(), headers.begin(), headers.end());
    storage_->publish(published, declarations_, modules);
}

void ProjectService::reparse() {
    std::lock_guard lock(mutex_);
    auto project = read_input([&] { return load_project(filelist_); });
    auto analysis = read_input([&] {
        return analyze_project(project.sources, {}, project.filelist.include_dirs,
                               project.filelist.defines, true, true);
    });
    filelist_options_ = std::move(project.filelist);
    sources_ = std::move(project.sources);
    declarations_ = std::move(project.declarations);
    headers_ = std::move(analysis.headers);
    publish(std::move(analysis.modules), headers_);
}

void ProjectService::reparse_file(const fs::path& file) {
    std::lock_guard lock(mutex_);
    const auto resolved = read_input([&] { return fs::weakly_canonical(fs::absolute(file)); });
    const auto in_sources = std::ranges::any_of(sources_, [&](const SourceSnapshot& item) {
        return item.file == resolved;
    });
    const auto in_headers = std::ranges::any_of(headers_, [&](const SourceSnapshot& item) {
        return item.file == resolved;
    });
    if (!in_sources && !in_headers) {
        throw ReparseError(ReparseError::Kind::not_found,
                           "file is not in the current project: " + resolved.string());
    }
    // Registered headers are analysis inputs of the selected file. They are
    // refreshed from disk so a partial reparse matches a clean startup of the
    // same disk. Newly reachable dependencies are admitted by the analysis.
    std::vector<SourceSnapshot> sources;
    sources.reserve(sources_.size());
    for (const auto& source : sources_) {
        sources.push_back(source.file == resolved
                              ? read_input([&] { return read_source_snapshot(resolved); })
                              : source);
    }
    std::vector<SourceSnapshot> headers;
    headers.reserve(headers_.size());
    for (const auto& header : headers_) {
        headers.push_back(header.file == resolved ? read_input([&] { return read_source_snapshot(resolved); })
                                                   : read_input([&] { return read_source_snapshot(header.file); }));
    }
    // Header discovery is enabled as for a clean startup: newly reachable
    // headers are admitted and published with the result, so a partial
    // reparse is equivalent to restarting on the same disk contents.
    const auto analysis = read_input([&] {
        return analyze_project(sources, headers, filelist_options_.include_dirs,
                               filelist_options_.defines, true, true);
    });
    // Swap the published snapshots only after the storage transaction commits,
    // so a publish failure keeps the previous graph and snapshots intact.
    // Publish exactly the snapshots that produced the result: the refreshed
    // sources plus every header the analysis discovered (registered or new).
    std::vector<SourceSnapshot> published = sources;
    published.insert(published.end(), analysis.headers.begin(), analysis.headers.end());
    storage_->publish(published, declarations_, analysis.modules);
    sources_ = std::move(sources);
    headers_ = analysis.headers;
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
