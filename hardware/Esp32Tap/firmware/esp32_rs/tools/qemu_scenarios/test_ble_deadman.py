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

repro: env -C tools/qemu_scenarios python3 -m pytest test_ble_deadman.py -q -s
"""

# BLE twin of `test_deadman.py`. The app is a Treddy GATT peer on CONN; "a BLE
# peer" is an FTMS peer on its own connection, FTMS. No NIC, no HTTP:
# `blec.boot(qemu)`.
#
# Mapping: POST /api/speed is SetSpeed (with nothing running it starts the
# 60-Min Manual program under the AppDeadman, bound to the Treddy conn),
# /api/program/quick-start is QuickStart, /api/program/start is a staged
# program committed with Start (PROG_FLAG_MANUAL for `"manual": true`),
# /api/program/stop is the Stop op, the Resume half of /api/program/pause is
# the Resume op. GET /api/status is STATE_NOTIFY plus QTSTATE, GET /api/program
# is the ProgJson bulk read, and GET /api/runs' newest record is the
# LastRunJson bulk read (latched when the session ends).
#
# The app's open /ws is the Treddy peer's HEARTBEAT, about once a guest
# second; where the original has no /ws client the port sends none once the
# setup is done. The app leaving (its /ws closing) is two things over BLE, and
# the tests whose claim is "the run stops when the app leaves" run both:
#   * `beats_stop`: the Treddy stops heartbeating. Only the 4 s app deadman
#     can end the run; this is the deadman claim itself.
#   * `link_drop`: the Treddy link drops (`QT ble_gatt_disc`). The run ends at
#     once (`control::treddy_link_lost`), well inside the bound.
# Where the claim is about the deadman alone (a BLE peer that keeps writing,
# the executor-boundary path), only `beats_stop` exercises it.

from __future__ import annotations

import itertools
import re
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
import synth  # noqa: E402
from blec import (  # noqa: E402
    FLAG_PAUSED,
    FLAG_RELAY,
    FLAG_RUNNING,
    MODE_EMULATE,
    MODE_PROXY,
    OP_RESUME,
    OP_SET_TARGET_SPEED,
    OP_STOP,
    RESULT_FAILED,
    RESULT_SUCCESS,
    beat,
    ble_cp,
    boot,
    frame,
    heartbeat_until,
    hold_guest,
    next_audit,
    quick_start,
    read_last_run,
    read_prog,
    set_speed,
    set_user_metrics,
    stage_and_start_program,
    stage_program,
    stop_op,
    wait_guest_time_delta,
    wire_wait,
)

#: The Treddy tablet (the app).
CONN = 1
#: An FTMS Control Point peer: a different device, on its own connection.
FTMS = 2

WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_45 = b"[hmph:1C2]"  # 4.50 mph
KMH_45 = (0xD5, 0x02)  # 7.25 km/h = 4.50 mph (0x02D5)
#: 4 s lease + one 1 s executor tick + harness polling.
DEADMAN_BOUND_US = 6_000_000
#: Either way a deadman ends a run: the controller's own expiry, or the app
#: deadman dropping the lease (`control::expire_app_deadman`).
HOLDS = ("hold_zero:lease_expired", "hold_zero:owner_disconnect")

STRUCTURED = (b"Deadman Structured", [(1800, 30, 0, b"Steady")])

LEAVE = ("beats_stop", "link_drop")

_req = itertools.count(1)


def armed(qemu):
    return boot(qemu)


def prog(s) -> dict:
    return read_prog(s, CONN, next(_req) & 0xFF)


def guest_us(s) -> int:
    return s.state()["t_us"]


def texts_since(s, idx: int) -> list[str]:
    return [t for i, t in s.audit_events() if i >= idx and t != "complete_console_frame"]


def nonzero_speed_frames(wire: bytes) -> list[bytes]:
    """Every `[hmph:...]` token on `wire` that commands the belt to move."""
    return [t for t in re.findall(rb"\[hmph:([0-9A-F]+)\]", wire) if int(t, 16) != 0]


def leave(s, how: str) -> int:
    """The app goes away; returns the guest time of its last evidence."""
    t0 = guest_us(s)
    if how == "link_drop":
        n0 = s.line_count()
        s.cmd_ok(f"QT ble_gatt_disc {CONN}")
        # The disconnect handler itself acted (`control::treddy_link_lost`).
        s.wait_log(rf"Treddy BLE peer \(handle {CONN}\) gone", timeout=10, since_line=n0)
    else:
        assert how == "beats_stop", how
    return t0


#: What ends the run when the Treddy link drops: `control::treddy_link_lost`
#: disconnects the run's identity at once (`hold_zero:owner_disconnect`), not
#: a deadman that ran out later (`hold_zero:lease_expired`).
LINK_DROP_HOLD = "hold_zero:owner_disconnect"


def assert_hold_for(how: str, hold: str) -> None:
    """`link_drop` must end the run through the disconnect itself; with
    `beats_stop` either deadman text is the deadman (see HOLDS)."""
    if how == "link_drop":
        assert hold == LINK_DROP_HOLD, f"the link drop did not end the run itself: {hold}"
    else:
        assert hold in HOLDS, hold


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
    after = frame(s, CONN)
    assert after["emu_speed_tenths"] == 0, after
    assert after["mode"] == MODE_EMULATE and after["flags"] & FLAG_RELAY, f"held, not handed back: {after}"
    hw = s.state()
    assert hw["speed"] == 0 and hw["mode"] == "EMULATING" and hw["relay"] == 1, hw
    deadline = time.monotonic() + 60
    while not frame(s, CONN)["flags"] & FLAG_PAUSED:
        assert time.monotonic() < deadline, "the executor never safety-paused the run"
        time.sleep(0.2)
    p = prog(s)
    assert p["running"] is True and p["paused"] is True, p


def start_manual_run(s, beating: bool = False) -> tuple[int, int]:
    """A Treddy SetSpeed 3.0 with nothing running: the 60-Min Manual run.
    `beating`: the Treddy is there (heartbeats while waiting); otherwise no
    peer traffic once the command is accepted, as with no app."""
    idx0 = next_audit(s)
    assert set_speed(s, CONN, 30) == 0
    if beating:
        wire_wait(s, CONN, WIRE_3, timeout=60)
    else:
        s.wait_tx_contains(WIRE_3, timeout=60)
    run = prog(s)
    if beating:
        beat(s, CONN)
    assert run["running"] is True and run["program"]["name"] == "60-Min Manual", run
    return idx0, guest_us(s)


def test_a_manual_run_with_no_treddy_stops_on_the_deadman_and_a_press_ends_the_hold(qemu):
    s = armed(qemu)
    idx0, t0 = start_manual_run(s)
    hold, dt = wait_hold(s, idx0, t0)
    print(f"\nno treddy: {hold} {dt} us after the belt reached 3.0 mph")
    assert dt <= DEADMAN_BOUND_US, f"the run outlived the treddy by {dt} us"
    assert_held_and_paused(s)
    assert not [t for t in texts_since(s, idx0) if t.startswith("emergency:")]

    # A console press hands the belt back (owner decision: hold until then).
    n0 = next_audit(s)
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", since=n0, timeout=30)
    after = frame(s, CONN)
    assert after["mode"] == MODE_PROXY and not after["flags"] & FLAG_RELAY, after
    hw = s.state()
    assert hw["mode"] == "PROXY" and hw["relay"] == 0, hw
    s.stop_pacer()


def test_treddy_keeps_a_manual_run_alive(qemu):
    s = armed(qemu)
    beat(s, CONN)
    idx0, _ = start_manual_run(s, beating=True)
    hold_guest(s, CONN, 30, timeout=240)
    events = texts_since(s, idx0)
    after = frame(s, CONN)
    p = prog(s)
    beat(s, CONN)
    assert not [t for t in events if t in HOLDS or "lease_expired" in t], events[:40]
    assert after["mode"] == MODE_EMULATE and after["emu_speed_tenths"] == 30, after
    assert p["running"] is True and p["paused"] is False, p
    s.stop_pacer()


@pytest.mark.parametrize("how", LEAVE)
def test_the_deadman_survives_a_split_and_fires_when_the_treddy_leaves(qemu, how):
    s = armed(qemu)
    beat(s, CONN)
    idx0, _ = start_manual_run(s, beating=True)
    hold_guest(s, CONN, 1)
    assert set_speed(s, CONN, 45) == 0
    wire_wait(s, CONN, WIRE_45, timeout=60)
    p = prog(s)
    beat(s, CONN)
    assert len(p["program"]["intervals"]) == 2, p
    assert p["program"]["intervals"][1]["speed"] == 4.5, p
    hold_guest(s, CONN, 1)
    # The treddy is gone. The last renewal was the heartbeat just sent.
    t0 = leave(s, how)
    hold, dt = wait_hold(s, idx0, t0)
    print(f"\nafter split, treddy gone ({how}): {hold} {dt} us")
    assert_hold_for(how, hold)
    assert dt <= DEADMAN_BOUND_US, f"the split run outlived the treddy by {dt} us"
    assert_held_and_paused(s)
    s.stop_pacer()


def test_a_ble_peer_does_not_renew_a_treddy_run(qemu):
    """BLE renews only a lease BLE commanded; a treddy run answers to the treddy."""
    s = armed(qemu)
    s.cmd_ok(f"QT ble_link up {FTMS}")
    idx0, t0 = start_manual_run(s)
    hold, dt = wait_hold(s, idx0, t0, each=lambda: s.cmd_ok("QT ble_tick"))
    print(f"\nBLE peer up, no treddy: {hold} {dt} us")
    assert dt <= DEADMAN_BOUND_US, f"a BLE peer kept a treddy run alive for {dt} us"
    assert_held_and_paused(s)
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_an_ftms_write_neither_takes_nor_renews_a_treddy_run(qemu):
    """An FTMS SetTargetSpeed on a treddy-started manual run goes through the
    program (SUCCESS, the belt takes it), but the run still answers to the
    TREDDY: BLE writes do not renew its deadman, so with the treddy gone it holds
    within the bound however often the peer writes. Once held, a BLE write
    does not resume it either (only an explicit Resume or the treddy does), and
    the HTTP/BLE slot never takes the belt."""
    s = armed(qemu)
    s.cmd_ok(f"QT ble_link up {FTMS}")
    # BLE: "goes through the program" is the app's FTMS override (owner
    # decision #3); with it off the write is refused FAILED. Turning it on
    # here is the original's precondition (Task 4 ruling).
    assert set_user_metrics(s, CONN, ftms_override_allowed=True) == 0
    beat(s, CONN)
    idx0, _ = start_manual_run(s, beating=True)
    idx_run = next_audit(s)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_45)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    wire_wait(s, CONN, WIRE_45, timeout=60)
    hold_guest(s, CONN, 1)
    # The treddy is gone: it stops heartbeating. From here only the BLE peer is
    # writing. (`link_drop` would end the run at once, whatever the peer does,
    # so it would not test the claim.)
    t0 = leave(s, "beats_stop")

    def ble_keeps_writing():
        s.cmd_ok("QT ble_tick")
        ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_45)

    hold, dt = wait_hold(s, idx0, t0, each=ble_keeps_writing)
    print(f"\nFTMS writes, no treddy: {hold} {dt} us")
    assert dt <= DEADMAN_BOUND_US, f"BLE writes kept a treddy run alive for {dt} us"
    assert_held_and_paused(s)

    tx0 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_45)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED), "a BLE write resumed a held treddy run"
    wait_guest_time_delta(s, 2_000_000, timeout=60)
    wire = s.tx_bytes()[tx0:]
    assert WIRE_45 not in wire, "the held belt moved for a BLE write"
    assert not nonzero_speed_frames(wire), nonzero_speed_frames(wire)
    assert_held_and_paused(s)
    since_run = texts_since(s, idx_run)
    assert not [t for t in since_run if t.startswith("lease_acquired:")], since_run[:40]
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_quick_start_has_the_deadman_and_resume_restores_it(qemu):
    s = armed(qemu)
    idx0 = next_audit(s)
    assert quick_start(s, CONN, 30, 0, 30) == 0
    body = prog(s)
    assert body["running"] is True, body
    # Ruling R13: the BLE Quick Start program is named "Quick Start" (HTTP
    # named it "30-Min Manual"); the deadman and Resume claims are unchanged.
    assert body["program"]["name"] == "Quick Start", body
    s.wait_tx_contains(WIRE_3, timeout=60)
    hold, dt = wait_hold(s, idx0, guest_us(s))
    assert dt <= DEADMAN_BOUND_US, f"Quick Start outlived the treddy by {dt} us"
    assert_held_and_paused(s)

    # An explicit Resume re-mints the run WITH its deadman: the program's
    # lease kind survives the pause, so it stops again with no treddy.
    idx1 = next_audit(s)
    tx0 = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_RESUME) == 0
    assert not frame(s, CONN)["flags"] & FLAG_PAUSED
    s.wait_tx_contains(WIRE_3, timeout=60, offset=tx0)
    hold, dt = wait_hold(s, idx1, guest_us(s))
    assert dt <= DEADMAN_BOUND_US, f"the resumed run outlived the treddy by {dt} us"
    s.stop_pacer()


def test_a_manual_program_posted_to_start_keeps_the_deadman(qemu):
    """codex H1: a MANUAL program answers to the treddy however it is entered.
    Re-posting a manual run (a saved Quick Start, say) through
    `/api/program/start` must not turn it into one that outlives the treddy."""
    s = armed(qemu)
    idx0 = next_audit(s)
    assert stage_program(s, CONN, b"Saved Manual", [(1800, 30, 0, b"Seg 1")], manual=True) == 0
    body = prog(s)
    assert body["running"] is True and body["program"]["manual"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    hold, dt = wait_hold(s, idx0, guest_us(s))
    assert dt <= DEADMAN_BOUND_US, f"a posted manual run outlived the treddy by {dt} us"
    assert_held_and_paused(s)
    s.stop_pacer()


@pytest.mark.parametrize("how", LEAVE)
def test_a_structured_workout_also_stops_on_the_deadman_when_treddy_drops(qemu, how):
    """Owner rule: ALL workouts (structured AND manual) require a live `/ws`
    tablet connection so the user can always stop from both treadmill and tablet.
    - While `/ws` stays connected, a structured workout runs past 10 s cleanly.
    - Once `/ws` drops, the belt holds at 0 mph and the workout safety-pauses
      within `DEADMAN_BOUND_US` (<= 6 s)."""
    s = armed(qemu)
    beat(s, CONN)
    idx0 = next_audit(s)
    name, intervals = STRUCTURED
    stage_and_start_program(s, CONN, name, intervals)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60)
    hold_guest(s, CONN, 10, timeout=120)
    events = texts_since(s, idx0)
    assert not [t for t in events if t in HOLDS or "lease_expired" in t], events[:40]
    after = frame(s, CONN)
    assert after["mode"] == MODE_EMULATE and after["emu_speed_tenths"] == 30, after
    p = prog(s)
    beat(s, CONN)
    assert p["running"] is True and p["paused"] is False, p
    # The Treddy dropped: structured workout must also stop on the 4 s deadman.
    t0 = leave(s, how)
    hold, dt = wait_hold(s, idx0, t0)
    print(f"\nstructured workout, treddy dropped ({how}): {hold} {dt} us")
    assert_hold_for(how, hold)
    assert dt <= DEADMAN_BOUND_US, f"structured workout outlived the treddy by {dt} us"
    assert_held_and_paused(s)
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


# ---------------------------------------------------------------------------
# What the run record says (WP-A x WP-B, integration). The session recorder
# (WP-B) ends a session `disconnect` when the SAFETY side cut the belt and
# `user_stop` when the user did. A deadman is the app going away -- the Pi's
# own `disconnect` (its WebSocket dropped) -- whichever of the two hold texts
# (`HOLDS`) it lands as, and a Stop pressed afterwards does not make it the
# user's. A speed of 0 is a Stop (WP-A) and is the user's.
# ---------------------------------------------------------------------------


def final_run(s, timeout: float = 120.0, beating: bool = False) -> dict:
    """The run latched when its session ended (LastRunJson). A fresh boot has
    latched none (`run_seq` 0), so the first one seen is this test's."""
    deadline = time.monotonic() + timeout
    while True:
        r = read_last_run(s, CONN, next(_req) & 0xFF)
        if r["run_seq"] > 0:
            return r
        assert time.monotonic() < deadline, f"the run never finalised: {r}"
        if beating:
            beat(s, CONN)
        time.sleep(0.3)


