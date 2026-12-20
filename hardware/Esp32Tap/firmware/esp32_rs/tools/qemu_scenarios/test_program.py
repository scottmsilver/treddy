"""Slice 4 proof: a program POSTed over HTTP actually RUNS on the device.

The unit tests in `program_core/` prove the state machine (67 of them, 0.00 s).
What they cannot prove is the thing this slice exists for: that a workout put
on the device over the network is then executed by the device's own clock,
against the real safety controller, on the real relay — with no client
involved. That is what these scenarios assert, in QEMU, deterministically.

WHAT IS PROVEN HERE
  * A POSTed program is stored, echoed back in the Pi's `to_dict()` shape, and
    started.
  * Starting it drives a REAL relay transfer (`relay_cmd_on`, `tx_enable_on`),
    and the FIRST frames on the motor wire after that entry are `[hmph:0]` and
    `[inc:0]` — PLAN entry step 6 — even though the program's first interval
    commands a nonzero speed.
  * Intervals advance ON THE GUEST CLOCK, with no request in flight, and the
    wire carries the new interval's speed.
  * A pause holds the program clock AND zeroes the belt; a resume restores it.
  * A skip advances immediately and the belt follows.
  * A stop ends the program, zeroes the belt and HANDS THE LEASE BACK, so a
    manual command works again afterwards.
  * A second `POST /api/speed` does NOT cycle the relay — the latent
    self-supersede bug in the old per-request identity minting.
  * An oversized program is refused at admission, and a malformed one is
    refused by the parser, in both cases without disturbing what is loaded.

WHY THERE IS NO `time.sleep(n)` ANYWHERE
Guest time under QEMU lags wall time, badly and variably under xdist. Every
wait below is on a GUEST-OBSERVED fact: an audit event, a log line, the
firmware's own 5 s heartbeat, or a value read back from the device. A
wall-clock sleep here would be an intermittent, and an intermittent is worse
than a hard failure.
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
INTERVAL_EXECUTOR_RS = (
    HERE.parents[1] / "esp32tap" / "src" / "tasks" / "interval_executor.rs"
)


def http(s, method, path, body=None, timeout=20):
    """`httpc.request`, but a 4xx/5xx is a RESULT rather than an exception.

    Half of what this file proves is that the device REFUSES things — an
    oversized program, a malformed one, a manual command while a program owns
    the belt — so the status code is data here, not an error.
    """
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


# Durations are the engine's MIN_DURATION (program_engine.MIN_DURATION = 10 s,
# ported verbatim). Shorter would be clamped UP by the device and the test
# would be asserting against a program it did not send.
PROGRAM = {
    "name": "QEMU Intervals",
    "intervals": [
        {"name": "Warmup", "duration": 10, "speed": 1.0, "incline": 0},
        {"name": "Push", "duration": 10, "speed": 4.0, "incline": 2.0},
        {"name": "Cooldown", "duration": 600, "speed": 2.0, "incline": 0},
    ],
}

ONE_INTERVAL_PROGRAM = {
    "name": "QEMU One Interval",
    "intervals": [
        {"name": "Only", "duration": 10, "speed": 1.0, "incline": 0},
    ],
}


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
    after the delay before acquiring `ctx.program` (matching `net/session.rs`).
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


def test_session_publishes_ws_push_before_checkpoint_and_uses_fixed_cadence():
    """`net/session.rs` must push `/ws` before 30 s LittleFS erases and hold 1 Hz.

    Running 200-400 ms flash sector erases BEFORE `publish()` +
    `ws::request_push()` stretches every 30 s push interval, and relative
    `delay_ms(TICK_MS)` drifts longer on every tick. The recorder must use
    fixed-rate `next_deadline` + WDT-safe `sleep_slice_ms` (<= 500 ms) and
    queue the `/ws` push before running the in-progress checkpoint writes.
    """
    import re

    sys.path.insert(0, str(HERE.parent))
    import check_wdt_chain  # noqa: E402

    session_rs = HERE.parents[1] / "esp32tap" / "src" / "net" / "session.rs"
    code = check_wdt_chain.strip_comments(session_rs.read_text())

    m = re.search(r"const\s+WDT_SLEEP_SLICE_MS\s*:\s*u32\s*=\s*([0-9_]+)\s*;", code)
    assert m is not None, "WDT_SLEEP_SLICE_MS constant missing from net/session.rs"
    slice_ms = int(m.group(1).replace("_", ""))
    assert 0 < slice_ms <= 500, f"WDT_SLEEP_SLICE_MS must be in 1..=500, got {slice_ms}"

    run_start = code.index("pub fn run(")
    loop_body = code[code.index("loop {", run_start) :]
    assert "delay_ms(TICK_MS)" not in loop_body, (
        "session.rs must not use relative delay_ms(TICK_MS) — use fixed-rate sliced sleep"
    )
    assert "next_deadline(" in loop_body, "session.rs must advance a fixed-rate deadline"
    assert "sleep_slice_ms(" in loop_body, "session.rs must sleep in WDT-safe slices"
    assert "delay_ms(slice_ms)" in loop_body, "session.rs must sleep using slice_ms"

    push_pos = loop_body.index("crate::net::ws::request_push();")
    publish_pos = loop_body.index("publish(&s, active, final_reason);")
    ckpt_pos = loop_body.index("persist(&mut s, EndReason::InProgress, false)")
    prog_ckpt_pos = loop_body.index(
        "persist_progress(&hist_id, prog.as_ref(), interval, prog_elapsed, false)"
    )
    assert publish_pos < push_pos < ckpt_pos, (
        f"publish ({publish_pos}) and request_push ({push_pos}) must run BEFORE "
        f"in-progress checkpoint persist ({ckpt_pos})"
    )
    assert push_pos < prog_ckpt_pos, (
        f"request_push ({push_pos}) must run BEFORE "
        f"in-progress checkpoint persist_progress ({prog_ckpt_pos})"
    )

# hmph is mph*100 in uppercase hex — the wire encoding the motor sees.
WIRE = {1.0: b"[hmph:64]", 4.0: b"[hmph:190]", 2.0: b"[hmph:C8]"}


def armed(qemu):
    """A booted guest with the HARDWARE preconditions for emulate entry met.

    Those are hardware state, so the shim scripts them exactly as it does for
    the QT-driven scenarios. Everything the tests actually assert arrives over
    HTTPS.
    """
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    # The shim's relay model tracks RELAY_CMD with a 2 ms break-before-make so
    # feedback can qualify a transfer; pinning it to bypass would stall entry
    # in ENTRY_WAIT_FEEDBACK forever.
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    ws = wsc.WsClient(s).__enter__()
    assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
    s._app_ws = ws
    return s


def assert_emulate_entry_completed(s, since: int, timeout: float = 30.0) -> None:
    """Wait for the guest fact that emulate entry FINISHED, not for its effects.

    WHY THIS EXISTS, AND WHY IT IS NOT A SLEEP OR A RETRY.

    Entry is `relay_cmd_on` -> a 10 ms feedback window -> `feedback_emulate_stable`
    -> the emulate cycle starts transmitting. `relay_cmd_on` therefore proves
    only that entry BEGAN. The window is a busy-poll at `FEEDBACK_POLL_US`
    (200 us) against `RELAY_FEEDBACK_DEADLINE_US` (10 ms), and blowing it is
    fail-closed by design: `entry_feedback_timeout` latches a fault, the relay
    drops, and the belt never transmits a byte.

    A test that waits for wire bytes after `relay_cmd_on` cannot tell those two
    outcomes apart. It reports "UART1 TX never contained b'[hmph:...]' (have 0
    bytes)" THIRTY SECONDS after the entry already failed, which reads as a
    silent firmware or a dead capture thread and sends the reader looking in
    the wrong place. That is exactly the ambiguity `_check_stimulus` was added
    to remove on the harness side, applied here to the guest side.

    So: assert the entry outcome AT the entry, where the audit ring still names
    the mechanism, and only then look at the wire. This TIGHTENS the test — it
    can now fail for a reason it previously could only fail obliquely — and
    adds no tolerance of any kind.

    IF THIS FIRES, READ BEAD precor-9_3x-9aj BEFORE CHANGING ANYTHING. There is
    a known, diagnosed way for it to happen that is NOT a firmware defect: the
    10 ms deadline is measured in `esp_timer_get_time()`, which esp-QEMU drives
    from QEMU_CLOCK_VIRTUAL — and with `-icount` off, that is HOST WALL TIME —
    while progress through the poll loop is measured by `esp_rom_delay_us`,
    which advances with the CPU cycle counter, i.e. GUEST INSTRUCTION TIME. A
    host that deschedules the QEMU process mid-window spends the budget without
    advancing the loop, and the transfer fails closed. On real silicon both
    clocks are the same silicon. The bead records the candidate fix
    (`-icount shift=auto`) and why it was not taken unilaterally. Do NOT raise
    the deadline, retry the entry, sleep, or lower -n: all four hide the
    divergence and none removes it.
    """

    def entry_events():
        # `complete_console_frame` fires at the pacer's rate and would push the
        # entry sequence out of any tail; drop it so the report is the transfer.
        return [(i, t) for i, t in s.audit_events() if i >= since and t != "complete_console_frame"]

    deadline = time.monotonic() + timeout
    while True:
        events = entry_events()
        texts = [t for _, t in events]
        if "feedback_emulate_stable" in texts:
            return
        # A fail-closed abort is TERMINAL — waiting the rest of the timeout out
        # would only delay the report and then blame the wrong thing.
        bad = [(i, t) for i, t in events if t.startswith("emergency:") or t.startswith("entry_abort:")]
        if bad or time.monotonic() > deadline:
            raise AssertionError(
                "emulate entry did not complete: no `feedback_emulate_stable`.\n"
                f"  aborts seen: {bad or 'none'}\n"
                f"  transfer events since the command: {events[:40]}\n"
                "  `relay_cmd_on` with no `feedback_emulate_stable` means the "
                "10 ms RELAY_FEEDBACK_DEADLINE window did not qualify."
            )
        time.sleep(0.05)


def prog(s):
    st, body = http(s, "GET", "/api/program")
    assert st == 200, body
    return body


def wait_for(s, predicate, what: str, timeout: float = 90.0):
    """Poll GET /api/program until `predicate(state)`, bounded by the GUEST's
    own heartbeat rather than by wall time."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = prog(s)
        if predicate(last):
            return last
        time.sleep(0.2)
    raise AssertionError(f"never observed {what}; last state was {last!r}")


