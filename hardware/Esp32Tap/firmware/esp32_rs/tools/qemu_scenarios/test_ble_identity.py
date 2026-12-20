"""The BLE surface's identity and liveness, end to end — still with no radio.

Safety-sweep root causes R3 and R6 (findings H5, M1, M4, M6). Each test here
was run against the image built BEFORE the fix and failed for the reason its
docstring names.

  * H5: a SetTargetInclination or a Start written while the CONSOLE drives the
    belt carried the device's own commanded speed, which in Proxy is zero, so
    the belt stopped under the runner. The device decodes no bus speed (R6),
    so the carried axis is unknown there and the write is refused.
  * M1: the BLE Stop's no-program fallback was a bare zero command rather than
    `control::stop_belt`. From Proxy it STARTED a relay transfer; on a manual
    run it zeroed and never released the lease.
  * M6: an FTMS Start resumed whatever non-zero speed any earlier BLE session
    had last set.
  * M4: BLE had no liveness of its own. The /ws renewal kept a BLE-commanded
    belt alive after the BLE peer left, and with no /ws an FTMS-only run was
    stopped by the 4 s deadman after every Control Point write.

`QT ble_link up <handle>` / `QT ble_link down` call the same functions as the
GAP connect/disconnect events (minus re-advertising), and `QT ble_tick` is the
BLE task's 1 Hz housekeeping tick. Nothing here proves anything about the
radio; bead precor-9_3x-l0h still owns that.
"""

# BLE-only since the Wi-Fi removal: no NIC, no HTTP, `blec.boot(qemu)` (via
# test_ble_control_point's `armed`).
#
# The app is a Treddy GATT peer on CONN; the Control Point peer is a
# different device on its own connection, FTMS, and `QT ble_link up/down`
# links that connection. `QT ble_link down` drops only linked handles, so the
# Treddy (never linked here) is not touched by it.
#
# Mapping: POST /api/speed is Treddy SetSpeed (with nothing running it starts
# the 60-Min Manual program), /api/program/start is a staged program
# committed with Start. GET /api/status is STATE_NOTIFY plus QTSTATE. The
# app's open /ws (`with wsc.WsClient(s)`) is the Treddy HEARTBEAT about once a
# guest second (`settle(beating=True)`, `wait_for(beating=True)`); a test
# whose original opens no explicit /ws ("Zwift alone, no app") sends none.
#
# Deleted with the app's /ws lease (it no longer exists without `net`):
#   * test_the_app_does_not_renew_a_ble_commanded_lease
#   * test_a_ble_drop_leaves_an_app_commanded_belt_alone
#   * test_a_ble_drop_leaves_an_app_run_it_overrode_alone

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import synth  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from blec import (  # noqa: E402
    FLAG_RELAY,
    FLAG_RUNNING,
    MODE_EMULATE,
    MODE_PROXY,
    OP_SET_TARGET_INCLINATION,
    OP_SET_TARGET_SPEED,
    OP_START_OR_RESUME,
    OP_STOP,
    OP_STOP_OR_PAUSE,
    RESULT_FAILED,
    RESULT_INVALID_PARAM,
    RESULT_SUCCESS,
    beat,
    ble_cp,
    frame,
    next_audit,
    nonzero_speed_frames,
    set_speed,
    set_user_metrics,
    stage_and_start_program,
    stop_op,
    texts_since,
    wire_wait,
)
from test_ble_control_point import (  # noqa: E402
    CONN,
    FTMS,
    KMH,
    armed,
)

WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_5 = b"[hmph:1F4]"  # 5.00 mph
CONSOLE_6MPH = synth.console_cycle_bytes(60, 0)


def guest_us(s) -> int:
    return s.state()["t_us"]


def settle(s, beating: bool = False, delta_us: int = 2_000_000, timeout: float = 60.0):
    """Let `delta_us` of GUEST time pass (the clock the controller runs on),
    heartbeating as the Treddy does when `beating` (the app is open)."""
    start = guest_us(s)
    deadline = time.monotonic() + timeout
    while guest_us(s) - start < delta_us:
        if time.monotonic() > deadline:
            raise AssertionError("guest clock did not advance")
        if beating:
            beat(s, CONN)
            time.sleep(0.3)
        else:
            time.sleep(0.1)


