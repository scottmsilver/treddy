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

repro: env -C tools/qemu_scenarios python3 -m pytest test_ble_stop_and_lease.py -q -s
"""

# BLE twin of `test_stop_and_lease.py`. The app is a Treddy GATT peer on
# CONN; "a BLE peer" is an FTMS Control Point peer on its own connection,
# FTMS (a second device: Zwift, a watch). No NIC, no HTTP: `blec.boot(qemu)`.
#
# Mapping: POST /api/speed and /api/incline are SetSpeed / SetIncline,
# /api/program/load is a staged program committed LOAD_ONLY,
# /api/program/start is one committed with Start, /api/program/stop is the
# Stop op. GET /api/status is STATE_NOTIFY plus QTSTATE; HTTP 409 is the
# specific ATT code. `QT stop_race` (net-only) is `QT ble_stop_race`, the
# same pinned Stop through the Treddy paths (`entry_treddy` / `exit_treddy`
# command the shared manual lease as Treddy conn 1, `command_treddy`, and the
# program entry is the Treddy Start's AppDeadman entry).
#
# The app's open /ws is the Treddy peer's HEARTBEAT, about once a guest
# second. Where the original has no /ws client the port sends no heartbeat
# once the setup is done, so the 4 s app deadman runs as it did there.
#
# Merged: test_ws_still_renews_the_apps_own_manual_lease is
# test_ble_attacks.py::test_a_manual_speed_survives_ten_seconds_while_the_treddy_is_connected
# (a Treddy SetSpeed 3.0, 10 guest seconds of heartbeats, no lease_expired,
# still emulating at 3.0 mph).

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
from blec import (  # noqa: E402
    ATT_ERR_BAD_FORMAT,
    ATT_ERR_EXITING,
    ATT_ERR_NOT_OWNER,
    ATT_ERR_REFUSED,
    FLAG_FAULT,
    FLAG_INHIBITED,
    FLAG_RELAY,
    FLAG_RUNNING,
    MODE_EMULATE,
    MODE_PROXY,
    OP_SET_EMULATE,
    OP_SET_TARGET_INCLINATION,
    OP_SET_TARGET_SPEED,
    OP_STOP,
    OP_PROG_COMMIT,
    OP_STOP_OR_PAUSE,
    PROG_COMMIT_LOAD_AND_START,
    PROG_COMMIT_LOAD_ONLY,
    RESULT_FAILED,
    RESULT_INVALID_PARAM,
    RESULT_SUCCESS,
    assert_driving_now,
    assert_wire_zeroed_since,
    beat,
    ble_cp,
    boot,
    control_write,
    frame,
    heartbeat_until,
    hold_guest,
    log_line_since,
    next_audit,
    qt_fields,
    quick_start,
    read_prog,
    set_incline,
    set_speed,
    set_user_metrics,
    stage_and_start_program,
    stage_program,
    stop_op,
    wait_beating,
    wait_driving,
    wait_guest_time_delta,
    wire_wait,
)

#: The Treddy tablet (the app).
CONN = 1
#: An FTMS Control Point peer: a different device, on its own connection.
FTMS = 2

WIRE_3 = b"[hmph:12C]"  # 3.00 mph

WIRE_4 = b"[hmph:190]"  # 4.00 mph
KMH_3 = (0xE3, 0x01)  # 4.83 km/h, decodes to exactly 3.0 mph (see test_ble_control_point)

ONE_INTERVAL = (b"QEMU Stop Race", [(1800, 30, 0, b"Steady")])


def armed(qemu):
    return boot(qemu)


def texts_since(s, idx: int) -> list[str]:
    return [t for i, t in s.audit_events() if i >= idx and t != "complete_console_frame"]


def nonzero_speed_frames(wire: bytes) -> list[bytes]:
    """Every `[hmph:...]` token on `wire` that commands the belt to move."""
    return [t for t in re.findall(rb"\[hmph:([0-9A-F]+)\]", wire) if int(t, 16) != 0]


def wait_qtstate_mode(s, mode: str, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = s.state()
        if last["mode"] == mode:
            return last
        time.sleep(0.2)
    raise AssertionError(f"never reached mode {mode}; last {last}")


def stop_race(s, kind: str) -> dict:
    line = s.cmd_ok(f"QT ble_stop_race {kind}", timeout=30)
    return {k: v for k, v in (tok.split("=", 1) for tok in line.split() if "=" in tok)}


def assert_no_motion_reaches_the_motor(s, tx0: int, idx0: int, guest_us: int = 1_500_000):
    wait_guest_time_delta(s, guest_us, timeout=120)
    wire = s.tx_bytes()[tx0:]
    assert WIRE_3 not in wire, "the stopped speed reached the motor"
    assert not nonzero_speed_frames(wire), nonzero_speed_frames(wire)
    # The COMMANDED speed: STATE_NOTIFY's emu speed and the controller's own.
    assert frame(s, CONN)["emu_speed_tenths"] == 0
    assert s.state()["speed"] == 0


# ---------------------------------------------------------------------------
# R1: a Stop in a transfer phase
# ---------------------------------------------------------------------------


def test_stop_during_treddy_entry_gap_aborts_the_transfer(qemu):
    """H3. `POST /api/speed 3.0` then Stop before the entry gap qualifies."""
    # BLE: like the original's `entry_http` (`control::command`), the shim's
    # `entry_treddy` commands 3.0 mph on the shared manual lease, as Treddy
    # conn 1 (`control::command_treddy`), from Proxy; the Stop is the one the
    # Treddy Stop op runs (`stop_program_and_belt`). `http_owns` is that
    # shared manual (`Surface::Http`) slot.
    s = armed(qemu)
    tx0, idx0 = len(s.tx_bytes()), next_audit(s)
    r = stop_race(s, "entry_treddy")
    print("\nentry_treddy:", r)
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
    name, intervals = ONE_INTERVAL
    assert stage_program(s, CONN, name, intervals, action=PROG_COMMIT_LOAD_ONLY) == 0
    tx0, idx0 = len(s.tx_bytes()), next_audit(s)
    r = stop_race(s, "entry_program")
    print("\nentry_program:", r)
    assert r["before"] == "ENTRY_WAIT_GAP", r
    assert r["stopped"] == "1" and r["speed"] == "0" and r["running"] == "0", r
    assert r["after"] == "PROXY" and r["relay"] == "0", r
    assert r["exec_owns"] == "0", r
    assert_no_motion_reaches_the_motor(s, tx0, idx0)
    # The lease is free: a manual command takes it at once.
    assert set_speed(s, CONN, 30) == 0
    s.stop_pacer()


def test_a_stop_during_a_normal_exit_zeroes_motion_accepted_mid_exit(qemu):
    """R1 remainder: Stop -> exit begins -> a queued speed arrives while the
    HTTP identity still owns the lease. It must be refused, and a second Stop
    must zero whatever motion is recorded, in the exit phase, and say so."""
    s = armed(qemu)
    # The Treddy (app manual) lease: an incline with nothing running. A speed
    # would start a 60-Min Manual program under the executor instead (WP-A).
    assert set_incline(s, CONN, 4) == 0  # 2.0 %
    wait_qtstate_mode(s, "EMULATING")
    r = stop_race(s, "exit_treddy")
    print("\nexit_treddy:", r)
    assert r["before"] == "EXIT_WAIT_GAP", r
    assert r["mid_exit_refused"] == "1", f"a motion command was accepted mid-exit: {r}"
    assert r["mid_exit_entry_refused"] == "1", f"a program entry was not refused mid-exit: {r}"
    assert r["stopped"] == "1", f"Stop reported failure in an exit phase: {r}"
    assert r["speed"] == "0" and r["incline"] == "0", f"Stop left motion commanded: {r}"
    after = wait_qtstate_mode(s, "PROXY")
    assert after["speed"] == 0 and after["incline"] == 0 and after["relay"] == 0, after
    st = frame(s, CONN)
    assert st["mode"] == MODE_PROXY, st
    assert st["emu_speed_tenths"] == 0 and st["emu_incline_half"] == 0, st
    assert not st["flags"] & FLAG_RELAY, st
    s.stop_pacer()


def test_stop_after_a_lost_executor_lease_mints_nothing(qemu):
    """A safety stop took the executor's lease and the 1 s tick has not yet
    noticed. Stop must not take a new lease (or start an entry) to zero it."""
    s = armed(qemu)
    name, intervals = ONE_INTERVAL
    stage_and_start_program(s, CONN, name, intervals)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60)
    idx0 = next_audit(s)
    r = stop_race(s, "lost_program")
    print("\nlost_program:", r)
    s.wait_audit("emergency:qemu_lost_lease", since=idx0, timeout=15)
    wait_guest_time_delta(s, 500_000, timeout=60)  # the shim drains the audit ring on its own tick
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
# The race verbs FAIL CLOSED (lesson 18, Task 7 review #5). A pinned race whose
# setup cannot hold must answer QTERR WITHOUT having commanded the belt: no
# speed on the wire, no lease taken. The verbs check the initial phase and
# ownership BEFORE any motion, and compensate with the one Stop if a check
# after the motion fails.
# ---------------------------------------------------------------------------


def race_reply(s, command: str, timeout: float = 30.0) -> str:
    """Send a race verb and return its reply line, QTOK or QTERR."""
    verb = command.split()[1].removeprefix("ble_")
    n0 = s.line_count()
    s.cmd(command)
    return s.wait_log(rf"QT(?:OK|ERR) (?:ble_)?{re.escape(verb)}", timeout=timeout, since_line=n0)


def test_stop_race_entry_setup_never_commands_an_already_driven_belt(qemu):
    """`entry_treddy` and `entry_program` start from Proxy with nobody owning
    the belt. Against a belt the Treddy already drives (an incline, the app's
    manual lease) they must refuse before commanding 3.0 mph."""
    s = armed(qemu)
    name, intervals = ONE_INTERVAL
    assert stage_program(s, CONN, name, intervals, action=PROG_COMMIT_LOAD_ONLY) == 0
    assert set_incline(s, CONN, 4) == 0  # 2.0 %: a manual lease, no program
    wait_qtstate_mode(s, "EMULATING")
    beat(s, CONN)
    for kind in ("entry_treddy", "entry_program"):
        tx0, idx0 = len(s.tx_bytes()), next_audit(s)
        line = race_reply(s, f"QT ble_stop_race {kind}")
        hold_guest(s, CONN, 1.5)
        wire = s.tx_bytes()[tx0:]
        assert WIRE_3 not in wire and not nonzero_speed_frames(wire), (kind, line, nonzero_speed_frames(wire))
        hw = s.state()
        assert hw["mode"] == "EMULATING" and hw["speed"] == 0 and hw["incline"] == 4, (kind, line, hw)
        f = frame(s, CONN)
        assert not f["flags"] & FLAG_RUNNING and f["emu_speed_tenths"] == 0, (kind, line, f)
        assert "owns=0" in s.cmd_ok("QT program_owner"), (kind, line)
        assert not [e for e in texts_since(s, idx0) if e.startswith("lease_acquired:")], (kind, line)
        assert line.startswith("QTERR ble_stop_race_precondition"), f"{kind}: {line}"
    s.stop_pacer()


def test_program_exit_race_never_restarts_a_program_whose_lease_was_lost(qemu):
    """`ble_program_exit_race` ends a program its executor OWNS and starts the
    next. With nothing running, or with the executor's lease already gone
    (the Treddy disconnected, and the frozen executor has not yet seen it),
    it must refuse before the entry: a restart there would put motion back
    under a peer that has left."""
    s = armed(qemu)
    tx0, idx0 = len(s.tx_bytes()), next_audit(s)
    line = race_reply(s, "QT ble_program_exit_race stop")
    assert line.startswith("QTERR"), f"nothing running: {line}"
    assert "relay_cmd_on" not in texts_since(s, idx0)
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:])

    s.cmd_ok("QT executor_hold 1")
    stage_and_start_program(s, CONN, *ONE_INTERVAL)
    wait_driving(s, CONN, 30, "the program at 3.0 mph")
    wire_wait(s, CONN, WIRE_3)
    s.cmd_ok(f"QT ble_gatt_disc {CONN}")
    assert "owns=0" in s.cmd_ok("QT program_owner"), "the disconnect did not take the lease"
    assert frame(s, CONN)["flags"] & FLAG_RUNNING, "precondition: the frozen program still reads running"
    for kind in ("stop", "finish"):
        tx1, idx1 = len(s.tx_bytes()), next_audit(s)
        line = race_reply(s, f"QT ble_program_exit_race {kind}")
        wait_guest_time_delta(s, 1_500_000, timeout=120)
        wire = s.tx_bytes()[tx1:]
        # The held run is still on the wire, at zero: require that zero, then
        # nothing but zero after it. A window with no zero frame proves
        # nothing about motion, so it fails rather than passes.
        first_zero = wire.find(b"[hmph:0]")
        assert first_zero >= 0, (kind, line, "no zero frame in the window", wire[-200:])
        assert not nonzero_speed_frames(wire[first_zero:]), (kind, line, nonzero_speed_frames(wire))
        owner = s.cmd_ok("QT program_owner")
        assert "owns=0" in owner, (kind, line, owner)
        events = texts_since(s, idx1)
        assert not [e for e in events if e.startswith("lease_acquired:")], (kind, line, events)
        assert s.state()["speed"] == 0, (kind, line)
        assert line.startswith("QTERR ble_program_exit_race_precondition"), f"{kind} with the lease lost: {line}"
    s.cmd_ok("QT executor_hold 0")
    s.stop_pacer()


# ---------------------------------------------------------------------------
# R4: the Treddy's heartbeat renews only the lease a Treddy command took, while
# it drives the belt
# ---------------------------------------------------------------------------


def test_treddy_does_not_renew_a_lease_a_ble_peer_took(qemu):
    """M4(a). An idle treddy on /ws must not keep a BLE-commanded belt alive."""
    s = armed(qemu)
    # BLE: the /ws hello is the Treddy's first accepted heartbeat; the BLE
    # peer is an FTMS peer on its own connection with no `QT ble_link` (the
    # original's conn 1, unlinked), so nothing but the Treddy could renew it.
    beat(s, CONN)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_3)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    wire_wait(s, CONN, WIRE_3, timeout=60)
    idx0 = next_audit(s)
    hold_guest(s, CONN, 8, timeout=120)
    events = texts_since(s, idx0)
    after = frame(s, CONN)
    print("\nBLE lease, treddy heartbeating:", after, events[:30])
    assert "owner_heartbeat" not in events, "the Treddy renewed a lease the BLE peer took"
    # Expiry while emulating is the hand-back hold (sweep H4), not a hand-back.
    assert "hold_zero:lease_expired" in events, events
    assert after["emu_speed_tenths"] == 0, after
    assert s.state()["speed"] == 0
    s.stop_pacer()


def test_treddy_does_not_renew_a_treddy_lease_held_in_proxy(qemu):
    """L3. A refused entry leaves the HTTP lease in PROXY; with the treddy open it
    must still lapse, so the next program start is not refused NotOwner.

    A treddy SPEED is a program entry now (WP-A `ensure_manual`), and a refused
    entry is rolled back on the spot, so it leaves no lease at all. The
    incline, which still takes the treddy's manual lease, is the L3 case."""
    s = armed(qemu)
    beat(s, CONN)
    s.cmd_ok("QT tread 0")  # entry refuses tread_not_ok; Proxy is unaffected
    tx0 = len(s.tx_bytes())
    # HTTP 409: the controller refused the entry (`Reject::Refused`).
    assert set_speed(s, CONN, 30) == ATT_ERR_REFUSED
    assert "owns=0" in s.cmd_ok("QT program_owner"), "a refused ensure_manual kept a lease"
    assert set_incline(s, CONN, 4) == ATT_ERR_REFUSED  # 2.0 %
    assert frame(s, CONN)["mode"] == MODE_PROXY
    assert s.state()["mode"] == "PROXY"
    idx0 = next_audit(s)
    hold_guest(s, CONN, 8, timeout=120)
    events = texts_since(s, idx0)
    print("\nTreddy lease in proxy, treddy heartbeating:", events[:30])
    assert "owner_heartbeat" not in events, "the Treddy renewed a lease held in PROXY"
    assert "emergency:lease_expired" in events, events
    # Nothing the refused commands asked for reached the motor.
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:]), nonzero_speed_frames(s.tx_bytes()[tx0:])
    s.cmd_ok("QT tread 1")
    name, intervals = ONE_INTERVAL
    stage_and_start_program(s, CONN, name, intervals)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