def test_a_posted_program_is_stored_and_echoed(qemu):
    s = armed(qemu)

    empty = prog(s)
    assert empty["program"] is None and empty["running"] is False, empty

    st, body = http(s, "POST", "/api/program/load", PROGRAM)
    assert st == 200, body
    # The Pi's ProgramState.to_dict() shape, field for field.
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
    assert body["total_duration"] == 620, body
    assert [iv["name"] for iv in body["program"]["intervals"]] == [
        "Warmup",
        "Push",
        "Cooldown",
    ]
    assert body["program"]["intervals"][1]["speed"] == 4.0
    assert body["program"]["intervals"][1]["incline"] == 2.0

    # It SURVIVES: a later GET, with no client state, returns the same thing.
    assert prog(s)["program"] == body["program"]
    s.stop_pacer()


def test_starting_a_program_drives_a_real_relay_transfer_and_enters_at_zero(qemu):
    s = armed(qemu)

    st, body = http(s, "GET", "/api/status")
    assert st == 200 and body["mode"] == "proxy" and body["relay"] is False, body

    n0 = len(s.audit_events())
    tx0 = len(s.tx_bytes())

    # ONE request loads and starts. After this the tablet may leave.
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    assert body["current_interval"] == 0, body

    # THE CLAIM: the program drove a real transfer, through the same safety
    # path an HTTP motion command uses.
    s.wait_audit("relay_cmd_on", since=n0, timeout=30)
    s.wait_audit("tx_enable_on", since=n0, timeout=5)

    # ...and PLAN entry step 6 holds even though interval 0 commands 1.0 mph:
    # the FIRST thing the motor is told after the bridge moves is zero.
    s.wait_tx_contains(b"[hmph:0]", timeout=20, offset=tx0)
    s.wait_tx_contains(b"[inc:0]", timeout=20, offset=tx0)
    wire = s.tx_bytes()[tx0:]
    first_speed = wire.index(b"[hmph:")
    assert wire[first_speed : first_speed + len(b"[hmph:0]")] == b"[hmph:0]", (
        "the first speed frame after entry was not zero: " f"{wire[first_speed:first_speed + 24]!r}"
    )

    # Only THEN does the program's own speed reach the wire.
    s.wait_tx_contains(WIRE[1.0], timeout=30, offset=tx0)
    s.stop_pacer()


