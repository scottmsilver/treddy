// Early RX filter for espressif/mdns (bd precor-9_3x-wxcs, precor-9_3x-2ge4).
//
// WHY THIS EXISTS. Every 300 s the LAN router queries `_services._dns-sd._udp.local`
// and LAN hosts answer with a 5 s multicast storm (~70-105 packets/s, >99% of them
// foreign PTR/SRV/TXT responses and unrelated service queries). Stock
// `espressif__mdns` (`mdns_networking_lwip.c:_udp_recv`) pushes EVERY UDP/5353
// pbuf straight onto `action_queue` via `_mdns_send_rx_action` without inspecting
// the DNS payload. Because Wi-Fi RX pbufs are zero-copy, 16 queued storm packets
// pin all 16 `CONFIG_ESP_WIFI_DYNAMIC_RX_BUFFER_NUM` buffers (~25.6 KB of internal
// heap gone and 0 RX buffers left for TCP/TLS handshakes).
//
// This firmware is a pure responder for ONE service (`_treadmill._tcp.local`,
// hostname `esp32tap.local`) and never calls `mdns_query*` or `mdns_browse*`.
// Wrapping `_mdns_send_rx_action` via `-Wl,--wrap=_mdns_send_rx_action` inspects
// each UDP/5353 payload in O(len) with zero heap allocations and drops irrelevant
// packets before they ever touch `action_queue`: `_udp_recv` immediately frees the
// pbuf and `mdns_rx_packet_t`. tools/check_mdns_filter.py fails the build if the
// wrap did not reach the final link.

#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdns_filter.h"

#define MDNS_HEADER_LEN 12u
#define MDNS_MAX_QUESTIONS 32u
#define MDNS_MAX_RRS 64u
#define MDNS_MAX_LABELS 64u
#define MDNS_MAX_JUMPS 8u
#define DNS_TYPE_PTR 12u
#define DNS_TYPE_SRV 33u

static atomic_uint_fast32_t s_dropped;
static atomic_uint_fast32_t s_accepted;

uint32_t mdns_filter_dropped(void) {
    return (uint32_t)atomic_load_explicit(&s_dropped, memory_order_relaxed);
}

uint32_t mdns_filter_accepted(void) {
    return (uint32_t)atomic_load_explicit(&s_accepted, memory_order_relaxed);
}

static uint16_t read_be16(const uint8_t *p) {
    return (uint16_t)(((uint16_t)p[0] << 8) | (uint16_t)p[1]);
}

static uint8_t ascii_lower(uint8_t c) {
    return (c >= (uint8_t)'A' && c <= (uint8_t)'Z') ? (uint8_t)(c + ('a' - 'A')) : c;
}

static bool label_eq_ci(const uint8_t *lab, size_t lab_len, const char *lit, size_t lit_len) {
    if (lab_len != lit_len) return false;
    for (size_t i = 0; i < lit_len; i++) {
        if (ascii_lower(lab[i]) != (uint8_t)lit[i]) return false;
    }
    return true;
}

// Matches "esp32tap" or collision-mangled "esp32tap-<suffix>".
static bool label_is_our_host(const uint8_t *lab, size_t lab_len) {
    static const char k_host[] = "esp32tap";
    const size_t n = sizeof(k_host) - 1u;
    if (lab_len < n) return false;
    for (size_t i = 0; i < n; i++) {
        if (ascii_lower(lab[i]) != (uint8_t)k_host[i]) return false;
    }
    return lab_len == n || lab[n] == (uint8_t)'-';
}

// Walk one DNS name starting at `off`, safely following compression pointers.
// Sets `*next_off` to the byte immediately after the name in the wire stream
// and `*matched` to true if the name references our service/host (or, when
// `allow_dnssd_meta` is true, `_services._dns-sd`). Returns false on malformed
// or looping wire syntax.
static bool walk_name(const uint8_t *data, size_t len, size_t off, bool allow_dnssd_meta,
                      size_t *next_off, bool *matched) {
    size_t cur = off;
    size_t end_off = 0;
    bool jumped = false;
    unsigned jumps = 0;
    unsigned labels = 0;
    bool prev_services = false;
    bool hit = false;

    while (labels < MDNS_MAX_LABELS) {
        if (cur >= len) return false;
        uint8_t tag = data[cur];
        if (tag == 0u) {
            if (!jumped) end_off = cur + 1u;
            *next_off = end_off;
            *matched = hit;
            return true;
        }
        if ((tag & 0xC0u) == 0xC0u) {
            if (cur + 1u >= len) return false;
            size_t ptr = (((size_t)(tag & 0x3Fu)) << 8) | (size_t)data[cur + 1u];
            if (ptr >= len) return false;
            if (!jumped) {
                end_off = cur + 2u;
                jumped = true;
            }
            cur = ptr;
            if (++jumps > MDNS_MAX_JUMPS) return false;
            continue;
        }
        if ((tag & 0xC0u) != 0u) return false;  // reserved label bits
        size_t lab_len = (size_t)tag;
        if (len - cur <= lab_len) return false;
        const uint8_t *lab = data + cur + 1u;

        if (labels == 0u && label_is_our_host(lab, lab_len)) {
            hit = true;
        }
        if (label_eq_ci(lab, lab_len, "_treadmill", 10u)) {
            hit = true;
        }
        if (allow_dnssd_meta && prev_services && label_eq_ci(lab, lab_len, "_dns-sd", 7u)) {
            hit = true;
        }
        prev_services = allow_dnssd_meta && label_eq_ci(lab, lab_len, "_services", 9u);

        cur += 1u + lab_len;
        labels++;
    }
    return false;
}

