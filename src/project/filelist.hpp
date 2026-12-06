#pragma once

#include <filesystem>
#include <string>
#include <vector>

namespace live_schematic {

// A v list and its `-f` includes, flattened. Every path is relative to the
// process working directory, exactly as `+incdir+` already is.
struct Filelist {
    std::vector<std::filesystem::path> sources;
    std::vector<std::filesystem::path> include_dirs;
    std::vector<std::string> defines;
    // `-v` entries of the v list and of its includes: the library search list.
    // This node still parses them as ordinary sources; only the startup module
    // scan will one day leave them out.
    std::vector<std::filesystem::path> library_sources;
};

std::filesystem::path path_from_utf8(const std::string& value);
// Reads a v list. A `-f <file>...` entry includes another v list, whose entries
// are appended and whose `+incdir+`, `+define+`, `-f` and `-v` entries have the
// same scope as the top level's. Not to be confused with the command-line `-f`
// that names the v list itself.
Filelist load_project_filelist(const std::filesystem::path& filelist);

}  // namespace live_schematic
