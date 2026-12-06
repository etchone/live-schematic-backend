cmake_minimum_required(VERSION 3.20)
project(live_schematic_backend LANGUAGES CXX)

add_library(filelist src/project/filelist.cpp src/project/module_scan.cpp)
target_include_directories(filelist PUBLIC src)
target_compile_features(filelist PUBLIC cxx_std_17)

add_executable(live-schematic-inputs src/app/check_inputs.cpp)
target_link_libraries(live-schematic-inputs PRIVATE filelist)

option(BUILD_SERVER "Build the SQLite and Pistache server" ON)
if(BUILD_SERVER)
    find_package(SQLite3 REQUIRED)
    find_package(Threads REQUIRED)
    find_package(slang 12.2.0 EXACT CONFIG REQUIRED)
    # The installed Slang 12.2 target selects SLANG_DEBUG by consumer config.
    # Single-ABI packages must instead use the compile definition of the library.
    get_target_property(slang_configs slang::slang IMPORTED_CONFIGURATIONS)
    if(slang_configs AND (slang_configs STREQUAL "DEBUG" OR NOT "DEBUG" IN_LIST slang_configs))
        get_target_property(slang_definitions slang::slang INTERFACE_COMPILE_DEFINITIONS)
        list(REMOVE_ITEM slang_definitions "$<$<CONFIG:Debug>:SLANG_DEBUG>")
        if(slang_configs STREQUAL "DEBUG")
            list(APPEND slang_definitions SLANG_DEBUG)
        endif()
        set_property(TARGET slang::slang PROPERTY INTERFACE_COMPILE_DEFINITIONS "${slang_definitions}")
    endif()
    find_path(PISTACHE_INCLUDE_DIR pistache/endpoint.h REQUIRED)
    find_library(PISTACHE_LIBRARY NAMES pistache REQUIRED)
    find_path(NLOHMANN_JSON_INCLUDE_DIR nlohmann/json.hpp REQUIRED)

    add_executable(live-schematic-backend
        src/app/backend.cpp
        src/app/project_service.cpp
        src/analysis/project.cpp
        src/analysis/slang_project.cpp
        src/analysis/slang_blocks.cpp
        src/http/server.cpp
        src/storage/storage.cpp)
    target_include_directories(live-schematic-backend SYSTEM PRIVATE
        ${PISTACHE_INCLUDE_DIR} ${NLOHMANN_JSON_INCLUDE_DIR})
    target_compile_features(live-schematic-backend PRIVATE cxx_std_20)
    target_link_libraries(live-schematic-backend PRIVATE
        filelist SQLite::SQLite3 ${PISTACHE_LIBRARY} Threads::Threads slang::slang)
endif()

include(CTest)
if(BUILD_TESTING)
    add_subdirectory(tests)
endif()