bool mdns_filter_should_accept(const uint8_t *data, size_t len) {
    if (data == NULL || len < MDNS_HEADER_LEN) return false;

    uint16_t qd = read_be16(data + 4u);
    uint16_t an = read_be16(data + 6u);
    uint16_t ns = read_be16(data + 8u);
    uint16_t ar = read_be16(data + 10u);
    if (qd == 0u && an == 0u && ns == 0u && ar == 0u) return false;

    size_t off = MDNS_HEADER_LEN;
    unsigned q_limit = qd < MDNS_MAX_QUESTIONS ? (unsigned)qd : MDNS_MAX_QUESTIONS;
    for (unsigned i = 0; i < q_limit; i++) {
        bool matched = false;
        if (!walk_name(data, len, off, true, &off, &matched)) return false;
        if (len - off < 4u) return false;
        off += 4u;  // QTYPE + QCLASS
        if (matched) return true;
    }
    if (qd > MDNS_MAX_QUESTIONS) return false;

    uint32_t rrs = (uint32_t)an + (uint32_t)ns + (uint32_t)ar;
    unsigned rr_limit = rrs < MDNS_MAX_RRS ? (unsigned)rrs : MDNS_MAX_RRS;
    for (unsigned i = 0; i < rr_limit; i++) {
        bool matched = false;
        // `_services._dns-sd` is only matched on questions above, NOT on
        // response RRs: every LAN host answers the router's 5-min meta-query
        // with `_services._dns-sd._udp.local PTR <other-service>`, which is
        // the storm itself. If a response's PTR target names `_treadmill`,
        // the PTR target check below accepts it.
        if (!walk_name(data, len, off, false, &off, &matched)) return false;
        if (len - off < 10u) return false;
        uint16_t rtype = read_be16(data + off);
        uint16_t rdlen = read_be16(data + off + 8u);
        size_t rdata = off + 10u;
        if (len - rdata < (size_t)rdlen) return false;
        if (matched) return true;

        size_t rdata_end = rdata + (size_t)rdlen;
        if (rtype == DNS_TYPE_PTR && rdlen > 0u) {
            size_t target_end = 0;
            bool target_matched = false;
            if (walk_name(data, len, rdata, false, &target_end, &target_matched) &&
                target_end <= rdata_end && target_matched) {
                return true;
            }
        } else if (rtype == DNS_TYPE_SRV && rdlen > 6u) {
            size_t target_end = 0;
            bool target_matched = false;
            if (walk_name(data, len, rdata + 6u, false, &target_end, &target_matched) &&
                target_end <= rdata_end && target_matched) {
                return true;
            }
        }
        off = rdata_end;
    }
    return false;
}

#ifdef ESP_PLATFORM
#include "esp_err.h"

typedef struct mdns_rx_packet_s mdns_rx_packet_t;
void *_mdns_get_packet_data(mdns_rx_packet_t *packet);
size_t _mdns_get_packet_len(mdns_rx_packet_t *packet);
esp_err_t __real__mdns_send_rx_action(mdns_rx_packet_t *packet);

esp_err_t __wrap__mdns_send_rx_action(mdns_rx_packet_t *packet) {
    if (packet == NULL) {
        atomic_fetch_add_explicit(&s_dropped, 1, memory_order_relaxed);
        return ESP_FAIL;
    }
    const uint8_t *data = (const uint8_t *)_mdns_get_packet_data(packet);
    size_t len = _mdns_get_packet_len(packet);
    if (!mdns_filter_should_accept(data, len)) {
        atomic_fetch_add_explicit(&s_dropped, 1, memory_order_relaxed);
        return ESP_FAIL;
    }
    atomic_fetch_add_explicit(&s_accepted, 1, memory_order_relaxed);
    return __real__mdns_send_rx_action(packet);
}
#endif
