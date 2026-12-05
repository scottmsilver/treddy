"""Pure-stdlib decoder for Esp32Tap's passive BLE `"TRDY"` discovery beacon.

Matches `ble_core/src/beacon.rs` and Android `BleTreadmillBeacon.kt` byte-for-byte.
Kept free of third-party imports so `ship_check.py`, `boardtests`, and QEMU
scenarios all share one parser without requiring `websocket-client` or `bleak`.
"""

from __future__ import annotations

BLE_BEACON_COMPANY_ID = 0xFFFF
BLE_BEACON_MAGIC = b"TRDY"
BLE_BEACON_VERSION = 0x01
BLE_BEACON_FLAG_HTTPS = 0x01
BLE_DEVICE_NAME = "Treddy"


def decode_ble_beacon(payload: bytes) -> tuple[bool, str, int] | None:
    """Decode the 12-byte BLE Scan Response payload (after Company ID 0xFFFF).

    Layout:
      0..4:  "TRDY"
      4:     version (0x01)
      5:     flags (bit 0 = 1 for https, 0 for http)
      6..10: IPv4 octets (reject 0.0.0.0, 255.255.255.255, multicast >= 224)
      10..12: TCP port (u16 big-endian, reject 0)

    Returns `(https, ip_str, port)` or `None`.
    """
    if len(payload) < 12:
        return None
    if payload[0:4] != BLE_BEACON_MAGIC or payload[4] != BLE_BEACON_VERSION:
        return None
    a, b, c, d = payload[6], payload[7], payload[8], payload[9]
    if a == 0 or a == 127 or a >= 224:
        return None
    port = (payload[10] << 8) | payload[11]
    if port == 0:
        return None
    https = (payload[5] & BLE_BEACON_FLAG_HTTPS) != 0
    return (https, f"{a}.{b}.{c}.{d}", port)
