#pragma once

#include "esp_err.h"

// Join the Wi-Fi network named in NVS (namespace "net", string keys "ssid"
// and "pass") as a station, and keep rejoining it whenever the link drops.
//
// Call once, after nvs_flash_init() and before any socket work. Returns as
// soon as the station is started; the address arrives later through DHCP on
// the "WIFI_STA_DEF" netif (net::wait_for_ip polls it).
//
// ESP_ERR_NVS_NOT_FOUND: no network has been provisioned (tools/provision_wifi.py).
esp_err_t esp32tap_wifi_start(void);