def test_failed_start_is_rolled_back_and_does_not_strand_the_executor_lease(qemu):
    """A safety refusal is a failed transaction, not a running workout."""
    s = armed(qemu)
    s.cmd_ok("QT tread 0")

    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 409 and body["ok"] is False, body
    loaded = prog(s)
    assert loaded["program"]["name"] == PROGRAM["name"], loaded
    assert loaded["running"] is False and loaded["paused"] is False, loaded

    # Restore health and prove the failed transaction did not leave the
    # executor owning the lease. This is deliberately a positive-speed app
    # command, which (WP-A) replaces the loaded program with a 60-Min Manual
    # run and STARTS it: success means there is no hidden owner to fight.
    s.cmd_ok("QT tread 1")
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200 and body["ok"] is True, body
    s.wait_tx_contains(WIRE[2.0], timeout=45)
    s.stop_pacer()


def test_start_ownership_conflict_cleans_attempted_executor_identity(qemu):
    # The app's manual lease, taken by an INCLINE: since WP-A a positive speed
    # with nothing running starts a 60-Min Manual program instead (the Pi's
    # `ensure_manual`), and an incline is the app command that still takes
    # the manual lease, exactly as on the Pi. /ws stays open, as the app's
    # does, so that 4 s lease is renewed and still holds the belt at Start.
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        n_manual = len(s.audit_events())
        st, body = http(s, "POST", "/api/incline", {"value": 2.0})
        assert st == 200 and body["ok"] is True, body
        s.wait_tx_contains(b"[inc:4]", timeout=45)
        st, body = http(s, "POST", "/api/program/load", PROGRAM)
        assert st == 200 and body["running"] is False, body

        st, body = http(s, "POST", "/api/program/start")
        assert st == 409 and body["ok"] is False, body
        owner = s.cmd_ok("QT program_owner")
        assert "generation=1" in owner, owner
        assert "current=0" in owner and "active=0" in owner and "owns=0" in owner, owner
        st, state = http(s, "GET", "/api/status")
        assert state["incline"] == 2.0, state

        # Stop releases the unrelated manual owner: the belt is HELD at zero
        # (safety sweep H4). A new explicit Start must mint generation 2
        # (never reuse the cleaned generation 1) and then succeed.
        st, body = http(s, "POST", "/api/program/stop")
        assert st == 200, body
        s.wait_audit("hold_zero:", since=n_manual, timeout=45, prefix=True)
        st, body = http(s, "POST", "/api/program/start")
        assert st == 200 and body["running"] is True, body
        owner = s.cmd_ok("QT program_owner")
        assert "generation=2" in owner, owner
        assert "current=1" in owner and "active=1" in owner and "owns=1" in owner, owner
    s.stop_pacer()


