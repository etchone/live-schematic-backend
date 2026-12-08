find_package(Python3 COMPONENTS Interpreter REQUIRED)

add_test(
    NAME backend_input_contract
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_inputs.py
            --executable $<TARGET_FILE:live-schematic-inputs>)
set_tests_properties(backend_input_contract PROPERTIES TIMEOUT 30)

if(CORALNPU_ROOT)
    if(NOT IS_DIRECTORY "${CORALNPU_ROOT}")
        message(FATAL_ERROR "CORALNPU_ROOT is not a directory: ${CORALNPU_ROOT}")
    endif()
    add_test(
        NAME backend_coralnpu_manifest
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_inputs.py
                --executable $<TARGET_FILE:live-schematic-inputs>
                --coral-root ${CORALNPU_ROOT})
    set_tests_properties(backend_coralnpu_manifest PROPERTIES TIMEOUT 30)
endif()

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

    if(CORALNPU_ROOT)
        add_test(
            NAME backend_coralnpu_graph
            COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_coralnpu_graph.py
                    --executable $<TARGET_FILE:live-schematic-backend>
                    --coral-root ${CORALNPU_ROOT})
        set_tests_properties(backend_coralnpu_graph PROPERTIES TIMEOUT 120)
    endif()
    add_test(
        NAME backend_preprocess
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/test_preprocess.py
                --executable $<TARGET_FILE:live-schematic-backend>)
    set_tests_properties(backend_preprocess PROPERTIES TIMEOUT 120)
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
