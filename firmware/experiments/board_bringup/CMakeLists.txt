cmake_minimum_required(VERSION 3.16)
# The flash-erase pacer the product uses (bd precor-9_3x-dh2). NO_FLASH_PACE=1
# in the environment at configure time builds the unpaced control instead.
if(NOT DEFINED ENV{NO_FLASH_PACE})
  set(EXTRA_COMPONENT_DIRS "${CMAKE_CURRENT_LIST_DIR}/../../components/flash_pace")
endif()
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(board_bringup)
