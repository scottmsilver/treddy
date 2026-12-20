"""The BLE tier's BELT EDGE, driven end to end — with no radio anywhere.

WHAT THIS FILE IS, AND WHAT IT IS NOT
=====================================

It is NOT proof that Bluetooth works. QEMU has no BLE radio and no board
exists. Nothing here advertises, connects, pairs, notifies or indicates, and
nothing here touches an mbuf. Bead `precor-9_3x-l0h` still owns all of that.

It IS proof of everything BELOW the radio. A Control Point write's journey is:

    ATT PDU -> access_cb (mbuf copy) -> plan -> effect_of -> apply
            -> control::command -> lease -> clamps -> auto-emulate -> BELT

Only the first two steps involve FFI or a radio. From `plan` down it is
ordinary Rust operating on the real safety controller and the real relay, so
the QEMU-test-only verb `QT ble_cp <hex>` can drive the whole of it on a
machine with no Bluetooth adapter at all. That verb is the same two calls
`on_control_point` makes, in the same order (see `qemu_test/shim_task.rs`).

WHY IT EXISTS
=============

Two REAL defects in this tier were, until this file, establishable only by
READING the source — which is the weakest form of knowing anything:

  1. FTMS Stop was DENIED by the lease exactly when it mattered most. Every
     effect, Stop included, went to `control::command(Surface::Http, ..)`.
     While the interval executor owned the belt that returns
     `Reject::NotOwner`, so a user running a 30-minute program at 6 mph who
     pressed stop in Zwift was answered `80 08 04` (FAILED) and the belt kept
     running. On the Pi, `treadmill::send_stop` wrote straight to
     `treadmill_io` and the zero always landed.

  2. A SetTargetSpeed carried a STALE incline. The surface read the belt under
     one lock hold and commanded under a second, and `motion_for` carries the
     other axis through unchanged — so an incline committed by the httpd task
     in between was silently reverted.

HOW MUCH OF THAT THIS FILE ACTUALLY PROVES, stated precisely because the whole
point of the file is to stop taking claims on trust:

  * (1) IS PROVEN. `test_stop_zeroes_the_belt_while_a_program_owns_the_lease`
    and `test_stop_hands_the_belt_back_so_a_manual_command_works_again` were
    both RUN AGAINST THE PRE-FIX IMAGE and both FAILED with `RESULT_FAILED`
    and a belt still running; they pass on the fix.
  * (2) IS NOT REPRODUCED HERE, and the test that covers its ground says so in
    its own docstring. The defect was a window between two lock acquisitions;
    closing it removed the window rather than making a race come out the other
    way, and a harness test for a window that narrow would be an intermittent.
    What is asserted is the carry-through invariant itself.

Everything else below (the negative-inclination clamp, the km/h conversion, the
zero-length write, the malformed-write bounds, the relay not cycling) is
asserted against the real safety controller and the real relay.
"""


# BLE-only since the Wi-Fi removal: no NIC, no HTTP, `blec.boot(qemu)`.
#
# The app is a Treddy GATT peer on CONN; the Control Point peer (Zwift, a
# watch) is a different device on its own connection, FTMS.
#
# Mapping: POST /api/speed and /api/incline are Treddy SetSpeed / SetIncline,
# /api/program/start is a staged program committed with Start,
# /api/program/stop is the Treddy Stop op. GET /api/status is STATE_NOTIFY
# (the commanded `emu_*`, the mode, FLAG_RELAY) plus QTSTATE (the
# controller's own mode, speed, incline, relay); GET /api/program is the
# ProgJson bulk read. The original's `armed` kept the app's /ws open for the
# whole test (`app_present` too): here that is the Treddy HEARTBEAT, about
# once a guest second, in every wait (`wire_wait`, `heartbeat_until`).
#
# FTMS override (owner decision #3): an FTMS motion write during a
# Treddy-owned run is refused RESULT_FAILED unless the app turned its FTMS
# override on (OP_SET_USER_METRICS). Where the original's FTMS write goes
# THROUGH the app's run, the port turns the override on first: that is the
# original's precondition (Task 4 ruling), not a corrective step.
# test_an_ftms_speed_write_during_a_treddy_program_is_routed_into_it pins
# both settings.

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import synth  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from blec import (  # noqa: E402,F401
    FLAG_FAULT,
    FLAG_FTMS_OVERRIDE,
    FLAG_PAUSED,
    FLAG_RELAY,
    FLAG_RUNNING,
    MODE_EMULATE,
    MODE_FAULT,
    MODE_PROXY,
    OP_REQUEST_CONTROL,
    OP_SET_TARGET_INCLINATION,
    OP_SET_TARGET_SPEED,
    OP_STOP,
    OP_STOP_OR_PAUSE,
    RESULT_FAILED,
    RESULT_INVALID_PARAM,
    RESULT_NOT_SUPPORTED,
    RESULT_SUCCESS,
    assert_driving_now,
    assert_wire_zeroed_since,
    assert_emulate_entry_completed,
    beat,
    ble_cp,
    boot,
    frame,
    heartbeat_until,
    hold_guest,
    next_audit,
    nonzero_speed_frames,
    read_prog,
    set_incline,
    set_speed,
    set_user_metrics,
    stage_and_start_program,
    stop_op,
    texts_since,
    wait_driving,
    wire_wait,
)

