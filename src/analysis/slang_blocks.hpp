#pragma once

#include "project.hpp"
#include <slang/text/SourceLocation.h>

#include <string>
#include <unordered_map>

namespace slang {
class SourceManager;
namespace ast { class InstanceBodySymbol; class Symbol; }
}

namespace live_schematic {

SourceRange source_range(slang::SourceRange range, const slang::SourceManager& sources);
// signals maps each elaborated net or variable symbol to its flattened module name.
void append_blocks(const slang::ast::InstanceBodySymbol& body,
                   const std::unordered_map<const slang::ast::Symbol*, std::string>& signals,
                   const slang::SourceManager& sources, Module& module);

}  // namespace live_schematic
