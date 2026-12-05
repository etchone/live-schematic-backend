cmake_minimum_required(VERSION 3.20)
project(live_schematic_backend LANGUAGES CXX)

add_library(filelist src/project/filelist.cpp)
target_include_directories(filelist PUBLIC src)
target_compile_features(filelist PUBLIC cxx_std_17)

add_executable(live-schematic-inputs src/app/check_inputs.cpp)
target_link_libraries(live-schematic-inputs PRIVATE filelist)

option(BUILD_SERVER "Build the SQLite and Pistache server" ON)
if(BUILD_SERVER)
    find_package(SQLite3 REQUIRED)
    find_package(Threads REQUIRED)
    find_path(PISTACHE_INCLUDE_DIR pistache/endpoint.h REQUIRED)
    find_library(PISTACHE_LIBRARY NAMES pistache REQUIRED)
    find_path(NLOHMANN_JSON_INCLUDE_DIR nlohmann/json.hpp REQUIRED)

    add_executable(live-schematic-backend
        src/app/backend.cpp
        src/app/project_service.cpp
        src/analysis/project.cpp
        src/http/server.cpp
        src/storage/storage.cpp)
    target_include_directories(live-schematic-backend SYSTEM PRIVATE
        ${PISTACHE_INCLUDE_DIR} ${NLOHMANN_JSON_INCLUDE_DIR})
    target_link_libraries(live-schematic-backend PRIVATE
        filelist SQLite::SQLite3 ${PISTACHE_LIBRARY} Threads::Threads)
endif()

include(CTest)
if(BUILD_TESTING)
    add_subdirectory(tests)
endif()
