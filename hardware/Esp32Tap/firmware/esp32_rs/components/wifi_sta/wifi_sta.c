// Wi-Fi station bring-up for the hardware build (bd precor-9_3x-p0q).
//
// WHY C AND NOT RUST: WIFI_INIT_CONFIG_DEFAULT() is a macro over some 25
// Kconfig-dependent fields, and esp_wifi_init() refuses a config whose magic or
// layout is off. The Rust tier transcribes small macros (net/mod.rs does it for
// Ethernet), but transcribing this one would be a copy that silently drifts
// with every sdkconfig change. Here the compiler expands the real macro against
// the real sdkconfig. The Rust side makes one call.
//
// The QEMU image keeps the emulated Ethernet in net/mod.rs and never calls this.

#include <stdint.h>
#include <string.h>

#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_random.h"
#include "freertos/FreeRTOS.h"
#include "freertos/timers.h"
#include "esp_wifi.h"
#include "nvs.h"
#include "wifi_sta.h"

static const char *TAG = "wifi";

// REJOIN WITH BACKOFF. A device that rejoins the instant it drops can hammer
// the access point: Rev E board 1, crash-looping, rejoined every 0.9 s and the
// LAN around it stopped working. Each failed attempt doubles the wait, from
// 1 s up to 60 s, with up to a quarter of it added at random so a room of
// devices does not retry in step. A lease resets it.
#define REJOIN_FIRST_MS 1000
#define REJOIN_MAX_MS 60000

// A FreeRTOS software timer, deliberately NOT an esp_timer: esp_timer
// callbacks share one task with the RELAY_PULSE toggler (hal/pulse.rs), and a
// rejoin has no business running there.
static TimerHandle_t s_rejoin;
static uint32_t s_backoff_ms = REJOIN_FIRST_MS;

// Overwrites `len` bytes in a way the compiler may not drop as a dead store.
static void wipe(void *p, size_t len) {
    volatile uint8_t *b = p;
    while (len--) *b++ = 0;
}

static void schedule_rejoin(void) {
    uint32_t wait = s_backoff_ms + esp_random() % (s_backoff_ms / 4 + 1);
    s_backoff_ms = s_backoff_ms >= REJOIN_MAX_MS / 2 ? REJOIN_MAX_MS : s_backoff_ms * 2;
    // Changing the period of a dormant timer also starts it.
    if (xTimerChangePeriod(s_rejoin, pdMS_TO_TICKS(wait), pdMS_TO_TICKS(100)) != pdPASS) {
        ESP_LOGE(TAG, "could not schedule a rejoin");
    } else {
        ESP_LOGW(TAG, "rejoining in %u ms", (unsigned)wait);
    }
}

static void rejoin(TimerHandle_t unused) {
    // A synchronous refusal produces no event, so it must schedule the next
    // attempt itself or the station would never try again.
    esp_err_t err = esp_wifi_connect();
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "connect refused (%s)", esp_err_to_name(err));
        schedule_rejoin();
    }
}

static void on_wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data) {
    if (id == WIFI_EVENT_STA_START) {
        rejoin(NULL);
    } else if (id == WIFI_EVENT_STA_DISCONNECTED) {
        // Keep rejoining for as long as the device runs: the belt does not
        // depend on the network, so there is nothing to give up for.
        const wifi_event_sta_disconnected_t *d = data;
        ESP_LOGW(TAG, "disconnected (reason %d)", d ? d->reason : -1);
        schedule_rejoin();
    }
}

static void on_ip_event(void *arg, esp_event_base_t base, int32_t id, void *data) {
    if (id == IP_EVENT_STA_GOT_IP) {
        const ip_event_got_ip_t *e = data;
        s_backoff_ms = REJOIN_FIRST_MS;
        ESP_LOGI(TAG, "joined, ip " IPSTR, IP2STR(&e->ip_info.ip));
    }
}