PACER_INTERVAL = 0.10

#: The Treddy tablet (the app).
CONN = 1
#: An FTMS Control Point peer: a different device, on its own connection.
FTMS = 2

# Set-Target-Speed parameters (km/h x 100, LE) that decode to an exact mph.
#
# THE ROUND TRIP IS LOSSY AND THE LOSS IS THE DAEMON'S, pinned deliberately in
# `ble_core` so a phone paired with the Pi sees the same numbers. Encoding is
# `mph_tenths * 1609 / 100` and decoding is `kmh_hundredths * 100 / 1609`, BOTH
# truncating, so encoding 4.0 mph gives 643 and decoding 643 gives 3.9 — a
# round trip loses a tenth. These are the SMALLEST parameters that decode to
# each target, which is what a real client sending "4.0 mph" as its own rounded
# km/h would land on.
KMH = {
    2.0: (0x42, 0x01),  # 322
    3.0: (0xE3, 0x01),  # 483
    4.0: (0x84, 0x02),  # 644
    5.0: (0x25, 0x03),  # 805
    6.0: (0xC6, 0x03),  # 966
}


def armed(qemu):
    """A booted guest with the HARDWARE preconditions for emulate entry met."""
    return boot(qemu)


_req = [0]


def prog(s) -> dict:
    """GET /api/program: the ProgJson bulk read."""
    _req[0] = (_req[0] % 250) + 1
    return read_prog(s, CONN, _req[0])


def wait_frame(s, predicate, what: str, timeout: float = 60.0) -> dict:
    """Poll STATE_NOTIFY until `predicate(frame)`, heartbeating as the app
    does. Bounded by the guest's own reported state, never by a bare sleep."""
    try:
        return heartbeat_until(s, CONN, predicate, timeout=timeout)
    except AssertionError as e:
        raise AssertionError(f"never observed {what}: {e}") from None


def driving(s, speed_tenths: int, what: str, incline_half: int | None = None, timeout: float = 60.0):
    """The BLE twin of waiting on HTTP status `speed` (and `incline`): the
    device is DRIVING the belt at that value, on STATE_NOTIFY and QTSTATE
    EMULATING alike. Heartbeats as the app does."""
    return wait_driving(s, CONN, speed_tenths, what, incline_half=incline_half, timeout=timeout)


def override_on(s) -> None:
    """The app turns its FTMS override on (owner decision #3)."""
    assert set_user_metrics(s, CONN, ftms_override_allowed=True) == 0
    assert frame(s, CONN)["flags"] & FLAG_FTMS_OVERRIDE


def override_off(s) -> None:
    assert set_user_metrics(s, CONN, ftms_override_allowed=False) == 0
    assert not frame(s, CONN)["flags"] & FLAG_FTMS_OVERRIDE


def start_program(s, name: bytes, intervals) -> None:
    """POST /api/program/start: a staged program committed with Start."""
    stage_and_start_program(s, CONN, name, intervals)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING


def assert_driving(s, speed_tenths: int, incline_half: int | None = None) -> None:
    """The device drives the belt at `speed_tenths`: STATE_NOTIFY and QTSTATE."""
    st = frame(s, CONN)
    hw = s.state()
    assert st["mode"] == MODE_EMULATE and st["emu_speed_tenths"] == speed_tenths, st
    assert hw["mode"] == "EMULATING" and hw["speed"] == speed_tenths, hw
    if incline_half is not None:
        assert st["emu_incline_half"] == incline_half, st
        assert hw["incline"] == incline_half, hw


# ---------------------------------------------------------------------------
# THE DEFECT THIS FILE WAS WRITTEN FOR
# ---------------------------------------------------------------------------


