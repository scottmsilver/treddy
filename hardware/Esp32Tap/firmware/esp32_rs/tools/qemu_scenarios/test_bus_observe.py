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

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402


def booted(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    return s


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


def test_undecodable_motor_values_are_not_observed(qemu):
    s = booted(qemu)
    s.send_motor(motor(hmph="ZZ", inc="FFFFFFFFFF"))
    s.send_motor(motor(hmph="FFFF"))  # decodes but is out of range -> ignored
    time.sleep(1.0)
    st = bus_state(s)
    assert st["speed"] == "none" and st["incline"] == "none", st


def test_kv_frames_reach_the_websocket_as_valid_json(qemu):
    s = booted(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)  # hello
        s.send_motor(motor(hmph="78", inc="A", amps="1F"))
        frames = ws.collect(6)
    kv = [f for f in frames if f.get("type") == "kv"]
    got = {(f["source"], f["key"]): f["value"] for f in kv}
    assert got.get(("motor", "hmph")) == "78", (got, [f.get("type") for f in frames])
    assert got.get(("motor", "inc")) == "A" and got.get(("motor", "amps")) == "1F", got
    for f in kv:
        assert isinstance(f["ts"], (int, float)), f


def test_hostile_bytes_never_reach_a_frame_and_a_key_flood_is_bounded(qemu):
    s = booted(qemu)
    s.send_motor(b'[a"b:1][k:\\x][k2:caf\xc3\xa9][waytoolongkey:1][k3:value-that-is-way-too-long]')
    flood = b"".join(f"[k{i}:1]".encode() for i in range(200))
    s.send_motor(flood)
    st = wait_bus(s, lambda st: int(st["rejected"]) > 0 and int(st["dropped"]) > 0)
    assert int(st["pending"]) <= 32, st
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        frames = ws.collect(4)  # json-decoding every frame IS the validity check
    for f in frames:
        if f.get("type") == "kv":
            assert re.fullmatch(r"[\x21-\x7e]+", f["key"]) and '"' not in f["value"], f
    # And the device is still alive and in proxy.
    assert s.state()["mode"] == "PROXY"


def test_motor_kv_never_moves_the_safety_state(qemu):
    s = booted(qemu)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), 0.10)
    s.wait_audit("complete_console_frame", timeout=30)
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