# ---------------------------------------------------------------------------
# R4/M4 integration: ONE record of who commanded the shared lease last
# (`control::Owner::via`). The Treddy and FTMS share the manual (HTTP)
# identity; only the last ACCEPTED commander's liveness keeps it. No
# `QT ble_link up` / `QT ble_tick` here, so nothing but the Treddy's heartbeat
# could renew an FTMS-commanded lease.
# ---------------------------------------------------------------------------


def _lease_over_8s(s) -> tuple[list[str], dict]:
    idx0 = next_audit(s)
    hold_guest(s, CONN, 8, timeout=120)
    return texts_since(s, idx0), frame(s, CONN)


def test_a_refused_ble_write_does_not_cost_the_treddy_its_renewal(qemu):
    """Treddy run, then an out-of-clamp BLE SPEED: refused (INVALID_PARAM; only
    FTMS incline clamps, WP-G), and the run is still the treddy's, which /ws keeps
    renewing. Since WP-A the treddy speed is a 60-Min Manual program and an FTMS
    write during it goes through the program; a refused one changes nothing."""
    s = armed(qemu)
    beat(s, CONN)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    # BLE: with the app's FTMS override off (the boot default, owner decision
    # #3) an FTMS write during a Treddy-owned run never reaches the program:
    # refused FAILED. That refusal must cost nothing either. With it on, the
    # write goes through the program as over HTTP and the clamp refuses it.
    tx0 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, 0x25, 0x19)  # 64.37 km/h = 40 mph
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED)
    assert set_user_metrics(s, CONN, ftms_override_allowed=True) == 0
    beat(s, CONN)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, 0x25, 0x19)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_INVALID_PARAM)
    events, after = _lease_over_8s(s)
    assert not [e for e in events if "lease_expired" in e], events[:30]
    assert after["mode"] == MODE_EMULATE and after["emu_speed_tenths"] == 30, after
    assert after["emu_incline_half"] == 0, f"a refused write changed the incline: {after}"
    # Nothing but the run's own 3.0 mph went to the motor after the refusals.
    moving = set(nonzero_speed_frames(s.tx_bytes()[tx0:]))
    assert moving <= {b"12C"}, moving
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


