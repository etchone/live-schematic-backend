#include "project/filelist.hpp"

#include <exception>
#include <iostream>
#include <string_view>

int main(int argc, char* argv[]) {
    constexpr auto usage = "Usage: live-schematic-inputs -f <vlist> <db-path>\n";
    if (argc == 2 && std::string_view(argv[1]) == "--help") {
        std::cout << usage;
        return 0;
    }
    if (argc != 4 || std::string_view(argv[1]) != "-f" || !*argv[2] || !*argv[3]) {
        std::cerr << usage;
        return 2;
    }
    try {
        const auto project = live_schematic::load_project_filelist(live_schematic::path_from_utf8(argv[2]));
        for (const auto& source : project.sources) {
            const auto utf8 = source.u8string();
            std::cout.write(reinterpret_cast<const char*>(utf8.data()),
                            static_cast<std::streamsize>(utf8.size()))
                .put('\n');
        }
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