def run_past_the_record_floor(s) -> None:
    """A manual run the treddy keeps alive until its record exists (5 s)."""
    # BLE: the record is latched when the session ends; the floor is the
    # session's own elapsed time on STATE_NOTIFY.
    start_manual_run(s, beating=True)
    heartbeat_until(s, CONN, lambda st: st["session_elapsed_s"] >= 5, timeout=120)


@pytest.mark.parametrize("how", LEAVE)
def test_a_run_the_deadman_ends_is_recorded_as_a_disconnect(qemu, how):
    s = armed(qemu)
    beat(s, CONN)
    idx0 = next_audit(s)
    run_past_the_record_floor(s)
    # The treddy is gone.
    t0 = leave(s, how)
    hold, _ = wait_hold(s, idx0, t0)
    assert_hold_for(how, hold)
    assert_held_and_paused(s)
    # The person presses Stop later; the run still ended because the treddy left.
    assert stop_op(s, CONN, OP_STOP) == 0
    rec = final_run(s)
    assert rec["end_reason"] == "disconnect", f"held by {hold}, recorded {rec}"
    s.stop_pacer()


def test_a_run_ended_by_speed_zero_is_recorded_as_a_user_stop(qemu):
    s = armed(qemu)
    beat(s, CONN)
    run_past_the_record_floor(s)
    assert set_speed(s, CONN, 0) == 0
    rec = final_run(s, beating=True)
    assert rec["end_reason"] == "user_stop", rec
    s.stop_pacer()


