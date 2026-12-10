cmake_minimum_required(VERSION 3.16)
project(lab_source LANGUAGES CXX)

set(SENDSPIN_CPP_DIR "" CACHE PATH "sendspin-cpp source tree")

# the source role alone; the library's option() calls take these as their values
set(SENDSPIN_ENABLE_PLAYER OFF)
set(SENDSPIN_ENABLE_CONTROLLER OFF)
set(SENDSPIN_ENABLE_METADATA OFF)
set(SENDSPIN_ENABLE_COLOR OFF)
set(SENDSPIN_ENABLE_ARTWORK OFF)
set(SENDSPIN_ENABLE_VISUALIZER OFF)
set(SENDSPIN_ENABLE_OPUS OFF)
add_subdirectory(${SENDSPIN_CPP_DIR} sendspin-cpp EXCLUDE_FROM_ALL)

add_executable(lab-source main.cpp)
target_link_libraries(lab-source PRIVATE sendspin)
target_compile_features(lab-source PRIVATE cxx_std_20)
