cmake_minimum_required(VERSION 3.16)
project(asyncua_open62541_interop C)

include(FetchContent)
set(UA_NAMESPACE_ZERO FULL CACHE STRING "" FORCE)
set(UA_ENABLE_ENCRYPTION OPENSSL CACHE STRING "" FORCE)
set(UA_ENABLE_HISTORIZING ON CACHE BOOL "" FORCE)
set(UA_ENABLE_SUBSCRIPTIONS_ALARMS_CONDITIONS ON CACHE BOOL "" FORCE)
set(UA_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
set(UA_BUILD_UNIT_TESTS OFF CACHE BOOL "" FORCE)
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
FetchContent_Declare(
    open62541
    GIT_REPOSITORY https://github.com/open62541/open62541.git
    GIT_TAG v1.4.22
    GIT_SHALLOW TRUE
    GIT_SUBMODULES "deps/ua-nodeset"
    UPDATE_DISCONNECTED TRUE
    PATCH_COMMAND git checkout -- . COMMAND git apply ${CMAKE_CURRENT_SOURCE_DIR}/open62541.patch
)
FetchContent_MakeAvailable(open62541)

foreach(program client simulation_server)
    add_executable(open62541_${program} ${program}.c)
    target_compile_options(open62541_${program} PRIVATE -std=gnu11 -Wno-c++-compat)
    target_link_libraries(open62541_${program} open62541::open62541 m)
endforeach()
