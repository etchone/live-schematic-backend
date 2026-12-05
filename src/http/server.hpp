#pragma once

#include <cstdint>

namespace live_schematic {

class Storage;
void serve(const Storage& storage, std::uint16_t port);

}  // namespace live_schematic