def test_a_ble_write_goes_through_a_treddy_started_run_without_taking_it(qemu):
    """WP-A: a treddy speed starts a 60-Min Manual PROGRAM. An FTMS write while
    it runs goes through the program like a treddy change (Pi parity: the
    daemon's write holds until the next interval; here it splits the manual
    run) and answers SUCCESS. The run stays the treddy's: the executor keeps the
    lease, the HTTP/BLE slot never takes one, and /ws keeps the deadman
    renewed."""
    s = armed(qemu)
    # BLE: "goes through the program" is the app's FTMS override (owner
    # decision #3); with it off the write is refused FAILED, which
    # test_a_refused_ble_write_does_not_cost_the_treddy_its_renewal pins.
    # Turning it on here is the original's precondition (Task 4 ruling).
    assert set_user_metrics(s, CONN, ftms_override_allowed=True) == 0
    beat(s, CONN)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    idx_run = next_audit(s)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_INCLINATION, 0x14, 0x00)  # 2.0 %
    assert (op, result) == (OP_SET_TARGET_INCLINATION, RESULT_SUCCESS)
    events, after = _lease_over_8s(s)
    owner = s.cmd_ok("QT program_owner")
    assert not [e for e in events if "lease_expired" in e], events[:30]
    since_run = texts_since(s, idx_run)
    assert not [e for e in since_run if e.startswith("lease_acquired:")], since_run[:30]
    assert "owns=1" in owner, owner
    assert after["mode"] == MODE_EMULATE and after["emu_speed_tenths"] == 30, after
    assert after["emu_incline_half"] == 4, after
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


