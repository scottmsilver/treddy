idf_component_register(SRCS "flash_pace.c"
                       INCLUDE_DIRS "include"
                       REQUIRES esp_partition freertos)
# Every call to esp_partition_erase_range, in any component, lands in
# __wrap_esp_partition_erase_range (flash_pace.c).
target_link_libraries(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=esp_partition_erase_range")
