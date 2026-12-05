#pragma once

#include <filesystem>
#include <string>
#include <vector>

namespace live_schematic {

struct SourceRange {
    std::filesystem::path file;
    int start_line, end_line;
};

struct Port { std::string name, direction; };
struct Net { std::string name, data_type; };
struct Instance { std::string name, target; SourceRange source; };
struct Endpoint { std::string net, instance, port, role; };

// A block's domain references ClockDomain::id, or is empty for combinational logic.
struct FunctionalBlock {
    std::string name, kind;
    SourceRange source;
    std::string domain;
};
struct BlockAccess { std::string block, net, role; };
// reset and reset_edge are empty for a clock-only domain.
struct ClockDomain { std::string id, clock, edge, reset, reset_edge; };

struct Module {
    std::string name;
    SourceRange source;
    std::vector<Port> ports;
    std::vector<Net> nets;
    std::vector<Instance> instances;
    std::vector<Endpoint> endpoints;
    std::vector<FunctionalBlock> blocks;
    std::vector<ClockDomain> domains;
    std::vector<BlockAccess> accesses;
};

// Supports ANSI module ports, wire/reg/logic declarations, simple child
// instances, and assign/always/always_ff blocks using simple net expressions.
// A leading if matching the polarity of one of two edge events identifies an
// asynchronous reset. Its condition is represented by the domain. Unsupported
// syntax or unresolved references throw with a file and line. Source ranges
// are inclusive and one-based.
std::vector<Module> analyze(const std::vector<std::filesystem::path>& sources);

}  // namespace live_schematic
