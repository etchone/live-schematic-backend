#pragma once

#include "project.hpp"
#include <slang/text/SourceLocation.h>

#include <string>
#include <unordered_map>
#include <unordered_set>

namespace slang {
class SourceManager;
namespace ast { class InstanceBodySymbol; class Symbol; }
}

namespace live_schematic {

SourceRange source_range(slang::SourceRange range, const slang::SourceManager& sources);
// A symbol's path relative to the elaborated module body.
std::string local_name(const slang::ast::Symbol& symbol, const slang::ast::InstanceBodySymbol& body);
// signals maps each elaborated net or variable symbol to its flattened module name.
// instances maps each published instance symbol to its flattened member name.
// inputs is the set of module input port symbols: reset and enable candidates must
// be an input port as well as a module net, which keeps an internal register used
// as a condition from being mistaken for a control signal.
void append_blocks(const slang::ast::InstanceBodySymbol& body,
                   const std::unordered_map<const slang::ast::Symbol*, std::string>& instances,
                   const std::unordered_map<const slang::ast::Symbol*, std::string>& signals,
                   const std::unordered_set<const slang::ast::Symbol*>& inputs,
                   const slang::SourceManager& sources, Module& module);

}  // namespace live_schematic