def test_intervals_advance_on_the_guest_clock_with_no_client(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE[1.0], timeout=60)
    tx0 = len(s.tx_bytes())

    # Warmup is 10 s of GUEST time. Nothing is sent to the device in between:
    # the advance is the executor's own doing.
    after = wait_for(s, lambda p: p["current_interval"] == 1, "the advance to interval 1")
    assert after["running"] is True and after["completed"] is False
    assert after["total_elapsed"] >= 10, after

    # The belt followed: 4.0 mph is on the wire and in the controller.
    s.wait_tx_contains(WIRE[4.0], timeout=60, offset=tx0)
    st, status = http(s, "GET", "/api/status")
    assert st == 200 and status["speed"] == 4.0, status
    assert status["incline"] == 2.0, status
    assert status["mode"] == "emulate", status
    s.stop_pacer()


def test_pause_holds_the_program_and_zeroes_the_belt_then_resume_restores_it(qemu):
    s = armed(qemu)
    http(s, "POST", "/api/program/start", PROGRAM)
    s.wait_tx_contains(WIRE[1.0], timeout=60)

    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is True, body
    held = body["total_elapsed"]

    # `server.py::_apply_pause_toggle` zeroes SPEED and leaves incline. Assert
    # the same effect on the real controller.
    st, status = http(s, "GET", "/api/status")
    assert st == 200 and status["speed"] == 0.0, status

    # Let the GUEST advance 6 s of its own clock — measured by the firmware's
    # 5 s heartbeat, i.e. by the same clock the executor ticks on, never by
    # wall time. The program clock must not move.
    s.wait_guest_uptime_delta(6, timeout=90)
    st, body = http(s, "GET", "/api/program")
    assert body["paused"] is True
    assert body["total_elapsed"] == held, f"a paused program advanced from {held} to {body['total_elapsed']}"
    assert body["current_interval"] == 0, body

    tx0 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is False, body
    # Resume re-commands the current interval.
    s.wait_tx_contains(WIRE[1.0], timeout=60, offset=tx0)
    s.stop_pacer()


def test_pause_of_stopped_program_is_a_semantic_noop(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/load", PROGRAM)
    assert st == 200 and body["running"] is False and body["paused"] is False, body
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["ok"] is False, body
    state = prog(s)
    assert state["running"] is False and state["paused"] is False, state
    s.stop_pacer()


def test_rejected_pause_does_not_publish_paused_while_motion_remains_nonzero(qemu):
    """Isolate the pre-executor-sync interlock window deterministically.

    Production sets this sticky bit during ownership loss and the 1 s executor
    consumes it later. The test-image command sets only that application gate,
    intentionally preserving the nonzero controller command so this asserts
    the stronger atomicity property: a rejected zero can never commit Pause.
    """
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True and body["paused"] is False, body
    s.wait_tx_contains(WIRE[1.0], timeout=60)
    s.cmd_ok("QT executor_inhibit 1")

    # Hold for more than one complete executor tick. QTOK is emitted only
    # after the shim has set the hold while owning and then releasing the
    # program lock; no already-in-flight tick may mutate program state after
    # that acknowledgement.
    s.wait_guest_uptime_delta(2, timeout=90)
    held = prog(s)
    assert held["running"] is True and held["paused"] is False, held
    st, held_belt = http(s, "GET", "/api/status")
    assert (
        st == 200
        and held_belt["speed"] == 1.0
        and held_belt["mode"] == "emulate"
    ), held_belt

    st, body = http(s, "POST", "/api/program/pause")
    assert st == 409 and body["ok"] is False, body
    state = prog(s)
    assert state["running"] is True and state["paused"] is False, state
    st, belt = http(s, "GET", "/api/status")
    assert st == 200 and belt["speed"] == 1.0 and belt["mode"] == "emulate", belt
    s.cmd_ok("QT executor_inhibit 0")
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_failed_resume_stays_paused_and_does_not_strand_the_executor_lease(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE[1.0], timeout=60)
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is True, body
    held = body["total_elapsed"]

    # Physical takeover makes the executor inhibit sticky and releases its
    # controller lease. Then make relay feedback unqualified for recovery.
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", timeout=20)
    s.cmd_ok("QT k1 closed")
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 409 and body["ok"] is False, body
    after = prog(s)
    assert after["running"] is True and after["paused"] is True, after
    assert after["total_elapsed"] == held, (held, after)

    # Restore health. The BOTH_CLOSED sample latched a fault, and a motion
    # command never acknowledges one (POST /api/reset is the only path). The
    # failed Resume left no delayed executor acquisition behind: the program
    # owner is visible directly, before the reset below could release one.
    s.cmd_ok("QT k1 auto")
    s.set_pacer_payload(synth.console_cycle_bytes(0, 0))
    s.wait_audit("complete_console_frame", timeout=20)
    owner = s.cmd_ok("QT program_owner")
    assert "owns=0" in owner, owner
    # A console press paused this program (on top of the user's pause), so the
    # belt is the person's on the console: an app speed does NOT resume it
    # (owner decision, WP-A follow-up). It is refused before any entry, with
    # an answer that says so, and takes no lease.
    request_from = s.audit_events()[-1][0] + 1
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 409 and "console" in body["error"], (st, body)
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:"),
        since=request_from,
        label="an app speed after a console takeover",
    )
    assert "owns=0" in s.cmd_ok("QT program_owner")

    st, body = http(s, "POST", "/api/reset")
    assert st == 200 and body.get("ok") is True, (st, body)
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200 and body["ok"] is True, body
    s.wait_tx_contains(WIRE[2.0], timeout=45)
    s.stop_pacer()


