if(DEFINED ENV{NO_FLASH_PACE})
  set(pace "")
  set(have_pace 0)
else()
  set(pace flash_pace)
  set(have_pace 1)
endif()
idf_component_register(SRCS "board_bringup.c"
                       PRIV_REQUIRES esp_timer esp_partition esp_wifi nvs_flash esp_netif esp_event
                                     esp_driver_gpio esp_driver_uart esp_driver_pcnt
                                     esp_driver_usb_serial_jtag spi_flash vfs ${pace})
target_compile_definitions(${COMPONENT_LIB} PRIVATE HAVE_FLASH_PACE=${have_pace})
