#include "analysis/project.hpp"
#include "http/server.hpp"
#include "project/filelist.hpp"
#include "storage/storage.hpp"

#include <charconv>
#include <exception>
#include <iostream>
#include <string_view>

int main(int argc, char* argv[]) {
    using namespace live_schematic;
    constexpr auto usage = "Usage: live-schematic-backend -f <vlist> <db-path> [--port <0..65535>]\n";
    if (argc == 2 && std::string_view(argv[1]) == "--help") {
        std::cout << usage;
        return 0;
    }
    if ((argc != 4 && argc != 6) || std::string_view(argv[1]) != "-f" || !*argv[2] || !*argv[3]) {
        std::cerr << usage;
        return 2;
    }
    unsigned port = 8080;
    if (argc == 6) {
        const std::string_view text(argv[5]);
        const auto* end = text.data() + text.size();
        const auto parsed = std::from_chars(text.data(), end, port);
        if (std::string_view(argv[4]) != "--port" || parsed.ec != std::errc{} || parsed.ptr != end || port > 65535) {
            std::cerr << usage;
            return 2;
        }
    }
    try {
        const auto sources = load_filelist(path_from_utf8(argv[2]));
        const auto modules = analyze(sources);
        Storage storage(path_from_utf8(argv[3]));
        storage.publish(sources, modules);
        serve(storage, static_cast<std::uint16_t>(port));
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