def test_stop_zeroes_the_belt_while_a_program_owns_the_lease(qemu):
    """A BLE Stop must land even when the interval executor holds the belt.

    This is the one Control Point opcode whose failure mode is safety-shaped
    and the only stop control a BLE-only peer has. `POST /api/program/stop` is
    not something a phone on Bluetooth can call.
    """
    s = armed(qemu)
    override_on(s)

    start_program(s, b"QEMU Long Run", [(1800, 60, 0, b"Steady")])

    # The belt is genuinely moving under the EXECUTOR's lease before the stop.
    wire_wait(s, CONN, b"[hmph:258]", timeout=60)  # 6.00 mph = 600 = 0x258
    driving(s, 60, "the program's belt speed")
    assert_driving(s, 60)

    # An FTMS speed while the program runs is an OVERRIDE through the program
    # (WP-A follow-up, Pi parity: the daemon's write holds until the next
    # interval), answered SUCCESS, and the EXECUTOR still owns the belt. That
    # ownership is exactly what used to swallow the BLE stop.
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[5.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS), result
    wire_wait(s, CONN, b"[hmph:1F4]", timeout=60)  # 5.00 mph
    assert "owns=1" in s.cmd_ok("QT program_owner")

    # THE ASSERTION. `08 01` = StopOrPause(stop).
    tx_stop = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_STOP_OR_PAUSE, 0x01)
    assert op == OP_STOP_OR_PAUSE
    assert result == RESULT_SUCCESS, (
        f"FTMS Stop answered {result} (RESULT_FAILED=4 means the lease denied it). "
        "The belt is still running at the program's speed and a BLE-only peer "
        "has no other way to stop it."
    )
    tx_answered = len(s.tx_bytes())  # only zeros from here on count as fresh

    # The belt is ACTUALLY stopped, not merely answered SUCCESS: the device
    # reports zero, and the MOTOR WIRE carries fresh zero frames with nothing
    # moving after them (the deleted HTTP twin read the wire too)...
    driving(s, 0, "the belt at zero after a BLE stop")
    assert s.state()["speed"] == 0
    assert_wire_zeroed_since(s, tx_stop, "an FTMS Stop of a Treddy program", fresh_from=tx_answered)
    # ...and the program is over, the way the Treddy Stop leaves it.
    p = prog(s)
    assert p["running"] is False, p
    assert not frame(s, CONN)["flags"] & FLAG_RUNNING
    s.stop_pacer()


