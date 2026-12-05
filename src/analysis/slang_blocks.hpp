#pragma once

#include "project.hpp"
#include <slang/text/SourceLocation.h>

namespace slang {
class SourceManager;
namespace ast { class InstanceBodySymbol; }
}

namespace live_schematic {

SourceRange source_range(slang::SourceRange range, const slang::SourceManager& sources);
void append_blocks(const slang::ast::InstanceBodySymbol& body, const slang::SourceManager& sources,
                   Module& module);

}  // namespace live_schematic
