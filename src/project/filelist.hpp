#pragma once

#include <filesystem>
#include <string>
#include <vector>

namespace live_schematic {

std::filesystem::path path_from_utf8(const std::string& value);
// Entries are resolved against the process working directory.
std::vector<std::filesystem::path> load_filelist(const std::filesystem::path& filelist);

}  // namespace live_schematic