// Reads one NVS string into buf (always NUL-terminated on success).
static esp_err_t read_str(nvs_handle_t h, const char *key, char *buf, size_t cap) {
    size_t len = cap;
    esp_err_t err = nvs_get_str(h, key, buf, &len);
    if (err == ESP_OK && len <= 1) err = ESP_ERR_NVS_INVALID_LENGTH;  // len counts the NUL
    return err;
}

// Everything after the credentials are in hand. Split out so start() can wipe
// them on every path, success or not.
static esp_err_t start_with(wifi_config_t *cfg, const char *ssid) {
    esp_err_t err;
    // The TCP/IP stack first: without it the first packet the driver delivers
    // asserts in lwIP ("tcpip_inpkt ... Invalid mbox"), which is exactly how
    // board 1 boot-looped, rejoining the access point every 0.9 s.
    if ((err = esp_netif_init()) != ESP_OK) return err;
    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) return err;
    if (esp_netif_create_default_wifi_sta() == NULL) return ESP_FAIL;

    s_rejoin = xTimerCreate("wifi_rejoin", pdMS_TO_TICKS(REJOIN_FIRST_MS), pdFALSE, NULL, rejoin);
    if (s_rejoin == NULL) return ESP_ERR_NO_MEM;

    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    if ((err = esp_wifi_init(&init)) != ESP_OK) return err;
    // The credentials live in our own namespace; the driver keeps no NVS copy.
    if ((err = esp_wifi_set_storage(WIFI_STORAGE_RAM)) != ESP_OK) return err;
    if ((err = esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi_event, NULL)) != ESP_OK) return err;
    if ((err = esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_ip_event, NULL)) != ESP_OK) return err;

    // Refuse to join anything weaker than WPA2 when a password is set: a
    // downgraded AP would otherwise be accepted silently.
    cfg->sta.threshold.authmode = cfg->sta.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    cfg->sta.pmf_cfg.capable = true;
    // JOIN THE STRONGEST ACCESS POINT, not the first. IDF's default fast scan
    // walks the channels from 1 and joins the first AP with the right SSID. On
    // a multi-AP network that is luck: at the treadmill, Rev E board 1 joined
    // the AP beside it at -35 dBm on one boot and, after a reset, a distant
    // one on channel 1 at -88 dBm (27% packet loss, TLS handshakes timing out).
    cfg->sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    cfg->sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    if ((err = esp_wifi_set_mode(WIFI_MODE_STA)) != ESP_OK) return err;
    if ((err = esp_wifi_set_config(WIFI_IF_STA, cfg)) != ESP_OK) return err;
    ESP_LOGI(TAG, "joining \"%.32s\"", ssid);
    return esp_wifi_start();
}

esp_err_t esp32tap_wifi_start(void) {
    wifi_config_t cfg = {0};
    // One byte more than each field for NVS's terminator: a 32-byte SSID and a
    // 64-hex-digit key fill their fields exactly and carry no NUL there.
    char ssid[sizeof cfg.sta.ssid + 1] = "", pass[sizeof cfg.sta.password + 1] = "";
    nvs_handle_t h;
    esp_err_t err = nvs_open("net", NVS_READONLY, &h);
    if (err != ESP_OK) return err;  // ESP_ERR_NVS_NOT_FOUND: never provisioned
    err = read_str(h, "ssid", ssid, sizeof ssid);
    if (err == ESP_OK) {
        // An open network has no "pass" key; anything else reading it fails loudly.
        esp_err_t p = read_str(h, "pass", pass, sizeof pass);
        if (p != ESP_OK && p != ESP_ERR_NVS_NOT_FOUND) err = p;
    }
    nvs_close(h);
    if (err == ESP_OK) {
        memcpy(cfg.sta.ssid, ssid, strnlen(ssid, sizeof cfg.sta.ssid));
        memcpy(cfg.sta.password, pass, strnlen(pass, sizeof cfg.sta.password));
        err = start_with(&cfg, ssid);
    }
    // Every path: the driver now holds its own copy, and these stack copies
    // must not outlive the call.
    wipe(pass, sizeof pass);
    wipe(&cfg, sizeof cfg);
    return err;
}