def test_stop_hands_the_belt_back_so_a_manual_command_works_again(qemu):
    """The stop RELEASES, so the surface a user reaches for next is not stuck.

    The lease is released and the belt is HELD at zero in emulate (safety
    sweep H4): the bridge is NOT returned to copper, because the console is
    still sending its own last setpoint and would restart the belt. A console
    button press hands it back. What is observable here is that the belt can
    be commanded again afterwards, without a relay transfer.
    """
    s = armed(qemu)
    start_program(s, b"QEMU Long Run", [(1800, 40, 0, b"Steady")])
    wire_wait(s, CONN, b"[hmph:190]", timeout=60)  # 4.00 mph
    driving(s, 40, "the program's belt speed")
    idx0 = next_audit(s)

    op, result = ble_cp(s, FTMS, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    driving(s, 0, "the belt at zero")

    # The release HOLDS: K1 stays closed and the wire carries zero.
    held, hw = driving(s, 0, "the belt held at zero in emulate")
    assert held["mode"] == MODE_EMULATE and held["flags"] & FLAG_RELAY, held
    assert hw["relay"] == 1, hw
    s.wait_audit("hold_zero:owner_disconnect", since=idx0, timeout=30)

    # The lease came back: a treddy speed starts a manual run on the held belt.
    idx1 = next_audit(s)
    assert set_speed(s, CONN, 20) == 0
    driving(s, 20, "the manual speed after a BLE stop")
    wire_wait(s, CONN, b"[hmph:C8]", timeout=60)  # 2.00 mph
    assert_driving(s, 20)
    assert "relay_cmd_on" not in texts_since(s, idx1), "the held belt was re-entered through a relay transfer"
    s.stop_pacer()


def test_each_axis_survives_a_write_to_the_other(qemu):
    """`motion_for` carries the OTHER axis through unchanged, so a speed write
    must preserve the incline and vice versa.

    WHAT THIS PROVES AND WHAT IT DOES NOT. It proves the CARRY-THROUGH is
    correctly wired end to end — that a `SetTargetSpeed` reaching the belt does
    not zero or stale the incline, which is the "silent cross-talk" `ble_core`'s
    own doc on `motion_for` says a host test is for, here asserted against the
    real controller with the two surfaces genuinely alternating.

    It does NOT reproduce the interleaving RACE that motivated the fix. That
    defect was a window between two lock acquisitions: the surface read the
    belt under one hold and commanded under a second, and the httpd task shares
    `Surface::Http` by design, so only the mutex serialised them. Hitting a
    window that narrow from the harness would need a test that is
    timing-dependent by construction, and a test that only sometimes catches a
    bug is worse than one that never does — it costs an investigation every
    time it fires. The window was closed the way `net::api`'s motion handler
    already had it closed, by building `BeltNow` inside the same `lock()` hold
    that commands: there is no window left to race. Verified by reading
    `ble::ftms::apply` against `net::api`'s handler, and stated here rather
    than implied by a green test that would pass either way.
    """
    # BLE: the two alternating surfaces are the Treddy (CONN) and the FTMS
    # Control Point (FTMS). Both reach `ble::ftms::apply_for` /
    # `treddy::handle_set_motion` under one program -> guarded hold.
    s = armed(qemu)
    override_on(s)

    # Bring the belt up from the treddy so both axes are non-zero. That is the
    # treddy's manual run ("60-Min Manual", WP-A), and a BLE write on it goes
    # through the program like the treddy's own (it splits the run) rather than
    # being refused, so no lease refusal can mask the bug.
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)
    driving(s, 30, "the manual belt speed")
    assert set_incline(s, CONN, 4) == 0  # 2.0 %
    driving(s, 30, "the manual incline", incline_half=4)
    n0 = next_audit(s)

    for _ in range(6):
        # The treddy raises the incline...
        assert set_incline(s, CONN, 16) == 0  # 8.0 %
        # ...and a BLE speed write must NOT drag it back down. See KMH above
        # for why 4.0 mph is written as 644 and not 643.
        op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[4.0])
        assert op == OP_SET_TARGET_SPEED
        assert result == RESULT_SUCCESS, result
        st = frame(s, CONN)
        hw = s.state()
        assert hw["mode"] == "EMULATING", hw
        assert st["emu_incline_half"] == 16 and hw["incline"] == 16, (
            f"a BLE SetTargetSpeed reverted the incline to {st['emu_incline_half']} half-pct "
            f"(controller {hw['incline']}) — it carried an incline read under a DIFFERENT "
            "lock hold than the one that commanded it"
        )

        # And the mirror image: a BLE incline write must not drop the speed
        # the treddy just set.
        assert set_speed(s, CONN, 50) == 0
        op, result = ble_cp(s, FTMS, OP_SET_TARGET_INCLINATION, 0x1E, 0x00)  # 30 = 3.0%
        assert (op, result) == (OP_SET_TARGET_INCLINATION, RESULT_SUCCESS)
        st = frame(s, CONN)
        hw = s.state()
        assert hw["mode"] == "EMULATING", hw
        assert st["emu_speed_tenths"] == 50 and hw["speed"] == 50, (
            f"a BLE SetTargetInclination reverted the speed to {st['emu_speed_tenths']} tenths "
            f"(controller {hw['speed']})"
        )
    # Every write went through the treddy's run: it is still running, the
    # executor still owns the belt, and the BLE/treddy slot never took it.
    p = prog(s)
    assert p["running"] is True and p["program"]["manual"] is True, p
    assert "owns=1" in s.cmd_ok("QT program_owner")
    # Lesson 4: ANY `lease_acquired:` after the run's own entry is a lease the
    # writes took (the manual slot's, or a re-minted executor's).
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:") or t.startswith("emergency:"),
        since=n0,
        label="BLE writes on the treddy's manual run",
    )
    s.stop_pacer()


# ---------------------------------------------------------------------------
# A BLE write while a program runs goes THROUGH the program (WP-A follow-up)
# ---------------------------------------------------------------------------


def test_an_ftms_speed_overrides_a_structured_interval_until_its_boundary(qemu):
    """Pi parity: `rust/ftms` writes the speed straight to `treadmill_io`, and
    the program's next interval replaces it. Here the write is routed through
    `program::route_motion` like an app override: SUCCESS, the belt takes it,
    the plan is unchanged, the EXECUTOR keeps the lease (no lease is taken,
    no relay cycles), and the next boundary ends it."""
    s = armed(qemu)
    override_on(s)
    start_program(s, b"FTMS Override", [(15, 30, 0, b"A"), (600, 20, 0, b"B")])
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)  # 3.00 mph
    n0 = next_audit(s)

    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[5.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS), result
    wire_wait(s, CONN, b"[hmph:1F4]", timeout=60)  # 5.00 mph
    p = prog(s)
    assert p["running"] is True and p["current_interval"] == 0, p
    assert p["program"]["intervals"][0]["speed"] == 3.0, f"an override rewrote the plan: {p}"
    assert "owns=1" in s.cmd_ok("QT program_owner")
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:") or t.startswith("emergency:") or t.startswith("relay_cmd"),
        since=n0,
        label="an FTMS override of a running program",
    )

    # The boundary ends it: B's own speed, not the override.
    wait_frame(s, lambda f: f["cur_iv"] == 1, "interval B", timeout=90)
    tx0 = len(s.tx_bytes())
    wire_wait(s, CONN, b"[hmph:C8]", timeout=60, offset=tx0)  # 2.00 mph
    driving(s, 20, "interval B's own speed")
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


