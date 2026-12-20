"""The app deadman of an app-started manual run (Pi-parity plan v2, WP-A).

Since WP-A a positive `POST /api/speed` with nothing running starts a
"60-Min Manual" PROGRAM (the Pi's `ensure_manual`), and so does Quick Start.
Those runs used to be the app's 4 s manual lease; becoming programs must not
make them outlive the app (owner decision: keep the deadman). They run under
`LeaseKind::AppDeadman`: the controller's `Manual(now + 4 s)` lease, plus the
app deadman in `control` that only the APP renews (its commands and `/ws`),
never the executor's own commands, never a BLE peer.

THE BOUND. The lease is 4 s from the last renewal, and `/ws` renews once a
second, so the run stops within 4 s of the app going away; when an executor
command pushed the controller's own deadline later, the executor's 1 s tick
enforces the app deadman, so the worst case is 4 s + one tick. The scenarios
below assert <= 6 s of GUEST time from the last app evidence: that bound plus
the polling granularity of this harness. Guest time is read from QTSTATE.

repro: env -C tools/qemu_scenarios python3 -m pytest test_deadman.py -q -s
"""

from __future__ import annotations

import json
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
WIRE_45 = b"[hmph:1C2]"  # 4.50 mph
#: 4 s lease + one 1 s executor tick + harness polling.
DEADMAN_BOUND_US = 6_000_000
#: Either way a deadman ends a run: the controller's own expiry, or the app
#: deadman dropping the lease (`control::expire_app_deadman`).
HOLDS = ("hold_zero:lease_expired", "hold_zero:owner_disconnect")

