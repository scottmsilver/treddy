idf_component_register(SRCS "mdns_filter.c"
                       INCLUDE_DIRS "include"
                       REQUIRES esp_common)
# Every call to _mdns_send_rx_action (from espressif__mdns's lwIP RX callback)
# lands in __wrap__mdns_send_rx_action (mdns_filter.c).
target_link_libraries(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=_mdns_send_rx_action")