#: The three Treddy commands that start a run (`ensure_manual`'s BLE twins):
#: each must take the belt from an FTMS-held manual lease.
TAKEOVERS = {
    # SetSpeed with nothing running: a 60-Min Manual program.
    "set_speed": lambda s: set_speed(s, CONN, 40),
    "quick_start": lambda s: quick_start(s, CONN, 40, 0, 30),
    # ProgCommit(Start): the original's /api/program/start.
    "start": lambda s: stage_program(s, CONN, b"QEMU Takeover", [(1800, 40, 0, b"Steady")]),
}

#: The takeover's audit record, written once the entry has answered
#: (`control::treddy_takeover`): who took the belt from whom, and the outcome.
TAKEOVER_ACCEPTED = "takeover:treddy_from_ftms:accepted"
#: The controller's record of the deliberate release (not an owner loss):
#: the hand-back hold of a moving belt.
HANDOVER_HOLD = "hold_zero:treddy_takeover"
#: The firmware log line naming both peers, written after the outcome.
TAKEOVER_LOG = r"control: Treddy BLE peer \(handle {conn}\) took the belt from FTMS peer \(handle {ftms}\)"


def _ftms_drives_at_3(s) -> None:
    """The FTMS peer, its link up and ticking, takes the manual lease at 3.0 mph."""
    s.cmd_ok(f"QT ble_link up {FTMS}")
    beat(s, CONN)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_3)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    deadline = time.monotonic() + 60
    while WIRE_3 not in s.tx_bytes():
        assert time.monotonic() < deadline, "the FTMS speed never reached the motor"
        s.cmd_ok("QT ble_tick")
        beat(s, CONN)
        time.sleep(0.2)
    before = frame(s, CONN)
    assert before["mode"] == MODE_EMULATE and before["emu_speed_tenths"] == 30, before
    assert not before["flags"] & FLAG_RUNNING, before
    hw = s.state()
    assert hw["mode"] == "EMULATING" and hw["speed"] == 30 and hw["relay"] == 1, hw
    assert "owns=0" in s.cmd_ok("QT program_owner")


@pytest.mark.parametrize("command", sorted(TAKEOVERS))
def test_an_accepted_treddy_command_puts_a_ble_lease_back_on_treddy_renewal(qemu, command):
    """BLE lease, then an accepted treddy speed: the treddy commanded last, so
    /ws renews it again. Since WP-A the treddy speed hands the BLE lease to
    a 60-Min Manual program (`ensure_manual`), whose deadman /ws renews."""
    # Owner decision bd precor-9_3x-6qs4 (2026-12-20): "tablet should be able
    # to take over." It supersedes ruling R12 (Treddy refused 0x81 while an
    # FTMS peer held the manual lease) and restores the original's contract
    # over BLE: a Treddy SetSpeed, Quick Start or Start releases the FTMS
    # peer's manual lease (`take_manual_lease`'s hand-back hold) and starts
    # the run through the normal entry path. Quick Start and Start are the
    # same claim for the other two `take_manual_lease` callers.
    s = armed(qemu)
    _ftms_drives_at_3(s)

    idx0, tx0, line0 = next_audit(s), len(s.tx_bytes()), s.line_count()
    assert TAKEOVERS[command](s) == 0, f"Treddy {command} over an FTMS lease"
    # The answer is the belt (lesson 20): driving at the Treddy's 4.0 at once.
    # The release is the hand-back hold, so the run commands the held belt
    # directly, with no relay transfer.
    f, hw = assert_driving_now(s, CONN, 40, f"straight after the Treddy {command}")
    assert f["flags"] & FLAG_RUNNING, f
    assert not f["flags"] & FLAG_FAULT and hw["fault"] == 0, (f, hw)
    assert "owns=1" in s.cmd_ok("QT program_owner")
    wire_wait(s, CONN, WIRE_4, timeout=60, offset=tx0)

    # The audit names the release and who took the belt: a deliberate
    # hand-over, recorded with its outcome, and no owner loss or emergency.
    # The outcome is pushed last, in the takeover's own lock hold: once it is
    # drained, so is everything the takeover wrote.
    wait_beating(
        s,
        CONN,
        lambda: [e for e in texts_since(s, idx0) if e.startswith("takeover:")],
        "the takeover's audit record",
        timeout=30,
    )
    events = texts_since(s, idx0)
    print(f"\nTreddy {command} over an FTMS lease:", events[:40])
    assert HANDOVER_HOLD in events, events[:40]
    assert TAKEOVER_ACCEPTED in events, events[:40]
    assert events.index(HANDOVER_HOLD) < events.index(TAKEOVER_ACCEPTED), events[:40]
    assert [e for e in events if e.startswith("lease_acquired:")], events[:40]
    for bad in ("emergency:", "owner_disconnect", "lease_expired", "entry_abort:", "takeover:treddy_from_ftms:refused"):
        assert not [e for e in events if bad in e], events[:40]
    for transfer in ("relay_cmd_on", "wait_entry_gap"):
        assert transfer not in events, f"the takeover went through a relay transfer: {events[:40]}"
    who = TAKEOVER_LOG.format(conn=CONN, ftms=FTMS)
    assert log_line_since(s, who, line0), f"no takeover record naming the Treddy: {who}"

    # The FTMS peer now writes to a Treddy-owned run: refused FAILED with the
    # override off (boot default, owner decision #3), and the belt stays the
    # Treddy's. From the instant before that write, every moving frame on the
    # wire is the Treddy's 4.0 (no transient return to the FTMS 3.0).
    tx_ftms = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_3)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_FAILED), (op, result)
    assert_driving_now(s, CONN, 40, "straight after the refused FTMS write")

    # The original's 8 s window: the Treddy heartbeat (its /ws) renews the run.
    events, after = _lease_over_8s(s)
    assert not [e for e in events if "lease_expired" in e], events[:30]
    assert "owner_heartbeat" in events, f"the Treddy did not renew its run: {events[:30]}"
    assert after["mode"] == MODE_EMULATE and after["emu_speed_tenths"] == 40, after
    assert after["flags"] & FLAG_RUNNING, after
    moving = set(nonzero_speed_frames(s.tx_bytes()[tx0:]))
    assert moving <= {b"12C", b"190"}, f"a foreign speed reached the motor: {moving}"
    since_ftms = set(nonzero_speed_frames(s.tx_bytes()[tx_ftms:]))
    assert since_ftms == {b"190"}, f"the refused FTMS write moved the belt: {since_ftms}"
    assert stop_op(s, CONN, OP_STOP) == 0
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_a_treddy_stop_stops_an_ftms_owned_belt(qemu):
    """Stop means stop across owners: with an FTMS peer driving the belt, the
    Treddy Stop stops it (the hand-back hold), takes nothing and records no
    takeover."""
    # Kept from the R12 port's tail (its "The Treddy Stop still stops the
    # FTMS-owned belt"), which the 6qs4 takeover test no longer reaches: Stop
    # is not a takeover, and must work whoever owns the belt.
    s = armed(qemu)
    _ftms_drives_at_3(s)
    idx1, line1 = next_audit(s), s.line_count()
    tx_stop = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_STOP) == 0
    tx_answered = len(s.tx_bytes())  # only zeros from here on count as fresh
    s.wait_audit("hold_zero:owner_disconnect", since=idx1, timeout=30)
    stopped = frame(s, CONN)
    assert stopped["emu_speed_tenths"] == 0 and not stopped["flags"] & FLAG_RUNNING, stopped
    assert s.state()["speed"] == 0
    # The motor wire itself: fresh zero frames after the Stop, nothing moving
    # after the first of them (an empty capture fails).
    assert_wire_zeroed_since(s, tx_stop, "a Treddy Stop of an FTMS-owned belt", fresh_from=tx_answered)
    assert read_prog(s, CONN, 44)["running"] is False, "a program is running after the Stop"
    events = texts_since(s, idx1)
    print("\nTreddy Stop of an FTMS-owned belt:", events[:30])
    assert not [e for e in events if e.startswith("lease_acquired:")], events[:30]
    assert not [e for e in events if e.startswith("takeover:")], events[:30]
    assert not log_line_since(s, TAKEOVER_LOG.format(conn=CONN, ftms=FTMS), line1)
    assert "owns=0" in s.cmd_ok("QT program_owner")
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


