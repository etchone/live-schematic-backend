#include "project/module_scan.hpp"

#include <cstddef>
#include <string_view>

namespace live_schematic {
namespace {

// A line comment ends before the newline, which stays ordinary text.
std::size_t line_end(const std::string& text, std::size_t at) {
    const auto newline = text.find('\n', at);
    return newline == std::string::npos ? text.size() : newline;
}

// The offset just past a comment or string literal starting at `at`, or
// text.size() when it is never closed; it then runs to the end of the file, as
// a preprocessor would see it (a trailing line comment has no newline).
std::size_t skip_token(const std::string& text, std::size_t at) {
    const auto end = text.size();
    if (text.compare(at, 2, "//") == 0) return line_end(text, at);
    if (text.compare(at, 2, "/*") == 0) {
        const auto close = text.find("*/", at + 2);
        return close == std::string::npos ? end : close + 2;
    }
    // A string literal: a backslash escapes the next character, so an escaped
    // quote does not end the string.
    for (std::size_t index = at + 1; index < end; ++index) {
        if (text[index] == '\\') ++index;
        else if (text[index] == '"') return index + 1;
    }
    return end;
}

bool identifier_start(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_';
}

bool identifier_char(char c) {
    return identifier_start(c) || (c >= '0' && c <= '9') || c == '$';
}

}  // namespace

std::vector<std::string> module_declarations(const std::string& text) {
    // One left-to-right pass. At each position the earliest starting comment or
    // string literal wins, so a `//` or `/*` inside a string never starts a
    // comment and a quote inside a comment never starts a string. Stripping the
    // three forms in separate passes would get both of those wrong.
    std::vector<std::string> names;
    for (std::size_t at = 0; at < text.size();) {
        if (text[at] == '"') {
            at = skip_token(text, at);
            continue;
        }
        if (text[at] == '/' && at + 1 < text.size() && (text[at + 1] == '/' || text[at + 1] == '*')) {
            at = skip_token(text, at);
            continue;
        }
        if (!identifier_start(text[at])) {
            ++at;
            continue;
        }
        auto end = at;
        while (end < text.size() && identifier_char(text[end])) ++end;
        const auto word = std::string_view(text).substr(at, end - at);
        at = end;
        if (word != "module" && word != "macromodule") continue;
        while (at < text.size() && (text[at] == ' ' || text[at] == '\t' || text[at] == '\r' || text[at] == '\n')) {
            ++at;
        }
        // Escaped identifiers, keywords and macros are not declarations:
        // Slang rejects the first two and skipping them keeps this scan simple.
        if (at >= text.size() || !identifier_start(text[at])) continue;
        auto name_end = at;
        while (name_end < text.size() && identifier_char(text[name_end])) ++name_end;
        names.emplace_back(text, at, name_end - at);
        at = name_end;
    }
    return names;
}

}  // namespace live_schematic
