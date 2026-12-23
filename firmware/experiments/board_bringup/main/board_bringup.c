// Bring-up instrument for an assembled Esp32Tap Rev E board on the bench.
//
// It is NOT the product firmware and must never run with the board connected
// to a treadmill: it energises the relay and drives the motor serial line on
// command. It makes no pass/fail decisions. It takes one-line commands on the
// console (native USB on the board), does one primitive measurement each, and
// replies with one line of key=value numbers. `hardware/rev-e/tools/bringup.py` holds the
// test plan and the limits. If no command arrives for 30 s it switches the
// relay command, the pulses and the transmitter off by itself.
//
// The pulse permission is a C port of safety_core::liveness::PulseBudget with
// the same constants; the Rust original is the one that
// ships and the one that is tested.
//
// Reply grammar: "OK k=v k=v ..." or "ERR reason". `watch` also prints
// "EVT k=v ..." lines before its OK. Anything else on the console is noise.
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/pulse_cnt.h"
#include "driver/uart.h"
#include "esp_chip_info.h"
#include "esp_event.h"
#include "esp_flash.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_partition.h"
#include "esp_rom_sys.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"
#if HAVE_FLASH_PACE
#include "flash_pace.h"
#else
// Built with NO_FLASH_PACE=1: erases are not paced (the bd dh2 control).
static uint32_t flash_pace_sectors(void) { return 0; }
#endif
#include "sdkconfig.h"

#if CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#else
#include "driver/uart_vfs.h"
#endif

// Rev E pin map; hardware/rev-e/tests/test_bringup.py checks it against hardware/rev-e/tools/design.py.
#define PIN_K1_NC_FB 4
#define PIN_K1_NO_FB 5
#define PIN_TREAD_OK 6
#define PIN_VBUS_PRESENT_N 7
#define PIN_RELAY_PULSE 8
#define PIN_TX_ENABLE 15
#define PIN_PIN3_RX 16
#define PIN_ESP_TX 17
#define PIN_CONS_RX 18
#define PIN_RELAY_CMD 21
#define PIN_STATUS_LED 38
#define PIN_BOOT 0

// safety_core::liveness constants.
#define HALF_PERIOD_US 500
#define PERMIT_US 20000
#define PERMIT_EDGES (PERMIT_US / HALF_PERIOD_US + 4)
#define RENEW_PERIOD_MS 5

#define SECTOR 4096
#define POLL_US 50

// ---- pulse permission -----------------------------------------------------
static atomic_bool s_armed, s_pulse_on, s_raw_hold;
// Outputs are dropped if the host goes quiet (crashed script, pulled cable).
#define IDLE_OFF_US 30000000u
static atomic_bool s_busy;
static atomic_uint s_last_command_us;
static atomic_uint s_expiry_us, s_edges_left, s_last_tick_us, s_raw_edges;
static bool s_level;
static atomic_uint s_tick_gap_max_us, s_renew_gap_max_us;

static uint32_t now_us(void) { return (uint32_t)esp_timer_get_time(); }

// What this firmware is currently driving, for the `in` reply.
static atomic_bool s_cmd_on, s_txen_on;
static void set_cmd(int on) {
    atomic_store(&s_cmd_on, on != 0);
    gpio_set_level(PIN_RELAY_CMD, on != 0);
}
static void set_txen(int on) {
    atomic_store(&s_txen_on, on != 0);
    gpio_set_level(PIN_TX_ENABLE, on != 0);
}

static void bump_max(atomic_uint *slot, uint32_t value) {
    uint32_t seen = atomic_load(slot);
    while (value > seen && !atomic_compare_exchange_weak(slot, &seen, value)) {
    }
}

