#include "project.hpp"

#include <fstream>
#include <iterator>

namespace live_schematic {
namespace {

using Path = std::filesystem::path;

std::string read_source(const Path& file) {
    std::error_code error;
    if (!std::filesystem::is_regular_file(file, error)) {
        throw AnalysisError(file.string() + ":1: cannot read RTL source");
    }
    std::ifstream input(file, std::ios::binary);
    if (!input) throw AnalysisError(file.string() + ":1: cannot read RTL source");
    return {std::istreambuf_iterator<char>(input), {}};
}

}  // namespace

SourceSnapshot read_source_snapshot(const Path& file) {
    // The mtime is the freshness token of the published graph, so a read must
    // never report a text newer or older than the mtime it is stored with.
    std::error_code error;
    const auto mtime = std::filesystem::last_write_time(file, error);
    if (error) throw AnalysisError(file.string() + ":1: cannot read RTL source");
    auto text = read_source(file);
    if (std::filesystem::last_write_time(file, error) != mtime || error) {
        throw AnalysisError(file.string() + ":1: RTL source changed while reading");
    }
    return {file, std::move(text), mtime};
}

}  // namespace live_schematic
