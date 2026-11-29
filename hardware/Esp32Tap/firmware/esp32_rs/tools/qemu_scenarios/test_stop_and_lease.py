"""Stop means stop in every mode, and /ws renews only the lease the app took.

Safety sweep (merge of feat/esp32tap-devkit-bringup), roots R1 and R4:

  R1  `control::stop_belt` zeroed commanded motion only in EMULATING, and
      `control::release` was refused in the transfer phases. The merge made
      `release` abort an in-flight ENTRY (H3, L4); the stop below pins that,
      and pins the remainder: a motion accepted DURING a normal exit survived a
      second Stop, which answered as if it had worked.
  R4  `control::keep_http_lease` renewed whatever the HTTP identity held while
      any /ws client was open: a lease a BLE peer took (M4), and a lease held
      in PROXY after a refused entry (L3), which then blocked every program
      start with NotOwner for as long as the app stayed open.
  M1  The FTMS Stop fallback commanded zero through `control::command`, which
      from PROXY takes the lease and STARTS A RELAY TRANSFER; on a manual BLE
      run it never released the lease.

Every assertion states the safe behaviour. Guest time is read from QTSTATE,
never assumed from wall time.

repro: env -C tools/qemu_scenarios python3 -m pytest test_stop_and_lease.py -q -s
"""

from __future__ import annotations

import json
import socket
import ssl
import sys
import time
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10
WIRE_3 = b"[hmph:12C]"  # 3.00 mph

OP_SET_TARGET_SPEED = 0x02
OP_SET_TARGET_INCLINATION = 0x03
OP_STOP_OR_PAUSE = 0x08
RESULT_SUCCESS = 1
RESULT_INVALID_PARAM = 3
RESULT_FAILED = 4  # ble_core result_for_reject(NotOwner): a program owns the belt
WIRE_4 = b"[hmph:190]"  # 4.00 mph
KMH_3 = (0xE3, 0x01)  # 4.83 km/h, decodes to exactly 3.0 mph (see test_ble_control_point)

ONE_INTERVAL = {
    "name": "QEMU Stop Race",
    "intervals": [{"name": "Steady", "duration": 1800, "speed": 3.0, "incline": 0}],
}


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def armed(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=240)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def status(s):
    st, body = http(s, "GET", "/api/status")
    assert st == 200, body
    return body


def next_index(s) -> int:
    ev = s.audit_events()
    return ev[-1][0] + 1 if ev else 0


def texts_since(s, idx: int) -> list[str]:
    return [t for i, t in s.audit_events() if i >= idx and t != "complete_console_frame"]