static void on_tick(void *arg) {
    uint32_t now = now_us();
    uint32_t gap = now - atomic_exchange(&s_last_tick_us, now);
    bump_max(&s_tick_gap_max_us, gap);

    // `edges`: a counted number of bare edges, outside the permission.
    uint32_t raw = atomic_load(&s_raw_edges);
    if (raw > 0) {
        atomic_store(&s_raw_edges, raw - 1);
        s_level = !s_level;
        gpio_set_level(PIN_RELAY_PULSE, s_level);
        return;
    }
    // After the counted edges the pin stays where it is until `edges` ends:
    // driving it low here would add an edge nobody asked for.
    if (atomic_load(&s_raw_hold)) return;

    bool armed = atomic_load(&s_armed) && gap <= PERMIT_US;
    uint32_t remaining = atomic_load(&s_expiry_us) - now;
    bool live = armed && remaining != 0 && remaining <= PERMIT_US;
    if (live) {
        // Take one edge from the budget. Retried if a renewal lands in
        // between, as PulseBudget's fetch_update does; a single failed swap
        // must not read as "expired".
        uint32_t left = atomic_load(&s_edges_left);
        while (left > 0 && !atomic_compare_exchange_weak(&s_edges_left, &left, left - 1)) {
        }
        live = left > 0;
    }
    if (!live) atomic_store(&s_armed, false);
    s_level = live && !s_level;
    gpio_set_level(PIN_RELAY_PULSE, s_level);
}

static void renew(void) {
    atomic_store(&s_expiry_us, now_us() + PERMIT_US);
    atomic_store(&s_edges_left, PERMIT_EDGES);
    atomic_store(&s_armed, true);
}

// Stands in for the 5 ms serial engine that renews the permission.
static void renew_task(void *arg) {
    TickType_t wake = xTaskGetTickCount();
    uint32_t last = now_us();
    for (;;) {
        uint32_t now = now_us();
        bump_max(&s_renew_gap_max_us, now - last);
        last = now;
        if (atomic_load(&s_pulse_on)) renew();
        if (!atomic_load(&s_busy) && now - atomic_load(&s_last_command_us) > IDLE_OFF_US) {
            // No command for a while: whatever the host left on goes off.
            atomic_store(&s_pulse_on, false);
            atomic_store(&s_armed, false);
            set_cmd(0);
            set_txen(0);
        }
        vTaskDelayUntil(&wake, pdMS_TO_TICKS(RENEW_PERIOD_MS));
    }
}

static void pulses(bool on) {
    atomic_store(&s_pulse_on, on);
    if (on) renew();
    else atomic_store(&s_armed, false);
}

// ---- relay feedback -------------------------------------------------------
// At rest pole B grounds K1_NC_FB (reads 0) and K1_NO_FB is pulled up (1).
// Energised it is the other way round.
static int nc(void) { return gpio_get_level(PIN_K1_NC_FB); }
static int no(void) { return gpio_get_level(PIN_K1_NO_FB); }

// Hardware edge counters on both feedback lines, so a relay that lets go while
// the CPU is held off by a flash operation is still seen.
static pcnt_unit_handle_t s_cnt_nc, s_cnt_no;

static bool counter_new(int pin, pcnt_unit_handle_t *out) {
    pcnt_unit_config_t unit = {.high_limit = 30000, .low_limit = -1};
    pcnt_chan_config_t chan = {.edge_gpio_num = pin, .level_gpio_num = -1};
    pcnt_glitch_filter_config_t filter = {.max_glitch_ns = 5000};
    pcnt_channel_handle_t channel;
    return pcnt_new_unit(&unit, out) == ESP_OK && pcnt_unit_set_glitch_filter(*out, &filter) == ESP_OK &&
           pcnt_new_channel(*out, &chan, &channel) == ESP_OK &&
           pcnt_channel_set_edge_action(channel, PCNT_CHANNEL_EDGE_ACTION_INCREASE,
                                        PCNT_CHANNEL_EDGE_ACTION_INCREASE) == ESP_OK &&
           pcnt_unit_enable(*out) == ESP_OK && pcnt_unit_start(*out) == ESP_OK;
}

