#pragma once

#include <filesystem>
#include <string>
#include <vector>

namespace live_schematic {

// A v list and its `-f` includes, flattened. Every path is relative to the
// process working directory, exactly as `+incdir+` and `-I` already are.
struct Filelist {
    std::vector<std::filesystem::path> sources;
    std::vector<std::filesystem::path> include_dirs;
    std::vector<std::string> defines;
    // Names whose final state is undefined.
    std::vector<std::string> undefines;
    // `-v` entries of the v list and of its includes: files that are parsed only
    // when a request closure reaches a module they declare, and indexed only
    // then. They are read at start-up so such a request can find them.
    std::vector<std::filesystem::path> library_sources;
};

std::filesystem::path path_from_utf8(const std::string& value);
// Reads a v list. A `-f <file>...` entry includes another v list, whose entries
// are appended and whose `+incdir+`, `+define+`, `+undefine+`, `-f` and `-v`
// entries have the same scope as the top level's. Each `-I` and `-D` line
// contributes exactly one include directory or define, in order, to the same
// lists. `+undefine+NAME[+NAME...]` drops a define; the last operation per name
// wins and an unknown name is a no-op. Whole-line // comments and C/C++ source
// entries (DPI) are ignored. Not to be confused with the command-line `-f` that
// names the v list itself.
Filelist load_project_filelist(const std::filesystem::path& filelist);

}  // namespace live_schematic
