#pragma once

#include <string>
#include <vector>

namespace live_schematic {

// The names declared by `module` and `macromodule` in one source text, in
// source order. Declarations inside comments or string literals are skipped.
// Only declarations are found: no elaboration, no package or typedef.
std::vector<std::string> module_declarations(const std::string& text);

}  // namespace live_schematic