static bool counters_ready(void) {
    static int state; // 0 untried, 1 ok, -1 failed
    if (state == 0) state = counter_new(PIN_K1_NC_FB, &s_cnt_nc) && counter_new(PIN_K1_NO_FB, &s_cnt_no) ? 1 : -1;
    // Creating the counters reconfigures the pins; keep them plain inputs with
    // no internal pulls, so the board's own 10k pull-ups are what is tested.
    gpio_set_direction(PIN_K1_NC_FB, GPIO_MODE_INPUT);
    gpio_set_direction(PIN_K1_NO_FB, GPIO_MODE_INPUT);
    gpio_set_pull_mode(PIN_K1_NC_FB, GPIO_FLOATING);
    gpio_set_pull_mode(PIN_K1_NO_FB, GPIO_FLOATING);
    return state == 1;
}

static void counters_clear(void) {
    pcnt_unit_clear_count(s_cnt_nc);
    pcnt_unit_clear_count(s_cnt_no);
}

static void counters_read(int *nc_edges, int *no_edges) {
    pcnt_unit_get_count(s_cnt_nc, nc_edges);
    pcnt_unit_get_count(s_cnt_no, no_edges);
}

// ---- argument parsing -----------------------------------------------------
static long arg_long(const char *line, const char *key, long fallback) {
    size_t n = strlen(key);
    for (const char *p = line; (p = strstr(p, key)) != NULL; p++) {
        if ((p == line || p[-1] == ' ') && p[n] == '=') return strtol(p + n + 1, NULL, 10);
    }
    return fallback;
}

static bool arg_is(const char *line, const char *key, const char *value) {
    char want[48];
    snprintf(want, sizeof want, " %s=%s", key, value);
    const char *p = strstr(line, want);
    if (!p) return false;
    char end = p[strlen(want)];
    return end == '\0' || end == ' ';
}

// ---- commands -------------------------------------------------------------
static void cmd_id(void) {
    esp_chip_info_t chip;
    esp_chip_info(&chip);
    uint32_t flash = 0;
    esp_flash_get_size(NULL, &flash);
    uint8_t mac[6] = {0};
    esp_efuse_mac_get_default(mac);
    printf("OK fw=board_bringup-1 model=%d cores=%d rev=%d flash_bytes=%" PRIu32 " reset=%d heap=%" PRIu32
           " mac=%02x%02x%02x%02x%02x%02x idf=%s flash_pace=%d\n",
           chip.model, chip.cores, chip.revision, flash, (int)esp_reset_reason(), esp_get_free_heap_size(), mac[0],
           mac[1], mac[2], mac[3], mac[4], mac[5], esp_get_idf_version(), HAVE_FLASH_PACE);
}

static void print_inputs(const char *prefix) {
    printf("%s tread_ok=%d vbus_n=%d nc=%d no=%d boot=%d o_cmd=%d o_pulse=%d o_txen=%d\n", prefix,
           gpio_get_level(PIN_TREAD_OK), gpio_get_level(PIN_VBUS_PRESENT_N), nc(), no(), gpio_get_level(PIN_BOOT),
           (int)atomic_load(&s_cmd_on), (int)atomic_load(&s_pulse_on), (int)atomic_load(&s_txen_on));
}

static void cmd_out(const char *line) {
    long cmd = arg_long(line, "cmd", -1), txen = arg_long(line, "txen", -1), led = arg_long(line, "led", -1);
    long pulse = arg_long(line, "pulse", -1);
    if (cmd >= 0) set_cmd(cmd != 0);
    if (txen >= 0) set_txen(txen != 0);
    if (led >= 0) gpio_set_level(PIN_STATUS_LED, led != 0);
    if (pulse >= 0) pulses(pulse != 0);
    vTaskDelay(pdMS_TO_TICKS(arg_long(line, "settle_ms", 20)));
    print_inputs("OK");
}