def test_an_ftms_write_during_a_console_takeover_hold_is_refused(qemu):
    """A console press paused the program: the human on the treadmill has the
    belt. A BLE write must not take it back (no lease, no transfer, nothing on
    the wire); only an explicit Resume restarts the program."""
    s = armed(qemu)
    # BLE: with the override off a Treddy-owned run refuses FTMS writes
    # anyway (owner decision #3). On, so the console's hold is the only
    # reason left to refuse them.
    override_on(s)
    start_program(s, b"FTMS Takeover", [(600, 30, 0, b"Run")])
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)
    n0 = next_audit(s)
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))  # the human presses 2.0
    s.wait_audit("emergency:console_takeover", since=n0, timeout=30)
    wait_frame(s, lambda f: f["flags"] & FLAG_PAUSED, "the takeover pausing the program", timeout=30)

    n1, tx0 = next_audit(s), len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[4.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED), result
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_INCLINATION, 0x32, 0x00)  # 5.0 %
    assert (op, result) == (OP_SET_TARGET_INCLINATION, RESULT_FAILED), result
    # A ZERO target is a write too (codex): it must not end the held program,
    # or the next positive write would take the belt on BLE's own lease
    # without any Resume. The Stop opcode is the undeniable stop, not this.
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, 0x00, 0x00)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED), result
    held = prog(s)
    assert held["running"] is True and held["paused"] is True, f"a zero write ended the held run: {held}"
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[4.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED), result
    audit_from = next_audit(s)
    s.wait_audit("complete_console_frame", since=audit_from, timeout=15)
    s.wait_audit("complete_console_frame", since=next_audit(s), timeout=15)
    after = frame(s, CONN)
    assert after["mode"] == MODE_PROXY and not after["flags"] & FLAG_RELAY, after
    hw = s.state()
    assert hw["mode"] == "PROXY" and hw["relay"] == 0, hw
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:") or t in ("relay_cmd_on", "tx_enable_on", "wait_entry_gap"),
        since=n1,
        label="a BLE write during a console takeover hold",
    )
    assert b"[hmph:" not in s.tx_bytes()[tx0:], "the device drove the motor"
    p = prog(s)
    assert p["running"] is True and p["paused"] is True, p
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


def test_the_advertised_minimum_speed_is_accepted_during_a_program(qemu):
    """Speed Range advertises 0.80 km/h, which decodes (truncating, as the
    daemon does) to 0.4 mph, below the 0.5 mph a program interval holds. It
    is accepted with no program running, so during one it must not become
    INVALID_PARAM (codex): it runs at the program's minimum, 0.5 mph."""
    s = armed(qemu)
    override_on(s)
    start_program(s, b"FTMS Minimum", [(600, 30, 0, b"Run")])
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, 0x50, 0x00)  # 80 = 0.80 km/h
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS), result
    wire_wait(s, CONN, b"[hmph:32]", timeout=60)  # 0.50 mph
    driving(s, 5, "the program's minimum speed")
    assert_driving(s, 5)
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


# ---------------------------------------------------------------------------
# THE OVERRIDE TOGGLE (owner decision #3; Task 5 review focus 1)
# ---------------------------------------------------------------------------


