"""Belt-safety proof over BLE: a program put on the board by a Treddy peer RUNS.

The BLE twin of `test_program.py` (HTTP). Same claims, driven through the
Treddy GATT service (`CMD_CONTROL` / `CMD_STOP_PAUSE`) and the FTMS Control
Point, and observed through the 44 B STATE_NOTIFY frame, QTSTATE, the audit
ring, the motor wire and BULK_STREAM. No NIC, no HTTP: `blec.boot(qemu)`.

The board's app deadman lease needs a Treddy HEARTBEAT about every second
while a program runs, or the belt safety-pauses after 4 s of GUEST time. Every
wait below that can outlast that therefore heartbeats while it waits
(`wire_wait`, `hold_guest`, `blec.heartbeat_until`); a wait that did not would
be testing the deadman, not the claim.

There is no `time.sleep(n)` standing in for a fact. Guest time lags wall time
under QEMU, so waits are on guest-observed facts: the wire, an audit event, a
STATE_NOTIFY field, or the controller's own monotonic clock (`t_us`).
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
import synth  # noqa: E402
import blec  # noqa: E402
from blec import (  # noqa: E402
    ATT_ERR_BAD_FORMAT,
    ATT_ERR_INHIBITED,
    ATT_ERR_NOT_OWNER,
    ATT_ERR_REFUSED,
    ATT_ERR_CONSOLE_HAS_BELT,
    ATT_ERR_NO_PAUSED_PROG,
    CHAR_CMD_CONTROL,
    FLAG_COMPLETED,
    FLAG_CONSOLE_FRESH,
    FLAG_LAST_RUN_PENDING,
    FLAG_MANUAL,
    FLAG_PAUSED,
    FLAG_RUNNING,
    INTERVAL_OP_ADJUST_DURATION,
    INTERVAL_OP_EXTEND,
    INTERVAL_OP_PREV,
    INTERVAL_OP_SKIP,
    INTERVAL_OP_START_LOADED,
    OP_HEARTBEAT,
    OP_PAUSE,
    OP_PROG_BEGIN,
    OP_PROG_COMMIT,
    OP_RESET_FAULT,
    OP_RESUME,
    OP_STOP,
    PACER_INTERVAL,
    PROG_COMMIT_LOAD_ONLY,
    assert_emulate_entry_completed,
    ble_cp,
    boot,
    control_write,
    frame,
    gatt_write,
    heartbeat_until,
    interval_op,
    next_audit,
    prog_epoch,
    quick_start,
    race_report,
    raced_at,
    read_last_run,
    read_prog,
    set_incline,
    set_speed,
    stage_and_start_program,
    stage_program,
    stop_op,
)

CONN = 1

# Durations are the engine's MIN_DURATION (10 s): the board clamps shorter
# ones UP, and a test must not assert against a program it did not send.
# Wire form is (duration_s, speed_tenths, incline_half, name).
PROGRAM = [
    (10, 10, 0, b"Warmup"),
    (10, 40, 4, b"Push"),
    (600, 20, 0, b"Cooldown"),
]
PROGRAM_NAME = b"QEMU Intervals"
ONE_INTERVAL = [(10, 10, 0, b"Only")]
ONE_INTERVAL_NAME = b"QEMU One Interval"

# hmph is mph*100 in uppercase hex: the wire encoding the motor sees.
WIRE = {1.0: b"[hmph:64]", 4.0: b"[hmph:190]", 2.0: b"[hmph:C8]"}


def start_program(s, intervals=PROGRAM, name=PROGRAM_NAME) -> None:
    stage_and_start_program(s, CONN, name, intervals)


def beat(s) -> None:
    blec.beat(s, CONN)


def st(s) -> dict:
    return frame(s, CONN)


def prog(s, req_id: int = 50) -> dict:
    return read_prog(s, CONN, req_id)


def wire_wait(s, needle: bytes, timeout: float = 60.0, offset: int = 0) -> None:
    blec.wire_wait(s, CONN, needle, timeout, offset)


def hold_guest(s, delta_s: float, timeout: float = 90.0) -> None:
    blec.hold_guest(s, CONN, delta_s, timeout)


def wait_frame(s, predicate, what: str, timeout: float = 90.0) -> dict:
    try:
        return heartbeat_until(s, CONN, predicate, timeout=timeout)
    except AssertionError as e:
        raise AssertionError(f"never observed {what}: {e}") from None


def test_a_ble_program_is_stored_and_echoed(qemu):
    s = boot(qemu)

    empty = prog(s)
    assert empty["program"] is None and empty["running"] is False, empty

    assert stage_program(s, CONN, PROGRAM_NAME, PROGRAM, PROG_COMMIT_LOAD_ONLY) == 0
    body = prog(s, 51)
    for k in (
        "type",
        "program",
        "running",
        "paused",
        "completed",
        "current_interval",
        "interval_elapsed",
        "total_elapsed",
        "total_duration",
    ):
        assert k in body, f"{k} missing from {body}"
    assert body["type"] == "program"
    assert body["running"] is False
    assert body["total_duration"] == 620, body
    assert [iv["name"] for iv in body["program"]["intervals"]] == ["Warmup", "Push", "Cooldown"]
    assert body["program"]["intervals"][1]["speed"] == 4.0
    assert body["program"]["intervals"][1]["incline"] == 2.0

    # It SURVIVES: a later read, with no client state, returns the same thing.
    assert prog(s, 52)["program"] == body["program"]
    s.stop_pacer()


def test_starting_a_program_drives_a_real_relay_transfer_and_enters_at_zero(qemu):
    s = boot(qemu)

    state = s.state()
    assert state["mode"] == "PROXY" and not state["relay"], state

    n0 = len(s.audit_events())
    tx0 = len(s.tx_bytes())

    # ONE commit loads and starts. After this the tablet only heartbeats.
    start_program(s)
    assert st(s)["flags"] & FLAG_RUNNING
    assert st(s)["cur_iv"] == 0

    # THE CLAIM: the program drove a real transfer through the same safety path
    # a manual command uses.
    s.wait_audit("relay_cmd_on", since=n0, timeout=30)
    s.wait_audit("tx_enable_on", since=n0, timeout=5)

    # ...and PLAN entry step 6 holds even though interval 0 commands 1.0 mph:
    # the FIRST thing the motor is told after the bridge moves is zero.
    wire_wait(s, b"[hmph:0]", timeout=20, offset=tx0)
    wire_wait(s, b"[inc:0]", timeout=20, offset=tx0)
    wire = s.tx_bytes()[tx0:]
    first_speed = wire.index(b"[hmph:")
    assert wire[first_speed : first_speed + len(b"[hmph:0]")] == b"[hmph:0]", (
        "the first speed frame after entry was not zero: " f"{wire[first_speed:first_speed + 24]!r}"
    )

    # Only THEN does the program's own speed reach the wire.
    wire_wait(s, WIRE[1.0], timeout=30, offset=tx0)
    s.stop_pacer()


def test_failed_start_is_rolled_back_and_does_not_strand_the_executor_lease(qemu):
    """A safety refusal is a failed transaction, not a running workout."""
    s = boot(qemu)
    s.cmd_ok("QT tread 0")

    status = stage_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert status == ATT_ERR_REFUSED, f"a Start with the tread poles open: {status:#x}"
    loaded = prog(s)
    assert loaded["program"]["name"] == PROGRAM_NAME.decode(), loaded
    assert loaded["running"] is False and loaded["paused"] is False, loaded
    assert not (st(s)["flags"] & FLAG_RUNNING)

    # Restore health and prove the failed transaction did not leave the
    # executor owning the lease. A positive-speed app command with nothing
    # running replaces the loaded program with a 60-Min Manual run and STARTS
    # it: success means there is no hidden owner to fight.
    s.cmd_ok("QT tread 1")
    assert set_speed(s, CONN, 20) == 0
    wire_wait(s, WIRE[2.0], timeout=45)
    s.stop_pacer()


def test_start_ownership_conflict_cleans_attempted_executor_identity(qemu):
    # The peer's manual lease, taken by an INCLINE: a positive speed with
    # nothing running starts a 60-Min Manual program instead, and an incline is
    # the command that still takes the manual lease. Heartbeats keep that 4 s
    # lease alive, as the tablet's do, so it still holds the belt at Start.
    s = boot(qemu)
    n_manual = len(s.audit_events())
    assert set_incline(s, CONN, 4) == 0  # 2.0 %
    wire_wait(s, b"[inc:4]", timeout=45)
    assert stage_program(s, CONN, PROGRAM_NAME, PROGRAM, PROG_COMMIT_LOAD_ONLY) == 0
    assert not (st(s)["flags"] & FLAG_RUNNING)

    beat(s)
    assert interval_op(s, CONN, INTERVAL_OP_START_LOADED) == ATT_ERR_NOT_OWNER
    owner = s.cmd_ok("QT program_owner")
    assert "generation=1" in owner, owner
    assert "current=0" in owner and "active=0" in owner and "owns=0" in owner, owner
    assert s.state()["incline"] == 4, s.state()

    # Stop releases the unrelated manual owner: the belt is HELD at zero. A new
    # explicit Start must mint generation 2 (never reuse the cleaned
    # generation 1) and then succeed.
    assert stop_op(s, CONN, OP_STOP) == 0
    s.wait_audit("hold_zero:", since=n_manual, timeout=45, prefix=True)
    assert interval_op(s, CONN, INTERVAL_OP_START_LOADED) == 0
    owner = s.cmd_ok("QT program_owner")
    assert "generation=2" in owner, owner
    assert "current=1" in owner and "active=1" in owner and "owns=1" in owner, owner
    s.stop_pacer()


def test_intervals_advance_on_the_guest_clock_with_no_client(qemu):
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    tx0 = len(s.tx_bytes())

    # Warmup is 10 s of GUEST time. The peer sends nothing but heartbeats: the
    # advance is the executor's own doing.
    after = wait_frame(s, lambda f: f["cur_iv"] == 1, "the advance to interval 1")
    assert after["flags"] & FLAG_RUNNING and not (after["flags"] & FLAG_COMPLETED)
    assert after["total_elapsed_s"] >= 10, after

    # The belt followed: 4.0 mph is on the wire and in the controller.
    wire_wait(s, WIRE[4.0], timeout=60, offset=tx0)
    state = s.state()
    assert state["speed"] == 40 and state["incline"] == 4, state
    assert state["mode"] == "EMULATING", state
    s.stop_pacer()


def test_pause_holds_the_program_and_zeroes_the_belt_then_resume_restores_it(qemu):
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)

    assert stop_op(s, CONN, OP_PAUSE) == 0
    f = st(s)
    assert f["flags"] & FLAG_PAUSED, f
    held = f["total_elapsed_s"]

    # Pause zeroes SPEED and leaves incline.
    assert s.state()["speed"] == 0

    # Let the GUEST advance 6 s of its own clock. The program clock must not move.
    hold_guest(s, 6)
    f = st(s)
    assert f["flags"] & FLAG_PAUSED
    assert f["total_elapsed_s"] == held, f"a paused program advanced from {held} to {f['total_elapsed_s']}"
    assert f["cur_iv"] == 0, f

    tx0 = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_RESUME) == 0
    assert not (st(s)["flags"] & FLAG_PAUSED)
    # Resume re-commands the current interval.
    wire_wait(s, WIRE[1.0], timeout=60, offset=tx0)
    s.stop_pacer()


def test_pause_of_stopped_program_is_a_semantic_noop(qemu):
    s = boot(qemu)
    assert stage_program(s, CONN, PROGRAM_NAME, PROGRAM, PROG_COMMIT_LOAD_ONLY) == 0
    assert stop_op(s, CONN, OP_PAUSE) == 0
    f = st(s)
    assert not (f["flags"] & FLAG_RUNNING) and not (f["flags"] & FLAG_PAUSED), f
    s.stop_pacer()


def test_rejected_pause_does_not_publish_paused_while_motion_remains_nonzero(qemu):
    """Isolate the pre-executor-sync interlock window deterministically.

    Production sets this sticky bit during ownership loss and the 1 s executor
    consumes it later. The test-image command sets only that application gate,
    intentionally preserving the nonzero controller command so this asserts
    the stronger atomicity property: a rejected zero can never commit Pause.
    """
    s = boot(qemu)
    start_program(s)
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    wire_wait(s, WIRE[1.0], timeout=60)
    s.cmd_ok("QT executor_inhibit 1")

    # Hold for more than one complete executor tick. QTOK is emitted only after
    # the shim has set the hold while owning and then releasing the program
    # lock; no already-in-flight tick may mutate program state after that.
    hold_guest(s, 2)
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    held = s.state()
    assert held["speed"] == 10 and held["mode"] == "EMULATING", held

    assert stop_op(s, CONN, OP_PAUSE) == ATT_ERR_INHIBITED
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    belt = s.state()
    assert belt["speed"] == 10 and belt["mode"] == "EMULATING", belt
    s.cmd_ok("QT executor_inhibit 0")
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


def test_failed_resume_stays_paused_and_does_not_strand_the_executor_lease(qemu):
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    assert stop_op(s, CONN, OP_PAUSE) == 0
    f = st(s)
    assert f["flags"] & FLAG_PAUSED, f
    held = f["total_elapsed_s"]

    # Physical takeover makes the executor inhibit sticky and releases its
    # controller lease. Then make relay feedback unqualified for recovery.
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", timeout=20)
    s.cmd_ok("QT k1 closed")
    assert stop_op(s, CONN, OP_RESUME) == ATT_ERR_REFUSED
    after = st(s)
    assert after["flags"] & FLAG_RUNNING and after["flags"] & FLAG_PAUSED, after
    assert after["total_elapsed_s"] == held, (held, after)

    # Restore health. The BOTH_CLOSED sample latched a fault, and a motion
    # command never acknowledges one (ResetFault is the only path). The failed
    # Resume left no delayed executor acquisition behind: the program owner is
    # visible directly, before the reset below could release one.
    s.cmd_ok("QT k1 auto")
    healthy_from = next_audit(s)
    s.set_pacer_payload(synth.console_cycle_bytes(0, 0))
    s.wait_audit("complete_console_frame", since=healthy_from, timeout=20)
    owner = s.cmd_ok("QT program_owner")
    assert "owns=0" in owner, owner
    # A console press paused this program (on top of the user's pause), so the
    # belt is the person's on the console: an app speed does NOT resume it. It
    # is refused before any entry, with an answer that says so, and takes no
    # lease.
    request_from = next_audit(s)
    assert set_speed(s, CONN, 20) == ATT_ERR_CONSOLE_HAS_BELT
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:"),
        since=request_from,
        label="an app speed after a console takeover",
    )
    assert "owns=0" in s.cmd_ok("QT program_owner")

    assert stop_op(s, CONN, OP_RESET_FAULT) == 0
    # ResetFault clears the latch only. The console's claim on the belt (the
    # sticky executor inhibit) outlives it, so a speed is STILL refused until
    # an explicit Resume takes the belt back (no Stop needed).
    assert set_speed(s, CONN, 20) == ATT_ERR_CONSOLE_HAS_BELT
    assert stop_op(s, CONN, OP_RESUME) == 0
    assert not (st(s)["flags"] & FLAG_PAUSED)
    assert set_speed(s, CONN, 20) == 0
    wire_wait(s, WIRE[2.0], timeout=45)
    s.stop_pacer()


def test_skip_advances_immediately_and_the_belt_follows(qemu):
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    tx0 = len(s.tx_bytes())

    assert interval_op(s, CONN, INTERVAL_OP_SKIP) == 0
    f = st(s)
    assert f["cur_iv"] == 1, f
    assert f["iv_elapsed_s"] == 0, f
    # PROGRAM TIME IS REAL TIME (Pi parity): skip truncates Warmup to the time
    # it actually ran rather than jumping the clock to its planned 10 s.
    ran = prog(s)["program"]["intervals"][0]["duration"]
    assert 1 <= ran <= 10, ran
    assert f["total_elapsed_s"] == ran, f
    assert f["total_duration_s"] == 620 - (10 - ran), f

    wire_wait(s, WIRE[4.0], timeout=60, offset=tx0)

    # And back again.
    assert interval_op(s, CONN, INTERVAL_OP_PREV) == 0
    f = st(s)
    assert f["cur_iv"] == 0, f
    assert f["total_elapsed_s"] == 0, f
    s.stop_pacer()


def test_skip_and_prev_while_paused_only_reposition_and_keep_the_belt_at_zero(qemu):
    """Sweep H2: Next/Prev on a PAUSED program must not command the next interval.

    Before the fix `ProgramState::skip` returned the new interval's motion and
    the executor (which keeps its lease at zero through a pause) commanded it:
    the belt ran at 4.0 mph while the program, and the app, said paused.
    """
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    assert stop_op(s, CONN, OP_PAUSE) == 0
    wire_wait(s, b"[hmph:0]", timeout=30, offset=len(s.tx_bytes()))
    tx0 = len(s.tx_bytes())

    assert interval_op(s, CONN, INTERVAL_OP_SKIP) == 0
    f = st(s)
    assert f["cur_iv"] == 1 and f["flags"] & FLAG_PAUSED, f
    # Truncated to the Warmup actually run before the pause (Pi parity).
    ran = prog(s)["program"]["intervals"][0]["duration"]
    assert f["flags"] & FLAG_RUNNING and 1 <= ran <= 10 and f["total_elapsed_s"] == ran, (f, ran)
    assert s.state()["speed"] == 0, f"skip while paused moved the belt: {s.state()}"

    # Prev while paused: same rule, back to interval 0, belt still at zero.
    assert interval_op(s, CONN, INTERVAL_OP_PREV) == 0
    f = st(s)
    assert f["cur_iv"] == 0 and f["flags"] & FLAG_PAUSED, f
    assert s.state()["speed"] == 0, f"prev while paused moved the belt: {s.state()}"

    # Two guest seconds of emulate cycles: nothing but zero speed on the wire.
    hold_guest(s, 2)
    wire = s.tx_bytes()[tx0:]
    assert b"[hmph:0]" in wire, wire[-200:]
    for mph, wire_frame in WIRE.items():
        assert wire_frame not in wire, f"{mph} mph reached the motor while paused"

    # Skip again, then Resume: the interval skipped TO is what resumes.
    assert interval_op(s, CONN, INTERVAL_OP_SKIP) == 0
    assert st(s)["cur_iv"] == 1
    tx1 = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_RESUME) == 0
    assert not (st(s)["flags"] & FLAG_PAUSED)
    wire_wait(s, WIRE[4.0], timeout=60, offset=tx1)
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


def test_pause_of_a_treddy_manual_run_holds_zero_while_the_app_is_connected(qemu):
    """Sweep H1, after WP-A: the app's Stop button sends `/api/program/pause`.

    An app speed with nothing running is a 60-Min Manual PROGRAM now (the Pi's
    `ensure_manual`), so the app's Stop pauses it. The connected /ws client
    renews the run's deadman every second; that must keep the PAUSED run
    paused, never bring the belt back.
    """
    # BLE: the app's Stop is a CMD_STOP_PAUSE Pause; the peer's Treddy
    # heartbeats stand in for the /ws client that renewed the deadman.
    s = boot(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, b"[hmph:12C]", timeout=60)
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and f["flags"] & FLAG_MANUAL, f
    run = prog(s)
    assert run["running"] is True and run["program"]["manual"] is True, run
    assert run["program"]["name"] == "60-Min Manual", run

    tx0 = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_PAUSE) == 0
    assert st(s)["flags"] & FLAG_PAUSED
    assert s.state()["speed"] == 0, f"pause left a manual belt running: {s.state()}"
    wire_wait(s, b"[hmph:0]", timeout=30, offset=tx0)

    hold_guest(s, 5)
    after_zero = s.tx_bytes()[tx0:]
    first_zero = after_zero.index(b"[hmph:0]")
    assert b"[hmph:12C]" not in after_zero[first_zero:], "3.0 mph came back after the pause"
    assert s.state()["speed"] == 0, s.state()
    assert st(s)["flags"] & FLAG_PAUSED
    s.stop_pacer()


def test_pause_with_no_program_stops_a_ble_belt(qemu):
    """Sweep H1: with NO program, pause stops the belt exactly as Stop does
    (Pi parity: `_apply_pause_toggle` always sends `_hw_set_speed(0)`). The
    one manual belt with no program left is a BLE peer's (an FTMS write never
    creates a program)."""
    s = boot(qemu)
    op, res = ble_cp(s, CONN, 0x02, 0xE3, 0x01)  # Set Target Speed 3.0 mph
    assert res == 1, (op, res)
    wire_wait(s, b"[hmph:12C]", timeout=60)
    assert not (st(s)["flags"] & FLAG_RUNNING)

    tx0 = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_PAUSE) == 0
    assert s.state()["speed"] == 0, f"pause left a manual belt running: {s.state()}"
    wire_wait(s, b"[hmph:0]", timeout=30, offset=tx0)
    s.stop_pacer()


def test_stop_ends_the_program_zeroes_the_belt_and_returns_the_lease(qemu):
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)

    # While a program owns the belt, an app speed OVERRIDES the interval under
    # the executor's own lease (Pi parity: `_apply_speed` sets the hardware
    # speed and the next boundary replaces it). It neither fights for the
    # lease nor cycles the relay.
    n_override = len(s.audit_events())
    assert set_speed(s, CONN, 70) == 0
    wire_wait(s, b"[hmph:2BC]", timeout=60)
    assert st(s)["flags"] & FLAG_RUNNING
    s.assert_no_audit(
        lambda t: t.startswith("emergency:") or t.startswith("relay_cmd"),
        since=n_override,
        label="an app speed over a running program",
    )

    n0 = len(s.audit_events())
    assert stop_op(s, CONN, OP_STOP) == 0
    assert not (st(s)["flags"] & FLAG_RUNNING)

    # The belt is HELD at zero in emulate and ownership was released. It is NOT
    # handed back to the console, whose own last setpoint would restart it
    # (safety sweep H4): only a console press does that.
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=30)
    state = s.state()
    assert state["speed"] == 0 and state["mode"] == "EMULATING", state
    assert state["relay"], state
    s.assert_no_audit(lambda t: t.startswith("relay_cmd_off"), since=n0, label="after Stop")

    # THE LEASE REALLY CAME BACK: a manual command works again. Without
    # `control::release` the executor's NoDeadline lease would be held forever
    # and the device would be unusable after one workout.
    assert set_speed(s, CONN, 20) == 0
    s.stop_pacer()


def _end_then_start_in_one_hold(qemu, kind):
    """A program ends and a new one starts with no scheduler gap between.

    Since the hand-back hold (safety sweep H4) ending a program holds the belt
    at zero in EMULATING rather than starting a normal exit, so there is no
    exit in flight to wait for and nothing to race: the Start takes the held
    belt directly, without a relay transfer, under a fresh executor lease.
    """
    # BLE: `QT ble_program_exit_race` does the end and the restart in ONE
    # program->guarded hold, the restart through the Treddy entry path.
    s = boot(qemu)
    start_program(s, ONE_INTERVAL, ONE_INTERVAL_NAME)
    wire_wait(s, WIRE[1.0], timeout=60)

    n0 = len(s.audit_events())
    race = s.cmd_ok(f"QT ble_program_exit_race {kind}")
    assert "exit_ok=1" in race and "before=EMULATING" in race, race
    assert "after=EMULATING" in race, race
    assert "start_ok=1" in race and "running=1" in race and "paused=0" in race, race
    assert "owns=1" in race, race
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=15)
    s.assert_no_audit(
        lambda text: text.startswith("emergency:") or text.startswith("relay_cmd"),
        since=n0,
        label="ending a program and starting the next",
    )
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    tx0 = len(s.tx_bytes())
    wire_wait(s, WIRE[1.0], timeout=60, offset=tx0)
    s.stop_pacer()


def test_stop_then_immediate_start_takes_the_held_belt(qemu):
    _end_then_start_in_one_hold(qemu, "stop")


def test_natural_completion_then_immediate_start_takes_the_held_belt(qemu):
    _end_then_start_in_one_hold(qemu, "finish")


def test_zero_then_motion_start_may_continue_through_legitimate_entry_phase(qemu):
    """Reject normal EXIT phases without confusing them with safe ENTRY."""
    s = boot(qemu)
    start_program(s, ONE_INTERVAL, ONE_INTERVAL_NAME)
    wire_wait(s, WIRE[1.0], timeout=60)

    # Keep ProgramState running while a hardware permission loss returns the
    # controller to Proxy. The fresh Start now prepares zero-then-motion:
    # command one begins entry, command two arrives in EntryWaitGap.
    s.cmd_ok("QT executor_inhibit 1")
    s.cmd_ok("QT tread 0")
    s.wait_audit("emergency:tread_not_ok", timeout=30)
    healthy_from = next_audit(s)
    s.cmd_ok("QT tread 1")
    s.wait_audit("complete_console_frame", since=healthy_from, timeout=30)

    n0 = len(s.audit_events())
    assert interval_op(s, CONN, INTERVAL_OP_START_LOADED) == 0
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    s.cmd_ok("QT executor_inhibit 0")
    assert_emulate_entry_completed(s, since=n0)
    wire_wait(s, WIRE[1.0], timeout=45)
    assert "owns=1" in s.cmd_ok("QT program_owner")
    s.stop_pacer()


def _verb_after_non_console_safety_stop(qemu, verb: str):
    """Sweep L2: a safety stop that is NOT a console takeover leaves the sticky
    inhibit clear until the executor's next 1 s tick notices the lost lease.

    `executor_hold` freezes that tick WITHOUT setting the inhibit (unlike
    `executor_inhibit 1`, which closes exactly the window under test), so the
    window is deterministic rather than a <=1 s race.
    """
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)

    s.cmd_ok("QT executor_hold 1")
    s.cmd_ok("QT tread 0")
    s.wait_audit("emergency:tread_not_ok", timeout=30)
    s.cmd_ok("QT tread 1")
    s.wait_audit("complete_console_frame", since=next_audit(s), timeout=30)
    before = s.cmd_ok("QT program_owner")
    assert "owns=0" in before, before
    assert not (st(s)["flags"] & FLAG_PAUSED), "the tick ran; the window is already closed"

    since, tx0 = next_audit(s), len(s.tx_bytes())
    if verb == "skip":
        interval_op(s, CONN, INTERVAL_OP_SKIP)
    else:
        stop_op(s, CONN, OP_STOP)

    # Synchronous guest state: the write has returned, so any acquisition it
    # made is already visible here.
    owner = s.cmd_ok("QT program_owner")
    assert "owns=0" in owner, (
        f"{verb} minted a NEW executor lease after a tread_not_ok stop, with no "
        f"explicit Start/Resume: {owner}"
    )
    state = s.state()
    assert state["mode"] == "PROXY" and not state["relay"], state
    s.wait_audit("complete_console_frame", since=next_audit(s), timeout=30)
    after = [t for i, t in s.audit_events() if i >= since]
    assert not any(t.startswith("lease_acquired:") for t in after), after
    assert "relay_cmd_on" not in after and "tx_enable_on" not in after, after
    assert WIRE[4.0] not in s.tx_bytes()[tx0:]

    # Release the tick: it now sees the loss and pauses for an explicit resume.
    s.cmd_ok("QT executor_hold 0")
    if verb != "stop":
        wait_frame(s, lambda f: f["flags"] & FLAG_PAUSED, "the safety pause after the hold")
    s.stop_pacer()


def test_skip_after_a_non_console_safety_stop_does_not_reacquire_the_belt(qemu):
    """Skip would command the NEXT interval's speed: the belt restarted at
    4 mph after a TREAD_OK dip, and the program then carried on unattended
    under a NoDeadline lease, never safety-paused."""
    _verb_after_non_console_safety_stop(qemu, "skip")


def test_stop_after_a_non_console_safety_stop_does_not_start_a_relay_transfer(qemu):
    """Stop's zero plan minted a lease and started a relay transfer at 0 mph
    for a belt this device no longer drives."""
    _verb_after_non_console_safety_stop(qemu, "stop")


def test_repeated_manual_commands_do_not_cycle_the_relay(qemu):
    """Regression: the per-request identity mint was a relay cycle per request.

    `SafetyController::connect` emergency-stops when a NEW generation arrives
    for a connection that already owns the lease (`owner_superseded`). The old
    handler minted one per request, so the SECOND `POST /api/speed` dropped the
    relay and re-entered emulate — mid-stride, on a moving treadmill. Only one
    scenario covered the endpoint and it issued one request.
    """
    # BLE: each "POST /api/speed" is a CMD_CONTROL SetSpeed from the same peer.
    s = boot(qemu)

    entry_from = len(s.audit_events())
    assert set_speed(s, CONN, 20) == 0
    s.wait_audit("relay_cmd_on", timeout=30, since=entry_from)
    # Entry BEGAN above; this is where it is proven to have FINISHED.
    assert_emulate_entry_completed(s, since=entry_from)
    wire_wait(s, b"[hmph:C8]", timeout=30)

    n0 = len(s.audit_events())
    for tenths, needle in ((30, b"[hmph:12C]"), (40, b"[hmph:190]"), (50, b"[hmph:1F4]")):
        assert set_speed(s, CONN, tenths) == 0, tenths
        wire_wait(s, needle, timeout=30)

    # THE ASSERTION: no supersede, no emergency, no second transfer.
    s.assert_no_audit(
        lambda t: t.startswith("emergency:"),
        since=n0,
        label="across repeated manual commands",
    )
    s.assert_no_audit(
        lambda t: t == "relay_cmd_on" or t == "relay_cmd_off",
        since=n0,
        label="across repeated manual commands",
    )
    state = s.state()
    assert state["mode"] == "EMULATING" and state["speed"] == 50, state
    s.stop_pacer()


def test_quick_start_runs_a_manual_program(qemu):
    s = boot(qemu)
    assert quick_start(s, CONN, 20, 2, 30) == 0
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and f["flags"] & FLAG_MANUAL, f
    assert f["total_duration_s"] == 1800, f
    body = prog(s)
    assert body["program"]["manual"] is True, body
    assert body["program"]["intervals"][0]["speed"] == 2.0, body

    wire_wait(s, WIRE[2.0], timeout=60)

    # adjust-duration is MANUAL-only on the Pi, and is here too.
    assert interval_op(s, CONN, INTERVAL_OP_ADJUST_DURATION, 300) == 0
    assert st(s)["total_duration_s"] == 2100
    s.stop_pacer()


def test_extend_changes_the_running_interval(qemu):
    s = boot(qemu)
    start_program(s)
    assert interval_op(s, CONN, INTERVAL_OP_EXTEND, 60) == 0
    body = prog(s)
    assert body["program"]["intervals"][0]["duration"] == 70, body
    assert body["total_duration"] == 680, body
    beat(s)

    # Below MIN_DURATION it clamps rather than producing a 0-second interval
    # the tick loop would spin through.
    interval_op(s, CONN, INTERVAL_OP_EXTEND, -3600)
    body = prog(s, 51)
    assert body["program"]["intervals"][0]["duration"] == 10, body
    s.stop_pacer()


def test_program_storage_is_bounded_and_refusal_is_clean(qemu):
    """The C++ tier died of unbounded client-supplied storage. Prove it cannot
    happen here — and that a refusal leaves the loaded program untouched."""
    import struct

    s = boot(qemu)
    assert stage_program(s, CONN, PROGRAM_NAME, PROGRAM, PROG_COMMIT_LOAD_ONLY) == 0
    good = prog(s)["program"]

    def begin(total: int, name: bytes) -> int:
        payload = struct.pack("<BBBBIHHB", 1, OP_PROG_BEGIN, total, 0, 0, 165, 10, len(name)) + name
        return gatt_write(s, CONN, CHAR_CMD_CONTROL, payload)

    # (1) Too many intervals: refused at Begin, not truncated.
    assert begin(30, b"huge") == ATT_ERR_BAD_FORMAT

    # (1b) A Commit with NOTHING staged (the refused Begin staged nothing) is
    # refused, checked before any valid Begin below could be mistaken for it.
    assert gatt_write(s, CONN, CHAR_CMD_CONTROL, struct.pack("<BBB", 9, OP_PROG_COMMIT, 1)) == ATT_ERR_BAD_FORMAT

    # (2) A name longer than the wire allows (MAX_PROG_NAME_LEN = 64) is
    # refused at ADMISSION, before a byte is staged, while the longest legal
    # one is accepted: the bound is exactly 64, not "something small".
    assert begin(1, b"x" * 65) == ATT_ERR_BAD_FORMAT
    assert begin(1, b"y" * 64) == 0

    # (3) Malformed: a Begin whose CRC does not match what is chunked in.
    assert begin(1, b"bad crc") == 0
    chunk = struct.pack("<BBBB", 10, 0x08, 0, 1) + struct.pack("<HBbB", 10, 10, 0, 1) + b"x"
    assert gatt_write(s, CONN, CHAR_CMD_CONTROL, chunk) == 0
    assert gatt_write(s, CONN, CHAR_CMD_CONTROL, struct.pack("<BBB", 11, OP_PROG_COMMIT, 1)) == ATT_ERR_BAD_FORMAT

    # THE LOADED PROGRAM IS UNCHANGED by any of them, and nothing is running.
    assert prog(s, 51)["program"] == good
    assert not (st(s)["flags"] & FLAG_RUNNING)
    s.stop_pacer()


# ---------------------------------------------------------------------------
# A DECLINED START IS ROLLED BACK UNTIL A FRESH EXPLICIT START.
#
# Start is a user-visible transaction. A stale console is an unsafe entry, so
# the commit is refused and leaves the loaded workout stopped. No background
# retry may convert that refusal into motion later; restoring health only
# makes a NEW explicit Start eligible to recover.
# ---------------------------------------------------------------------------


def test_stale_console_start_rolls_back_until_a_fresh_explicit_start(qemu):
    s = boot(qemu)

    # Take the console away. The staleness threshold is 1.5 s of GUEST time, so
    # the wait is on a guest-observed fact (the firmware's own 5 s heartbeat)
    # rather than a wall-clock sleep.
    s.stop_pacer()
    n_lines = len(s.lines())
    s.wait_log(r"heartbeat uptime=", timeout=30, since_line=n_lines)

    idx0 = s.audit_events()[-1][0] if s.audit_events() else 0
    assert stage_program(s, CONN, PROGRAM_NAME, PROGRAM) == ATT_ERR_REFUSED
    f = st(s)
    assert not (f["flags"] & FLAG_RUNNING) and not (f["flags"] & FLAG_PAUSED), f

    # The entry IS refused, and for the reason this test is about.
    rollback = s.wait_audit("emergency:owner_disconnect", timeout=30, since=idx0)
    assert b"[hmph:" not in s.tx_bytes(), "the belt moved with a stale console"
    s.wait_guest_uptime_delta(6, timeout=90)
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:"),
        since=rollback + 1,
        label="after a rejected transactional Start",
    )

    # Restored health is necessary but not sufficient. The fresh explicit
    # Start is the sole event allowed to clear the sticky executor inhibit.
    fresh_from = next_audit(s)
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    # A frame AFTER the restart: an earlier one (since=0) would be satisfied by
    # the pre-outage console and the Start would race the pacer's first byte.
    s.wait_audit("complete_console_frame", since=fresh_from, timeout=30)
    assert interval_op(s, CONN, INTERVAL_OP_START_LOADED) == 0
    assert st(s)["flags"] & FLAG_RUNNING
    wire_wait(s, WIRE[1.0], timeout=45)

    state = s.state()
    assert state["mode"] == "EMULATING", state
    assert state["speed"] == 10, state
    s.stop_pacer()


def test_pause_query_action_is_idempotent_and_syncs_after_safety_takeover(qemu):
    """POST /api/program/pause?action=pause|resume contract:
    - `?action=pause` pauses and stays paused on repeat (never resumes).
    - `?action=resume` resumes and stays running on repeat (never pauses).
    - `?action=bogus` returns 400 (never silently toggles).
    - After a real console takeover zeroes controller motion, `?action=pause`
      returns 200 (`paused: true`) instead of 409 even before the 1 Hz tick.
    """
    # BLE: `?action=pause|resume` are the distinct CMD_STOP_PAUSE ops Pause and
    # Resume. Resume is not a toggle: a second Resume on a running program is
    # refused with ATT_ERR_NO_PAUSED_PROG (never pauses), and an unknown op is
    # ATT_ERR_BAD_FORMAT (the 400). A takeover-synced Pause is accepted (200).
    s = boot(qemu)
    start_program(s)
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    wire_wait(s, WIRE[1.0], timeout=60)

    # Unknown op -> BAD_FORMAT, belt untouched.
    assert stop_op(s, CONN, 0x7F) == ATT_ERR_BAD_FORMAT
    assert s.state()["speed"] == 10

    # Idempotent pause twice -> stays paused
    for _ in range(2):
        assert stop_op(s, CONN, OP_PAUSE) == 0
        f = st(s)
        assert f["flags"] & FLAG_RUNNING and f["flags"] & FLAG_PAUSED, f

    # Resume, then a second Resume: stays running, unpaused.
    assert stop_op(s, CONN, OP_RESUME) == 0
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    assert stop_op(s, CONN, OP_RESUME) == ATT_ERR_NO_PAUSED_PROG
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f

    # Console takeover drops ownership and switches to Proxy -> pause syncs
    # cleanly (accepted, paused).
    s.stop_pacer()
    s.start_pacer(synth.console_cycle_bytes(10, 0), PACER_INTERVAL)
    s.wait_audit("emergency:console_takeover", timeout=30)
    assert stop_op(s, CONN, OP_PAUSE) == 0
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and f["flags"] & FLAG_PAUSED, f

    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


def test_a_completed_ble_program_latches_its_run(qemu):
    """A 2-interval program runs to the end: the board latches the run, flags it
    pending in STATE_NOTIFY and serves it over BULK_STREAM until acknowledged.

    Also the surviving half of test_records.py::
    test_a_completed_program_is_recorded_as_program_complete (Task 7 fix
    round 1): the end reason is the REAL one, `program_complete`, never a
    default, and the latched run is this program's (its CRC) with its own
    elapsed time and distance. The history row the HTTP test also checked
    went with the record store."""
    s = boot(qemu)
    start_program(s, [(3, 20, 0, b"One"), (3, 30, 2, b"Two")], b"Short Run")
    running_crc = st(s)["program_crc16"]
    assert running_crc != 0, st(s)
    # The board clamps each interval to its 10 s minimum.
    done = wait_frame(
        s,
        lambda f: f["flags"] & FLAG_LAST_RUN_PENDING and not (f["flags"] & FLAG_RUNNING),
        "the run to end and latch",
        timeout=120,
    )
    assert done["flags"] & FLAG_LAST_RUN_PENDING
    assert frame(s, CONN)["flags"] & FLAG_LAST_RUN_PENDING
    rec = read_last_run(s, CONN, 60)
    assert rec["end_reason"] == "program_complete", rec
    assert rec["program_crc16"] == running_crc, (running_crc, rec)
    # Two intervals clamped to the 10 s minimum: the run lasted ~20 s.
    assert rec["elapsed_s"] >= 19, rec
    assert rec["distance_mm"] > 0, rec
    s.stop_pacer()


def test_an_idle_load_only_loads(qemu):
    """test_gpx.py::test_an_upload_loads_the_pis_program_and_only_loads, on
    the load every app path makes now (history, workout, GPX: a staged program
    committed LOAD_ONLY). With nothing running a load is THE loaded program,
    not running, and nothing reaches the relay, TX enable or the motor."""
    s = boot(qemu)
    idx0, tx0 = next_audit(s), len(s.tx_bytes())
    assert stage_program(s, CONN, PROGRAM_NAME, PROGRAM, PROG_COMMIT_LOAD_ONLY) == 0
    loaded = prog(s)
    assert loaded["program"]["name"] == PROGRAM_NAME.decode(), loaded
    assert [(i["duration"], i["speed"]) for i in loaded["program"]["intervals"]] == [
        (d, spd / 10) for d, spd, _, _ in PROGRAM
    ], loaded
    assert loaded["running"] is False, loaded
    # A guest second and a half for anything the load set in motion to show.
    blec.wait_guest_time_delta(s, 1_500_000, timeout=120)
    f = st(s)
    assert not f["flags"] & (FLAG_RUNNING | blec.FLAG_RELAY), f
    assert f["mode"] == blec.MODE_PROXY and f["emu_speed_tenths"] == 0, f
    hw = s.state()
    assert hw["mode"] == "PROXY" and hw["relay"] == 0 and hw["tx"] == 0, hw
    s.assert_no_audit(
        lambda t: t.startswith(("relay_cmd", "emergency", "tx_enable", "lease_acquired")),
        since=idx0,
        label="an idle load",
    )
    assert s.tx_bytes()[tx0:] == b"", "an idle load put bytes on the motor wire"
    s.stop_pacer()


def test_a_refused_start_of_the_loaded_program_strands_no_lease_and_can_be_retried(qemu):
    """The surviving half of test_records.py::
    test_history_resume_rolls_back_on_safety_refusal_and_can_be_retried: a
    resume is a Start of the loaded program (INTERVAL_OP_START_LOADED). One
    refused for safety (tread poles open) is a failed transaction: no
    executor identity is left behind, an INCLINE (which takes the manual
    lease, not a program) is accepted at once, and after Stop a fresh Start
    of the same loaded program commits. The history lookup went with the
    record store."""
    s = boot(qemu)
    assert stage_program(s, CONN, PROGRAM_NAME, PROGRAM, PROG_COMMIT_LOAD_ONLY) == 0
    s.cmd_ok("QT tread 0")
    status = interval_op(s, CONN, INTERVAL_OP_START_LOADED)
    assert status == ATT_ERR_REFUSED, f"a Start with the tread poles open: {status:#x}"
    p = prog(s)
    assert p["running"] is False and p["paused"] is False, p
    owner = s.cmd_ok("QT program_owner")
    assert "current=0" in owner and "owns=0" in owner, owner

    s.cmd_ok("QT tread 1")
    assert set_incline(s, CONN, 4) == 0, "manual control is dead after the refused Start"
    wire_wait(s, b"[inc:4]", timeout=45)
    assert "owns=0" in s.cmd_ok("QT program_owner")
    assert stop_op(s, CONN, OP_STOP) == 0
    beat(s)
    assert interval_op(s, CONN, INTERVAL_OP_START_LOADED) == 0, "the retried Start was refused"
    f = wait_frame(s, lambda f: f["flags"] & FLAG_RUNNING, "the retried program running")
    assert f["program_crc16"] != 0, f
    assert "owns=1" in s.cmd_ok("QT program_owner")
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


def raced(s, op):
    return raced_at(s, op)[0]


def no_stale_console(s, since: int, label: str) -> None:
    s.assert_no_audit(
        lambda t: t in ("entry_rejected:console_not_fresh", "emergency:console_stale"),
        since=since,
        label=label,
    )


def test_resume_is_not_refused_by_a_console_frame_stamped_after_the_clock_sample(qemu):
    """The decision time must be sampled UNDER the locks: a console frame the
    serial engine stamps while the write waits for them is newer than an
    earlier reading, its age is negative and `console_is_fresh` rejects it, so a
    perfectly live console refuses the Resume (0x83, `entry_rejected:
    console_not_fresh`)."""
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    assert stop_op(s, CONN, OP_PAUSE) == 0
    since = next_audit(s)
    assert raced(s, lambda: stop_op(s, CONN, OP_RESUME)) == 0
    no_stale_console(s, since, "a Resume with a live console")
    assert not (st(s)["flags"] & FLAG_PAUSED)
    s.stop_pacer()


def test_start_is_not_refused_by_a_console_frame_stamped_after_the_clock_sample(qemu):
    """Same window as the Resume test, on the Start path (a fresh entry from
    Proxy through CMD_CONTROL)."""
    s = boot(qemu)
    since = next_audit(s)
    assert raced(s, lambda: set_speed(s, CONN, 20)) == 0
    no_stale_console(s, since, "a Start with a live console")
    wire_wait(s, WIRE[2.0], timeout=45)
    s.stop_pacer()


def test_reset_fault_is_not_refused_by_a_console_frame_stamped_after_the_clock_sample(qemu):
    """ResetFault is gated on a fresh console too (`fault_clear_refused:
    console_not_fresh`), so it has the same clock-sample-before-lock window."""
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    s.cmd_ok("QT k1 closed")
    s.wait_audit("emergency:", timeout=20, prefix=True)
    assert s.state()["fault"], s.state()
    healthy_from = next_audit(s)
    s.cmd_ok("QT k1 auto")
    s.wait_audit("complete_console_frame", since=healthy_from, timeout=20)

    assert raced(s, lambda: stop_op(s, CONN, OP_RESET_FAULT)) == 0
    assert not s.state()["fault"], s.state()
    s.stop_pacer()


def test_heartbeat_does_not_emergency_stop_a_running_belt_on_a_newer_console_frame(qemu):
    """A heartbeat decides with a clock reading too. In EMULATING every timed
    controller input first enforces the safety deadlines, and a reading older
    than the last console frame has a negative age: `console_stale`, an
    emergency stop of a belt whose console is alive."""
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    since = next_audit(s)
    assert raced(s, lambda: control_write(s, CONN, OP_HEARTBEAT)) == 0
    no_stale_console(s, since, "a heartbeat with a live console")
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    assert s.state()["speed"] == 10, s.state()
    s.stop_pacer()


def test_skip_does_not_emergency_stop_a_running_belt_on_a_newer_console_frame(qemu):
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    since = next_audit(s)
    assert raced(s, lambda: interval_op(s, CONN, INTERVAL_OP_SKIP)) == 0
    no_stale_console(s, since, "a Skip with a live console")
    f = st(s)
    assert f["cur_iv"] == 1 and f["flags"] & FLAG_RUNNING, f
    s.stop_pacer()


def test_ftms_stop_hands_the_belt_back_on_a_newer_console_frame(qemu):
    """FTMS Stop (`stop_the_belt`) must take the same post-lock reading: with a
    stale one the zero command hits `console_stale` and is an emergency stop
    instead of the normal hold-at-zero hand-back."""
    s = boot(qemu)
    start_program(s)
    wire_wait(s, WIRE[1.0], timeout=60)
    since = next_audit(s)
    op, res = raced(s, lambda: ble_cp(s, CONN, 0x08, 0x01))
    assert (op, res) == (0x08, 1), (op, res)
    s.wait_audit("hold_zero:owner_disconnect", since=since, timeout=30)
    no_stale_console(s, since, "an FTMS Stop with a live console")
    s.stop_pacer()


def test_state_notify_reports_a_live_console_fresh_on_a_frame_stamped_after_the_clock_sample(qemu):
    """STATE_NOTIFY's FLAG_CONSOLE_FRESH (bd precor-9_3x-2bxg) is the
    controller's `console_is_fresh`, so its clock reading has the same window
    (precor-9_3x-7cw9): a console frame stamped while the read waits for
    `guarded` is newer than a reading taken before it, its age is negative,
    and a live console would flicker to "disconnected" in the app."""
    s = boot(qemu)
    f = raced(s, lambda: st(s))
    assert f["flags"] & FLAG_CONSOLE_FRESH, f
    s.stop_pacer()


# One long interval: the program clock reads in whole seconds and the epoch
# probe must not be clamped by an interval ending.
LONG = [(600, 10, 0, b"Long")]
LONG_NAME = b"QEMU Long"


def test_a_start_s_program_clock_does_not_include_the_wait_for_the_safety_lock(qemu):
    """Program time and decision time are two readings (precor-9_3x-7cw9 R4-1).
    The program clock starts at the reading taken once the PROGRAM lock is
    held; the safety decision uses a later one taken once `guarded` is held.
    With the window held open between the two, the program's clock must read
    zero at the program-lock instant, exactly: a Start that used the decision
    time would start the clock late by the whole wait for the safety lock."""
    s = boot(qemu)
    since = next_audit(s)
    _, prog_at = raced_at(s, lambda: start_program(s, LONG, LONG_NAME))
    assert prog_at is not None
    no_stale_console(s, since, "a Start with a live console")
    epoch = prog_epoch(s)
    assert epoch == prog_at, (
        f"program clock starts {epoch - prog_at} us after the program-lock reading"
    )
    s.stop_pacer()


def test_a_resume_s_program_clock_does_not_include_the_wait_for_the_safety_lock(qemu):
    """The R4-1 twin for Pause/Resume. The recorded pause runs from the Pause's
    program-lock reading to the Resume's, so the program's clock moves by
    exactly that much and never by a wait for the safety lock."""
    s = boot(qemu)
    start_program(s, LONG, LONG_NAME)
    wire_wait(s, WIRE[1.0], timeout=60)
    e0 = prog_epoch(s)
    rc, paused_at = raced_at(s, lambda: stop_op(s, CONN, OP_PAUSE))
    assert rc == 0 and paused_at is not None
    assert st(s)["flags"] & FLAG_PAUSED
    hold_guest(s, 1.0)
    since = next_audit(s)
    rc, resumed_at = raced_at(s, lambda: stop_op(s, CONN, OP_RESUME))
    assert rc == 0 and resumed_at is not None
    no_stale_console(s, since, "a Resume with a live console")
    e1 = prog_epoch(s)
    assert e1 - e0 == resumed_at - paused_at, (
        f"program clock moved {e1 - e0} us for a pause of {resumed_at - paused_at} us"
    )
    s.stop_pacer()


def test_executor_tick_does_not_emergency_stop_a_running_belt_on_a_newer_console_frame(qemu):
    """The interval executor decides with a clock reading every tick too
    (precor-9_3x-7cw9 R4-2): the app deadman check and the re-assert run the
    controller's safety deadlines. A reading taken before the locks is older
    than a console frame stamped while the tick waited for them; its negative
    age is `console_stale`, an emergency stop of a belt whose console is
    alive."""
    s = boot(qemu)
    start_program(s, LONG, LONG_NAME)
    wire_wait(s, WIRE[1.0], timeout=60)
    since = next_audit(s)
    raced_at(s, lambda: hold_guest(s, 3.0), target="exec")
    no_stale_console(s, since, "executor ticks with a live console")
    f = st(s)
    assert f["flags"] & FLAG_RUNNING and not (f["flags"] & FLAG_PAUSED), f
    state = s.state()
    assert state["mode"] == "EMULATING" and state["speed"] == 10, state
    s.stop_pacer()


def test_a_race_window_that_never_sees_a_console_frame_ends_within_its_bound(qemu):
    """The race hook is bounded (1 s) and feeds the task watchdog while it polls
    (R4-3): with no console at all the armed write still completes, reports
    `raced=0`, and the device keeps answering. QEMU does not deliver the task-WDT
    panic (`hal/wdt.rs`), so this pins the bound, not the watchdog itself."""
    s = boot(qemu)
    s.stop_pacer()
    # A frame already on the wire when the pacer stopped completes within
    # ~160 ms of guest time; let the guest clock pass that first.
    hold_guest(s, 0.5)
    s.cmd_ok("QT treddy_race 1")
    try:
        t0 = s.state()["t_us"]
        assert control_write(s, CONN, OP_HEARTBEAT) == 0
        waited = s.state()["t_us"] - t0
    finally:
        out = s.cmd_ok("QT treddy_race 0")
    assert race_report(out) == (0, None), out
    assert waited >= 1_000_000, f"the window closed after {waited} us without a frame"
    assert s.state()["mode"] == "PROXY", s.state()


# Moved verbatim from test_program.py when the HTTP scenarios were deleted
# (Task 7): both are source checks on the shipped interval executor, not
# HTTP tests, so they stay.
INTERVAL_EXECUTOR_RS = (
    HERE.parents[1] / "esp32tap" / "src" / "tasks" / "interval_executor.rs"
)


def test_executor_hold_is_rechecked_after_acquiring_program_lock():
    """The QEMU hold must close the pre-lock check/use race.

    A tick can pass the cheap pre-lock check, wait behind the test shim's
    program lock, and wake only after the shim has set the hold. Rechecking
    while owning that lock ensures the shim's lock drain is a real barrier.
    """
    source = INTERVAL_EXECUTOR_RS.read_text()
    lock_at = source.index("let mut p = lock(&ctx.program);")
    first_mutation = source.index("if !p.running()", lock_at)
    post_lock_gate = source[lock_at:first_mutation]
    assert "executor_held()" in post_lock_gate, post_lock_gate
    assert "drop(p);" in post_lock_gate, post_lock_gate
    assert "continue;" in post_lock_gate, post_lock_gate


def test_executor_feeds_wdt_across_sliced_tick_delay():
    """`interval_exec` must not burn half its 2 s WDT budget sleeping.

    With `CONFIG_ESP_TASK_WDT_TIMEOUT_S = 2`, a single un-fed
    `delay_ms(EXECUTOR_TICK_MS)` (1000 ms) spends half the watchdog budget
    before the tick even wakes (precor-9_3x-1syw). The executor must slice the
    1 s wait to <= 500 ms with `wdt::feed()` before each slice AND feed again
    after the delay before acquiring `ctx.program` (as `session_runtime` does).
    """
    import re

    sys.path.insert(0, str(HERE.parent))
    import check_wdt_chain  # noqa: E402

    code = check_wdt_chain.strip_comments(INTERVAL_EXECUTOR_RS.read_text())
    m = re.search(r"const\s+WDT_SLEEP_SLICE_MS\s*:\s*u32\s*=\s*([0-9_]+)\s*;", code)
    assert m is not None, "WDT_SLEEP_SLICE_MS constant missing from interval_executor.rs"
    slice_ms = int(m.group(1).replace("_", ""))
    assert 0 < slice_ms <= 500, f"WDT_SLEEP_SLICE_MS must be in 1..=500, got {slice_ms}"
    assert 1000 % slice_ms == 0, f"WDT_SLEEP_SLICE_MS ({slice_ms}) must divide 1000 ms evenly"

    run_start = code.index("pub fn run(")
    loop_start = code.index("loop {", run_start)
    lock_at = code.index("let mut p = lock(&ctx.program);", loop_start)
    pre_work = code[loop_start:lock_at]

    assert "delay_ms(EXECUTOR_TICK_MS)" not in pre_work, (
        "interval_exec must not sleep a full un-fed EXECUTOR_TICK_MS (1000 ms)"
    )
    assert "sleep_slice_ms(" in pre_work, pre_work
    assert "next_deadline(" in pre_work, pre_work
    assert "delay_ms(slice_ms)" in pre_work, pre_work
    delay_pos = pre_work.index("delay_ms(slice_ms)")
    assert "wdt::feed();" in pre_work[:delay_pos], "missing wdt::feed() before delay_ms"
    assert "wdt::feed();" in pre_work[delay_pos:], (
        "missing wdt::feed() after delay_ms before tick work"
    )