// Time from an action until the relay feedback shows the wanted state.
// `energised` picks the direction. Reports when each contact changed, in
// microseconds, or -1 if it never did.
static void wait_relay(bool energised, long timeout_ms, uint32_t t0) {
    int32_t t_nc = -1, t_no = -1;
    int want_nc = energised ? 1 : 0, want_no = energised ? 0 : 1;
    if (timeout_ms < 1) timeout_ms = 1;
    if (timeout_ms > 10000) timeout_ms = 10000;
    uint32_t limit = (uint32_t)timeout_ms * 1000;
    for (;;) {
        uint32_t t = now_us() - t0;
        if (t_nc < 0 && nc() == want_nc) t_nc = (int32_t)t;
        if (t_no < 0 && no() == want_no) t_no = (int32_t)t;
        if ((t_nc >= 0 && t_no >= 0) || t > limit) break;
        esp_rom_delay_us(POLL_US);
    }
    printf("OK nc_us=%" PRId32 " no_us=%" PRId32 " nc=%d no=%d tread_ok=%d\n", t_nc, t_no, nc(), no(),
           gpio_get_level(PIN_TREAD_OK));
}

// pickup first=pulse|cmd [lead_ms=200] [timeout_ms=1000]
// Turns on whichever of RELAY_CMD / pulses is named by `first`, waits lead_ms,
// then turns on the other and times the relay closing from that moment.
static void cmd_pickup(const char *line) {
    bool pulse_first = arg_is(line, "first", "pulse");
    if (!pulse_first && !arg_is(line, "first", "cmd")) {
        printf("ERR pickup needs first=pulse or first=cmd\n");
        return;
    }
    if (nc() != 0 || no() != 1) {
        printf("ERR relay is not at rest (nc=%d no=%d)\n", nc(), no());
        return;
    }
    if (pulse_first) pulses(true);
    else set_cmd(1);
    vTaskDelay(pdMS_TO_TICKS(arg_long(line, "lead_ms", 200)));
    uint32_t t0 = now_us();
    if (pulse_first) set_cmd(1);
    else pulses(true);
    wait_relay(true, arg_long(line, "timeout_ms", 1000), t0);
}

// release by=pulse|cmd [timeout_ms=2000]
static void cmd_release(const char *line) {
    bool by_pulse = arg_is(line, "by", "pulse");
    if (!by_pulse && !arg_is(line, "by", "cmd")) {
        printf("ERR release needs by=pulse or by=cmd\n");
        return;
    }
    if (nc() != 1 || no() != 0) {
        printf("ERR relay is not energised (nc=%d no=%d)\n", nc(), no());
        return;
    }
    uint32_t t0 = now_us();
    if (by_pulse) pulses(false);
    else set_cmd(0);
    wait_relay(false, arg_long(line, "timeout_ms", 2000), t0);
}

// hold ms=N: leave the outputs as they are and count feedback edges.
static void cmd_hold(const char *line) {
    if (!counters_ready()) {
        printf("ERR edge counters unavailable\n");
        return;
    }
    counters_clear();
    atomic_store(&s_tick_gap_max_us, 0);
    atomic_store(&s_renew_gap_max_us, 0);
    vTaskDelay(pdMS_TO_TICKS(arg_long(line, "ms", 1000)));
    int nc_edges = 0, no_edges = 0;
    counters_read(&nc_edges, &no_edges);
    printf("OK nc_edges=%d no_edges=%d nc=%d no=%d tread_ok=%d tick_gap_max_us=%u renew_gap_max_us=%u\n", nc_edges,
           no_edges, nc(), no(), gpio_get_level(PIN_TREAD_OK), atomic_load(&s_tick_gap_max_us),
           atomic_load(&s_renew_gap_max_us));
}

// edges n=K [ms=300]: K bare edges on RELAY_PULSE with no permission, then watch.
static void cmd_edges(const char *line) {
    if (!counters_ready()) {
        printf("ERR edge counters unavailable\n");
        return;
    }
    if (atomic_load(&s_pulse_on)) {
        printf("ERR pulses are on\n");
        return;
    }
    long n = arg_long(line, "n", 1), ms = arg_long(line, "ms", 300);
    if (n < 1 || n > 100 || ms < 100 || ms > 10000) {
        printf("ERR n or ms out of range\n");
        return;
    }
    counters_clear();
    atomic_store(&s_raw_hold, true);
    atomic_store(&s_raw_edges, (uint32_t)n);
    vTaskDelay(pdMS_TO_TICKS(ms));
    int nc_edges = 0, no_edges = 0;
    counters_read(&nc_edges, &no_edges);
    int nc_now = nc(), no_now = no();
    atomic_store(&s_raw_hold, false); // the next tick returns the pin to low
    printf("OK nc_edges=%d no_edges=%d nc=%d no=%d\n", nc_edges, no_edges, nc_now, no_now);
}

