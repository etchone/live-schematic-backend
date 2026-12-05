#include "project.hpp"

#include <fstream>
#include <iterator>
#include <stdexcept>
#include <utility>

namespace live_schematic {
namespace {

using Path = std::filesystem::path;

std::string read_source(const Path& file) {
    if (!std::filesystem::is_regular_file(file)) {
        throw std::runtime_error(file.string() + ":1: cannot read RTL source");
    }
    std::ifstream input(file, std::ios::binary);
    if (!input) throw std::runtime_error(file.string() + ":1: cannot read RTL source");
    return {std::istreambuf_iterator<char>(input), {}};
}

}  // namespace

SourceSnapshot read_source_snapshot(const Path& file) {
    const auto mtime = std::filesystem::last_write_time(file);
    auto text = read_source(file);
    if (std::filesystem::last_write_time(file) != mtime) {
        throw std::runtime_error(file.string() + ":1: RTL source changed while reading");
    }
    return {file, std::move(text), mtime};
}

std::vector<Module> analyze(const std::vector<Path>& sources) {
    std::vector<SourceSnapshot> snapshots;
    snapshots.reserve(sources.size());
    for (const auto& source : sources) snapshots.push_back(read_source_snapshot(source));
    return analyze(snapshots);
}

}  // namespace live_schematic