STRUCTURED = {
    "name": "Deadman Structured",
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


def prog(s):
    st, body = http(s, "GET", "/api/program")
    assert st == 200, body
    return body


def guest_us(s) -> int:
    return s.state()["t_us"]


def next_index(s) -> int:
    ev = s.audit_events()
    return ev[-1][0] + 1 if ev else 0


def texts_since(s, idx: int) -> list[str]:
    return [t for i, t in s.audit_events() if i >= idx and t != "complete_console_frame"]


def drain(ws, seconds: float) -> None:
    """Discard frames for `seconds`; the client's reader answers the device's
    PINGs meanwhile, as the app's does."""
    ws.pump(seconds)


def wait_guest(s, delta_us: int, timeout: float = 120.0, ws=None, each=None):
    start = guest_us(s)
    deadline = time.monotonic() + timeout
    while guest_us(s) - start < delta_us:
        assert time.monotonic() < deadline, "guest clock did not advance"
        if each is not None:
            each()
        if ws is not None:
            drain(ws, 0.3)
        else:
            time.sleep(0.1)


def wait_hold(s, since: int, t0_us: int, timeout: float = 60.0, each=None) -> tuple[str, int]:
    """The first deadman hold at or after `since`, and the guest time it was
    seen at, measured from `t0_us`."""
    deadline = time.monotonic() + timeout
    while True:
        for i, t in s.audit_events():
            if i >= since and t in HOLDS:
                return t, guest_us(s) - t0_us
        assert time.monotonic() < deadline, f"no deadman hold; tail={texts_since(s, since)[-20:]}"
        if each is not None:
            each()
        time.sleep(0.05)


def assert_held_and_paused(s) -> None:
    after = status(s)
    assert after["speed"] == 0.0, after
    assert after["mode"] == "emulate" and after["relay"] is True, f"held, not handed back: {after}"
    deadline = time.monotonic() + 60
    while not prog(s)["paused"]:
        assert time.monotonic() < deadline, "the executor never safety-paused the run"
        time.sleep(0.2)
    p = prog(s)
    assert p["running"] is True and p["paused"] is True, p


def start_manual_run(s) -> tuple[int, int]:
    idx0 = next_index(s)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200 and body["ok"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    run = prog(s)
    assert run["running"] is True and run["program"]["name"] == "60-Min Manual", run
    return idx0, guest_us(s)


def test_a_manual_run_with_no_app_stops_on_the_deadman_and_a_press_ends_the_hold(qemu):
    s = armed(qemu)
    idx0, t0 = start_manual_run(s)
    hold, dt = wait_hold(s, idx0, t0)
    print(f"\nno app: {hold} {dt} us after the belt reached 3.0 mph")
    assert dt <= DEADMAN_BOUND_US, f"the run outlived the app by {dt} us"
    assert_held_and_paused(s)
    assert not [t for t in texts_since(s, idx0) if t.startswith("emergency:")]

    # A console press hands the belt back (owner decision: hold until then).
    n0 = next_index(s)
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", since=n0, timeout=30)
    after = status(s)
    assert after["mode"] == "proxy" and after["relay"] is False, after
    s.stop_pacer()


def test_ws_keeps_a_manual_run_alive(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        idx0, _ = start_manual_run(s)
        wait_guest(s, 30_000_000, ws=ws)
        events = texts_since(s, idx0)
        after = status(s)
        p = prog(s)
    assert not [t for t in events if t in HOLDS or "lease_expired" in t], events[:40]
    assert after["mode"] == "emulate" and after["speed"] == 3.0, after
    assert p["running"] is True and p["paused"] is False, p
    s.stop_pacer()


def test_the_deadman_survives_a_split_and_fires_when_the_app_leaves(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        idx0, _ = start_manual_run(s)
        drain(ws, 1.0)
        st, body = http(s, "POST", "/api/speed", {"value": 4.5})
        assert st == 200, body
        s.wait_tx_contains(WIRE_45, timeout=60)
        p = prog(s)
        assert len(p["program"]["intervals"]) == 2, p
        assert p["program"]["intervals"][1]["speed"] == 4.5, p
        drain(ws, 1.0)
    # The app is gone: /ws closed. The last renewal was at most ~1 s ago.
    t0 = guest_us(s)
    hold, dt = wait_hold(s, idx0, t0)
    print(f"\nafter split, app gone: {hold} {dt} us")
    assert dt <= DEADMAN_BOUND_US, f"the split run outlived the app by {dt} us"
    assert_held_and_paused(s)
    s.stop_pacer()


def test_a_ble_peer_does_not_renew_an_app_run(qemu):
    """BLE renews only a lease BLE commanded; an app run answers to the app."""
    s = armed(qemu)
    s.cmd_ok("QT ble_link up 1")
    idx0, t0 = start_manual_run(s)
    hold, dt = wait_hold(s, idx0, t0, each=lambda: s.cmd_ok("QT ble_tick"))
    print(f"\nBLE peer up, no app: {hold} {dt} us")
    assert dt <= DEADMAN_BOUND_US, f"a BLE peer kept an app run alive for {dt} us"
    assert_held_and_paused(s)
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_an_ftms_write_neither_takes_nor_renews_an_app_run(qemu):
    """An FTMS SetTargetSpeed on an app-started manual run goes through the
    program (SUCCESS, the belt takes it), but the run still answers to the
    APP: BLE writes do not renew its deadman, so with the app gone it holds
    within the bound however often the peer writes. Once held, a BLE write
    does not resume it either (only an explicit Resume or the app does), and
    the HTTP/BLE slot never takes the belt."""
    s = armed(qemu)
    s.cmd_ok("QT ble_link up 1")
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        idx0, _ = start_manual_run(s)
        line = s.cmd_ok("QT ble_cp 1 02 D5 02", timeout=30)  # 7.25 km/h = 4.50 mph (0x02D5)
        assert "result=1" in line, line
        s.wait_tx_contains(WIRE_45, timeout=60)
        drain(ws, 1.0)
    # The app is gone: /ws closed. The last renewal was at most ~1 s ago; from
    # here only the BLE peer is writing.
    t0 = guest_us(s)

    def ble_keeps_writing():
        s.cmd_ok("QT ble_tick")
        s.cmd_ok("QT ble_cp 1 02 D5 02", timeout=30)

    hold, dt = wait_hold(s, idx0, t0, each=ble_keeps_writing)
    print(f"\nFTMS writes, no app: {hold} {dt} us")
    assert dt <= DEADMAN_BOUND_US, f"BLE writes kept an app run alive for {dt} us"
    assert_held_and_paused(s)

    tx0 = len(s.tx_bytes())
    line = s.cmd_ok("QT ble_cp 1 02 D5 02", timeout=30)
    assert "result=4" in line, f"a BLE write resumed a held app run: {line}"
    wait_guest(s, 2_000_000)
    assert WIRE_45 not in s.tx_bytes()[tx0:], "the held belt moved for a BLE write"
    assert_held_and_paused(s)
    assert not [t for t in texts_since(s, idx0) if t.startswith("lease_acquired:WSS:1213486160:")]
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_quick_start_has_the_deadman_and_resume_restores_it(qemu):
    s = armed(qemu)
    idx0 = next_index(s)
    st, body = http(
        s, "POST", "/api/program/quick-start", {"speed": 3.0, "incline": 0, "duration_minutes": 30}
    )
    assert st == 200 and body["running"] is True, body
    assert body["program"]["name"] == "30-Min Manual", body
    s.wait_tx_contains(WIRE_3, timeout=60)
    hold, dt = wait_hold(s, idx0, guest_us(s))
    assert dt <= DEADMAN_BOUND_US, f"Quick Start outlived the app by {dt} us"
    assert_held_and_paused(s)

    # An explicit Resume re-mints the run WITH its deadman: the program's
    # lease kind survives the pause, so it stops again with no app.
    idx1 = next_index(s)
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is False, body
    tx0 = len(s.tx_bytes())
    s.wait_tx_contains(WIRE_3, timeout=60, offset=tx0)
    hold, dt = wait_hold(s, idx1, guest_us(s))
    assert dt <= DEADMAN_BOUND_US, f"the resumed run outlived the app by {dt} us"
    s.stop_pacer()


def test_a_manual_program_posted_to_start_keeps_the_deadman(qemu):
    """codex H1: a MANUAL program answers to the app however it is entered.
    Re-posting a manual run (a saved Quick Start, say) through
    `/api/program/start` must not turn it into one that outlives the app."""
    s = armed(qemu)
    idx0 = next_index(s)
    manual = {
        "name": "Saved Manual",
        "manual": True,
        "intervals": [{"name": "Seg 1", "duration": 1800, "speed": 3.0, "incline": 0}],
    }
    st, body = http(s, "POST", "/api/program/start", manual)
    assert st == 200 and body["running"] is True and body["program"]["manual"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    hold, dt = wait_hold(s, idx0, guest_us(s))
    assert dt <= DEADMAN_BOUND_US, f"a posted manual run outlived the app by {dt} us"
    assert_held_and_paused(s)
    s.stop_pacer()


def test_a_structured_workout_also_stops_on_the_deadman_when_ws_drops(qemu):
    """Owner rule: ALL workouts (structured AND manual) require a live `/ws`
    tablet connection so the user can always stop from both treadmill and tablet.
    - While `/ws` stays connected, a structured workout runs past 10 s cleanly.
    - Once `/ws` drops, the belt holds at 0 mph and the workout safety-pauses
      within `DEADMAN_BOUND_US` (<= 6 s)."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        idx0 = next_index(s)
        st, body = http(s, "POST", "/api/program/start", STRUCTURED)
        assert st == 200 and body["running"] is True, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        wait_guest(s, 10_000_000, ws=ws)
        events = texts_since(s, idx0)
        assert not [t for t in events if t in HOLDS or "lease_expired" in t], events[:40]
        after = status(s)
        assert after["mode"] == "emulate" and after["speed"] == 3.0, after
        p = prog(s)
        assert p["running"] is True and p["paused"] is False, p
    # Tablet `/ws` dropped: structured workout must also stop on the 4 s deadman.
    t0 = guest_us(s)
    hold, dt = wait_hold(s, idx0, t0)
    print(f"\nstructured workout, ws dropped: {hold} {dt} us")
    assert dt <= DEADMAN_BOUND_US, f"structured workout outlived /ws by {dt} us"
    assert_held_and_paused(s)
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


# ---------------------------------------------------------------------------
# What the run record says (WP-A x WP-B, integration). The session recorder
# (WP-B) ends a session `disconnect` when the SAFETY side cut the belt and
# `user_stop` when the user did. A deadman is the app going away -- the Pi's
# own `disconnect` (its WebSocket dropped) -- whichever of the two hold texts
# (`HOLDS`) it lands as, and a Stop pressed afterwards does not make it the
# user's. A speed of 0 is a Stop (WP-A) and is the user's.
# ---------------------------------------------------------------------------


def runs(s):
    st, body = http(s, "GET", "/api/runs")
    assert st == 200, body
    return body


def final_run(s, timeout: float = 120.0, ws=None) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        r = runs(s)
        if r and r[0]["end_reason"] != "in_progress":
            return r[0]
        assert time.monotonic() < deadline, f"the run never finalised: {r[:1]}"
        if ws is not None:
            drain(ws, 0.3)
        else:
            time.sleep(0.3)


def run_past_the_record_floor(s, ws) -> None:
    """A manual run the app keeps alive until its record exists (5 s)."""
    start_manual_run(s)
    deadline = time.monotonic() + 120
    while not runs(s):
        assert time.monotonic() < deadline, "no run record was created"
        drain(ws, 0.5)


def test_a_run_the_deadman_ends_is_recorded_as_a_disconnect(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        idx0 = next_index(s)
        run_past_the_record_floor(s, ws)
    # The app is gone.
    hold, _ = wait_hold(s, idx0, guest_us(s))
    assert_held_and_paused(s)
    # The person presses Stop later; the run still ended because the app left.
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    rec = final_run(s)
    assert rec["end_reason"] == "disconnect", f"held by {hold}, recorded {rec}"
    s.stop_pacer()


def test_a_run_ended_by_speed_zero_is_recorded_as_a_user_stop(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        run_past_the_record_floor(s, ws)
        st, body = http(s, "POST", "/api/speed", {"value": 0})
        assert st == 200, body
        rec = final_run(s, ws=ws)
    assert rec["end_reason"] == "user_stop", rec
    s.stop_pacer()


def test_a_deadman_after_an_executor_boundary_is_still_a_disconnect(qemu):
    """The other hold text. An executor boundary command renews the
    CONTROLLER's lease but never the app deadman, so when the app leaves
    shortly before a boundary the deadman runs out first and
    `control::expire_app_deadman` drops the lease through `disconnect`:
    `hold_zero:owner_disconnect`, the same text a user Stop records. The run
    still ended because the app went away."""
    s = armed(qemu)
    manual = {
        "name": "Boundary Manual",
        "manual": True,
        "intervals": [
            {"name": "Seg 1", "duration": 10, "speed": 3.0, "incline": 0},
            {"name": "Seg 2", "duration": 1800, "speed": 3.0, "incline": 1.0},
        ],
    }
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        idx0 = next_index(s)
        st, body = http(s, "POST", "/api/program/start", manual)
        assert st == 200 and body["running"] is True, body
        # Leave 1-3 s before the 10 s boundary: inside the 4 s deadman.
        deadline = time.monotonic() + 120
        while True:
            te = prog(s)["total_elapsed"]
            if te >= 8:
                break
            assert time.monotonic() < deadline, "the program never reached 8 s"
            drain(ws, 0.2)
        assert te <= 9, f"left too late to land before the boundary: {te}"
    hold, _ = wait_hold(s, idx0, guest_us(s))
    assert hold == "hold_zero:owner_disconnect", f"did not exercise the app-deadman path: {hold}"
    assert_held_and_paused(s)
    assert runs(s), "no run record was created"
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    rec = final_run(s)
    assert rec["end_reason"] == "disconnect", rec
    s.stop_pacer()
