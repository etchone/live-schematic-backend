#pragma once

#include <cstdint>

namespace live_schematic {

class ProjectService;
void serve(ProjectService& service, std::uint16_t port);

}  // namespace live_schematic