def wait_for(s, predicate, what: str, beating: bool = False, timeout: float = 20.0) -> dict:
    """Poll STATE_NOTIFY until `predicate(frame)`."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        if beating:
            beat(s, CONN)
        last = frame(s, CONN)
        if predicate(last):
            return last
        time.sleep(0.2)
    raise AssertionError(f"never observed {what}; last frame was {last!r}")


def held_at_zero(f: dict) -> bool:
    """Held at zero in emulate (sweep H4): K1 closed, zero commanded."""
    return f["mode"] == MODE_EMULATE and bool(f["flags"] & FLAG_RELAY) and f["emu_speed_tenths"] == 0


def assert_the_console_keeps_the_belt(s, n0: int, tx0: int):
    """Nothing of the device's reached the motor: no transfer began, the relay
    stayed on copper and the transmitter sent nothing."""
    events = texts_since(s, n0)
    began = [e for e in events if e in ("tx_enable_on", "relay_cmd_on", "wait_entry_gap")]
    assert not began, f"a transfer began under the console's belt: {events[:40]}"
    st = frame(s, CONN)
    assert st["mode"] == MODE_PROXY, st
    assert not st["flags"] & FLAG_RELAY, st
    hw = s.state()
    assert hw["mode"] == "PROXY" and hw["relay"] == 0, hw
    sent = s.tx_bytes()[tx0:]
    assert b"[hmph:" not in sent, f"the device drove the motor: {sent[:200]!r}"


def console_drives_at_6mph(s) -> tuple[int, int]:
    s.set_pacer_payload(CONSOLE_6MPH)
    n0 = next_audit(s)
    s.wait_audit("complete_console_frame", since=n0, timeout=30)
    return next_audit(s), len(s.tx_bytes())


# ---------------------------------------------------------------------------
# H5 — a single-axis write or a Start from Proxy
# ---------------------------------------------------------------------------


def test_an_incline_write_while_the_console_drives_does_not_take_the_belt(qemu):
    """Kinomap on a grade change while the user runs 6 mph from the console.

    The carried speed would be the device's commanded value, which in Proxy
    is zero: K1 would close and the motor would be told hmph:0.
    """
    s = armed(qemu)
    n0, tx0 = console_drives_at_6mph(s)

    op, result = ble_cp(s, FTMS, OP_SET_TARGET_INCLINATION, 0x32, 0x00)  # 5.0%
    assert op == OP_SET_TARGET_INCLINATION
    settle(s)
    assert_the_console_keeps_the_belt(s, n0, tx0)
    assert result == RESULT_FAILED, result
    s.stop_pacer()


def test_start_while_the_console_drives_does_not_take_the_belt(qemu):
    """A Start from Proxy, after an earlier BLE session ran 5 mph and stopped.

    Before the fix this resumed the earlier session's 5 mph (M6) through an
    emulate entry under a console-driven belt (H5).
    """
    s = armed(qemu)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[5.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    s.wait_tx_contains(WIRE_5, timeout=60)
    op, result = ble_cp(s, FTMS, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    # The Stop holds the belt at zero (sweep H4); the console press ends it.
    wait_for(s, lambda x: x["emu_speed_tenths"] == 0, "the belt held at zero")
    s.set_pacer_payload(CONSOLE_6MPH)
    wait_for(s, lambda x: x["mode"] == MODE_PROXY, "the console press ending the hold")

    n0, tx0 = console_drives_at_6mph(s)
    op, result = ble_cp(s, FTMS, OP_START_OR_RESUME)
    assert op == OP_START_OR_RESUME
    settle(s)
    assert_the_console_keeps_the_belt(s, n0, tx0)
    assert result == RESULT_FAILED, result
    s.stop_pacer()


# ---------------------------------------------------------------------------
# M6 — Start never jumps to a remembered speed
# ---------------------------------------------------------------------------


def test_start_never_jumps_to_an_earlier_ble_speed(qemu):
    """The device drives the belt at zero; a Start must not bring back 5 mph.

    Treddy 3 mph, BLE 5 mph, Treddy 0 (the device keeps the belt, at zero), then
    an FTMS Start. Before the fix the Start resumed the BLE's 5 mph.

    The 3 mph is the treddy's manual run (WP-A), so the BLE 5 mph goes through
    that program like the treddy's own change: SUCCESS, the executor keeps the
    lease. Treddy 0 is the Stop that ends the run.
    """
    s = armed(qemu)
    # BLE: "goes through that program" is the app's FTMS override (owner
    # decision #3); with it off the write is refused FAILED. Turning it on is
    # the original's precondition (Task 4 ruling).
    assert set_user_metrics(s, CONN, ftms_override_allowed=True) == 0
    beat(s, CONN)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[5.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    wire_wait(s, CONN, WIRE_5, timeout=60)
    assert "owns=1" in s.cmd_ok("QT program_owner")
    assert set_speed(s, CONN, 0) == 0
    wait_for(s, lambda x: x["emu_speed_tenths"] == 0, "the belt at zero", beating=True)

    tx0 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_START_OR_RESUME)
    assert op == OP_START_OR_RESUME
    after = frame(s, CONN)
    assert after["emu_speed_tenths"] == 0, f"a Start jumped the belt to an earlier speed: {after}"
    assert s.state()["speed"] == 0, "a Start jumped the belt to an earlier speed"
    settle(s, beating=True)
    sent = s.tx_bytes()[tx0:]
    assert WIRE_5 not in sent, "a Start resumed an earlier BLE session's 5 mph"
    s.stop_pacer()


# ---------------------------------------------------------------------------
# M1 — the BLE Stop is control::stop_belt
# ---------------------------------------------------------------------------


def test_a_stop_with_nothing_running_touches_nothing(qemu):
    """Proxy, no owner, FTMS Stop: SUCCESS and nothing else. Before the fix it
    minted a lease and began an emulate entry."""
    s = armed(qemu)
    n0, tx0 = next_audit(s), len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    settle(s)
    events = texts_since(s, n0)
    assert not [e for e in events if e.startswith("lease_acquired")], events[:40]
    assert_the_console_keeps_the_belt(s, n0, tx0)
    s.stop_pacer()


def test_a_stop_on_a_manual_run_hands_the_belt_back(qemu):
    """Treddy-started manual run with the treddy connected, then an FTMS Stop.

    Before the fix the belt was zeroed but the lease never released, and the
    treddy renewal held it in emulate forever: a program Start answered 409.
    """
    s = armed(qemu)
    beat(s, CONN)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    n0 = next_audit(s)

    op, result = ble_cp(s, FTMS, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    wait_for(
        s,
        held_at_zero,
        "the belt held at zero after a BLE stop (sweep H4)",
        beating=True,
    )
    events = texts_since(s, n0)
    assert not [e for e in events if "lease_expired" in e], (
        f"the deadman, not the Stop, handed the belt back: {events[:40]}"
    )
    # BLE: the program Start's 200 is the staged commit's ATT 0.
    stage_and_start_program(s, CONN, b"After Stop", [(600, 20, 0, b"Walk")])
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


# ---------------------------------------------------------------------------
# M4 — BLE liveness of its own
# ---------------------------------------------------------------------------


def test_an_ftms_only_run_keeps_its_belt_while_the_link_is_up(qemu):
    """Zwift alone, no treddy: writes only on change. The connected link is the
    liveness, so the belt must not be stopped 4 s after the write."""
    s = armed(qemu)
    s.cmd_ok(f"QT ble_link up {FTMS}")
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[3.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    s.wait_tx_contains(WIRE_3, timeout=60)
    n0 = next_audit(s)

    start = guest_us(s)
    while guest_us(s) - start < 8_000_000:
        s.cmd_ok("QT ble_tick")
        time.sleep(0.3)

    events = texts_since(s, n0)
    assert not [e for e in events if "lease_expired" in e], events[:40]
    st = frame(s, CONN)
    assert st["mode"] == MODE_EMULATE and st["emu_speed_tenths"] == 30, st
    hw = s.state()
    assert hw["mode"] == "EMULATING" and hw["speed"] == 30, hw
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_a_ble_drop_stops_a_ble_commanded_belt_even_with_the_treddy_open(qemu):
    """PLAN: BLE manual, BLE drop -> zero + hold. An idle tablet on the treddy must
    not keep a belt alive that a phone on Bluetooth commanded and then left."""
    s = armed(qemu)
    beat(s, CONN)
    s.cmd_ok(f"QT ble_link up {FTMS}")
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[3.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    wire_wait(s, CONN, WIRE_3, timeout=60)
    n0, line0 = next_audit(s), s.line_count()

    s.cmd_ok("QT ble_link down")
    wait_for(
        s,
        held_at_zero,
        "the belt held at zero by the BLE drop (sweep H4)",
        beating=True,
        timeout=15,
    )
    # Lesson 17: the drop itself ended it (`control::ftms_link_lost`), not a
    # deadman that ran out later.
    s.wait_log(rf"FTMS peer \(handle {FTMS}\) gone", timeout=10, since_line=line0)
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=15)
    events = texts_since(s, n0)
    assert not [e for e in events if "lease_expired" in e], (
        f"the deadman, not the drop, stopped the belt: {events[:40]}"
    )
    s.stop_pacer()


def test_a_refused_ble_write_does_not_leave_a_lease_the_treddy_keeps_alive(qemu):
    """Codex review: a BLE write mints a fresh lease, the entry is refused
    (tread not OK), and the lease stays at zero in Proxy. It was tagged with
    the PREVIOUS lease's transport (the treddy), so an open treddy renewed it
    forever and every program Start answered 409. A BLE-minted lease answers
    to BLE, and BLE does not renew a lease that is not driving the belt."""
    # BLE: the open treddy is the Treddy heartbeating throughout.
    s = armed(qemu)
    beat(s, CONN)
    s.cmd_ok(f"QT ble_link up {FTMS}")
    s.cmd_ok("QT tread 0")
    tx0 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[3.0])
    # The controller refused the entry (`Reject::Refused` -> INVALID_PARAM).
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_INVALID_PARAM), result
    n0 = next_audit(s)

    start = guest_us(s)
    while guest_us(s) - start < 8_000_000:
        s.cmd_ok("QT ble_tick")
        beat(s, CONN)
        time.sleep(0.3)
    events = texts_since(s, n0)
    assert [e for e in events if "lease_expired" in e], events[:40]
    # Lesson 15: the refused write moved nothing in its window.
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:]), nonzero_speed_frames(s.tx_bytes()[tx0:])

    s.cmd_ok("QT tread 1")
    # BLE: the program Start's 200 is the staged commit's ATT 0.
    stage_and_start_program(s, CONN, b"After Refusal", [(600, 20, 0, b"Walk")])
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    assert stop_op(s, CONN, OP_STOP) == 0
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()
