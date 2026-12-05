"""Contract tests for passive BLE discovery beacon, Treddy branding & mDNS removal.

Pins the shared wire format (`0xFFFF` + `"TRDY"` + v1 + flags + IPv4 + port)
between `ble_core/src/beacon.rs` and `tools/ble_beacon.py` (used by
`tools/ship_check.py`), pins the BLE GAP advertised name (`"Treddy"`), and
verifies `espressif/mdns`, `components/mdns_filter`, and `CONFIG_MDNS_*` stay
completely removed from Esp32Tap firmware and build configuration.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RS = ROOT / "firmware" / "esp32_rs"
sys.path.insert(0, str(ROOT / "tools"))

import ble_beacon  # noqa: E402


def test_ble_beacon_decodes_valid_https_and_http_beacons() -> None:
    # Matches ble_core::beacon::encode_endpoint_mfg_data([192, 168, 1, 194], 8000, true)[2:]
    https_payload = bytes([0x54, 0x52, 0x44, 0x59, 0x01, 0x01, 192, 168, 1, 194, 0x1F, 0x40])
    assert ble_beacon.decode_ble_beacon(https_payload) == (True, "192.168.1.194", 8000)

    http_payload = bytes([0x54, 0x52, 0x44, 0x59, 0x01, 0x00, 172, 16, 254, 254, 0x1F, 0x90])
    assert ble_beacon.decode_ble_beacon(http_payload) == (False, "172.16.254.254", 8080)


def test_ble_beacon_rejects_malformed_payloads() -> None:
    valid = bytearray([0x54, 0x52, 0x44, 0x59, 0x01, 0x01, 10, 0, 2, 15, 0x1F, 0x40])
    assert ble_beacon.decode_ble_beacon(bytes(valid)) == (True, "10.0.2.15", 8000)
    assert ble_beacon.decode_ble_beacon(bytes(valid[:11])) is None
    assert ble_beacon.decode_ble_beacon(b"") is None

    for idx, bad_val in ((0, ord("X")), (4, 2)):
        mut = bytearray(valid)
        mut[idx] = bad_val
        assert ble_beacon.decode_ble_beacon(bytes(mut)) is None

    for bad_ip in ([0, 0, 0, 0], [127, 0, 0, 1], [224, 0, 0, 251], [255, 255, 255, 255]):
        mut = bytearray(valid)
        mut[6:10] = bytes(bad_ip)
        assert ble_beacon.decode_ble_beacon(bytes(mut)) is None

    mut = bytearray(valid)
    mut[10:12] = b"\x00\x00"
    assert ble_beacon.decode_ble_beacon(bytes(mut)) is None


def test_match_treddy_beacon_requires_same_ftms_peripheral() -> None:
    payload = bytes([0x54, 0x52, 0x44, 0x59, 0x01, 0x01, 192, 168, 1, 194, 0x1F, 0x40])
    # A Treddy FTMS hit without the TRDY beacon fails even if another device elsewhere has it.
    match, decoded = ble_beacon.match_treddy_beacon(
        [("AA:BB:CC:DD:EE:01", "Treddy", {})],
        "192.168.1.194",
        8000,
    )
    assert match is None and decoded == []

    # Same Treddy FTMS peripheral carrying the matching TRDY beacon succeeds.
    match2, decoded2 = ble_beacon.match_treddy_beacon(
        [("AA:BB:CC:DD:EE:01", "Treddy", {ble_beacon.BLE_BEACON_COMPANY_ID: payload})],
        "192.168.1.194",
        8000,
    )
    assert match2 == ("AA:BB:CC:DD:EE:01", "Treddy", (True, "192.168.1.194", 8000))
    assert decoded2 == [match2]


def test_ship_check_matches_beacon_only_on_treddy_hits() -> None:
    ship = (ROOT / "tools" / "ship_check.py").read_text(encoding="utf-8")
    assert "match_treddy_beacon(" in ship
    assert "for addr, name, a in treddy_hits" in ship


def test_ble_device_name_is_treddy() -> None:
    ble_mod = (RS / "esp32tap" / "src" / "ble" / "mod.rs").read_text(encoding="utf-8")
    assert 'pub const DEVICE_NAME: &core::ffi::CStr = c"Treddy";' in ble_mod
    assert ble_beacon.BLE_DEVICE_NAME == "Treddy"


def test_mdns_component_and_config_are_removed() -> None:
    cargo = (RS / "esp32tap" / "Cargo.toml").read_text(encoding="utf-8")
    assert "espressif/mdns" not in cargo
    assert "mdns_filter" not in cargo
    lock = (RS / "esp32tap" / "components_esp32s3.lock").read_text(encoding="utf-8")
    assert "espressif/mdns" not in lock
    assert not (RS / "components" / "mdns_filter").exists()
    assert not (RS / "esp32tap" / "src" / "net" / "mdns.rs").exists()
    assert not (RS / "tools" / "check_mdns_filter.py").exists()

    for name in ("sdkconfig.defaults", "sdkconfig.defaults.hw", "sdkconfig.defaults.qemu"):
        sdk = (RS / name).read_text(encoding="utf-8")
        assert "CONFIG_MDNS_" not in sdk, f"stale CONFIG_MDNS_* in {name}"

    build = (RS / "tools" / "build.sh").read_text(encoding="utf-8")
    assert "check_mdns_filter.py" not in build
    assert "no-mdns: zero espressif/mdns symbols in image" in build