def drain(ws, seconds: float) -> None:
    """Read and DISCARD raw bytes from the socket. Parsing frames with a short
    timeout can stop mid-frame and desynchronise the reader; after this the
    caller only needs the socket to stay open and unstalled."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ws.tls.settimeout(max(0.05, end - time.monotonic()))
        try:
            if not ws.tls.recv(4096):
                raise AssertionError("the device closed the app's /ws")
        except (socket.timeout, ssl.SSLError):
            pass


def wait_guest(s, delta_us: int, timeout: float = 120.0, ws=None):
    """Advance `delta_us` of the guest clock; drain `ws` meanwhile so the device
    never sees a stalled client (a full send buffer would close it)."""
    start = s.state()["t_us"]
    deadline = time.monotonic() + timeout
    while s.state()["t_us"] - start < delta_us:
        assert time.monotonic() < deadline, "guest clock did not advance"
        if ws is not None:
            drain(ws, 0.3)
        else:
            time.sleep(0.1)


def wait_mode(s, mode: str, timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = status(s)
        if last["mode"] == mode:
            return last
        time.sleep(0.2)
    raise AssertionError(f"never reached mode {mode}; last {last}")


def ble_cp(s, *bytes_: int) -> tuple[int, int]:
    args = " ".join(f"{b:02X}" for b in bytes_)
    line = s.cmd_ok(f"QT ble_cp {args}", timeout=30)
    f = dict(tok.split("=", 1) for tok in line.split() if "=" in tok)
    return int(f["op"]), int(f["result"])


def stop_race(s, kind: str) -> dict:
    line = s.cmd_ok(f"QT stop_race {kind}", timeout=30)
    return {k: v for k, v in (tok.split("=", 1) for tok in line.split() if "=" in tok)}


def assert_no_motion_reaches_the_motor(s, tx0: int, idx0: int, guest_us: int = 1_500_000):
    wait_guest(s, guest_us)
    assert WIRE_3 not in s.tx_bytes()[tx0:], "the stopped speed reached the motor"
    # The COMMANDED speed: in Proxy `speed` is the motor's report (null here).
    assert status(s)["emu_speed_mph"] == 0.0


# ---------------------------------------------------------------------------
# R1: a Stop in a transfer phase
# ---------------------------------------------------------------------------


def test_stop_during_http_entry_gap_aborts_the_transfer(qemu):
    """H3. `POST /api/speed 3.0` then Stop before the entry gap qualifies."""
    s = armed(qemu)
    tx0, idx0 = len(s.tx_bytes()), next_index(s)
    r = stop_race(s, "entry_http")
    print("\nentry_http:", r)
    assert r["before"] == "ENTRY_WAIT_GAP", r
    assert r["stopped"] == "1" and r["speed"] == "0", r
    assert r["after"] == "PROXY" and r["relay"] == "0" and r["tx"] == "0", r
    assert r["http_owns"] == "0", r
    assert_no_motion_reaches_the_motor(s, tx0, idx0)
    assert "relay_cmd_on" not in texts_since(s, idx0)
    s.stop_pacer()


def test_stop_during_program_entry_gap_releases_the_executor(qemu):
    """L4. Start then Stop before the executor's first tick: no orphaned lease."""
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/load", ONE_INTERVAL)
    assert st == 200, body
    tx0, idx0 = len(s.tx_bytes()), next_index(s)
    r = stop_race(s, "entry_program")
    print("\nentry_program:", r)
    assert r["before"] == "ENTRY_WAIT_GAP", r
    assert r["stopped"] == "1" and r["speed"] == "0" and r["running"] == "0", r
    assert r["after"] == "PROXY" and r["relay"] == "0", r
    assert r["exec_owns"] == "0", r
    assert_no_motion_reaches_the_motor(s, tx0, idx0)
    # The lease is free: a manual command takes it at once.
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, (st, body)
    s.stop_pacer()


def test_a_stop_during_a_normal_exit_zeroes_motion_accepted_mid_exit(qemu):
    """R1 remainder: Stop -> exit begins -> a queued speed arrives while the
    HTTP identity still owns the lease. It must be refused, and a second Stop
    must zero whatever motion is recorded, in the exit phase, and say so."""
    s = armed(qemu)
    # The HTTP (app manual) lease: an incline with nothing running. A speed
    # would start a 60-Min Manual program under the executor instead (WP-A).
    st, body = http(s, "POST", "/api/incline", {"value": 2.0})
    assert st == 200, body
    wait_mode(s, "emulate")
    r = stop_race(s, "exit_http")
    print("\nexit_http:", r)
    assert r["before"] == "EXIT_WAIT_GAP", r
    assert r["mid_exit_refused"] == "1", f"a motion command was accepted mid-exit: {r}"
    assert r["mid_exit_entry_refused"] == "1", f"a program entry was not refused mid-exit: {r}"
    assert r["stopped"] == "1", f"Stop reported failure in an exit phase: {r}"
    assert r["speed"] == "0" and r["incline"] == "0", f"Stop left motion commanded: {r}"
    after = wait_mode(s, "proxy")
    assert after["emu_speed_mph"] == 0.0 and after["emu_incline"] == 0.0, after
    assert after["relay"] is False, after
    s.stop_pacer()


def test_stop_after_a_lost_executor_lease_mints_nothing(qemu):
    """A safety stop took the executor's lease and the 1 s tick has not yet
    noticed. Stop must not take a new lease (or start an entry) to zero it."""
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", ONE_INTERVAL)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    idx0 = next_index(s)
    r = stop_race(s, "lost_program")
    print("\nlost_program:", r)
    s.wait_audit("emergency:qemu_lost_lease", since=idx0, timeout=15)
    wait_guest(s, 500_000)  # the shim drains the audit ring on its own tick
    events = texts_since(s, idx0)
    print("audit:", events[:30])
    assert r["stopped"] == "1" and r["running"] == "0", r
    assert r["after"] == "PROXY" and r["tx"] == "0" and r["relay"] == "0", r
    assert r["exec_owns"] == "0" and r["http_owns"] == "0", r
    assert not [e for e in events if e.startswith("lease_acquired:")], events
    for bad in ("tx_enable_on", "wait_entry_gap", "relay_cmd_on"):
        assert bad not in events, f"Stop started an emulate entry: {events}"
    s.stop_pacer()


