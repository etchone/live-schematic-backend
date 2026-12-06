#include "project/filelist.hpp"

#include <algorithm>
#include <fstream>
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

std::string error_text(const std::error_code& error) {
    return error ? ": " + error.message() : "";
}

[[noreturn]] void fail(const fs::path& filelist, std::size_t line, const std::string& message) {
    throw std::runtime_error(filelist.string() + ':' + std::to_string(line) + ": " + message);
}

}  // namespace

std::vector<fs::path> load_filelist(const fs::path& filelist) {
    std::error_code filelist_error;
    const auto filelist_status = fs::status(filelist, filelist_error);
    if (filelist_error || !fs::is_regular_file(filelist_status)) {
        throw std::runtime_error("cannot read file list: " + filelist.string() +
                                 error_text(filelist_error));
    }
    std::ifstream input(filelist, std::ios::binary);
    if (!input) {
        throw std::runtime_error("cannot read file list: " + filelist.string());
    }

    std::vector<fs::path> sources;
    std::size_t line_number = 0;
    for (std::string line; std::getline(input, line);) {
        ++line_number;
        if (line_number == 1 && line.compare(0, 3, "\xef\xbb\xbf") == 0) {
            line.erase(0, 3);
        }
        const auto first = line.find_first_not_of(" \t\r");
        if (first == std::string::npos) {
            continue;
        }
        const auto last = line.find_last_not_of(" \t\r");
        const auto entry = line.substr(first, last - first + 1);
        if (entry.find('\0') != std::string::npos) {
            fail(filelist, line_number, "NUL in source path");
        }
        if (entry.front() == '+' || entry.front() == '-') {
            fail(filelist, line_number, "unsupported file list option: " + entry);
        }

        const auto source = path_from_utf8(entry);
        std::error_code error;
        const auto status = fs::status(source, error);
        if (error || !fs::is_regular_file(status)) {
            fail(filelist, line_number, "cannot read source file: " + entry + error_text(error));
        }
        std::ifstream source_input(source, std::ios::binary);
        if (!source_input) {
            fail(filelist, line_number, "cannot read source file: " + entry);
        }
        const auto normalized = fs::canonical(source, error);
        if (error) {
            fail(filelist, line_number,
                 "cannot normalize source file: " + entry + error_text(error));
        }
        sources.push_back(normalized);
    }
    if (!input.eof() || input.bad()) {
        throw std::runtime_error("error reading file list: " + filelist.string());
    }
    if (sources.empty()) {
        throw std::runtime_error("empty file list: " + filelist.string());
    }
    return sources;
}

namespace {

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

}  // namespace

Filelist load_project_filelist(const fs::path& filelist) {
    std::error_code filelist_error;
    const auto filelist_status = fs::status(filelist, filelist_error);
    if (filelist_error || !fs::is_regular_file(filelist_status)) {
        throw std::runtime_error("cannot read file list: " + filelist.string() +
                                 error_text(filelist_error));
    }
    std::ifstream input(filelist, std::ios::binary);
    if (!input) throw std::runtime_error("cannot read file list: " + filelist.string());

    Filelist result;
    std::size_t line_number = 0;
    for (std::string line; std::getline(input, line);) {
        ++line_number;
        if (line_number == 1 && line.compare(0, 3, "\xef\xbb\xbf") == 0) line.erase(0, 3);
        const auto first = line.find_first_not_of(" \t\r");
        if (first == std::string::npos) continue;
        const auto last = line.find_last_not_of(" \t\r");
        const auto entry = line.substr(first, last - first + 1);
        if (entry.find('\0') != std::string::npos) fail(filelist, line_number, "NUL in file list entry");

        if (entry.rfind("+incdir+", 0) == 0) {
            for (const auto& value : split_plus(entry.substr(8), filelist, line_number, "include directory")) {
                const auto directory = path_from_utf8(value);
                std::error_code error;
                const auto status = fs::status(directory, error);
                if (error || !fs::is_directory(status)) {
                    fail(filelist, line_number, "cannot read include directory: " + value + error_text(error));
                }
                const auto normalized = fs::canonical(directory, error);
                if (error) fail(filelist, line_number, "cannot normalize include directory: " + value);
                result.include_dirs.push_back(normalized);
            }
            continue;
        }
        if (entry.rfind("+define+", 0) == 0) {
            // Later definitions of the same macro win, matching simulator
            // command-line behavior; the order is otherwise preserved.
            for (auto& value : split_plus(entry.substr(8), filelist, line_number, "define")) {
                const auto name = value.substr(0, value.find('='));
                const auto previous = std::find_if(result.defines.begin(), result.defines.end(),
                                                   [&](const std::string& item) {
                                                       return item.substr(0, item.find('=')) == name;
                                                   });
                if (previous == result.defines.end()) result.defines.push_back(std::move(value));
                else *previous = std::move(value);
            }
            continue;
        }
        if (entry.front() == '+' || entry.front() == '-') {
            fail(filelist, line_number, "unsupported file list option: " + entry);
        }
        const auto source = path_from_utf8(entry);
        std::error_code error;
        const auto status = fs::status(source, error);
        if (error || !fs::is_regular_file(status)) {
            fail(filelist, line_number, "cannot read source file: " + entry + error_text(error));
        }
        std::ifstream source_input(source, std::ios::binary);
        if (!source_input) fail(filelist, line_number, "cannot read source file: " + entry);
        const auto normalized = fs::canonical(source, error);
        if (error) fail(filelist, line_number, "cannot normalize source file: " + entry);
        result.sources.push_back(normalized);
    }
    if (!input.eof() || input.bad()) throw std::runtime_error("error reading file list: " + filelist.string());
    if (result.sources.empty()) throw std::runtime_error("empty file list: " + filelist.string());
    return result;
}

}  // namespace live_schematic