def test_skip_advances_immediately_and_the_belt_follows(qemu):
    s = armed(qemu)
    http(s, "POST", "/api/program/start", PROGRAM)
    s.wait_tx_contains(WIRE[1.0], timeout=60)
    tx0 = len(s.tx_bytes())

    st, body = http(s, "POST", "/api/program/skip")
    assert st == 200, body
    assert body["current_interval"] == 1, body
    assert body["interval_elapsed"] == 0, body
    # PROGRAM TIME IS REAL TIME (Pi parity): skip truncates Warmup to the time
    # it actually ran rather than jumping the clock to its planned 10 s.
    ran = body["program"]["intervals"][0]["duration"]
    assert 1 <= ran <= 10, body
    assert body["total_elapsed"] == ran, body
    assert body["total_duration"] == 620 - (10 - ran), body

    s.wait_tx_contains(WIRE[4.0], timeout=60, offset=tx0)

    # And back again.
    st, body = http(s, "POST", "/api/program/prev")
    assert st == 200 and body["current_interval"] == 0, body
    assert body["total_elapsed"] == 0, body
    s.stop_pacer()


def _guest_us(s):
    return s.state()["t_us"]


def _wait_guest_us(s, delta_us: int, timeout: float = 90.0):
    """Wait on the controller's own monotonic clock (QTSTATE `t_us`), never wall time."""
    start = _guest_us(s)
    deadline = time.monotonic() + timeout
    while _guest_us(s) - start < delta_us:
        assert time.monotonic() < deadline, f"guest clock stalled from {start}"
        time.sleep(0.05)


def test_skip_and_prev_while_paused_only_reposition_and_keep_the_belt_at_zero(qemu):
    """Sweep H2: Next/Prev on a PAUSED program must not command the next interval.

    Before the fix `ProgramState::skip` returned the new interval's motion and
    the executor (which keeps its lease at zero through a pause) commanded it:
    the belt ran at 4.0 mph while the program, and the app, said paused.
    """
    s = armed(qemu)
    http(s, "POST", "/api/program/start", PROGRAM)
    s.wait_tx_contains(WIRE[1.0], timeout=60)
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is True, body
    s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=len(s.tx_bytes()))
    tx0 = len(s.tx_bytes())

    st, body = http(s, "POST", "/api/program/skip")
    assert st == 200, body
    assert body["current_interval"] == 1 and body["paused"] is True, body
    # Truncated to the Warmup actually run before the pause (Pi parity).
    ran = body["program"]["intervals"][0]["duration"]
    assert body["running"] is True and 1 <= ran <= 10 and body["total_elapsed"] == ran, body
    st, belt = http(s, "GET", "/api/status")
    assert st == 200 and belt["speed"] == 0.0, f"skip while paused moved the belt: {belt}"

    # Prev while paused: same rule, back to interval 0, belt still at zero.
    st, body = http(s, "POST", "/api/program/prev")
    assert st == 200 and body["current_interval"] == 0 and body["paused"] is True, body
    st, belt = http(s, "GET", "/api/status")
    assert st == 200 and belt["speed"] == 0.0, f"prev while paused moved the belt: {belt}"

    # Two guest seconds of emulate cycles: nothing but zero speed on the wire.
    _wait_guest_us(s, 2_000_000)
    wire = s.tx_bytes()[tx0:]
    assert b"[hmph:0]" in wire, wire[-200:]
    for mph, frame in WIRE.items():
        assert frame not in wire, f"{mph} mph reached the motor while paused"

    # Skip again, then Resume: the interval skipped TO is what resumes.
    st, body = http(s, "POST", "/api/program/skip")
    assert st == 200 and body["current_interval"] == 1, body
    tx1 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is False, body
    s.wait_tx_contains(WIRE[4.0], timeout=60, offset=tx1)
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_pause_of_an_app_manual_run_holds_zero_while_the_app_is_connected(qemu):
    """Sweep H1, after WP-A: the app's Stop button sends `/api/program/pause`.

    An app speed with nothing running is a 60-Min Manual PROGRAM now (the Pi's
    `ensure_manual`), so the app's Stop pauses it. The connected /ws client
    renews the run's deadman every second; that must keep the PAUSED run
    paused, never bring the belt back.
    """
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        hello = ws.frame(timeout=20)
        assert hello == {"type": "connection", "connected": True}, hello
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(b"[hmph:12C]", timeout=60)
        run = prog(s)
        assert run["running"] is True and run["program"]["manual"] is True, run
        assert run["program"]["name"] == "60-Min Manual", run

        tx0 = len(s.tx_bytes())
        st, body = http(s, "POST", "/api/program/pause")
        assert st == 200 and body["paused"] is True, body
        st, belt = http(s, "GET", "/api/status")
        assert st == 200 and belt["speed"] == 0.0, f"pause left a manual belt running: {belt}"
        s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=tx0)

        start = _guest_us(s)
        deadline = time.monotonic() + 90
        while _guest_us(s) - start < 5_000_000:
            assert time.monotonic() < deadline, "guest clock stalled"
            ws.collect(0.5)
        after_zero = s.tx_bytes()[tx0:]
        first_zero = after_zero.index(b"[hmph:0]")
        assert b"[hmph:12C]" not in after_zero[first_zero:], "3.0 mph came back after the pause"
        st, belt = http(s, "GET", "/api/status")
        assert st == 200 and belt["speed"] == 0.0, belt
        assert prog(s)["paused"] is True
    s.stop_pacer()