// flash n=N [gap_ms=300]: erase and program a 4 KB sector N times, as a
// workout checkpoint does, and report the longest stalls and any feedback edge.
static void cmd_flash(const char *line) {
    const esp_partition_t *part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, 0x40, "bench");
    if (!part) {
        printf("ERR no bench partition\n");
        return;
    }
    if (!counters_ready()) {
        printf("ERR edge counters unavailable\n");
        return;
    }
    static uint8_t page[SECTOR] __attribute__((aligned(4)));
    long n = arg_long(line, "n", 10), gap_ms = arg_long(line, "gap_ms", 300);
    uint32_t sectors = part->size / SECTOR, erase_max = 0, write_max = 0, errors = 0;
    if (sectors == 0 || n < 1 || n > 1000 || gap_ms < 0 || gap_ms > 10000) {
        printf("ERR n or gap_ms out of range\n");
        return;
    }
    counters_clear();
    atomic_store(&s_tick_gap_max_us, 0);
    atomic_store(&s_renew_gap_max_us, 0);
    uint32_t paced0 = flash_pace_sectors();
    for (long i = 0; i < n; i++) {
        uint32_t offset = ((uint32_t)i % sectors) * SECTOR;
        memset(page, (int)(i & 0xff), sizeof page);
        uint32_t t0 = now_us();
        if (esp_partition_erase_range(part, offset, SECTOR) != ESP_OK) errors++;
        uint32_t t1 = now_us();
        if (esp_partition_write(part, offset, page, sizeof page) != ESP_OK) errors++;
        uint32_t t2 = now_us();
        if (t1 - t0 > erase_max) erase_max = t1 - t0;
        if (t2 - t1 > write_max) write_max = t2 - t1;
        vTaskDelay(pdMS_TO_TICKS(gap_ms));
    }
    int nc_edges = 0, no_edges = 0;
    counters_read(&nc_edges, &no_edges);
    printf("OK n=%ld errors=%" PRIu32 " erase_max_us=%" PRIu32 " write_max_us=%" PRIu32
           " tick_gap_max_us=%u renew_gap_max_us=%u nc_edges=%d no_edges=%d nc=%d no=%d paced=%" PRIu32 "\n",
           n, errors, erase_max, write_max, atomic_load(&s_tick_gap_max_us), atomic_load(&s_renew_gap_max_us),
           nc_edges, no_edges, nc(), no(), flash_pace_sectors() - paced0);
}

// erase n=N: ONE esp_partition_erase_range call over N sectors of the bench
// partition, as OTA or a filesystem format does. Unpaced, ESP-IDF erases an
// aligned 64 KB as one block: a single freeze far longer than the relay's
// 88 ms hold-up. Paced, it goes a sector at a time.
static void cmd_erase(const char *line) {
    const esp_partition_t *part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, 0x40, "bench");
    if (!part) {
        printf("ERR no bench partition\n");
        return;
    }
    if (!counters_ready()) {
        printf("ERR edge counters unavailable\n");
        return;
    }
    long n = arg_long(line, "n", 16);
    if (n < 1 || (uint32_t)n > part->size / SECTOR) {
        printf("ERR n out of range\n");
        return;
    }
    counters_clear();
    atomic_store(&s_tick_gap_max_us, 0);
    atomic_store(&s_renew_gap_max_us, 0);
    uint32_t paced0 = flash_pace_sectors();
    uint32_t t0 = now_us();
    esp_err_t err = esp_partition_erase_range(part, 0, (size_t)n * SECTOR);
    uint32_t took = now_us() - t0;
    // Let the pulse tick run once after the freeze, so the gap it measured is
    // in the counters before they are read.
    vTaskDelay(pdMS_TO_TICKS(5));
    int nc_edges = 0, no_edges = 0;
    counters_read(&nc_edges, &no_edges);
    printf("OK n=%ld err=%d erase_us=%" PRIu32 " tick_gap_max_us=%u renew_gap_max_us=%u nc_edges=%d no_edges=%d nc=%d"
           " no=%d paced=%" PRIu32 "\n",
           n, (int)err, took, atomic_load(&s_tick_gap_max_us), atomic_load(&s_renew_gap_max_us), nc_edges, no_edges,
           nc(), no(), flash_pace_sectors() - paced0);
}

