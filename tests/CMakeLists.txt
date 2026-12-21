find_package(Python3 COMPONENTS Interpreter REQUIRED)

# The CoralNPU checkout is a test input fetched over the network when absent.
# Fetching is a fixture setup step, not a test: it has its own timeout and its
# time never counts against the tests that read the checkout. Those tests never
# fetch; they skip when the setup step left nothing behind.
add_test(
    NAME backend_coralnpu_checkout
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/prepare_coralnpu.py)
set_tests_properties(backend_coralnpu_checkout PROPERTIES
    FIXTURES_SETUP coralnpu
    TIMEOUT 600
    LABELS setup
    SKIP_RETURN_CODE 77)

add_test(
    NAME backend_input_contract
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_inputs.py
            --executable $<TARGET_FILE:live-schematic-inputs>)
set_tests_properties(backend_input_contract PROPERTIES TIMEOUT 30)

add_test(
    NAME backend_coralnpu_manifest
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_inputs.py
            --executable $<TARGET_FILE:live-schematic-inputs> --coral)
set_tests_properties(backend_coralnpu_manifest PROPERTIES
    FIXTURES_REQUIRED coralnpu
    TIMEOUT 120
    SKIP_RETURN_CODE 77)

# The skip convention is part of the contract: a missing or unfetchable
# CoralNPU checkout must make CTest report Skipped, not Passed.  This test
# forces the unavailable path and checks both the scripts' return codes and
# the skip properties CTest was configured with.
add_test(
    NAME backend_coralnpu_skip_contract
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_inputs.py
            --executable $<TARGET_FILE:live-schematic-inputs>
            --verify-skip
            --ctest "${CMAKE_CTEST_COMMAND}"
            --build-dir "${CMAKE_BINARY_DIR}")
set_tests_properties(backend_coralnpu_skip_contract PROPERTIES TIMEOUT 60)

if(TARGET live-schematic-backend)
    add_test(
        NAME backend_startup_query
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_startup_query.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_startup_query PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_signal_analysis
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_signal_analysis.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_signal_analysis PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_sync_reset
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_sync_reset.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_sync_reset PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_reparse
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_reparse.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_reparse PROPERTIES TIMEOUT 120)

    add_test(
        NAME backend_coralnpu_graph
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_coralnpu_graph.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_coralnpu_graph PROPERTIES
        FIXTURES_REQUIRED coralnpu
        TIMEOUT 180
        SKIP_RETURN_CODE 77)
    add_test(
        NAME backend_preprocess
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_preprocess.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_preprocess PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_macro_source_ranges
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_macro_source_ranges.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_macro_source_ranges PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_source_ranges
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_source_ranges.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_source_ranges PROPERTIES TIMEOUT 180)
    add_test(
        NAME backend_parameter_variants
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_parameter_variants.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_parameter_variants PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_generate_hierarchy
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_generate_hierarchy.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_generate_hierarchy PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_function_access
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_function_access.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_function_access PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_logic_blocks
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_logic_blocks.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_logic_blocks PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_auto_logic_blocks
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_auto_logic_blocks.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_auto_logic_blocks PROPERTIES TIMEOUT 180)
    add_test(
        NAME backend_module_layouts
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_module_layouts.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_module_layouts PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_module_declarations
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_module_declarations.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_module_declarations PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_on_demand
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_on_demand.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_on_demand PROPERTIES TIMEOUT 180)
    add_test(
        NAME backend_incremental_publish
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_incremental_publish.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_incremental_publish PROPERTIES TIMEOUT 120)
    add_test(
        NAME backend_rescan
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_rescan.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_rescan PROPERTIES TIMEOUT 300)
    add_test(
        NAME backend_struct_types
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_struct_types.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_struct_types PROPERTIES TIMEOUT 180)
endif()
