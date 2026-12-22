"""Passive bus observation in the real image (Pi-parity plan v2, WP-C).

The serial engine decodes the motor's own `hmph`/`inc` into a lock-free cell and
keeps a coalescing KV ring; `/ws` carries it as `kv` frames. The host tests in
`safety_core/tests/observe.rs` prove the decode, the ring and that nothing in
that module can name the safety controller. This file proves the wiring in the
real image: bytes written to the motor tap arrive, and the safety state does not
move because of them.

Motor bytes are injected with `send_motor` (UART0 RX; anything that is not a
`QT ` line is motor-tap data). `QT bus_state` / `QT bus_map` read the result back
because `/api/status` does not expose it until the API package lands.
"""

# BLE twin of the safety half of `test_bus_observe.py`. No NIC, no HTTP: the
# image boots with `blec.boot(qemu)`. The original read everything through
# `QT bus_state` / `QT bus_map` / QTSTATE already (neither verb is net-gated),
# so these tests are the originals on a NIC-less boot. Where the original
# booted a bare device (`booted`: no console, no tread), the port boots with
# `armed=False`.
#
# Ported, partly: test_hostile_bytes_never_reach_a_frame_and_a_key_flood_is_bounded.
# The key-flood bound (`QT bus_state` dropped/rejected/pending) and "still
# alive and in proxy" are ported. Its /ws half (every `kv` frame is valid JSON
# with a printable key) is not: BLE carries no `kv` stream.
#
# Not ported: test_kv_frames_reach_the_websocket_as_valid_json. It is the /ws
# `kv` frame transport, which has no BLE counterpart.

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
from blec import boot, frame, wait_guest_time_delta  # noqa: E402

#: A Treddy peer reading STATE_NOTIFY (read only; it commands nothing).
CONN = 1


def booted(qemu):
    return boot(qemu, armed=False)


def bus_state(s) -> dict:
    line = s.cmd_ok("QT bus_state")
    return dict(re.findall(r"(\w+)=(\S+)", line.split("bus_state", 1)[1]))


def wait_bus(s, pred, timeout=10.0):
    end = time.monotonic() + timeout
    while True:
        st = bus_state(s)
        if pred(st):
            return st
        assert time.monotonic() < end, f"bus never reached the expected state: {st}"
        time.sleep(0.2)


# What the motor sends back: `[key:value]` with no 0xFF delimiter.
def motor(**kv) -> bytes:
    return b"".join(f"[{k}:{v}]".encode() for k, v in kv.items())


def test_motor_speed_and_incline_are_decoded(qemu):
    s = booted(qemu)
    assert bus_state(s)["speed"] == "none"
    # 1.2 mph = 0x78 hundredths -> 12 tenths; 5% = 0xA half-percent -> 10.
    s.send_motor(motor(hmph="78", inc="A"))
    st = wait_bus(s, lambda st: st["speed"] != "none" and st["incline"] != "none")
    assert (st["speed"], st["incline"]) == ("12", "10"), st
    m = s.cmd_ok("QT bus_map")
    assert '"hmph":"78"' in m and '"inc":"A"' in m, m
    # BLE: STATE_NOTIFY carries the same decode to the app (`bus_*`).
    f = frame(s, CONN)
    assert (f["bus_speed_tenths"], f["bus_incline_half"]) == (12, 10), f


def test_undecodable_motor_values_are_not_observed(qemu):
    s = booted(qemu)
    s.send_motor(motor(hmph="ZZ", inc="FFFFFFFFFF"))
    s.send_motor(motor(hmph="FFFF"))  # decodes but is out of range -> ignored
    # BLE: the original's 1 s wall sleep, measured on the guest's own clock,
    # since it is the guest's serial engine that has to have parsed the bytes.
    wait_guest_time_delta(s, 1_000_000, timeout=60)
    st = bus_state(s)
    assert st["speed"] == "none" and st["incline"] == "none", st
    # BLE: and STATE_NOTIFY reports "nothing decoded" (-1), not a value.
    f = frame(s, CONN)
    assert (f["bus_speed_tenths"], f["bus_incline_half"]) == (-1, -1), f


def test_hostile_bytes_never_reach_a_frame_and_a_key_flood_is_bounded(qemu):
    s = booted(qemu)
    s.send_motor(b'[a"b:1][k:\\x][k2:caf\xc3\xa9][waytoolongkey:1][k3:value-that-is-way-too-long]')
    flood = b"".join(f"[k{i}:1]".encode() for i in range(200))
    s.send_motor(flood)
    st = wait_bus(s, lambda st: int(st["rejected"]) > 0 and int(st["dropped"]) > 0)
    assert int(st["pending"]) <= 32, st
    # BLE: the original's /ws `kv` frame check is not ported (no BLE `kv`
    # stream). Its 4 s collection window is kept on the guest clock, so the
    # flood has had the same time to do damage before the liveness check.
    wait_guest_time_delta(s, 4_000_000, timeout=60)
    # And the device is still alive and in proxy.
    assert s.state()["mode"] == "PROXY"


def test_motor_kv_never_moves_the_safety_state(qemu):
    # BLE: the original's tread 1, k1 auto, console pacer at 0 and first
    # complete console frame are exactly `blec.boot`'s arming.
    s = boot(qemu)
    before = s.state()
    # A motor tap shouting a stopped belt, a runaway belt, an error and garbage.
    for burst in (
        motor(hmph="0", inc="0", err="1"),
        motor(hmph="1388", inc="1F4", amps="FF", belt="0"),
        b"[[[[[:::]]]]]\x00\xff\xfe[hmph:",
    ):
        s.send_motor(burst)
        time.sleep(0.3)
    after = s.state()
    for k in ("mode", "relay", "tx", "fault", "speed", "incline"):
        assert after[k] == before[k], (k, before, after)
    assert after["motor_bytes"] != before["motor_bytes"], "the bytes did arrive"
