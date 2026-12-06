#pragma once

#include <filesystem>
#include <map>
#include <string>
#include <vector>

namespace live_schematic {

struct SourceRange {
    std::filesystem::path file;
    int start_line, end_line;
};

struct Port { std::string name, direction; };
struct Net {
    std::string name, data_type;
    int bit_width = 0;  // Zero denotes an unknown bit width.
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
    std::vector<ClockDomain> domains;
    std::vector<BlockAccess> accesses;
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

AnalysisResult analyze_project(const std::vector<SourceSnapshot>& sources,
                               const std::vector<SourceSnapshot>& headers,
                               const std::vector<std::filesystem::path>& include_dirs,
                               const std::vector<std::string>& defines,
                               bool discover_headers,
                               bool allow_missing_modules = false);

// Analyzes the supplied source snapshots. Source ranges are inclusive and one-based.
// When allow_missing_modules is true, an unresolved instance has no bound endpoints.
std::vector<Module> analyze(const std::vector<SourceSnapshot>& sources,
                            bool allow_missing_modules = false);
std::vector<Module> analyze(const std::vector<std::filesystem::path>& sources);

}  // namespace live_schematic
