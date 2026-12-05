cmake_minimum_required(VERSION 3.16)
project(asyncua_open62541_client C)

find_package(open62541 1.4 QUIET)
if(NOT open62541_FOUND)
    include(FetchContent)
    set(UA_NAMESPACE_ZERO REDUCED CACHE STRING "" FORCE)
    set(UA_ENABLE_ENCRYPTION OFF CACHE STRING "" FORCE)
    set(UA_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
    set(UA_BUILD_UNIT_TESTS OFF CACHE BOOL "" FORCE)
    set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
    FetchContent_Declare(
        open62541
        GIT_REPOSITORY https://github.com/open62541/open62541.git
        GIT_TAG v1.4.22
        GIT_SHALLOW TRUE
        GIT_SUBMODULES ""
    )
    FetchContent_MakeAvailable(open62541)
endif()

add_executable(open62541_client client.c)
target_compile_options(open62541_client PRIVATE -std=gnu11 -Wno-c++-compat)
target_link_libraries(open62541_client open62541::open62541)