def test_pause_with_no_program_stops_a_ble_belt(qemu):
    """Sweep H1: with NO program, pause stops the belt exactly as Stop does
    (Pi parity: `_apply_pause_toggle` always sends `_hw_set_speed(0)`). The
    one manual belt with no program left is a BLE peer's (an FTMS write never
    creates a program)."""
    s = armed(qemu)
    line = s.cmd_ok("QT ble_cp 1 02 E3 01", timeout=30)  # Set Target Speed 3.0 mph
    assert "result=1" in line, line
    s.wait_tx_contains(b"[hmph:12C]", timeout=60)
    assert prog(s)["running"] is False

    tx0 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["ok"] is False, body
    st, belt = http(s, "GET", "/api/status")
    assert st == 200 and belt["speed"] == 0.0, f"pause left a manual belt running: {belt}"
    s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=tx0)
    s.stop_pacer()


def test_stop_ends_the_program_zeroes_the_belt_and_returns_the_lease(qemu):
    s = armed(qemu)
    http(s, "POST", "/api/program/start", PROGRAM)
    s.wait_tx_contains(WIRE[1.0], timeout=60)

    # While a program owns the belt, an app speed OVERRIDES the interval
    # under the executor's own lease (WP-A, Pi parity: `_apply_speed` sets the
    # hardware speed and the next boundary replaces it). It neither fights for
    # the lease nor cycles the relay.
    n_override = len(s.audit_events())
    st, body = http(s, "POST", "/api/speed", {"value": 7.0})
    assert st == 200 and body["ok"] is True and body["speed"] == 7.0, body
    s.wait_tx_contains(b"[hmph:2BC]", timeout=60)
    assert prog(s)["running"] is True
    s.assert_no_audit(
        lambda t: t.startswith("emergency:") or t.startswith("relay_cmd"),
        since=n_override,
        label="an app speed over a running program",
    )

    n0 = len(s.audit_events())
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200 and body["running"] is False, body

    # The belt is HELD at zero in emulate and ownership was released. It is
    # NOT handed back to the console, whose own last setpoint would restart
    # it (safety sweep H4): only a console press does that.
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=30)
    st, status = http(s, "GET", "/api/status")
    assert status["speed"] == 0.0 and status["mode"] == "emulate", status
    assert status["relay"] is True, status
    s.assert_no_audit(lambda t: t.startswith("relay_cmd_off"), since=n0, label="after Stop")

    # THE LEASE REALLY CAME BACK: a manual command works again. Without
    # `control::release` the executor's NoDeadline lease would be held forever
    # and the device would be unusable after one workout.
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200 and body["ok"] is True, body
    s.stop_pacer()


def _end_then_start_in_one_hold(qemu, kind):
    """A program ends and a new one starts with no scheduler gap between.

    Since the hand-back hold (safety sweep H4) ending a program holds the belt
    at zero in EMULATING rather than starting a normal exit, so there is no
    exit in flight to wait for and nothing to race: the Start takes the held
    belt directly, without a relay transfer, under a fresh executor lease.
    """
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", ONE_INTERVAL_PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE[1.0], timeout=60)

    n0 = len(s.audit_events())
    race = s.cmd_ok(f"QT program_exit_race {kind}")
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
    state = prog(s)
    assert state["running"] is True and state["paused"] is False, state
    tx0 = len(s.tx_bytes())
    s.wait_tx_contains(WIRE[1.0], timeout=60, offset=tx0)
    s.stop_pacer()


def test_stop_then_immediate_start_takes_the_held_belt(qemu):
    _end_then_start_in_one_hold(qemu, "stop")


def test_natural_completion_then_immediate_start_takes_the_held_belt(qemu):
    _end_then_start_in_one_hold(qemu, "finish")


def test_zero_then_motion_start_may_continue_through_legitimate_entry_phase(qemu):
    """Reject normal EXIT phases without confusing them with safe ENTRY."""
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", ONE_INTERVAL_PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE[1.0], timeout=60)

    # Keep ProgramState running while a hardware permission loss returns the
    # controller to Proxy. The fresh Start now prepares zero-then-motion:
    # command one begins entry, command two arrives in EntryWaitGap.
    s.cmd_ok("QT executor_inhibit 1")
    s.cmd_ok("QT tread 0")
    s.wait_audit("emergency:tread_not_ok", timeout=30)
    s.cmd_ok("QT tread 1")
    s.wait_audit("complete_console_frame", timeout=30)

    n0 = len(s.audit_events())
    st, body = http(s, "POST", "/api/program/start")
    assert st == 200 and body["running"] is True and body["paused"] is False, body
    s.cmd_ok("QT executor_inhibit 0")
    assert_emulate_entry_completed(s, since=n0)
    s.wait_tx_contains(WIRE[1.0], timeout=45)
    owner = s.cmd_ok("QT program_owner")
    assert "owns=1" in owner, owner
    s.stop_pacer()


