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

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from blec import (  # noqa: E402
    OP_SET_TARGET_INCLINATION,
    OP_SET_TARGET_SPEED,
    OP_START_OR_RESUME,
    OP_STOP_OR_PAUSE,
    RESULT_FAILED,
    RESULT_SUCCESS,
    ble_cp,
)
from test_ble_control_point import (  # noqa: E402
    KMH,
    armed,
    http,
    status,
    wait_for,
)

WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_5 = b"[hmph:1F4]"  # 5.00 mph
CONSOLE_6MPH = synth.console_cycle_bytes(60, 0)


def guest_us(s) -> int:
    return s.state()["t_us"]


def settle(s, ws=None, delta_us: int = 2_000_000, timeout: float = 60.0):
    """Let `delta_us` of GUEST time pass (the clock the controller runs on),
    reading /ws meanwhile so the device never sees a stalled client."""
    start = guest_us(s)
    deadline = time.monotonic() + timeout
    while guest_us(s) - start < delta_us:
        if time.monotonic() > deadline:
            raise AssertionError("guest clock did not advance")
        if ws is not None:
            ws.collect(0.3)
        else:
            time.sleep(0.1)


def wait_for_ws(s, ws, predicate, what: str, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = status(s)
        if predicate(last):
            return last
        ws.collect(0.3)
    raise AssertionError(f"never observed {what}; last status was {last!r}")


def non_frame_events(s, since: int) -> list[str]:
    return [t for _, t in s.audit_events()[since:] if t != "complete_console_frame"]


def assert_the_console_keeps_the_belt(s, n0: int, tx0: int):
    """Nothing of the device's reached the motor: no transfer began, the relay
    stayed on copper and the transmitter sent nothing."""
    events = non_frame_events(s, n0)
    began = [e for e in events if e in ("tx_enable_on", "relay_cmd_on", "wait_entry_gap")]
    assert not began, f"a transfer began under the console's belt: {events[:40]}"
    st = status(s)
    assert st["mode"] == "proxy", st
    assert st["relay"] is False, st
    sent = s.tx_bytes()[tx0:]
    assert b"[hmph:" not in sent, f"the device drove the motor: {sent[:200]!r}"


def console_drives_at_6mph(s) -> tuple[int, int]:
    s.set_pacer_payload(CONSOLE_6MPH)
    n0 = len(s.audit_events())
    s.wait_audit("complete_console_frame", since=n0, timeout=30)
    return len(s.audit_events()), len(s.tx_bytes())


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

    op, result = ble_cp(s, 1, OP_SET_TARGET_INCLINATION, 0x32, 0x00)  # 5.0%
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
    op, result = ble_cp(s, 1, OP_SET_TARGET_SPEED, *KMH[5.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    s.wait_tx_contains(WIRE_5, timeout=60)
    op, result = ble_cp(s, 1, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    # The Stop holds the belt at zero (sweep H4); the console press ends it.
    wait_for(s, lambda x: x["speed"] == 0.0, "the belt held at zero")
    s.set_pacer_payload(CONSOLE_6MPH)
    wait_for(s, lambda x: x["mode"] == "proxy", "the console press ending the hold")

    n0, tx0 = console_drives_at_6mph(s)
    op, result = ble_cp(s, 1, OP_START_OR_RESUME)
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

    HTTP 3 mph, BLE 5 mph, HTTP 0 (the device keeps the belt, at zero), then
    an FTMS Start. Before the fix the Start resumed the BLE's 5 mph.

    The 3 mph is the app's manual run (WP-A), so the BLE 5 mph goes through
    that program like the app's own change: SUCCESS, the executor keeps the
    lease. HTTP 0 is the Stop that ends the run.
    """
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200 and body["ok"] is True, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        op, result = ble_cp(s, 1, OP_SET_TARGET_SPEED, *KMH[5.0])
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
        s.wait_tx_contains(WIRE_5, timeout=60)
        assert "owns=1" in s.cmd_ok("QT program_owner")
        st, body = http(s, "POST", "/api/speed", {"value": 0.0})
        assert st == 200, body
        wait_for_ws(s, ws, lambda x: x["speed"] == 0.0, "the belt at zero")

        tx0 = len(s.tx_bytes())
        op, result = ble_cp(s, 1, OP_START_OR_RESUME)
        assert op == OP_START_OR_RESUME
        assert status(s)["speed"] == 0.0, "a Start jumped the belt to an earlier speed"
        settle(s, ws)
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
    n0, tx0 = len(s.audit_events()), len(s.tx_bytes())
    op, result = ble_cp(s, 1, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    settle(s)
    events = non_frame_events(s, n0)
    assert not [e for e in events if e.startswith("lease_acquired")], events[:40]
    assert_the_console_keeps_the_belt(s, n0, tx0)
    s.stop_pacer()


def test_a_stop_on_a_manual_run_hands_the_belt_back(qemu):
    """App-started manual run with the app connected, then an FTMS Stop.

    Before the fix the belt was zeroed but the lease never released, and the
    /ws renewal held it in emulate forever: a program Start answered 409.
    """
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200 and body["ok"] is True, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        n0 = len(s.audit_events())

        op, result = ble_cp(s, 1, OP_STOP_OR_PAUSE, 0x01)
        assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
        wait_for_ws(
            s,
            ws,
            lambda x: x["mode"] == "emulate" and x["relay"] is True and x["speed"] == 0.0,
            "the belt held at zero after a BLE stop (sweep H4)",
        )
        events = non_frame_events(s, n0)
        assert not [e for e in events if "lease_expired" in e], (
            f"the deadman, not the Stop, handed the belt back: {events[:40]}"
        )
        program = {
            "name": "After Stop",
            "intervals": [{"name": "Walk", "duration": 600, "speed": 2.0, "incline": 0}],
        }
        st, body = http(s, "POST", "/api/program/start", program)
        assert st == 200, (st, body)
    s.stop_pacer()


# ---------------------------------------------------------------------------
# M4 — BLE liveness of its own
# ---------------------------------------------------------------------------


def test_an_ftms_only_run_keeps_its_belt_while_the_link_is_up(qemu):
    """Zwift alone, no app: writes only on change. The connected link is the
    liveness, so the belt must not be stopped 4 s after the write."""
    s = armed(qemu)
    s.cmd_ok("QT ble_link up 1")
    op, result = ble_cp(s, 1, OP_SET_TARGET_SPEED, *KMH[3.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    s.wait_tx_contains(WIRE_3, timeout=60)
    n0 = len(s.audit_events())

    start = guest_us(s)
    while guest_us(s) - start < 8_000_000:
        s.cmd_ok("QT ble_tick")
        time.sleep(0.3)

    events = non_frame_events(s, n0)
    assert not [e for e in events if "lease_expired" in e], events[:40]
    st = status(s)
    assert st["mode"] == "emulate" and st["speed"] == 3.0, st
    s.stop_pacer()


def test_a_ble_drop_stops_a_ble_commanded_belt_even_with_the_app_open(qemu):
    """PLAN: BLE manual, BLE drop -> zero + hold. An idle tablet on /ws must
    not keep a belt alive that a phone on Bluetooth commanded and then left."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        s.cmd_ok("QT ble_link up 1")
        op, result = ble_cp(s, 1, OP_SET_TARGET_SPEED, *KMH[3.0])
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
        s.wait_tx_contains(WIRE_3, timeout=60)
        n0 = len(s.audit_events())

        s.cmd_ok("QT ble_link down")
        wait_for_ws(
            s,
            ws,
            lambda x: x["mode"] == "emulate" and x["relay"] is True and x["speed"] == 0.0,
            "the belt held at zero by the BLE drop (sweep H4)",
            timeout=15,
        )
        events = non_frame_events(s, n0)
        assert not [e for e in events if "lease_expired" in e], (
            f"the deadman, not the drop, stopped the belt: {events[:40]}"
        )
    s.stop_pacer()


def test_the_app_does_not_renew_a_ble_commanded_lease(qemu):
    """The link is up but the BLE task has stopped ticking (stalled). The /ws
    renewal belongs to the app's commands only, so the deadman still fires."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        s.cmd_ok("QT ble_link up 1")
        op, result = ble_cp(s, 1, OP_SET_TARGET_SPEED, *KMH[3.0])
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
        s.wait_tx_contains(WIRE_3, timeout=60)
        n0 = len(s.audit_events())

        settle(s, ws, delta_us=8_000_000, timeout=90)
        events = non_frame_events(s, n0)
        assert "hold_zero:lease_expired" in events, events[:40]
        st = status(s)
        assert st["mode"] == "emulate" and st["speed"] == 0.0, st
    s.stop_pacer()


def test_a_ble_drop_leaves_an_app_commanded_belt_alone(qemu):
    """The other half: the app commanded last, so a phone leaving Bluetooth
    range is not this belt's business."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        s.cmd_ok("QT ble_link up 1")
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200 and body["ok"] is True, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        n0 = len(s.audit_events())

        s.cmd_ok("QT ble_link down")
        settle(s, ws, delta_us=6_000_000, timeout=90)
        events = non_frame_events(s, n0)
        assert not [e for e in events if e.startswith("emergency:")], events[:40]
        st = status(s)
        assert st["mode"] == "emulate" and st["speed"] == 3.0, st
    s.stop_pacer()


def test_a_ble_drop_leaves_an_app_run_it_overrode_alone(qemu):
    """An FTMS write on the app's manual run goes through the program, so the
    belt is still the APP's: the write does not hand it to BLE, and the phone
    leaving Bluetooth range afterwards neither stops it nor pauses the run."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        s.cmd_ok("QT ble_link up 1")
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200 and body["ok"] is True, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        op, result = ble_cp(s, 1, OP_SET_TARGET_SPEED, *KMH[5.0])
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
        s.wait_tx_contains(WIRE_5, timeout=60)
        n0 = len(s.audit_events())

        s.cmd_ok("QT ble_link down")
        settle(s, ws, delta_us=6_000_000, timeout=90)
        events = non_frame_events(s, n0)
        assert not [e for e in events if e.startswith("emergency:") or e.startswith("hold_zero:")], events[:40]
        st = status(s)
        assert st["mode"] == "emulate" and st["speed"] == 5.0, st
        _, prog = http(s, "GET", "/api/program")
        assert prog["running"] is True and prog["paused"] is False, prog
        assert "owns=1" in s.cmd_ok("QT program_owner")
        http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_a_refused_ble_write_does_not_leave_a_lease_the_app_keeps_alive(qemu):
    """Codex review: a BLE write mints a fresh lease, the entry is refused
    (tread not OK), and the lease stays at zero in Proxy. It was tagged with
    the PREVIOUS lease's transport (the app), so an open /ws renewed it
    forever and every program Start answered 409. A BLE-minted lease answers
    to BLE, and BLE does not renew a lease that is not driving the belt."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        s.cmd_ok("QT ble_link up 1")
        s.cmd_ok("QT tread 0")
        op, result = ble_cp(s, 1, OP_SET_TARGET_SPEED, *KMH[3.0])
        assert op == OP_SET_TARGET_SPEED and result != RESULT_SUCCESS, result
        n0 = len(s.audit_events())

        start = guest_us(s)
        while guest_us(s) - start < 8_000_000:
            s.cmd_ok("QT ble_tick")
            ws.collect(0.3)
        events = non_frame_events(s, n0)
        assert [e for e in events if "lease_expired" in e], events[:40]

        s.cmd_ok("QT tread 1")
        program = {
            "name": "After Refusal",
            "intervals": [{"name": "Walk", "duration": 600, "speed": 2.0, "incline": 0}],
        }
        st, body = http(s, "POST", "/api/program/start", program)
        assert st == 200, (st, body)
    s.stop_pacer()