#: The takeover's other log line: its entry was refused after the release.
TAKEOVER_REFUSED_LOG = (
    r"control: Treddy BLE peer \(handle {conn}\) released FTMS peer \(handle {ftms}\)'s belt"
)


def test_a_takeover_that_meets_the_ftms_lease_deadline_records_no_takeover(qemu):
    """Codex 6b re-review (Important): a Treddy takeover landing at the FTMS
    lease's own deadline. Due safety runs first and wins (the lease expires,
    `hold_zero:lease_expired`), so the takeover released nothing and records
    nothing: no `takeover:` outcome, no hand-over, no log line naming the
    FTMS peer."""
    # `QT ble_takeover_at_deadline` runs `control::treddy_takeover` at the
    # deadline instant under the guarded lock, with an entry that only notes
    # it ran: the wrapper's own bookkeeping is the subject.
    s = armed(qemu)
    _ftms_drives_at_3(s)
    idx1, line1 = next_audit(s), s.line_count()
    r = qt_fields(s.cmd_ok("QT ble_takeover_at_deadline", timeout=30))
    print("\nTreddy takeover at the FTMS lease deadline:", r)
    assert r["holder_before"] == f"ftms:{FTMS}", r
    assert 0 <= int(r["early_us"]) <= 4_000_000, r
    # The slot was free once the lease expired, so the entry ran.
    assert r["entry_ran"] == "1" and r["outcome"] == "ok", r
    assert r["owns_after"] == "0" and r["mode"] == "EMULATING", r
    # The expiry is the lease's own record. Everything the takeover would
    # write is pushed in the same lock hold, after it, so it is all in the
    # ring before the shim's next drain. The drain empties the ring, each
    # record on its own UART line, BEFORE that shim tick answers queued
    # commands. So a `QT state` reply requested after the expiry was seen
    # arrives after every one of those lines: a drain barrier.
    s.wait_audit("hold_zero:lease_expired", since=idx1, timeout=30)
    s.state()
    events = texts_since(s, idx1)
    print("audit:", events[:30])
    claimed = {
        "takeover": [e for e in events if e.startswith("takeover:")],
        "handover": [e for e in events if e.startswith("lease_handover:") or e == HANDOVER_HOLD],
        "owner_disconnect": [e for e in events if e.endswith(":owner_disconnect")],
        "log": [
            pat
            for pat in (
                TAKEOVER_LOG.format(conn=CONN, ftms=FTMS),
                TAKEOVER_REFUSED_LOG.format(conn=CONN, ftms=FTMS),
            )
            if log_line_since(s, pat, line1)
        ],
    }
    want = {"takeover": [], "handover": [], "owner_disconnect": [], "log": []}
    assert claimed == want, f"a takeover of an already-expired lease was recorded: {claimed}"
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


#: What the Treddy had loaded before the FTMS peer took the belt.
PRELOADED = (b"QEMU Preloaded", [(1800, 25, 2, b"Kept")])

#: The user's weight before the refused command, and what it must still be
#: afterwards. Unlike both weights the refused commands carry (the
#: QuickStart's 100 lb, the staged program's 165 + 10).
OLD_WEIGHT_LBS = 400