def test_a_deadman_after_an_executor_boundary_is_still_a_disconnect(qemu):
    """The other hold text. An executor boundary command renews the
    CONTROLLER's lease but never the app deadman, so when the treddy leaves
    shortly before a boundary the deadman runs out first and
    `control::expire_app_deadman` drops the lease through `disconnect`:
    `hold_zero:owner_disconnect`, the same text a user Stop records. The run
    still ended because the treddy went away."""
    # BLE: "leaves" is the heartbeats stopping. A link drop would end the run
    # through `treddy_link_lost`, not through the app deadman this pins.
    s = armed(qemu)
    beat(s, CONN)
    idx0 = next_audit(s)
    assert stage_program(
        s,
        CONN,
        b"Boundary Manual",
        [(10, 30, 0, b"Seg 1"), (1800, 30, 2, b"Seg 2")],  # Seg 2 at 1.0 %
        manual=True,
    ) == 0
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    # Leave 1-3 s before the 10 s boundary: inside the 4 s deadman.
    st = heartbeat_until(s, CONN, lambda st: st["total_elapsed_s"] >= 8, timeout=120)
    te = st["total_elapsed_s"]
    assert te <= 9, f"left too late to land before the boundary: {te}"
    t0 = leave(s, "beats_stop")
    hold, _ = wait_hold(s, idx0, t0)
    assert hold == "hold_zero:owner_disconnect", f"did not exercise the app-deadman path: {hold}"
    assert_held_and_paused(s)
    # GET /api/runs non-empty: the session is past the record floor.
    assert frame(s, CONN)["session_elapsed_s"] >= 5, "no run record would be created"
    assert stop_op(s, CONN, OP_STOP) == 0
    rec = final_run(s)
    assert rec["end_reason"] == "disconnect", rec
    s.stop_pacer()
