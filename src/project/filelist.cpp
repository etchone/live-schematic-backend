#include "project/filelist.hpp"

#include <algorithm>
#include <fstream>
#include <iterator>
#include <stdexcept>
#include <string>

namespace live_schematic {
namespace fs = std::filesystem;

fs::path path_from_utf8(const std::string& value) {
#if defined(__cpp_char8_t)
    return fs::path(std::u8string(value.begin(), value.end()));
#else
    return fs::u8path(value);
#endif
}

namespace {

// A `-f` chain deeper than this is rejected, which bounds the recursion.
constexpr std::size_t max_include_depth = 32;

std::string error_text(const std::error_code& error) {
    return error ? ": " + error.message() : "";
}

[[noreturn]] void fail(const fs::path& filelist, std::size_t line, const std::string& message) {
    throw std::runtime_error(filelist.string() + ':' + std::to_string(line) + ": " + message);
}

std::vector<std::string> split_plus(const std::string& value, const fs::path& filelist,
                                    std::size_t line_number, const std::string& kind) {
    std::vector<std::string> parts;
    std::size_t start = 0;
    while (start <= value.size()) {
        const auto end = value.find('+', start);
        const auto part = value.substr(start, end == std::string::npos ? std::string::npos : end - start);
        if (part.empty()) fail(filelist, line_number, "empty " + kind + " component");
        parts.push_back(part);
        if (end == std::string::npos) break;
        start = end + 1;
    }
    return parts;
}

// A regular file that can be opened, reported at the entry that names it.
fs::path open_file(const std::string& text, const fs::path& filelist, std::size_t line,
                   const std::string& kind) {
    const auto file = path_from_utf8(text);
    std::error_code error;
    if (error || !fs::is_regular_file(fs::status(file, error))) {
        fail(filelist, line, "cannot read " + kind + ": " + text + error_text(error));
    }
    if (!std::ifstream(file, std::ios::binary)) fail(filelist, line, "cannot read " + kind + ": " + text);
    const auto normalized = fs::canonical(file, error);
    if (error) fail(filelist, line, "cannot normalize " + kind + ": " + text);
    return normalized;
}

// The value after an option's leading '+' or '-' marker, with the single
// space that may separate a "-f a.f" style option from its argument dropped.
// A bare marker with no value yields an empty string, which is an error later.
std::string option_value(const std::string& entry, std::string_view marker) {
    if (entry.rfind(marker, 0) != 0) return {};
    auto value = entry.substr(marker.size());
    const auto first = value.find_first_not_of(" \t\r");
    return first == std::string::npos ? std::string() : value.substr(first);
}

// Reads one v list into result, appending to it rather than replacing it: an
// included list extends its includer. active is the chain being read, so a
// file that is reached twice on one path is a cycle.
void read_list(const fs::path& filelist, std::vector<fs::path>& active, Filelist& result) {
    std::error_code status_error;
    if (status_error || !fs::is_regular_file(fs::status(filelist, status_error))) {
        throw std::runtime_error("cannot read file list: " + filelist.string() + error_text(status_error));
    }
    std::ifstream input(filelist, std::ios::binary);
    if (!input) throw std::runtime_error("cannot read file list: " + filelist.string());
    active.push_back(filelist);
    std::size_t line_number = 0;
    const auto is_identifier = [](const std::string& name) {
        if (name.empty()) return false;
        const auto start = [](char value) {
            return (value >= 'a' && value <= 'z') || (value >= 'A' && value <= 'Z') || value == '_';
        };
        if (!start(name.front())) return false;
        for (const auto value : name) {
            if (!start(value) && (value < '0' || value > '9') && value != '$') return false;
        }
        return true;
    };
    const auto is_c_source = [](const std::string& name) {
        const auto dot = name.rfind('.');
        if (dot == std::string::npos) return false;
        for (const char* ext : {".c", ".cc", ".cpp", ".cxx", ".C", ".h", ".hpp", ".hh", ".hxx"}) {
            if (name.compare(dot, std::string::npos, ext) == 0) return true;
        }
        return false;
    };
    // Adds one macro definition. A later definition of the same macro replaces
    // the earlier one in place; `-D` and `+define+` share this one ordered list
    // and the same identifier rule, so both spellings are interchangeable.
    const auto add_define = [&](std::string item) {
        const auto name = item.substr(0, item.find('='));
        if (!is_identifier(name)) fail(filelist, line_number, "invalid define: " + item);
        result.undefines.erase(std::remove(result.undefines.begin(), result.undefines.end(), name),
                               result.undefines.end());
        const auto previous = std::find_if(result.defines.begin(), result.defines.end(),
                                           [&](const std::string& define) {
                                               return define.substr(0, define.find('=')) == name;
                                           });
        if (previous == result.defines.end()) result.defines.push_back(std::move(item));
        else *previous = std::move(item);
    };
    // Undefines one macro name, dropping every definition of it; an unknown
    // name is a no-op and is recorded once.
    const auto add_undefine = [&](const std::string& item) {
        if (!is_identifier(item)) fail(filelist, line_number, "invalid undefine: " + item);
        result.defines.erase(std::remove_if(result.defines.begin(), result.defines.end(),
                                            [&](const std::string& define) {
                                                return define.substr(0, define.find('=')) == item;
                                            }),
                             result.defines.end());
        if (std::find(result.undefines.begin(), result.undefines.end(), item) == result.undefines.end()) {
            result.undefines.push_back(item);
        }
    };
    for (std::string line; std::getline(input, line);) {
        ++line_number;
        if (line_number == 1 && line.compare(0, 3, "\xef\xbb\xbf") == 0) line.erase(0, 3);
        const auto first = line.find_first_not_of(" \t\r");
        if (first == std::string::npos) continue;
        const auto last = line.find_last_not_of(" \t\r");
        const auto entry = line.substr(first, last - first + 1);
        // A whole line starting with // is a comment, never a path (as VCS reads it).
        if (entry.compare(0, 2, "//") == 0) continue;
        if (entry.find('\0') != std::string::npos) fail(filelist, line_number, "NUL in file list entry");

        if (const auto value = option_value(entry, "+incdir+"); !value.empty()) {
            for (const auto& item : split_plus(value, filelist, line_number, "include directory")) {
                const auto directory = path_from_utf8(item);
                std::error_code error;
                if (error || !fs::is_directory(fs::status(directory, error))) {
                    fail(filelist, line_number, "cannot read include directory: " + item + error_text(error));
                }
                const auto normalized = fs::canonical(directory, error);
                if (error) fail(filelist, line_number, "cannot normalize include directory: " + item);
                result.include_dirs.push_back(normalized);
            }
        } else if (const auto value = option_value(entry, "+define+"); !value.empty()) {
            // Later definitions of the same macro win, matching simulator
            // command-line behavior; the order is otherwise preserved.
            for (auto& item : split_plus(value, filelist, line_number, "define")) {
                add_define(std::move(item));
            }
        } else if (const auto value = option_value(entry, "+undefine+"); !value.empty()) {
            for (const auto& item : split_plus(value, filelist, line_number, "undefine")) {
                add_undefine(item);
            }
        } else if (entry.rfind("-I", 0) == 0) {
            // `-I <dir>` and `-Idir` take exactly one directory; a plus sign or
            // a space belongs to the path rather than separating more entries.
            const auto value = option_value(entry, "-I");
            if (value.empty()) fail(filelist, line_number, "missing include directory for -I");
            const auto directory = path_from_utf8(value);
            std::error_code error;
            if (error || !fs::is_directory(fs::status(directory, error))) {
                fail(filelist, line_number, "cannot read include directory: " + value + error_text(error));
            }
            const auto normalized = fs::canonical(directory, error);
            if (error) fail(filelist, line_number, "cannot normalize include directory: " + value);
            result.include_dirs.push_back(normalized);
        } else if (entry.rfind("-D", 0) == 0) {
            // `-D NAME[=value]` and `-DNAME[=value]` take exactly one definition.
            const auto value = option_value(entry, "-D");
            if (value.empty()) fail(filelist, line_number, "missing define for -D");
            add_define(value);
        } else if (const auto value = option_value(entry, "-f"); !value.empty()) {
            // Inside a v list, `-f` names another v list to include; the -f
            // command-line argument that names the top v list is not this.
            for (const auto& item : split_plus(value, filelist, line_number, "file list")) {
                std::error_code error;
                const auto included = fs::canonical(path_from_utf8(item), error);
                if (error) fail(filelist, line_number, "cannot include file list: " + item + error_text(error));
                if (std::count(active.begin(), active.end(), included) != 0) {
                    fail(filelist, line_number, "file list includes itself: " + item);
                }
                if (active.size() >= max_include_depth) {
                    fail(filelist, line_number, "file list includes nested too deeply: " + item);
                }
                read_list(included, active, result);
            }
        } else if (const auto value = option_value(entry, "-v"); !value.empty()) {
            // A `-v` entry is its own list, never an ordinary source.
            for (const auto& item : split_plus(value, filelist, line_number, "library file")) {
                result.library_sources.push_back(open_file(item, filelist, line_number, "library file"));
            }
        } else if (entry.front() == '+' || entry.front() == '-') {
            fail(filelist, line_number, "unsupported file list option: " + entry);
        } else if (is_c_source(entry)) {
            // VCS hands C/C++ sources to the C compiler as DPI, not RTL.
        } else {
            result.sources.push_back(open_file(entry, filelist, line_number, "source file"));
        }
    }
    if (!input.eof() || input.bad()) throw std::runtime_error("error reading file list: " + filelist.string());
    active.pop_back();
}

}  // namespace

Filelist load_project_filelist(const fs::path& filelist) {
    Filelist result;
    std::vector<fs::path> active;
    read_list(filelist, active, result);
    if (result.sources.empty() && result.library_sources.empty()) {
        throw std::runtime_error("empty file list: " + filelist.string());
    }
    return result;
}

}  // namespace live_schematic
