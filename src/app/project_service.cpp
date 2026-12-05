#include "project_service.hpp"

#include "project/filelist.hpp"

#include <algorithm>
#include <utility>

namespace live_schematic {
namespace fs = std::filesystem;

namespace {

std::vector<SourceSnapshot> load_snapshots(const fs::path& filelist) {
    const auto sources = load_filelist(filelist);
    std::vector<SourceSnapshot> snapshots;
    snapshots.reserve(sources.size());
    for (const auto& source : sources) snapshots.push_back(read_source_snapshot(source));
    return snapshots;
}

template<class Operation>
auto read_input(Operation operation) {
    try {
        return operation();
    } catch (const std::runtime_error& error) {
        throw ReparseError(ReparseError::Kind::invalid_source, error.what());
    }
}

}  // namespace

ProjectService::ProjectService(fs::path filelist, fs::path database)
    : filelist_(std::move(filelist)), snapshots_(load_snapshots(filelist_)) {
    const auto modules = analyze(snapshots_, true);
    storage_ = std::make_unique<Storage>(database);
    storage_->publish(snapshots_, modules);
}

void ProjectService::publish(std::vector<SourceSnapshot> snapshots) {
    const auto modules = read_input([&] { return analyze(snapshots, true); });
    storage_->publish(snapshots, modules);
    snapshots_.swap(snapshots);
}

void ProjectService::reparse() {
    std::lock_guard lock(mutex_);
    publish(read_input([&] { return load_snapshots(filelist_); }));
}

void ProjectService::reparse_file(const fs::path& file) {
    std::lock_guard lock(mutex_);
    const auto resolved = read_input([&] { return fs::weakly_canonical(fs::absolute(file)); });
    const auto member = [&](const SourceSnapshot& snapshot) { return snapshot.file == resolved; };
    if (std::none_of(snapshots_.begin(), snapshots_.end(), member)) {
        throw ReparseError(ReparseError::Kind::not_found, "source file is not in the current v list: " + resolved.string());
    }

    const auto replacement = read_input([&] { return read_source_snapshot(resolved); });
    auto snapshots = snapshots_;
    for (auto& snapshot : snapshots) {
        if (member(snapshot)) snapshot = replacement;
    }
    publish(std::move(snapshots));
}

nlohmann::json ProjectService::module(const std::string& name) {
    std::lock_guard lock(mutex_);
    return storage_->module(name);
}

nlohmann::json ProjectService::module_source(const std::string& name) {
    std::lock_guard lock(mutex_);
    return storage_->module_source(name);
}

nlohmann::json ProjectService::instance_source(const std::string& module, const std::string& instance) {
    std::lock_guard lock(mutex_);
    return storage_->instance_source(module, instance);
}

}  // namespace live_schematic