@pytest.mark.parametrize("kind", ["commit", "quick_start", "set_speed", "start_loaded"])
def test_a_treddy_speed_during_a_normal_exit_of_an_ftms_lease_is_refused(qemu, kind):
    """bd precor-9_3x-6qs4: the takeover never interrupts a normal exit. A
    Treddy SetSpeed, Quick Start or Start landing inside the exit of an
    FTMS-held belt is refused ATT_ERR_EXITING (`take_manual_lease`'s
    `ExitInProgress`) before it changes anything, takes no lease, and the exit
    runs on to zero and Proxy."""
    # New (no HTTP original). Releasing mid-exit would turn the gap-safe exit
    # into an emergency stop, and an entry would strand the new run after the
    # exit drops the relay. `QT ble_takeover_mid_exit <kind>` pins the window:
    # the Treddy ProxyHandback starts the exit, then the real body of the
    # command (SetSpeed, QuickStart, ProgCommit Start, IntervalOp
    # StartLoaded) runs in the same holds. A refusal is not a transaction: the
    # workout the Treddy had loaded and the executor inhibit survive it.
    s = armed(qemu)
    name, intervals = PRELOADED
    assert stage_program(s, CONN, name, intervals, action=PROG_COMMIT_LOAD_ONLY) == 0
    if kind == "commit":
        # Staged, not committed: the shim commits it inside the exit.
        assert stage_program(s, CONN, b"QEMU Takeover", [(1800, 40, 0, b"Steady")], action=None) == 0
    # The user's weight now. The refused QuickStart and commit carry others.
    assert set_user_metrics(s, CONN, weight_lbs=OLD_WEIGHT_LBS) == 0
    _ftms_drives_at_3(s)
    loaded = read_prog(s, CONN, 1)
    assert loaded["program"]["name"] == name.decode() and loaded["running"] is False, loaded
    assert not frame(s, CONN)["flags"] & FLAG_INHIBITED

    idx0, tx0, line0 = next_audit(s), len(s.tx_bytes()), s.line_count()
    r = qt_fields(s.cmd_ok(f"QT ble_takeover_mid_exit {kind}", timeout=30))
    print(f"\nTreddy {kind} mid-exit:", r)
    assert r["kind"] == kind, r
    assert r["before"] in ("EXIT_WAIT_GAP", "EXIT_WAIT_FEEDBACK"), r
    assert int(r["status"]) == ATT_ERR_EXITING, r
    assert r["speed"] == "0" and r["incline"] == "0", f"motion survived the refusal: {r}"
    # Nothing was taken or released: the exiting lease is still the one
    # holding the belt, and no run started.
    assert r["http_owns"] == "1" and r["exec_owns"] == "0" and r["running"] == "0", r
    # Nothing else changed either: the executor inhibit is as it was, and the
    # loaded workout is still the Treddy's (no 60-Min Manual / Quick Start /
    # staged program replaced it).
    kept = read_prog(s, CONN, 2)
    survived = {
        "inhibited_before": r["inhibited_before"],
        "inhibited_after": r["inhibited_after"],
        "loaded": kept["program"]["name"],
        "running": kept["running"],
    }
    want = {"inhibited_before": "0", "inhibited_after": "0", "loaded": name.decode(), "running": False}
    assert survived == want, f"the refused {kind} changed state: {survived}"
    assert not frame(s, CONN)["flags"] & FLAG_INHIBITED

    after = wait_qtstate_mode(s, "PROXY")
    assert after["speed"] == 0 and after["incline"] == 0 and after["relay"] == 0, after
    assert after["fault"] == 0, after
    st = frame(s, CONN)
    assert st["mode"] == MODE_PROXY and st["emu_speed_tenths"] == 0, st
    assert not st["flags"] & (FLAG_RUNNING | FLAG_RELAY | FLAG_FAULT), st
    events = texts_since(s, idx0)
    print("audit:", events[:40])
    assert not [e for e in events if e.startswith("lease_acquired:")], events[:40]
    assert not [e for e in events if e.startswith("emergency:")], events[:40]
    assert not [e for e in events if e.startswith("takeover:")], events[:40]
    assert not log_line_since(s, TAKEOVER_LOG.format(conn=CONN, ftms=FTMS), line0)
    # The wire went to zero: the Treddy's 4.0 never appeared, and the last
    # speed sent before the relay opened is the exit's zero frame.
    wire = s.tx_bytes()[tx0:]
    assert WIRE_4 not in wire, "the refused speed reached the motor"
    speeds = re.findall(rb"\[hmph:([0-9A-F]+)\]", wire)
    assert speeds and int(speeds[-1], 16) == 0, speeds[-10:]
    assert set(nonzero_speed_frames(wire)) <= {b"12C"}, nonzero_speed_frames(wire)
    if kind in ("commit", "quick_start"):
        _refusal_kept_metrics_and_staging(s, kind)
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def _refusal_kept_metrics_and_staging(s, kind: str) -> None:
    """After a QuickStart or commit refused mid-exit, once that exit has
    finished (the caller saw Proxy): the user's weight and vest are still the
    old ones, and (commit) the staged program is still staged, so repeating
    the commit starts it instead of `ATT_ERR_BAD_FORMAT`. Codex 6b re-review,
    check C.

    The weight is read where calorie accounting reads it,
    `session_runtime::user_metrics()` (`QT ble_user_metrics`): in the BLE-only
    image `session_runtime` feeds it to `Metrics::tick` every tick. This test
    image also builds `net`, whose session computes calories from the net
    profile instead, so a run's calories here cannot show it."""
    m = qt_fields(s.cmd_ok("QT ble_user_metrics"))
    after_exit = {"weight": (int(m["weight"]), int(m["vest"]))}
    want = {"weight": (OLD_WEIGHT_LBS, 0)}
    if kind == "commit":
        after_exit["recommit"] = control_write(s, CONN, OP_PROG_COMMIT, bytes([PROG_COMMIT_LOAD_AND_START]))
        want["recommit"] = 0
    assert after_exit == want, f"the refused {kind} changed what it must not: {after_exit}"
    if kind == "commit":
        wait_driving(s, CONN, 40, "the repeated commit's 4.0 mph")
        prog = read_prog(s, CONN, 9)
        assert prog["program"]["name"] == "QEMU Takeover" and prog["running"] is True, prog
        assert stop_op(s, CONN, OP_STOP) == 0


# ---------------------------------------------------------------------------
# M1: the FTMS Stop goes through the one Stop
# ---------------------------------------------------------------------------


def test_ble_stop_from_idle_proxy_takes_nothing(qemu):
    """A BLE Stop with nothing running must not take the lease or the relay."""
    s = armed(qemu)
    idx0 = next_audit(s)
    op, result = ble_cp(s, FTMS, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    wait_guest_time_delta(s, 1_000_000, timeout=60)
    events = texts_since(s, idx0)
    print("\nBLE stop from idle proxy:", events[:30])
    for bad in ("relay_cmd_on", "tx_enable_on", "wait_entry_gap"):
        assert bad not in events, f"a Stop started a relay transfer: {events}"
    assert not [e for e in events if e.startswith("lease_acquired:")], events
    after = frame(s, CONN)
    assert after["mode"] == MODE_PROXY and not after["flags"] & FLAG_RELAY, after
    hw = s.state()
    assert hw["mode"] == "PROXY" and hw["relay"] == 0, hw
    s.stop_pacer()


def test_ble_stop_of_a_manual_run_holds_at_zero_and_frees_the_lease(qemu):
    """A BLE Stop of a BLE-commanded run zeroes AND releases the lease (no
    deadman wait). The belt is held at zero in emulate, not handed back to the
    console's stale setpoint (sweep H4); the freed lease lets a program start."""
    s = armed(qemu)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_3)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_SUCCESS)
    s.wait_tx_contains(WIRE_3, timeout=60)
    idx0 = next_audit(s)
    op, result = ble_cp(s, FTMS, OP_STOP_OR_PAUSE, 0x01)
    assert (op, result) == (OP_STOP_OR_PAUSE, RESULT_SUCCESS)
    s.wait_audit("hold_zero:owner_disconnect", since=idx0, timeout=30)
    events = texts_since(s, idx0)
    print("\nBLE stop of a manual run:", events[:30])
    assert not [e for e in events if "lease_expired" in e], events
    after = frame(s, CONN)
    assert after["emu_speed_tenths"] == 0 and after["mode"] == MODE_EMULATE, after
    assert after["flags"] & FLAG_RELAY, after
    hw = s.state()
    assert hw["speed"] == 0 and hw["mode"] == "EMULATING" and hw["relay"] == 1, hw
    name, intervals = ONE_INTERVAL
    stage_and_start_program(s, CONN, name, intervals)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