// uart n=N: send N bytes out ESP_TX at the product's 9600 baud, inverted, and
// count how many come back intact on the pin-3 tap and the console tap.
static bool uarts_ready(void) {
    static int state;
    if (state != 0) return state == 1;
    uart_config_t cfg = {.baud_rate = 9600,
                         .data_bits = UART_DATA_8_BITS,
                         .parity = UART_PARITY_DISABLE,
                         .stop_bits = UART_STOP_BITS_1,
                         .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
                         .source_clk = UART_SCLK_DEFAULT};
    bool ok = uart_driver_install(UART_NUM_1, 1024, 0, 0, NULL, 0) == ESP_OK &&
              uart_param_config(UART_NUM_1, &cfg) == ESP_OK &&
              uart_set_pin(UART_NUM_1, PIN_ESP_TX, PIN_PIN3_RX, -1, -1) == ESP_OK &&
              uart_set_line_inverse(UART_NUM_1, UART_SIGNAL_RXD_INV | UART_SIGNAL_TXD_INV) == ESP_OK &&
              uart_driver_install(UART_NUM_2, 1024, 0, 0, NULL, 0) == ESP_OK &&
              uart_param_config(UART_NUM_2, &cfg) == ESP_OK &&
              uart_set_pin(UART_NUM_2, -1, PIN_CONS_RX, -1, -1) == ESP_OK &&
              uart_set_line_inverse(UART_NUM_2, UART_SIGNAL_RXD_INV) == ESP_OK;
    state = ok ? 1 : -1;
    return ok;
}

static int count_matching(uart_port_t port, const uint8_t *sent, int n) {
    uint8_t got[256];
    int have = uart_read_bytes(port, got, n, pdMS_TO_TICKS(300));
    int good = 0;
    for (int i = 0; i < have && i < n; i++) good += got[i] == sent[i];
    return have < 0 ? 0 : good;
}

static void cmd_uart(const char *line) {
    if (!uarts_ready()) {
        printf("ERR uart setup failed\n");
        return;
    }
    long n = arg_long(line, "n", 64);
    if (n < 1 || n > 256) {
        printf("ERR n out of range\n");
        return;
    }
    uint8_t sent[256];
    for (long i = 0; i < n; i++) sent[i] = (uint8_t)(i * 37 + 0x5b); // every bit pattern over 256 bytes
    vTaskDelay(pdMS_TO_TICKS(30)); // let the line settle after the caller switched it
    uart_flush_input(UART_NUM_1);
    uart_flush_input(UART_NUM_2);
    uart_write_bytes(UART_NUM_1, sent, n);
    uart_wait_tx_done(UART_NUM_1, pdMS_TO_TICKS(2000));
    int pin3 = count_matching(UART_NUM_1, sent, n), cons = count_matching(UART_NUM_2, sent, n);
    printf("OK sent=%ld pin3_ok=%d cons_ok=%d nc=%d no=%d\n", n, pin3, cons, nc(), no());
}

// True if the host sent anything; the byte is consumed.
static bool console_input_waiting(void) {
    uint8_t byte;
#if CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG
    return usb_serial_jtag_read_bytes(&byte, 1, 0) > 0;
#else
    return uart_read_bytes(UART_NUM_0, &byte, 1, 0) > 0;
#endif
}

