"""BLE advertising with no IP endpoint (Review focus 5 of the Wi-Fi removal).

The board used to advertise its LAN endpoint: a 14-byte Manufacturer Specific
Data entry (`0xFFFF` + `"TRDY"` + v1 + flags + IPv4 + port) in the Scan
Response of `"Treddy"`, kept in step with the DHCP lease. The BLE-only board
has no IP, so a scanner must still find it by name and service, with no
endpoint field, and the advertising path must not fall into an error loop over
a field that no longer exists.

Three properties, on the BLE-only image:
1. The advertisement carries the flags, the complete name `"Treddy"` and the
   FTMS 16-bit Service UUID (0x1826).
2. The Scan Response carries the complete 128-bit Treddy Service UUID
   (`ble_core::treddy::SERVICE_UUID_STR`, what the app scans for) and no
   Manufacturer Specific Data: no endpoint field.
3. Advertising, once started, stays started: over 60 s of the 1 Hz BLE tick
   nothing is retried, nothing is left pending, and the log carries no retry
   line.

QEMU has no radio, so nothing here goes on air. `QT ble_adv_payload` returns
both payloads as NimBLE's own encoder (`ble_hs_adv_set_fields`, which
`ble_gap_adv_set_fields` and `ble_gap_adv_rsp_set_fields` call) builds them
from the production field builders, against the 31-byte legacy limit. A
payload over that limit is the one way these fields could fail on the board
every time they are applied. `QT ble_adv_sim 0 0` stands in for a controller
that accepts the advertising start, as `test_ble_degraded_safety.py` uses it.
"""

from __future__ import annotations

import re
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conftest import *  # noqa: F401,F403,E402
from blec import BLE_UNAVAILABLE, boot  # noqa: E402

DEVICE_NAME = b"Treddy"
# `ble_core::ftms` / `proto::SERVICE_FTMS`.
FTMS_SERVICE_UUID16 = 0x1826
# `ble_core::treddy::SERVICE_UUID_STR`, sent little-endian on air.
TREDDY_SERVICE_UUID = uuid.UUID("74726564-6479-4001-8000-00805f9b34fb")

# AD types (Bluetooth Core Supplement, Part A, 1.x).
AD_FLAGS = 0x01
AD_UUID16_COMPLETE = 0x03
AD_UUID128_COMPLETE = 0x07
AD_NAME_COMPLETE = 0x09
AD_MFG_DATA = 0xFF
# LE General Discoverable, BR/EDR not supported.
FLAGS_GEN_DISC_NO_BREDR = 0x06

LEGACY_ADV_MAX = 31

_PAYLOAD_RE = re.compile(
    r"QTOK ble_adv_payload adv_rc=(-?\d+) adv=([0-9a-f]+|-) rsp_rc=(-?\d+) rsp=([0-9a-f]+|-)"
)
# Any line the advertising or scan-response paths print when they will try
# again (`ble::ftms::start_advertising`, `apply_scan_response`).
_RETRY_RE = re.compile(r"retrying|advertising failed|scan response update failed|payload rejected")


def ad_structures(raw: bytes) -> list[tuple[int, bytes]]:
    """Split an advertising payload into (AD type, data), failing on any
    malformed length byte."""
    out = []
    off = 0
    while off < len(raw):
        n = raw[off]
        assert n > 0, f"zero-length AD structure at {off} in {raw.hex()}"
        assert off + 1 + n <= len(raw), f"AD structure at {off} overruns {raw.hex()}"
        out.append((raw[off + 1], raw[off + 2 : off + 1 + n]))
        off += 1 + n
    return out


def adv_payload(s) -> tuple[int, bytes, int, bytes]:
    line = s.cmd_ok("QT ble_adv_payload")
    m = _PAYLOAD_RE.search(line)
    assert m, f"unexpected ble_adv_payload output: {line!r}"
    adv = b"" if m.group(2) == "-" else bytes.fromhex(m.group(2))
    rsp = b"" if m.group(4) == "-" else bytes.fromhex(m.group(4))
    return int(m.group(1)), adv, int(m.group(3)), rsp


def adv_state(s) -> dict[str, int]:
    line = s.cmd_ok("QT ble_adv_state")
    return {k: int(v) for tok in line.split() if "=" in tok for k, v in [tok.split("=", 1)]}


def read_beacon(s) -> tuple[str, int]:
    line = s.cmd_ok("QT ble_beacon", timeout=20)
    m = re.search(r"mfg=([0-9a-f]+|none) dirty=([01])", line)
    assert m, f"unexpected ble_beacon output: {line!r}"
    return m.group(1), int(m.group(2))


def test_ble_advertises_name_and_treddy_service_with_no_endpoint_and_no_retry_loop(qemu):
    s = boot(qemu, armed=False)
    # The radio task has parked (QEMU has no controller), so nothing but this
    # test drives the advertising path.
    s.wait_log(BLE_UNAVAILABLE, timeout=60)

    # 1. The advertisement: flags, complete name, FTMS UUID. Nothing else.
    adv_rc, adv, rsp_rc, rsp = adv_payload(s)
    assert adv_rc == 0, f"NimBLE refused to encode the advertisement: rc={adv_rc}"
    assert 0 < len(adv) <= LEGACY_ADV_MAX, adv.hex()
    assert ad_structures(adv) == [
        (AD_FLAGS, bytes([FLAGS_GEN_DISC_NO_BREDR])),
        (AD_UUID16_COMPLETE, FTMS_SERVICE_UUID16.to_bytes(2, "little")),
        (AD_NAME_COMPLETE, DEVICE_NAME),
    ], adv.hex()

    # 2. The scan response: the Treddy service UUID, and no endpoint field.
    assert rsp_rc == 0, f"NimBLE refused to encode the scan response: rc={rsp_rc}"
    assert 0 < len(rsp) <= LEGACY_ADV_MAX, rsp.hex()
    assert ad_structures(rsp) == [
        (AD_UUID128_COMPLETE, TREDDY_SERVICE_UUID.bytes[::-1]),
    ], rsp.hex()
    assert all(t != AD_MFG_DATA for t, _ in ad_structures(adv) + ad_structures(rsp))
    mfg, _ = read_beacon(s)
    assert mfg == "none", f"an endpoint is still stored for the scan response: {mfg}"

    # 3. Advertising starts once and stays started for 60 s of BLE ticks.
    s.cmd_ok("QT ble_adv_sim 0 0")
    mark = s.line_count()
    s.cmd_ok("QT ble_adv_start")
    started = {"attempts": 1, "ok": 1, "pending": 0, "failures": 0}
    assert adv_state(s) == started
    s.wait_log(r'ble: advertising FTMS\+Treddy as "Treddy"', timeout=10, since_line=mark)
    assert read_beacon(s)[1] == 0, "the scan response was left pending after the start"

    t0 = time.monotonic()
    for i in range(60):
        s.cmd_ok("QT ble_tick")
        # One tick a second, as `ble::run` ticks, so the window is 60 s of
        # wall time as well as 60 ticks.
        time.sleep(max(0.0, t0 + i + 1 - time.monotonic()))
    assert time.monotonic() - t0 >= 60.0
    assert adv_state(s) == started, "advertising was retried after it started"
    assert read_beacon(s) == ("none", 0), "the scan response went pending again"
    # The payloads are what they were before the ticks.
    assert adv_payload(s) == (0, adv, 0, rsp)
    retries = [ln for ln in s.lines()[mark:] if _RETRY_RE.search(ln)]
    assert not retries, f"retry lines in the log over 60 s: {retries}"