# ---------------------------------------------------------------------------
# Belt claims of the deleted HTTP scenarios (Task 7). The HTTP routes went
# with the network tier; these are the same claims on the Treddy ops that
# replaced them.
#
#   test_mem_review.py::test_a_history_load_hands_the_belt_back,
#   ::test_a_workout_load_hands_the_belt_back and
#   test_gpx.py::test_loading_over_a_running_program_stops_it_like_any_load
#     -> test_a_load_over_a_running_program_hands_the_belt_back
#        (the app's history, workout and GPX loads are all a staged program
#        committed LOAD_ONLY)
#   test_gpx.py::test_an_upload_does_not_touch_a_belt_moving_by_hand
#     -> test_a_load_does_not_touch_a_belt_moving_by_hand
#   test_debug_surface.py::test_emulate_true_enters_emulate_at_zero
#     -> test_set_emulate_on_enters_emulate_at_zero
#   test_debug_surface.py::test_emulate_is_refused_while_a_program_owns_the_belt
#     -> test_set_emulate_on_is_refused_while_a_program_owns_the_belt
#   test_debug_surface.py::test_proxy_true_stops_a_running_program and
#   ::test_proxy_false_and_emulate_false_follow_the_one_stop_path
#     -> test_set_emulate_off_stops_a_running_program_and_hands_the_belt_back
#   test_debug_surface.py::test_mode_toggles_reject_a_missing_or_malformed_body
#     -> test_set_emulate_rejects_a_malformed_body_and_changes_nothing
# ---------------------------------------------------------------------------

#: A second program for the loads: different name, different speed.
OTHER = (b"Loaded Later", [(600, 20, 0, b"Easy")])


def test_a_load_over_a_running_program_hands_the_belt_back(qemu):
    """bd precor-9_3x-y03s. A LOAD_ONLY commit over a running program must stop
    it AND hand its belt back in the same transaction, not leave the
    executor's lease to be noticed on the executor's next tick.

    `QT executor_hold 1` freezes that tick for the whole check, so nothing
    but the load itself can release the lease: the program is started and
    replaced with the executor never having seen it run. The Treddy keeps
    heartbeating throughout, as the tablet does; that renews any lease the
    executor still holds, so a stranded lease keeps the old speed on the wire
    for as long as the app is connected."""
    s = armed(qemu)
    s.cmd_ok("QT executor_hold 1")
    stage_and_start_program(s, CONN, *ONE_INTERVAL)
    wait_driving(s, CONN, 30, "the program at 3.0 mph")
    wire_wait(s, CONN, WIRE_3)
    assert "owns=1" in s.cmd_ok("QT program_owner"), "the started program does not own the belt"

    tx0 = len(s.tx_bytes())
    assert stage_program(s, CONN, *OTHER, action=PROG_COMMIT_LOAD_ONLY) == 0
    f = frame(s, CONN)
    owner = s.cmd_ok("QT program_owner")
    # The load must have installed the replacement (deleted test_gpx.py read
    # its name back): a load that only stopped the old program would pass
    # every belt check below, and the next Start would run the wrong workout.
    loaded = read_prog(s, CONN, 31)
    # Let the device drive the motor for two guest seconds, heartbeating,
    # with the executor still frozen. Its first frames may still carry the
    # old speed (the load lands mid-frame); every frame after the first zero
    # must be zero.
    hold_guest(s, CONN, 2)
    wire = s.tx_bytes()[tx0:]
    first_zero = wire.find(b"[hmph:0]")
    after_zero = nonzero_speed_frames(wire[first_zero:]) if first_zero >= 0 else None
    still = frame(s, CONN)
    problems = []
    if f["flags"] & FLAG_RUNNING:
        problems.append(f"the load left the old program running: {f!r}")
    if "owns=0" not in owner:
        problems.append(f"the executor still owns the belt after the load: {owner}")
    if first_zero < 0 or after_zero:
        problems.append(f"motion stayed on the wire: first_zero={first_zero} nonzero_after={after_zero}")
    if still["emu_speed_tenths"] != 0:
        problems.append(f"the device still commands the old speed: {still!r}")
    want = (OTHER[0].decode(), [(d, spd / 10, inc / 2, n.decode()) for d, spd, inc, n in OTHER[1]])
    got = loaded.get("program") or {}
    got = (got.get("name"), [(i["duration"], i["speed"], i["incline"], i["name"]) for i in got.get("intervals", [])])
    if got != want or loaded.get("running") is not False:
        problems.append(f"the load did not install the replacement, stopped: want {want}, got {got}: {loaded!r}")
    s.cmd_ok("QT executor_hold 0")
    assert not problems, "\n".join(problems)

    # Released: the executor's next ticks must not resurrect anything.
    hold_guest(s, CONN, 2)
    assert "owns=0" in s.cmd_ok("QT program_owner")
    assert frame(s, CONN)["emu_speed_tenths"] == 0
    s.stop_pacer()


