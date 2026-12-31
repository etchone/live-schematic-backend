#pragma once

#include <filesystem>
#include <map>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace live_schematic {

// An RTL input that cannot be read or elaborated. A request that needs a parse
// reports it as 422: the project files are the input, so the request itself is
// not invalid. A start-up that hits one still fails, because no request can be
// served from a project whose files cannot be read.
class AnalysisError : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

struct SourceRange {
    std::filesystem::path file;
    int start_line, end_line;
};

struct Port {
    std::string name, direction;
    std::optional<SourceRange> source;
};
struct Net {
    std::string name, data_type;
    int bit_width = 0;  // Zero denotes an unknown bit width.
    std::optional<SourceRange> source;
};
// parameters is the bound target body's non-local parameter mapping.
struct Instance {
    std::string name, target;
    SourceRange source;
    std::map<std::string, std::string> parameters;
};
struct Endpoint { std::string net, instance, port, role; };

// A block's domain references ClockDomain::id, or is empty for combinational logic.
// enables names the input ports that gate the block, in source order.
struct FunctionalBlock {
    std::string name, kind;
    SourceRange source;
    std::string domain;
    std::vector<std::string> enables;
};
struct LogicBlockMember { std::string kind, name; };
// An automatic logic block candidate. Members name an instance, a functional
// block, or another candidate of the same module variant.
struct LogicBlockCandidate {
    std::string name;
    std::vector<LogicBlockMember> members;
};
struct BlockAccess { std::string block, net, role; };
// reset, reset_kind, and reset_edge are empty for a clock-only domain.
// reset_kind is "async" when the reset is an edge in the event list and "sync"
// when it is a structural reset inside the clocked body; only an async domain
// reports the reset edge, since a sync reset has no reliable polarity.
struct ClockDomain { std::string id, clock, edge, reset, reset_edge, reset_kind; };

struct Module {
    std::string name;
    std::map<std::string, std::string> parameters;
    bool is_default = false;
    SourceRange source;
    std::vector<Port> ports;
    std::vector<Net> nets;
    std::vector<Instance> instances;
    std::vector<Endpoint> endpoints;
    std::vector<FunctionalBlock> blocks;
    std::vector<LogicBlockCandidate> logic_blocks;
    std::vector<ClockDomain> domains;
    std::vector<BlockAccess> accesses;
    // Every file this variant was computed from: its own source, the headers
    // that source opened, and the same for each module it instantiates. They are
    // recorded with their mtime so a later request can tell the variant is stale.
    std::vector<std::filesystem::path> inputs;
};

struct SourceSnapshot {
    std::filesystem::path file;
    std::string text;
    std::filesystem::file_time_type mtime;
};

SourceSnapshot read_source_snapshot(const std::filesystem::path& file);

struct AnalysisResult {
    std::vector<Module> modules;
    std::vector<SourceSnapshot> headers;
};

// A source file and the modules it declares, as the start-up/request scan found
// them. A file that declares nothing still has an entry: the scan covers every
// ordinary source, not only those the analysis reached. A `-v` file reaches the
// index only when a request closure admits it, and is then marked from_library.
struct SourceDeclaration {
    std::filesystem::path file;
    std::vector<std::string> modules;
    bool from_library = false;
};

// Elaborates exactly `top` and returns every module variant its closure
// produces, so the caller can publish just that subgraph. Unknown instantiated
// modules are tolerated; headers the design opens are reported back with the
// exact text and mtime that produced the graph.
AnalysisResult analyze_project(const std::vector<SourceSnapshot>& sources,
                               std::string_view top,
                               const std::vector<std::filesystem::path>& include_dirs,
                               const std::vector<std::string>& defines,
                               const std::vector<std::string>& undefines);

}  // namespace live_schematic
