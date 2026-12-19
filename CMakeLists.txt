cmake_minimum_required(VERSION 3.20)
project(live_schematic_backend LANGUAGES C CXX)

add_library(filelist src/project/filelist.cpp src/project/module_scan.cpp)
target_include_directories(filelist PUBLIC src)
target_compile_features(filelist PUBLIC cxx_std_17)

add_executable(live-schematic-inputs src/app/check_inputs.cpp)
target_link_libraries(live-schematic-inputs PRIVATE filelist)

option(BUILD_SERVER "Build the SQLite and Pistache server" ON)
if(BUILD_SERVER)
    # Every dependency is fetched from its pinned revision at configure time, so
    # a clone of this repository builds on any machine with a toolchain and
    # network access: no system packages, no local prefixes to point at.
    # Show FetchContent progress by default; an explicit -D still wins because
    # the cached value is only a default.
    set(FETCHCONTENT_QUIET OFF CACHE BOOL "Suppress FetchContent output")
    include(FetchContent)
    # Pistache vendors rapidjson 1.1.0, whose cmake_minimum_required predates
    # 3.5; CMake 4 refuses it without this compatibility floor.
    set(CMAKE_POLICY_VERSION_MINIMUM 3.5)

    # The static sqlite3.c amalgamation: one source file, no configure step and
    # no dependencies, so it compiles as an ordinary object library.
    FetchContent_Declare(sqlite
        URL https://sqlite.org/2024/sqlite-amalgamation-3460100.zip
        URL_HASH SHA256=77823cb110929c2bcb0f5d48e4833b5c59a8a6e40cdea3936b99e199dbbe5784
        DOWNLOAD_EXTRACT_TIMESTAMP TRUE)
    FetchContent_MakeAvailable(sqlite)

    # v12.2 is an annotated tag; it peels to 1130e4d4, the revision the local
    # prefix used before this change was built from.
    FetchContent_Declare(slang
        GIT_REPOSITORY https://github.com/MikePopoloski/slang.git
        GIT_TAG v12.2
        GIT_SHALLOW ON)
    # Slang's own dependencies (fmt, boost::regex, tomlplusplus) are fetched by
    # its external/CMakeLists.txt. Only the library is needed here.
    set(SLANG_INCLUDE_TOOLS OFF CACHE BOOL "" FORCE)
    set(SLANG_INCLUDE_TESTS OFF CACHE BOOL "" FORCE)
    set(SLANG_INCLUDE_DOCS OFF CACHE BOOL "" FORCE)
    set(SLANG_INCLUDE_PYLIB OFF CACHE BOOL "" FORCE)
    set(SLANG_INCLUDE_INSTALL OFF CACHE BOOL "" FORCE)
    FetchContent_MakeAvailable(slang)

    FetchContent_Declare(pistache
        URL https://github.com/pistacheio/pistache/archive/refs/tags/v0.4.26.tar.gz
        URL_HASH SHA256=29af6562547497acf6f49170661786fe8cf1ed3712ad80e69c53da4661c59544
        DOWNLOAD_EXTRACT_TIMESTAMP TRUE)
    set(PISTACHE_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
    set(PISTACHE_BUILD_TESTS OFF CACHE BOOL "" FORCE)
    set(PISTACHE_BUILD_DOCS OFF CACHE BOOL "" FORCE)
    FetchContent_MakeAvailable(pistache)

    FetchContent_Declare(nlohmann_json
        URL https://github.com/nlohmann/json/releases/download/v3.12.0/json.tar.xz
        URL_HASH SHA256=42f6e95cad6ec532fd372391373363b62a14af6d771056dbfc86160e6dfff7aa
        DOWNLOAD_EXTRACT_TIMESTAMP TRUE)
    set(JSON_BuildTests OFF CACHE INTERNAL "")
    set(JSON_Install OFF CACHE INTERNAL "")
    FetchContent_MakeAvailable(nlohmann_json)

    add_library(sqlite3 STATIC "${sqlite_SOURCE_DIR}/sqlite3.c")
    target_include_directories(sqlite3 PUBLIC "${sqlite_SOURCE_DIR}")

    find_package(Threads REQUIRED)

    add_executable(live-schematic-backend
        src/app/backend.cpp
        src/app/project_service.cpp
        src/analysis/project.cpp
        src/analysis/slang_project.cpp
        src/analysis/slang_blocks.cpp
        src/http/server.cpp
        src/storage/storage.cpp)
    target_compile_features(live-schematic-backend PRIVATE cxx_std_20)
    target_link_libraries(live-schematic-backend PRIVATE
        filelist sqlite3 pistache_static nlohmann_json::nlohmann_json
        Threads::Threads slang::slang)
endif()

include(CTest)
if(BUILD_TESTING)
    add_subdirectory(tests)
endif()