// watch ms=N: report every change of the inputs for N milliseconds, or until
// the host sends a byte.
static void cmd_watch(const char *line) {
    long ms = arg_long(line, "ms", 10000);
    int last = -1;
    uint32_t t0 = now_us();
    while ((now_us() - t0) / 1000 < (uint32_t)ms) {
        int state = gpio_get_level(PIN_TREAD_OK) | gpio_get_level(PIN_VBUS_PRESENT_N) << 1 | nc() << 2 | no() << 3;
        if (state != last) {
            last = state;
            printf("EVT t_ms=%" PRIu32 " tread_ok=%d vbus_n=%d nc=%d no=%d\n", (now_us() - t0) / 1000, state & 1,
                   state >> 1 & 1, state >> 2 & 1, state >> 3 & 1);
            fflush(stdout);
        }
        if (console_input_waiting()) break;
        vTaskDelay(1);
    }
    printf("OK watched_ms=%" PRIu32 "\n", (now_us() - t0) / 1000);
}

// ---- radio ----------------------------------------------------------------
static bool wifi_ready(void) {
    static int state;
    if (state != 0) return state == 1;
    esp_err_t nvs = nvs_flash_init();
    if (nvs == ESP_ERR_NVS_NO_FREE_PAGES || nvs == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        nvs = nvs_flash_init();
    }
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    bool ok = nvs == ESP_OK && esp_netif_init() == ESP_OK && esp_event_loop_create_default() == ESP_OK &&
              esp_netif_create_default_wifi_sta() != NULL && esp_netif_create_default_wifi_ap() != NULL &&
              esp_wifi_init(&init) == ESP_OK && esp_wifi_set_storage(WIFI_STORAGE_RAM) == ESP_OK;
    state = ok ? 1 : -1;
    return ok;
}

static void cmd_scan(void) {
    if (!wifi_ready()) {
        printf("ERR wifi init failed\n");
        return;
    }
    esp_wifi_stop(); // whatever `ap` left running; an error here means it was already stopped
    if (esp_wifi_set_mode(WIFI_MODE_STA) != ESP_OK || esp_wifi_start() != ESP_OK) {
        printf("ERR wifi start failed\n");
        return;
    }
    uint32_t t0 = now_us();
    esp_err_t err = esp_wifi_scan_start(NULL, true);
    uint16_t found = 0;
    esp_wifi_scan_get_ap_num(&found);
    uint16_t take = found > 20 ? 20 : found;
    static wifi_ap_record_t records[20];
    int best = -127;
    if (take && esp_wifi_scan_get_ap_records(&take, records) == ESP_OK) {
        for (int i = 0; i < take; i++)
            if (records[i].rssi > best) best = records[i].rssi;
    }
    esp_wifi_stop();
    if (err != ESP_OK) printf("ERR scan failed err=%d\n", err);
    else printf("OK aps=%u best_rssi=%d scan_ms=%" PRIu32 "\n", found, best, (now_us() - t0) / 1000);
}

// ap v=1|0: an open access point named treddy-bringup, so a phone can see
// the board transmit and so the radio is busy during `flash`.
static void cmd_ap(const char *line) {
    if (!wifi_ready()) {
        printf("ERR wifi init failed\n");
        return;
    }
    if (arg_long(line, "v", 1) == 0) {
        esp_wifi_stop();
        printf("OK ap=0\n");
        return;
    }
    wifi_config_t ap = {.ap = {.ssid = "treddy-bringup", .ssid_len = sizeof("treddy-bringup") - 1, .channel = 6, .max_connection = 2,
                               .authmode = WIFI_AUTH_OPEN}};
    esp_wifi_stop();
    bool ok = esp_wifi_set_mode(WIFI_MODE_AP) == ESP_OK && esp_wifi_set_config(WIFI_IF_AP, &ap) == ESP_OK &&
              esp_wifi_start() == ESP_OK;
    printf(ok ? "OK ap=1 ssid=treddy-bringup channel=6\n" : "ERR ap start failed\n");
}

// ---- console --------------------------------------------------------------
static void all_off(void) {
    pulses(false);
    set_cmd(0);
    set_txen(0);
    gpio_set_level(PIN_STATUS_LED, 0);
}

