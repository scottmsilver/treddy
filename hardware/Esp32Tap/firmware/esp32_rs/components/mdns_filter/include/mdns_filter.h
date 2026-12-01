#ifndef ESP32TAP_MDNS_FILTER_H
#define ESP32TAP_MDNS_FILTER_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

// Pure DNS wire-format RX predicate for our mDNS responder (bd precor-9_3x-wxcs).
// Returns true only when `data[..len]` is a query for our service/host/DNS-SD
// meta-discovery or a record mentioning our service/host (for RFC 6762 conflict
// detection / duplicate-answer suppression). Zero allocations, zero static state.
bool mdns_filter_should_accept(const uint8_t *data, size_t len);

// Counters of packets dropped vs passed through __wrap__mdns_send_rx_action.
uint32_t mdns_filter_dropped(void);
uint32_t mdns_filter_accepted(void);

#endif