def _next_audit(s) -> int:
    events = s.audit_events()
    return events[-1][0] + 1 if events else 0


def _verb_after_non_console_safety_stop(qemu, verb: str):
    """Sweep L2: a safety stop that is NOT a console takeover leaves the sticky
    inhibit clear until the executor's next 1 s tick notices the lost lease.

    `executor_hold` freezes that tick WITHOUT setting the inhibit (unlike
    `executor_inhibit 1`, which closes exactly the window under test), so the
    window is deterministic rather than a <=1 s race.
    """
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE[1.0], timeout=60)

    s.cmd_ok("QT executor_hold 1")
    s.cmd_ok("QT tread 0")
    s.wait_audit("emergency:tread_not_ok", timeout=30)
    s.cmd_ok("QT tread 1")
    s.wait_audit("complete_console_frame", since=_next_audit(s), timeout=30)
    before = s.cmd_ok("QT program_owner")
    assert "owns=0" in before, before
    assert prog(s)["paused"] is False, "the tick ran; the window is already closed"

    since, tx0 = _next_audit(s), len(s.tx_bytes())
    http(s, "POST", f"/api/program/{verb}")

    # Synchronous guest state: the handler has returned, so any acquisition it
    # made is already visible here.
    owner = s.cmd_ok("QT program_owner")
    assert "owns=0" in owner, (
        f"/api/program/{verb} minted a NEW executor lease after a tread_not_ok "
        f"stop, with no explicit Start/Resume: {owner}"
    )
    st, status = http(s, "GET", "/api/status")
    assert status["mode"] == "proxy" and status["relay"] is False, status
    s.wait_audit("complete_console_frame", since=_next_audit(s), timeout=30)
    after = [t for i, t in s.audit_events() if i >= since]
    assert not any(t.startswith("lease_acquired:EXECUTOR") for t in after), after
    assert "relay_cmd_on" not in after and "tx_enable_on" not in after, after
    assert WIRE[4.0] not in s.tx_bytes()[tx0:]

    # Release the tick: it now sees the loss and pauses for an explicit resume.
    s.cmd_ok("QT executor_hold 0")
    if verb != "stop":
        wait_for(s, lambda p: p["paused"] is True, "the safety pause after the hold")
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
    s = armed(qemu)

    entry_from = len(s.audit_events())
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200 and body["ok"] is True, body
    s.wait_audit("relay_cmd_on", timeout=30, since=entry_from)
    # Entry BEGAN above; this is where it is proven to have FINISHED.
    assert_emulate_entry_completed(s, since=entry_from)
    s.wait_tx_contains(b"[hmph:C8]", timeout=30)

    n0 = len(s.audit_events())
    for value, needle in ((3.0, b"[hmph:12C]"), (4.0, b"[hmph:190]"), (5.0, b"[hmph:1F4]")):
        st, body = http(s, "POST", "/api/speed", {"value": value})
        assert st == 200 and body["ok"] is True, (value, body)
        s.wait_tx_contains(needle, timeout=30)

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
    st, status = http(s, "GET", "/api/status")
    assert status["mode"] == "emulate" and status["speed"] == 5.0, status
    s.stop_pacer()


def test_quick_start_runs_a_manual_program(qemu):
    s = armed(qemu)
    st, body = http(
        s,
        "POST",
        "/api/program/quick-start",
        {"speed": 2.0, "incline": 1.0, "duration_minutes": 30},
    )
    assert st == 200 and body["running"] is True, body
    assert body["program"]["manual"] is True, body
    assert body["total_duration"] == 1800, body
    assert body["program"]["intervals"][0]["speed"] == 2.0, body

    s.wait_tx_contains(WIRE[2.0], timeout=60)

    # adjust-duration is MANUAL-only on the Pi, and is here too.
    st, body = http(s, "POST", "/api/program/adjust-duration", {"delta_seconds": 300})
    assert st == 200, body
    assert body["total_duration"] == 2100, body
    s.stop_pacer()


def test_extend_changes_the_running_interval(qemu):
    s = armed(qemu)
    http(s, "POST", "/api/program/start", PROGRAM)
    st, body = http(s, "POST", "/api/program/extend", {"seconds": 60})
    assert st == 200, body
    assert body["program"]["intervals"][0]["duration"] == 70, body
    assert body["total_duration"] == 680, body

    # Below MIN_DURATION it clamps rather than producing a 0-second interval
    # the tick loop would spin through.
    st, body = http(s, "POST", "/api/program/extend", {"seconds": -3600})
    assert body["program"]["intervals"][0]["duration"] == 10, body
    s.stop_pacer()