static void dispatch(char *line) {
    char *end = line + strlen(line);
    while (end > line && (end[-1] == '\r' || end[-1] == '\n' || end[-1] == ' ')) *--end = '\0';
    if (!*line) return;
    char verb[16] = {0};
    sscanf(line, "%15s", verb);
    if (!strcmp(verb, "id")) cmd_id();
    else if (!strcmp(verb, "in")) print_inputs("OK");
    else if (!strcmp(verb, "out")) cmd_out(line);
    else if (!strcmp(verb, "off")) { all_off(); vTaskDelay(pdMS_TO_TICKS(400)); print_inputs("OK"); }
    else if (!strcmp(verb, "pickup")) cmd_pickup(line);
    else if (!strcmp(verb, "release")) cmd_release(line);
    else if (!strcmp(verb, "hold")) cmd_hold(line);
    else if (!strcmp(verb, "edges")) cmd_edges(line);
    else if (!strcmp(verb, "flash")) cmd_flash(line);
    else if (!strcmp(verb, "erase")) cmd_erase(line);
    else if (!strcmp(verb, "uart")) cmd_uart(line);
    else if (!strcmp(verb, "watch")) cmd_watch(line);
    else if (!strcmp(verb, "scan")) cmd_scan();
    else if (!strcmp(verb, "ap")) cmd_ap(line);
    else if (!strcmp(verb, "reboot")) { all_off(); printf("OK rebooting\n"); fflush(stdout); esp_restart(); }
    else printf("ERR unknown command %s\n", verb);
}

static void console_task(void *arg) {
    static char line[160];
    printf("OK ready fw=board_bringup-1 BENCH ONLY never connect a treadmill\n");
    fflush(stdout);
    for (;;) {
        if (fgets(line, sizeof line, stdin)) {
            atomic_store(&s_busy, true);
            dispatch(line);
            fflush(stdout);
            atomic_store(&s_last_command_us, now_us());
            atomic_store(&s_busy, false);
        } else {
            clearerr(stdin); // a dropped USB connection must not end the console for good
            vTaskDelay(pdMS_TO_TICKS(10));
        }
    }
}

void app_main(void) {
    // Outputs low before anything else: relay off, transmitter off.
    gpio_config_t out = {.pin_bit_mask = 1ULL << PIN_RELAY_PULSE | 1ULL << PIN_RELAY_CMD | 1ULL << PIN_TX_ENABLE |
                                         1ULL << PIN_STATUS_LED,
                         .mode = GPIO_MODE_OUTPUT};
    gpio_config(&out);
    all_off();
    gpio_set_level(PIN_RELAY_PULSE, 0);
    // No internal pulls: the board has its own, and they are part of the test.
    gpio_config_t in = {.pin_bit_mask = 1ULL << PIN_K1_NC_FB | 1ULL << PIN_K1_NO_FB | 1ULL << PIN_TREAD_OK |
                                        1ULL << PIN_VBUS_PRESENT_N | 1ULL << PIN_BOOT,
                        .mode = GPIO_MODE_INPUT};
    gpio_config(&in);

#if CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG
    usb_serial_jtag_driver_config_t usb = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    usb_serial_jtag_driver_install(&usb);
    usb_serial_jtag_vfs_use_driver();
#else
    uart_driver_install(UART_NUM_0, 512, 0, 0, NULL, 0);
    uart_vfs_dev_use_driver(UART_NUM_0);
#endif
    setvbuf(stdin, NULL, _IONBF, 0);

    atomic_store(&s_last_tick_us, now_us());
    atomic_store(&s_last_command_us, now_us());
    const esp_timer_create_args_t tick = {.callback = on_tick, .name = "pulse"};
    esp_timer_handle_t timer;
    esp_timer_create(&tick, &timer);
    esp_timer_start_periodic(timer, HALF_PERIOD_US);

    xTaskCreatePinnedToCore(renew_task, "renew", 3072, NULL, 10, NULL, 0);
    xTaskCreatePinnedToCore(console_task, "console", 8192, NULL, 5, NULL, 1);
}