def test_an_ftms_speed_write_during_a_treddy_program_is_routed_into_it(qemu):
    """A Treddy program owns the belt. With the app's FTMS override on, an
    FTMS SetTargetSpeed is routed INTO the program (SUCCESS, the belt takes
    it, the program keeps running and keeps the lease); with it off the same
    write is refused FAILED and changes nothing. The toggle is the app's own
    op, OP_SET_USER_METRICS (`session_runtime::set_ftms_override_allowed`)."""
    # Until Task 7 this image still has `net`, so the write takes the
    # `cfg(feature = "net")` branch of `ble/ftms.rs` (`program_motion` ->
    # `net::program::route_motion_in`); after Task 7 it takes the shipping
    # `program_motion_ble_only`. Both check the same toggle and route the same
    # way, and everything below is observed at the belt, not in either branch.
    s = armed(qemu)
    start_program(s, b"FTMS Routing", [(1800, 30, 0, b"Steady")])
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)  # 3.00 mph
    assert "owns=1" in s.cmd_ok("QT program_owner")
    n0 = next_audit(s)

    # OFF (set explicitly through the app's op, not left to the boot default):
    # refused FAILED, and the program's 3.0 mph stays on the belt.
    override_off(s)
    tx0 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[4.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED), result
    hold_guest(s, CONN, 2)
    st = frame(s, CONN)
    assert st["flags"] & FLAG_RUNNING and not st["flags"] & FLAG_PAUSED, st
    assert st["emu_speed_tenths"] == 30, f"a refused FTMS write moved the belt: {st}"
    assert s.state()["speed"] == 30
    moving = set(nonzero_speed_frames(s.tx_bytes()[tx0:]))
    assert moving <= {b"12C"}, f"a refused FTMS write reached the motor: {moving}"

    # ON: the same write goes into the program and the belt takes it, under
    # the program's own lease.
    override_on(s)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[4.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS), result
    st = frame(s, CONN)
    assert st["flags"] & FLAG_RUNNING and not st["flags"] & FLAG_PAUSED, st
    assert st["emu_speed_tenths"] == 40, st
    wire_wait(s, CONN, b"[hmph:190]", timeout=60)  # 4.00 mph
    p = prog(s)
    assert p["running"] is True and p["current_interval"] == 0, p
    assert p["program"]["intervals"][0]["speed"] == 3.0, f"an override rewrote the plan: {p}"
    assert "owns=1" in s.cmd_ok("QT program_owner")

    # The override is the PROGRAM's target, not only a command to the belt:
    # an incline-only write carries the speed from the program's current
    # motion (`motion_of_current`), so it keeps 4.0 mph only if the speed
    # write updated the program (`set_override`), not just the controller.
    tx_inc = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_INCLINATION, 0x14, 0x00)  # 2.0 %
    assert (op, result) == (OP_SET_TARGET_INCLINATION, RESULT_SUCCESS), result
    st, hw = assert_driving_now(s, CONN, 40, "4.0 mph kept across an incline-only write", incline_half=4)
    assert st["flags"] & FLAG_RUNNING and not st["flags"] & FLAG_PAUSED, st
    wire_wait(s, CONN, b"[inc:4]", timeout=60, offset=tx_inc)
    hold_guest(s, CONN, 2)
    assert_driving_now(s, CONN, 40, "4.0 mph two guest seconds after the incline write", incline_half=4)
    moving = set(nonzero_speed_frames(s.tx_bytes()[tx_inc:]))
    assert moving <= {b"190"}, f"the incline write dropped the override's speed: {moving}"

    # OFF again: the toggle is live, not only the boot default. The next
    # write is refused and the override's 4.0 mph stays.
    override_off(s)
    tx1 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[5.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED), result
    hold_guest(s, CONN, 2)
    st = frame(s, CONN)
    assert st["flags"] & FLAG_RUNNING and st["emu_speed_tenths"] == 40, st
    assert s.state()["speed"] == 40
    moving = set(nonzero_speed_frames(s.tx_bytes()[tx1:]))
    assert moving <= {b"190"}, f"a refused FTMS write reached the motor: {moving}"

    # No write took a lease or cycled the relay: the program kept the belt.
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:") or t.startswith("emergency:") or t.startswith("relay_cmd"),
        since=n0,
        label="FTMS writes into a Treddy program",
    )
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


# ---------------------------------------------------------------------------
# Conversion and clamping, at the belt rather than in a host test
# ---------------------------------------------------------------------------


def test_a_descent_flattens_the_belt_instead_of_being_refused(qemu):
    """A route-simulating app on a downhill must not leave the belt uphill.

    `03 9C FF` is SetTargetInclination(-10.0%). The daemon clamped it to 0.0%
    and answered SUCCESS; this device used to pass the negative through to the
    controller, which refuses `incline < 0`, so the belt STAYED on the previous
    uphill grade for the whole descent while the app collected error
    indications.
    """
    s = armed(qemu)
    override_on(s)

    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)
    driving(s, 30, "the belt running")
    assert set_incline(s, CONN, 16) == 0  # 8.0 %
    driving(s, 30, "the uphill grade", incline_half=16)

    op, result = ble_cp(s, FTMS, OP_SET_TARGET_INCLINATION, 0x9C, 0xFF)  # -100 tenths
    assert op == OP_SET_TARGET_INCLINATION
    assert result == RESULT_SUCCESS, f"a descent was answered {result}; the belt is stuck on the last hill"
    driving(s, 30, "the belt flattened for the descent", incline_half=0)
    assert s.state()["incline"] == 0
    # The speed is untouched — this was an inclination write.
    assert_driving(s, 30, 0)
    # Recorded in the treddy's manual run, which still owns the belt.
    p = prog(s)
    assert p["running"] is True, p
    assert p["program"]["intervals"][-1]["incline"] == 0.0, p
    assert "owns=1" in s.cmd_ok("QT program_owner")
    s.stop_pacer()