# ---------------------------------------------------------------------------
# R4: /ws renews only the lease an HTTP command took, while it drives the belt
# ---------------------------------------------------------------------------


def test_ws_does_not_renew_a_lease_a_ble_peer_took(qemu):
    """M4(a). An idle app on /ws must not keep a BLE-commanded belt alive."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        op, result = ble_cp(s, OP_SET_TARGET_SPEED, *KMH_3)
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
        s.wait_tx_contains(WIRE_3, timeout=60)
        idx0 = next_index(s)
        wait_guest(s, 8_000_000, ws=ws)
        events = texts_since(s, idx0)
        after = status(s)
    print("\nBLE lease, app on /ws:", after, events[:30])
    assert "owner_heartbeat" not in events, "/ws renewed a lease the BLE peer took"
    # Expiry while emulating is the hand-back hold (sweep H4), not a hand-back.
    assert "hold_zero:lease_expired" in events, events
    assert after["speed"] == 0.0, after
    s.stop_pacer()


def test_ws_does_not_renew_an_http_lease_held_in_proxy(qemu):
    """L3. A refused entry leaves the HTTP lease in PROXY; with the app open it
    must still lapse, so the next program start is not refused NotOwner.

    An app SPEED is a program entry now (WP-A `ensure_manual`), and a refused
    entry is rolled back on the spot, so it leaves no lease at all. The
    incline, which still takes the app's manual lease, is the L3 case."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        s.cmd_ok("QT tread 0")  # entry refuses tread_not_ok; Proxy is unaffected
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 409, (st, body)
        assert "owns=0" in s.cmd_ok("QT program_owner"), "a refused ensure_manual kept a lease"
        st, body = http(s, "POST", "/api/incline", {"value": 2.0})
        assert st == 409, (st, body)
        assert status(s)["mode"] == "proxy"
        idx0 = next_index(s)
        wait_guest(s, 8_000_000, ws=ws)
        events = texts_since(s, idx0)
        print("\nHTTP lease in proxy, app on /ws:", events[:30])
        assert "owner_heartbeat" not in events, "/ws renewed a lease held in PROXY"
        assert "emergency:lease_expired" in events, events
        s.cmd_ok("QT tread 1")
        st, body = http(s, "POST", "/api/program/start", ONE_INTERVAL)
        assert st == 200 and body.get("running") is True, (st, body)
        st, body = http(s, "POST", "/api/program/stop")
        assert st == 200, body
    s.stop_pacer()


def test_ws_still_renews_the_apps_own_manual_lease(qemu):
    """Positive control for both fixes: the app's own manual run survives."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        idx0 = next_index(s)
        wait_guest(s, 8_000_000, ws=ws)
        events = texts_since(s, idx0)
        after = status(s)
    assert not [e for e in events if "lease_expired" in e], events
    assert after["mode"] == "emulate" and after["speed"] == 3.0, after
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    s.stop_pacer()


# ---------------------------------------------------------------------------
# R4/M4 integration: ONE record of who commanded the shared lease last
# (`control::Owner::via`). The app and BLE share the HTTP identity; only the
# last ACCEPTED commander's liveness keeps it. No `QT ble_link up` / `QT
# ble_tick` here, so nothing but /ws could renew a BLE-commanded lease.
# ---------------------------------------------------------------------------


def _lease_over_8s(s, ws) -> tuple[list[str], dict]:
    idx0 = next_index(s)
    wait_guest(s, 8_000_000, ws=ws)
    return texts_since(s, idx0), status(s)


def test_a_refused_ble_write_does_not_cost_the_app_its_renewal(qemu):
    """App run, then an out-of-clamp BLE SPEED: refused (INVALID_PARAM; only
    FTMS incline clamps, WP-G), and the run is still the app's, which /ws keeps
    renewing. Since WP-A the app speed is a 60-Min Manual program and an FTMS
    write during it goes through the program; a refused one changes nothing."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        op, result = ble_cp(s, OP_SET_TARGET_SPEED, 0x25, 0x19)  # 64.37 km/h = 40 mph
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_INVALID_PARAM)
        events, after = _lease_over_8s(s, ws)
    assert not [e for e in events if "lease_expired" in e], events[:30]
    assert after["mode"] == "emulate" and after["speed"] == 3.0, after
    assert after["incline"] == 0.0, f"a refused write changed the incline: {after}"
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    s.stop_pacer()