def test_program_storage_is_bounded_and_refusal_is_clean(qemu):
    """The C++ tier died of unbounded client-supplied storage. Prove it cannot
    happen here — and that a refusal leaves the loaded program untouched."""
    s = armed(qemu)
    http(s, "POST", "/api/program/load", PROGRAM)
    good = prog(s)["program"]

    # (1) Too many intervals: refused by the parser, not truncated.
    st, body = http(
        s,
        "POST",
        "/api/program/load",
        {"name": "huge", "intervals": [dict(PROGRAM["intervals"][0]) for _ in range(30)]},
    )
    assert st == 400 and "interval" in body["error"], body

    # (2) A body larger than one request slot: refused at ADMISSION, before a
    # byte is parsed.
    st, body = http(
        s,
        "POST",
        "/api/program/load",
        {"name": "x" * 4000, "intervals": list(PROGRAM["intervals"])},
    )
    assert st == 413, f"oversized program was not refused at admission: {st} {body}"

    # (3) Malformed.
    st, body = http(s, "POST", "/api/program/load", {"name": "no intervals here"})
    assert st == 400, body

    # THE LOADED PROGRAM IS UNCHANGED by any of the three.
    assert prog(s)["program"] == good
    s.stop_pacer()


# ---------------------------------------------------------------------------
# A DECLINED START IS ROLLED BACK UNTIL A FRESH EXPLICIT START.
#
# Start is a user-visible transaction now. A stale console is an unsafe entry,
# so the request reports 409 and leaves the loaded workout stopped. No
# background retry may convert that refusal into motion later; restoring health
# only makes a NEW explicit Start eligible to recover.
# ---------------------------------------------------------------------------


def test_stale_console_start_rolls_back_until_a_fresh_explicit_start(qemu):
    s = armed(qemu)

    # Take the console away. The staleness threshold is 1.5 s of GUEST time, so
    # the wait is on a guest-observed fact — the firmware's own 5 s heartbeat —
    # rather than on a wall-clock sleep, which under xdist would be the
    # intermittent this test exists to remove.
    s.stop_pacer()
    n_lines = len(s.lines())
    s.wait_log(r"heartbeat uptime=", timeout=30, since_line=n_lines)

    idx0 = s.audit_events()[-1][0] if s.audit_events() else 0
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 409 and body["ok"] is False, body
    state = prog(s)
    assert state["running"] is False and state["paused"] is False, state

    # The entry IS refused, and for the reason this test is about.
    rollback = s.wait_audit("emergency:owner_disconnect", timeout=30, since=idx0)
    assert b"[hmph:" not in s.tx_bytes(), "the belt moved with a stale console"
    s.wait_guest_uptime_delta(6, timeout=90)
    s.assert_no_audit(
        lambda t: t.startswith("lease_acquired:EXECUTOR"),
        since=rollback + 1,
        label="after a rejected transactional Start",
    )

    # Restored health is necessary but not sufficient. The fresh explicit
    # Start is the sole event allowed to clear the sticky executor inhibit.
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    st, body = http(s, "POST", "/api/program/start")
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE[1.0], timeout=45)

    st, state = http(s, "GET", "/api/status")
    assert state["emulate"] is True, state
    assert state["speed"] == 1.0, state
    s.stop_pacer()


def test_pause_query_action_is_idempotent_and_syncs_after_safety_takeover(qemu):
    """POST /api/program/pause?action=pause|resume contract:
    - `?action=pause` pauses and stays paused on repeat (never resumes).
    - `?action=resume` resumes and stays running on repeat (never pauses).
    - `?action=bogus` returns 400 (never silently toggles).
    - After a real console takeover zeroes controller motion, `?action=pause`
      returns 200 (`paused: true`) instead of 409 even before the 1 Hz tick.
    """
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True and body["paused"] is False, body
    s.wait_tx_contains(WIRE[1.0], timeout=60)

    # Bogus action -> 400, belt untouched
    st, bad = http(s, "POST", "/api/program/pause?action=bogus")
    assert st == 400 and bad["ok"] is False, (st, bad)

    # Idempotent pause twice -> stays paused
    st, p1 = http(s, "POST", "/api/program/pause?action=pause")
    assert st == 200 and p1["running"] is True and p1["paused"] is True, p1
    st, p2 = http(s, "POST", "/api/program/pause?action=pause")
    assert st == 200 and p2["running"] is True and p2["paused"] is True, p2

    # Idempotent resume twice -> stays running unpaused
    st, r1 = http(s, "POST", "/api/program/pause?action=resume")
    assert st == 200 and r1["running"] is True and r1["paused"] is False, r1
    st, r2 = http(s, "POST", "/api/program/pause?action=resume")
    assert st == 200 and r2["running"] is True and r2["paused"] is False, r2

    # Console takeover drops ownership and switches to Proxy -> pause syncs cleanly (200 paused=true)
    s.stop_pacer()
    s.start_pacer(synth.console_cycle_bytes(10, 0), PACER_INTERVAL)
    s.wait_audit("emergency:console_takeover", timeout=30)
    st, synced = http(s, "POST", "/api/program/pause?action=pause")
    assert st == 200 and synced["running"] is True and synced["paused"] is True, (st, synced)

    http(s, "POST", "/api/program/stop")
    s.stop_pacer()