def test_incline_above_the_range_clamps_to_15_and_answers_success(qemu):
    """The Pi's behaviour, by owner decision: 40.0% is clamped to 15.0% and the
    write is answered SUCCESS (Zwift/Kinomap grades above 15% are ordinary
    terrain). The clamp is in the controller command path, not `ble_core`.
    Since WP-A the app speed below is a 60-Min Manual PROGRAM, so the write
    goes through the program's override path, and it must clamp there too."""
    s = armed(qemu)
    override_on(s)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)
    driving(s, 30, "the belt running")

    op, result = ble_cp(s, FTMS, OP_SET_TARGET_INCLINATION, 0x90, 0x01)  # 400 tenths
    assert op == OP_SET_TARGET_INCLINATION
    assert result == RESULT_SUCCESS, result
    driving(s, 30, "the incline clamped to 15%", incline_half=30)
    assert_driving(s, 30, 30)  # an incline write must not touch the speed
    s.stop_pacer()


def test_speed_above_the_range_is_still_refused(qemu):
    """Only INCLINE clamps. A 40 mph write is refused and the belt stays put."""
    s = armed(qemu)
    tx0 = len(s.tx_bytes())
    # 64.37 km/h = 40 mph
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, 0x25, 0x19)
    assert op == OP_SET_TARGET_SPEED
    assert result == RESULT_INVALID_PARAM, result
    assert frame(s, CONN)["emu_speed_tenths"] == 0
    assert s.state()["speed"] == 0
    # Lesson 15: nothing reached the motor in the refused window.
    s.wait_audit("complete_console_frame", since=next_audit(s), timeout=15)
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:]), nonzero_speed_frames(s.tx_bytes()[tx0:])
    s.stop_pacer()


def ble_data(s) -> tuple[int, int]:
    """(speed km/h x 100, incline tenths) of the Treadmill Data a peer gets."""
    line = s.cmd_ok("QT ble_data")
    f = dict(tok.split("=", 1) for tok in line.split() if "=" in tok)
    return int(f["speed"]), int(f["incline"])


def test_treadmill_data_follows_the_commanded_belt_while_emulating(qemu):
    """#17. While the device drives, Treadmill Data is what it commanded. (The
    Proxy half -- the motor's own decoded speed -- needs `bus::observed()`,
    which is WP-C's; with nothing observed it reports the idle 0.50 km/h.)"""
    s = armed(qemu)
    speed, incline = ble_data(s)
    assert (speed, incline) == (50, 0), "idle in Proxy: the 0.50 km/h alive floor"
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)
    driving(s, 30, "the belt running")
    assert set_incline(s, CONN, 10) == 0  # 5.0 %
    driving(s, 30, "the incline", incline_half=10)
    speed, incline = ble_data(s)
    assert speed == 482, speed  # 30 tenths mph -> 482 km/h x100 (the daemon's truncation)
    assert incline == 50, incline
    s.stop_pacer()


def test_kmh_to_mph_conversion_happens_at_the_edge(qemu):
    """FTMS speaks km/h x 100 and the belt speaks tenths of mph.

    `ble_core` pins the arithmetic over the whole u16 domain in a host test;
    this asserts the conversion is actually WIRED — that the number the peer
    wrote comes back out of `/api/status` as the mph it means, rather than as
    a km/h value the belt would run 60% too fast at.
    """
    # BLE: `/api/status` is STATE_NOTIFY's commanded speed plus QTSTATE.
    s = armed(qemu)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[4.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    driving(s, 40, "4.0 mph from a 6.44 km/h write")
    wire_wait(s, CONN, b"[hmph:190]", timeout=60)  # 4.00 mph = 400 = 0x190
    assert_driving(s, 40)
    s.stop_pacer()


def test_positive_speed_reports_failed_recovery_while_feedback_is_invalid(qemu):
    """A positive FTMS target speed is an explicit, health-gated recovery."""
    s = armed(qemu)
    s.cmd_ok("QT k1 closed")
    s.wait_audit("emergency:relay_feedback_both_closed", timeout=30)

    tx0 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[2.0])
    assert op == OP_SET_TARGET_SPEED
    # `control::Reject::Refused` deliberately uses the existing FTMS mapping:
    # the write was accepted syntactically, but the controller rejected it.
    assert result == RESULT_INVALID_PARAM, result

    # BLE: `/api/status` mode "proxy" is QTSTATE's PROXY. The BOTH_CLOSED
    # sample latched a fault, so STATE_NOTIFY reads MODE_FAULT with FLAG_FAULT
    # (lesson 13: the BLE flag and the controller's own state).
    after = frame(s, CONN)
    assert after["mode"] == MODE_FAULT and after["flags"] & FLAG_FAULT, after
    assert not after["flags"] & FLAG_RELAY, after
    # The COMMANDED speed.
    assert after["emu_speed_tenths"] == 0, after
    hw = s.state()
    assert hw["mode"] == "PROXY" and hw["relay"] == 0 and hw["speed"] == 0, hw
    assert hw["fault"] == 1, hw
    audit0 = next_audit(s)
    s.wait_audit("complete_console_frame", since=audit0, timeout=5)
    assert b"[hmph:C8]" not in s.tx_bytes()[tx0:]
    s.stop_pacer()