def test_a_refused_load_over_a_running_program_changes_nothing(qemu):
    """A load over a running program is refused (ATT 0x83) when stopping the
    program could not stop the belt, and a refusal changes nothing (porting
    lesson 25): it must not consume the staged program, apply its weight and
    vest, or stop the old program first.

    The belt here moves for someone the stop cannot zero. The executor is
    frozen (`QT executor_hold 1`) with the program started, and the test
    app then goes quiet past its deadman, which drops the executor's lease;
    the test image's independent owner (`QT lease`, `QT emulate`,
    `QT motion`) takes the belt to 3.0 mph. The frozen executor's program
    still reads running and owns nothing: the moving-foreign-owner state
    the review found. The
    load that is then refused must leave the old program loaded and running,
    the user's weight and vest as they were, and the foreign lease's 3.0 mph
    on the wire. The staged program survives too: once the foreign belt is
    at zero, a bare Commit (no new Begin or Chunk) loads it."""
    s = armed(qemu)
    s.cmd_ok("QT executor_hold 1")
    stage_and_start_program(s, CONN, *ONE_INTERVAL)
    wait_driving(s, CONN, 30, "the program at 3.0 mph")
    # The app goes quiet past its deadman: the controller drops the
    # executor's lease. The frozen executor never sees it, so the program
    # still reads running.
    wait_guest_time_delta(s, 6_000_000, timeout=120)
    assert "owns=0" in s.cmd_ok("QT program_owner"), "precondition: the executor still owns the belt"
    held = s.state()
    assert held["mode"] in ("EMULATING", "PROXY") and held["speed"] == 0, f"the deadman did not zero the run: {held}"
    assert "acquire=1" in s.cmd_ok("QT lease"), "the independent owner did not take the lease"
    if held["mode"] == "PROXY":
        assert "ok=1" in s.cmd_ok("QT emulate")
    assert "ok=1" in s.cmd_ok("QT motion 30 0")
    heartbeat_until(s, CONN, lambda f: f["emu_speed_tenths"] == 30 and f["mode"] == MODE_EMULATE, timeout=60)
    before = read_prog(s, CONN, 41)
    assert before["running"] is True and before["program"]["name"] == ONE_INTERVAL[0].decode(), before
    metrics0 = s.cmd_ok("QT ble_user_metrics")
    tx0 = len(s.tx_bytes())

    status = stage_program(s, CONN, *OTHER, action=PROG_COMMIT_LOAD_ONLY, weight_lbs=250, vest_lbs=20)
    after = read_prog(s, CONN, 42)
    metrics1 = s.cmd_ok("QT ble_user_metrics")
    f = frame(s, CONN)
    hold_guest(s, CONN, 1.5)
    wire = s.tx_bytes()[tx0:]

    problems = []
    if status != ATT_ERR_REFUSED:
        problems.append(f"the load was not refused 0x83: {status:#x}")
    if after.get("program") != before["program"] or after.get("running") is not True:
        problems.append(f"the refused load changed the program: before {before!r}, after {after!r}")
    if metrics1.split("ble_user_metrics", 1)[1] != metrics0.split("ble_user_metrics", 1)[1]:
        problems.append(f"the refused load applied its weight and vest: {metrics0!r} -> {metrics1!r}")
    if not f["flags"] & FLAG_RUNNING or f["emu_speed_tenths"] != 30:
        problems.append(f"the refused load stopped the program or the belt: {f!r}")
    # Positive evidence: the foreign lease's 3.0 mph is on the wire through
    # the refusal, and nothing else is (an empty capture proves nothing).
    if WIRE_3 not in wire or set(nonzero_speed_frames(wire)) != {b"12C"}:
        problems.append(f"no steady 3.0 mph on the wire through the refusal: {set(nonzero_speed_frames(wire))}")
    if b"[hmph:0]" in wire:
        problems.append("the refused load put a zero on the wire")
    assert not problems, "\n".join(problems)

    # The staging survived the refusal: once the foreign owner brings its belt
    # to zero, the SAME staged program commits with no new Begin or Chunk, and
    # it is the replacement that gets loaded.
    assert "ok=1" in s.cmd_ok("QT motion 0 0")
    heartbeat_until(s, CONN, lambda fr: fr["emu_speed_tenths"] == 0, timeout=30)
    assert control_write(s, CONN, OP_PROG_COMMIT, bytes([PROG_COMMIT_LOAD_ONLY])) == 0
    loaded = read_prog(s, CONN, 43)
    assert loaded["program"]["name"] == OTHER[0].decode() and loaded["running"] is False, loaded
    assert [(i["duration"], i["speed"]) for i in loaded["program"]["intervals"]] == [
        (d, spd / 10) for d, spd, _, _ in OTHER[1]
    ], loaded
    m = qt_fields(s.cmd_ok("QT ble_user_metrics"))
    assert (int(m["weight"]), int(m["vest"])) == (250, 20), m  # the staged weight lands with its commit
    s.cmd_ok("QT executor_hold 0")
    s.stop_pacer()


def test_a_load_does_not_touch_a_belt_moving_by_hand(qemu):
    """A belt driven with NO program (an FTMS peer's manual run) keeps moving
    through a load: a load replaces the program, and there is none."""
    s = armed(qemu)
    _ftms_drives_at_3(s)
    idx0 = next_audit(s)

    assert stage_program(s, CONN, *OTHER, action=PROG_COMMIT_LOAD_ONLY) == 0
    s.cmd_ok("QT ble_tick")
    beat(s, CONN)

    f = frame(s, CONN)
    assert f["mode"] == MODE_EMULATE and f["emu_speed_tenths"] == 30, f
    assert not f["flags"] & FLAG_RUNNING, f
    hw = s.state()
    assert hw["mode"] == "EMULATING" and hw["speed"] == 30 and hw["relay"] == 1, hw
    s.assert_no_audit(
        lambda t: t.startswith(("relay_cmd_off", "emergency", "hold_zero")),
        since=idx0,
        label="a load over a hand-driven belt",
    )
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def set_emulate(s, conn: int, body: bytes) -> int:
    return control_write(s, conn, OP_SET_EMULATE, body)


def test_set_emulate_on_enters_emulate_at_zero(qemu):
    s = armed(qemu)
    idx0 = next_audit(s)
    tx0 = len(s.tx_bytes())
    assert set_emulate(s, CONN, b"\x01") == 0
    wait_beating(s, CONN, lambda: "relay_cmd_on" in texts_since(s, idx0), "relay_cmd_on")
    wire_wait(s, CONN, b"[hmph:0]", offset=tx0)
    f, _ = wait_driving(s, CONN, 0, "emulate at zero")
    assert f["mode"] == MODE_EMULATE and f["flags"] & FLAG_RELAY, f
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:]), nonzero_speed_frames(s.tx_bytes()[tx0:])
    s.stop_pacer()


def test_set_emulate_on_is_refused_while_a_program_owns_the_belt(qemu):
    s = armed(qemu)
    stage_and_start_program(s, CONN, *ONE_INTERVAL)
    wait_driving(s, CONN, 30, "the program at 3.0 mph")
    before = frame(s, CONN)
    assert before["flags"] & FLAG_RUNNING, f"precondition: the program is not running: {before!r}"
    assert "owns=1" in s.cmd_ok("QT program_owner"), "precondition: the program does not own the belt"
    # The occupied lease's refusal, `Reject::NotOwner`, and nothing else: a
    # malformed write or an auth failure is a different code.
    st = set_emulate(s, CONN, b"\x01")
    assert st == ATT_ERR_NOT_OWNER, f"SetEmulate(on) over a running program: ATT {st:#x}, want 0x81"
    f, _ = assert_driving_now(s, CONN, 30, "the program after the refused SetEmulate")
    assert f["flags"] & FLAG_RUNNING, f
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


def test_set_emulate_off_stops_a_running_program_and_hands_the_belt_back(qemu):
    s = armed(qemu)
    stage_and_start_program(s, CONN, *ONE_INTERVAL)
    wait_driving(s, CONN, 30, "the program at 3.0 mph")
    assert set_emulate(s, CONN, b"\x00") == 0
    f = frame(s, CONN)
    assert not f["flags"] & FLAG_RUNNING, f"SetEmulate(off) left the program running: {f!r}"
    assert f["emu_speed_tenths"] == 0, f
    wait_qtstate_mode(s, "PROXY")
    # Off in proxy is the same stop path, already done: accepted, no motion.
    idx0 = next_audit(s)
    assert set_emulate(s, CONN, b"\x00") == 0
    assert s.state()["mode"] == "PROXY"
    assert "relay_cmd_on" not in texts_since(s, idx0), texts_since(s, idx0)
    s.stop_pacer()


def test_set_emulate_rejects_a_malformed_body_and_changes_nothing(qemu):
    s = armed(qemu)
    idx0 = next_audit(s)
    for bad in (b"", b"\x07", b"\x01\x00"):
        st = set_emulate(s, CONN, bad)
        assert st == ATT_ERR_BAD_FORMAT, (bad, st)
    wait_guest_time_delta(s, 1_000_000, timeout=120)
    assert s.state()["mode"] == "PROXY", "a refused SetEmulate changed the mode"
    assert "relay_cmd_on" not in texts_since(s, idx0), texts_since(s, idx0)
    s.stop_pacer()