def test_a_ble_write_goes_through_an_app_started_run_without_taking_it(qemu):
    """WP-A: an app speed starts a 60-Min Manual PROGRAM. An FTMS write while
    it runs goes through the program like an app change (Pi parity: the
    daemon's write holds until the next interval; here it splits the manual
    run) and answers SUCCESS. The run stays the app's: the executor keeps the
    lease, the HTTP/BLE slot never takes one, and /ws keeps the deadman
    renewed."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        op, result = ble_cp(s, OP_SET_TARGET_INCLINATION, 0x14, 0x00)  # 2.0 %
        assert (op, result) == (OP_SET_TARGET_INCLINATION, RESULT_SUCCESS)
        events, after = _lease_over_8s(s, ws)
        owner = s.cmd_ok("QT program_owner")
    assert not [e for e in events if "lease_expired" in e], events[:30]
    assert not [e for e in events if e.startswith("lease_acquired:")], events[:30]
    assert "owns=1" in owner, owner
    assert after["mode"] == "emulate" and after["speed"] == 3.0, after
    assert after["incline"] == 2.0, after
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    s.stop_pacer()


def test_an_accepted_app_command_puts_a_ble_lease_back_on_ws_renewal(qemu):
    """BLE lease, then an accepted app speed: the app commanded last, so /ws
    renews it again. Since WP-A the app speed hands the BLE lease to a
    60-Min Manual program (`ensure_manual`), whose deadman /ws renews."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        op, result = ble_cp(s, OP_SET_TARGET_SPEED, *KMH_3)
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
        s.wait_tx_contains(WIRE_3, timeout=60)
        st, body = http(s, "POST", "/api/speed", {"value": 4.0})
        assert st == 200, body
        s.wait_tx_contains(WIRE_4, timeout=60)
        events, after = _lease_over_8s(s, ws)
    assert not [e for e in events if "lease_expired" in e], events[:30]
    assert after["mode"] == "emulate" and after["speed"] == 4.0, after
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    s.stop_pacer()


# ---------------------------------------------------------------------------
# M1: the FTMS Stop goes through the one Stop
# ---------------------------------------------------------------------------


def test_ble_stop_from_idle_proxy_takes_nothing(qemu):
    """A BLE Stop with nothing running must not take the lease or the relay."""
    s = armed(qemu)
    idx0 = next_index(s)
    op, result = ble_cp(s, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    wait_guest(s, 1_000_000)
    events = texts_since(s, idx0)
    print("\nBLE stop from idle proxy:", events[:30])
    for bad in ("relay_cmd_on", "tx_enable_on", "wait_entry_gap"):
        assert bad not in events, f"a Stop started a relay transfer: {events}"
    assert not [e for e in events if e.startswith("lease_acquired:")], events
    after = status(s)
    assert after["mode"] == "proxy" and after["relay"] is False, after
    s.stop_pacer()


def test_ble_stop_of_a_manual_run_holds_at_zero_and_frees_the_lease(qemu):
    """A BLE Stop of a BLE-commanded run zeroes AND releases the lease (no
    deadman wait). The belt is held at zero in emulate, not handed back to the
    console's stale setpoint (sweep H4); the freed lease lets a program start."""
    s = armed(qemu)
    op, result = ble_cp(s, OP_SET_TARGET_SPEED, *KMH_3)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    s.wait_tx_contains(WIRE_3, timeout=60)
    idx0 = next_index(s)
    op, result = ble_cp(s, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    s.wait_audit("hold_zero:owner_disconnect", since=idx0, timeout=30)
    events = texts_since(s, idx0)
    print("\nBLE stop of a manual run:", events[:30])
    assert not [e for e in events if "lease_expired" in e], events
    after = status(s)
    assert after["speed"] == 0.0 and after["mode"] == "emulate" and after["relay"] is True, after
    st, body = http(s, "POST", "/api/program/start", ONE_INTERVAL)
    assert st == 200 and body.get("running") is True, (st, body)
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    s.stop_pacer()