# ---------------------------------------------------------------------------
# Untrusted input
# ---------------------------------------------------------------------------


def test_a_zero_length_write_is_not_answered_as_opcode_zero(qemu):
    """An empty ATT write carries NO opcode, and 0x00 is RequestControl.

    The old recovery was `bytes.first().copied().unwrap_or(0)`, so a zero-length
    write was answered `[0x80, 0x00, 0x02]` — "RequestControl not supported" —
    naming an opcode the peer never sent, for the ONE opcode this device always
    accepts. A client debugging its handshake was told the exact opposite of
    the truth.
    """
    s = armed(qemu)
    op, result = ble_cp(s, FTMS)
    assert result == RESULT_INVALID_PARAM, (
        f"a zero-length write was answered {result}; NOT_SUPPORTED(2) alongside "
        "op=0 is the old bug, which claims RequestControl is unsupported"
    )

    # ...and RequestControl itself is still accepted, which is what makes the
    # old answer a lie rather than merely imprecise.
    op, result = ble_cp(s, FTMS, OP_REQUEST_CONTROL)
    assert (op, result) == (OP_REQUEST_CONTROL, RESULT_SUCCESS)
    s.stop_pacer()


def test_garbage_and_truncated_writes_never_reach_the_belt(qemu):
    """Every malformed shape a peer can send, against a moving belt.

    UNTRUSTED INPUT: anything in radio range can write this characteristic
    without pairing. The parse is total (proven exhaustively over the 1-, 2-
    and 3-byte domains in `ble_core`); what is asserted HERE is that a refused
    write leaves the belt exactly where it was and does not fault the device.
    """
    s = armed(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, b"[hmph:12C]", timeout=60)
    driving(s, 30, "the belt running")
    n0 = next_audit(s)

    malformed = [
        (0xFF,),  # unknown opcode
        (0x99, 0x01, 0x02),  # unknown opcode with a payload
        (OP_SET_TARGET_SPEED,),  # opcode, no parameter
        (OP_SET_TARGET_SPEED, 0x01),  # parameter one byte short
        (OP_SET_TARGET_INCLINATION, 0x01),  # parameter one byte short
        (OP_STOP_OR_PAUSE,),  # opcode, no parameter
    ]
    for write in malformed:
        op, result = ble_cp(s, FTMS, *write)
        assert result == RESULT_NOT_SUPPORTED, (write, result)
        assert op == write[0], (write, op)
        beat(s, CONN)

    # The belt never moved and nothing latched.
    assert_driving(s, 30)
    s.assert_no_audit(
        lambda t: t.startswith("emergency:") or t.startswith("motion_rejected:"),
        since=n0,
        label="across malformed Control Point writes",
    )
    s.stop_pacer()


def test_repeated_writes_do_not_cycle_the_relay(qemu):
    """A peer can write at ATT rate. That must not be a relay cycle each time.

    Same property `test_program.py` pins for the HTTP surface: the lease is
    REUSED while it is still ours, so a stream of Control Point writes commands
    motion without re-minting a generation and superseding itself — which would
    emergency-stop the treadmill mid-stride, once per write.
    """
    s = armed(qemu)
    entry_from = next_audit(s)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[4.0])
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    driving(s, 40, "the belt at 4.0 mph")
    # The baseline is taken after the entry FINISHED, so the writes below
    # are judged against a belt that is genuinely emulating.
    assert_emulate_entry_completed(s, entry_from)
    n0 = next_audit(s)

    for mph in (2.0, 3.0, 5.0):
        op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH[mph])
        assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS), (mph, result)
        tenths = round(mph * 10)
        driving(s, tenths, f"the belt at {mph} mph")

    s.assert_no_audit(
        lambda t: t.startswith("emergency:"),
        since=n0,
        label="across repeated Control Point writes",
    )
    s.assert_no_audit(
        lambda t: t in ("relay_cmd_on", "relay_cmd_off"),
        since=n0,
        label="across repeated Control Point writes",
    )
    s.stop_pacer()
