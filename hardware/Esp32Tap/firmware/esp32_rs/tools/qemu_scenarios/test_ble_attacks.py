"""SECOND-PASS adversarial review — attacks the existing suite does not make.

Every test here states the SAFE behaviour as its assertion. A failure is a
claim about the device, reproducible with the command in the docstring.
Nothing here retries, sleeps for a guest fact, or loosens a bound.
"""

# BLE twin of `test_reviewer_attacks.py`. Same attacks, driven by a Treddy
# GATT peer (`CMD_CONTROL` / `CMD_STOP_PAUSE`) and observed through the 44 B
# STATE_NOTIFY frame, QTSTATE, the audit ring and the motor wire. No NIC, no
# HTTP: `blec.boot(qemu)`.
#
# Mapping: POST /api/speed and /api/incline are SetSpeed / SetIncline,
# POST /api/program/start is a staged program committed with Start,
# /api/program/stop is Stop, the Resume half of /api/program/pause is Resume,
# POST /api/reset is ResetFault (op 6). GET /api/status is STATE_NOTIFY plus
# QTSTATE; GET /api/program is STATE_NOTIFY's program fields.
#
# The app's open /ws is the Treddy peer's once-a-second HEARTBEAT. Where the
# original has no /ws client the port sends no heartbeat once the setup is
# done, so the 4 s app deadman runs exactly as it did there.
#
# Not ported (HTTP transport only, no BLE counterpart):
#   test_http_route_body_policy_is_complete  - the HTTP route inventory.
#   test_c_an_unread_declared_body_cannot_park_the_worker - the sole HTTP
#       worker parked by a dribbled body. A GATT write is one bounded ATT PDU.

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
import synth  # noqa: E402
from test_scenarios import assert_state  # noqa: E402
from blec import (  # noqa: E402
    ATT_ERR_CONSOLE_HAS_BELT,
    ATT_ERR_FAULT_LATCHED,
    ATT_ERR_INHIBITED,
    ATT_ERR_REFUSED,
    FLAG_FAULT,
    FLAG_PAUSED,
    FLAG_RELAY,
    FLAG_RUNNING,
    MODE_EMULATE,
    MODE_FAULT,
    MODE_PROXY,
    OP_RESET_FAULT,
    OP_RESUME,
    OP_SET_TARGET_SPEED,
    OP_STOP,
    RESULT_SUCCESS,
    beat,
    ble_cp,
    boot,
    frame,
    heartbeat_until,
    hold_guest,
    next_audit,
    prog_epoch,
    raced_at,
    set_incline,
    set_speed,
    stage_and_start_program,
    stop_op,
    wait_guest_time_delta,
    wire_wait,
)

CONN = 1

WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_2 = b"[hmph:C8]"  # 2.00 mph
WIRE_0 = b"[hmph:0]"
WIRE_INC_5 = b"[inc:A]"  # 5.0% = 10 half-percent units
WIRE_INC_0 = b"[inc:0]"

ENTRY_SEQUENCE = [
    "command_zero",
    "configure_inverted_uart",
    "verify_physical_idle_low",
    "tx_enable_on",
    "wait_entry_gap",
    "relay_cmd_on",
    "feedback_candidate",
    "feedback_emulate_stable",
]


def st(s) -> dict:
    return frame(s, CONN)


def nonzero_speed_frames(wire: bytes) -> list[bytes]:
    """Every `[hmph:...]` token on `wire` that commands the belt to move."""
    return [t for t in re.findall(rb"\[hmph:([0-9A-F]+)\]", wire) if int(t, 16) != 0]


def assert_proxy_fault_stop(s):
    belt = st(s)
    # GET /api/status said `mode: proxy` with `fault: true`. STATE_NOTIFY folds
    # a latched fault into MODE_FAULT; QTSTATE below is the controller's PROXY.
    assert belt["mode"] == MODE_FAULT, belt
    assert not belt["flags"] & FLAG_RELAY, belt
    # The COMMANDED motion.
    assert belt["emu_speed_tenths"] == 0, belt
    assert belt["emu_incline_half"] == 0, belt
    assert belt["flags"] & FLAG_FAULT, belt

    hardware = s.state()
    assert hardware["mode"] == "PROXY", hardware
    assert hardware["relay"] == 0 and hardware["io_relay"] == 0, hardware
    assert hardware["tx"] == 0 and hardware["io_tx"] == 0, hardware
    assert hardware["speed"] == 0 and hardware["incline"] == 0, hardware
    assert hardware["fault"] == 1, hardware


def inject_relay_feedback_fault(s, take_belt=None):
    """Pin K1 to Bypass while Emulating and observe the fail-closed result."""
    # BLE: `take_belt` puts 3.0 mph on the belt; by default the Treddy app's
    # SetSpeed (which, like POST /api/speed, starts a manual run).
    if take_belt is None:
        assert set_speed(s, CONN, 30) == 0
    else:
        take_belt()
    wire_wait(s, CONN, WIRE_3, timeout=60)
    idx0 = s.audit_events()[-1][0] + 1
    s.cmd_ok("QT k1 bypass")
    fault_idx = s.wait_audit("emergency:relay_feedback_invalid", since=idx0, timeout=30)
    assert_proxy_fault_stop(s)
    return fault_idx


def wait_for_qualified_bypass(s):
    """Restore the relay model, then give Bypass a measured guest-time hold."""
    s.cmd_ok("QT k1 auto")
    frame_from = s.audit_events()[-1][0] + 1
    wait_guest_time_delta(s, 1_000_000, timeout=60)
    s.wait_audit("complete_console_frame", since=frame_from, timeout=15)


# ---------------------------------------------------------------------------
# ATTACK A — A MANUAL COMMAND PERSISTS WITHOUT CLIENT TRAFFIC.
#
# `SafetyController::acquire` gives a non-Executor transport
# `LeaseExpiry::Manual(now + MANUAL_LEASE_US)` = 4 s, renewed only by an
# ACCEPTED `command_motion` or by `heartbeat()`. The owner decision for bd
# precor-9_3x-3yk (2026-11-28, after the first run on the real treadmill): the
# device renews the owner's lease while the app is there. Over BLE that is the
# Treddy peer's HEARTBEAT (control::keep_treddy_leases), which the tablet sends
# about once a second for as long as it runs, so a user who set a speed and
# started walking keeps the belt; an app that goes away entirely stops it
# within the 4 s lease.
#
# repro: env -C tools/qemu_scenarios python3 -m pytest \
#          test_ble_attacks.py -k test_a_ -q -s
# ---------------------------------------------------------------------------


def test_a_manual_speed_survives_ten_seconds_while_the_treddy_is_connected(qemu):
    s = boot(qemu)
    # BLE: "connected" is the peer's heartbeat being accepted (the /ws hello).
    beat(s, CONN)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    assert st(s)["mode"] == MODE_EMULATE
    n0 = next_audit(s)

    # Do NOTHING for ten seconds but stay connected, exactly as the app
    # does while a user walks: no further request. BLE: ten GUEST seconds of
    # heartbeats only (the clock the lease runs on, not wall time).
    t0 = time.monotonic()
    hold_guest(s, CONN, 10, timeout=120)

    after = st(s)
    events = [t for i, t in s.audit_events() if i >= n0 and t != "complete_console_frame"]
    expired = [e for e in events if "lease_expired" in e]
    print(f"\nATTACK A: {time.monotonic()-t0:.1f}s connected -> frame={after}")
    print(f"          audit(non-frame): {events[:40]}")
    assert not expired, (
        "the belt was emergency-stopped by the 4 s manual lease with the app still "
        f"connected: {expired}; frame={after}"
    )
    assert after["mode"] == MODE_EMULATE, after
    assert after["emu_speed_tenths"] == 30, after
    assert after["flags"] & FLAG_RELAY, after
    # The device Stop still succeeds after the sustained renewal (the merged
    # test_stop_and_lease.py positive control ends with POST /api/program/stop).
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


def test_a_with_no_treddy_connected_the_lease_still_stops_the_belt(qemu):
    # The deadman half of the same decision: renewal is tied to a connected
    # app, not unconditional. No heartbeat, no renewal, and the belt stops
    # within the lease. It is HELD at zero in emulate rather than handed back
    # to the console's own stale setpoint (safety sweep H4).
    s = boot(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    assert st(s)["mode"] == MODE_EMULATE
    n0 = next_audit(s)

    # Eight seconds of the GUEST clock, the one that drives the lease: twice
    # the 4 s lease, and nothing renews it.
    t0 = time.monotonic()
    guest_start, guest_end = wait_guest_time_delta(s, 8_000_000, timeout=90)
    assert guest_end - guest_start >= 8_000_000

    after = st(s)
    events = [t for i, t in s.audit_events() if i >= n0 and t != "complete_console_frame"]
    print(f"\nATTACK A': 8 guest seconds ({time.monotonic()-t0:.1f}s wall) with no app -> frame={after}")
    print(f"           audit(non-frame): {events[:40]}")
    assert "hold_zero:lease_expired" in events, events
    assert after["mode"] == MODE_EMULATE, after
    assert after["flags"] & FLAG_RELAY, after
    assert after["emu_speed_tenths"] == 0, after
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK B — STOP MUST STOP.
#
# Stop is one public contract regardless of who owns the belt: command BOTH
# axes to zero, put those zeros on the motor wire, release ownership, and HOLD
# the belt at zero in emulate (safety sweep H4: handing K1 back to the console
# would restart the belt at the console's stale setpoint). This exercises the
# easy-to-miss manual case where ProgramState itself has no running plan to
# stop.
#
# repro: ...::test_b_program_stop_zeroes_a_manually_commanded_belt -q -s
# ---------------------------------------------------------------------------


def test_b_program_stop_zeroes_a_manually_commanded_belt(qemu):
    s = boot(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    assert set_incline(s, CONN, 10) == 0
    wire_wait(s, CONN, WIRE_INC_5, timeout=30)

    audit_from = s.audit_events()[-1][0] + 1
    tx_from = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_STOP) == 0
    # The Stop, or the 4 s manual lease if it ran out first: either way HELD.
    s.wait_audit("hold_zero:", since=audit_from, timeout=45, prefix=True)
    s.wait_tx_contains(WIRE_0, timeout=20, offset=tx_from)
    s.wait_tx_contains(WIRE_INC_0, timeout=20, offset=tx_from)
    after = st(s)
    print(f"\nATTACK B: after Stop -> {after}")
    assert after["emu_speed_tenths"] == 0 and after["emu_incline_half"] == 0, after
    assert after["mode"] == MODE_EMULATE and after["flags"] & FLAG_RELAY, after
    hardware = s.state()
    assert hardware["mode"] == "EMULATING", hardware
    assert hardware["relay"] == 1 and hardware["tx"] == 1, hardware
    assert hardware["io_relay"] == 1 and hardware["io_tx"] == 1, hardware
    assert hardware["speed"] == 0 and hardware["incline"] == 0, hardware
    s.assert_no_audit(lambda t: t.startswith("relay_cmd_off"), since=audit_from, label="after Stop")
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK D — CONSOLE TAKEOVER MUST STICK.
#
# A physical console button press emergency-stops and drops to PROXY
# (`emergency:console_takeover`). The safety loss must also become a sticky
# program pause. Otherwise, at the next interval boundary the executor can
# mint a fresh generation, re-acquire the free lease and re-enter emulate —
# taking the belt back from the human who just grabbed it.
#
# Two minimum-duration 10-second intervals put two boundaries inside the
# 25-second guest-time observation window.
#
# repro: ...::test_d_console_takeover_is_not_undone_by_the_running_program -q -s
# ---------------------------------------------------------------------------

TAKEOVER = [
    (10, 30, 0, b"A"),
    (10, 40, 0, b"B"),
    (600, 50, 0, b"C"),
]


def test_d_console_takeover_is_not_undone_by_the_running_program(qemu):
    s = boot(qemu)
    stage_and_start_program(s, CONN, b"Takeover", TAKEOVER)
    assert st(s)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60)

    ev = s.audit_events()
    idx0 = ev[-1][0] if ev else 0
    # Console button press: hmph 0 -> 2.0 mph at unchanged cadence.
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    takeover_idx = s.wait_audit("emergency:console_takeover", since=idx0, timeout=15)
    # Baseline at the takeover event itself, before waiting for the executor's
    # paused observation; otherwise a one-tick reacquisition can hide inside
    # the observation wait.
    tx0 = len(s.tx_bytes())
    took = st(s)
    assert took["mode"] == MODE_PROXY and not took["flags"] & FLAG_RELAY, took

    # The executor observes the loss on its next 1 s iteration. It must keep
    # the workout loaded/running for explicit Resume, but pause its clock at
    # the exact interval position where control was lost.
    paused = heartbeat_until(
        s,
        CONN,
        lambda f: f["flags"] & FLAG_RUNNING and f["flags"] & FLAG_PAUSED,
        timeout=15,
    )
    held = (
        paused["cur_iv"],
        paused["iv_elapsed_s"],
        paused["total_elapsed_s"],
    )
    # Observe 25 s of GUEST time — more than two complete 10 s intervals,
    # even though QEMU wall time is elastic. Poll throughout so a forbidden
    # audit event cannot roll out of the fixed-size ring under console traffic.
    # BLE: the tablet stays connected and heartbeats once a guest second; a
    # heartbeat renews only a lease its peer still owns, so it must not be the
    # way back in either. ANY `lease_acquired:` is forbidden (the Treddy
    # program's AppDeadman lease is minted on WSS, not EXECUTOR).
    takeover_t_us = s.state()["t_us"]
    observed_t_us = takeover_t_us
    deadline = time.monotonic() + 180
    next_idx = takeover_idx + 1
    observed_events = [(takeover_idx, "emergency:console_takeover")]
    samples = []
    sampled_second = -1
    forbidden = []
    reclaimed = None
    while observed_t_us - takeover_t_us < 25_000_000:
        f = st(s)
        if f["mode"] != MODE_PROXY or f["flags"] & FLAG_RELAY:
            reclaimed = f
            break
        hw = s.state()
        observed_t_us = hw["t_us"]
        guest_second = hw["t_us"] // 1_000_000
        if guest_second > sampled_second:
            sampled_second = guest_second
            beat(s, CONN)
            samples.append(
                (
                    guest_second,
                    f["mode"],
                    bool(f["flags"] & FLAG_RELAY),
                    bool(f["flags"] & FLAG_PAUSED),
                    f["cur_iv"],
                    f["iv_elapsed_s"],
                    f["total_elapsed_s"],
                )
            )
        for idx, text in s.audit_events():
            if idx >= next_idx:
                next_idx = idx + 1
                if text != "complete_console_frame":
                    observed_events.append((idx, text))
                if text.startswith("lease_acquired:") or text == "relay_cmd_on":
                    forbidden.append((idx, text))
        if time.monotonic() > deadline:
            raise AssertionError("guest did not advance 25 s while observing console takeover")
        time.sleep(0.2)

    after = st(s)
    assert observed_t_us - takeover_t_us >= 25_000_000
    post_takeover_wire = s.tx_bytes()[tx0:]
    nonzero_motor = nonzero_speed_frames(post_takeover_wire)
    print(f"\nATTACK D: reclaimed={reclaimed}")
    print(f"          program={after}")
    print(f"          forbidden audit={forbidden}")
    print(f"          nonzero motor frames={nonzero_motor}")
    print(f"          indexed audit={observed_events}")
    print(f"          guest samples={samples}")
    print(f"          guest monotonic delta_us={observed_t_us - takeover_t_us}")
    assert reclaimed is None, f"the running program took the belt back: {reclaimed}"
    assert after["flags"] & FLAG_RUNNING and after["flags"] & FLAG_PAUSED, after
    assert (
        after["cur_iv"],
        after["iv_elapsed_s"],
        after["total_elapsed_s"],
    ) == held, (
        f"safety-paused program advanced: {held} -> "
        f"{(after['cur_iv'], after['iv_elapsed_s'], after['total_elapsed_s'])}"
    )
    assert not forbidden, f"executor reacquired control after takeover: {forbidden}"
    assert not nonzero_motor, f"nonzero motor frames after takeover: {nonzero_motor}"

    # Restoring healthy console intent is still insufficient by itself. The
    # one user action below is the explicit Resume (BLE: the Resume op), and
    # it must continue from the exact safety-paused position.
    s.set_pacer_payload(synth.console_cycle_bytes(0, 0))
    frame_from = s.audit_events()[-1][0] + 1
    s.wait_audit("complete_console_frame", since=frame_from, timeout=15)
    entry_from = s.audit_events()[-1][0] + 1
    tx1 = len(s.tx_bytes())
    # BLE: Resume answers with a status, not the program, and the clock runs
    # again the moment it commits, so a STATE_NOTIFY read after it is not the
    # position Resume continued from. The race hook's program-lock reading IS
    # the Resume instant, and `QT prog_epoch` the resumed clock's zero: their
    # difference is the exact position the program continued from.
    # `prog_epoch` probes up to 2 s ahead inside one interval, so the held
    # position must leave that much of interval A.
    assert held[1] <= TAKEOVER[held[0]][0] - 3, f"held too near a boundary to probe: {held}"
    rc, resumed_at = raced_at(s, lambda: stop_op(s, CONN, OP_RESUME))
    assert rc == 0 and resumed_at is not None, (rc, resumed_at)
    resumed = st(s)
    assert resumed["flags"] & FLAG_RUNNING and not resumed["flags"] & FLAG_PAUSED, resumed
    resumed_total = (resumed_at - prog_epoch(s)) // 1_000_000
    interval_start = sum(d for d, *_ in TAKEOVER[: resumed["cur_iv"]])
    assert (
        resumed["cur_iv"],
        resumed_total - interval_start,
        resumed_total,
    ) == held, (
        f"explicit Resume changed the held position: {held} -> "
        f"{(resumed['cur_iv'], resumed_total - interval_start, resumed_total)}"
    )
    s.wait_audit_sequence(ENTRY_SEQUENCE, since=entry_from, timeout=45)
    requested_tenths = TAKEOVER[held[0]][1]
    requested_wire = f"[hmph:{requested_tenths * 10:X}]".encode()
    assert requested_wire != WIRE_0
    wire_wait(s, CONN, requested_wire, timeout=45, offset=tx1)
    resumed_belt = st(s)
    assert resumed_belt["mode"] == MODE_EMULATE and resumed_belt["flags"] & FLAG_RELAY, resumed_belt
    assert resumed_belt["emu_speed_tenths"] == requested_tenths, resumed_belt
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK E — IS A LATCHED FAULT PERMANENT, AND IS IT LATCHED FOR NOTHING?
#
# Before bd precor-9_3x-3yk: an ordinary 4 s lease expiry was followed by
# `proxy_feedback_invalid` (the contacts had not released by the time the mode
# was already PROXY), which latched a fault that NOTHING cleared, so one
# ordinary event disabled the belt until a power cycle. Reproduced on the real
# treadmill, Rev E board 1, 2026-11-28.
#
# The owner-approved contract change: a non-BYPASS feedback inside the 50 ms
# release settle window after an emergency stop does not latch
# (`proxy_feedback_settling`); past the window it latches as before, so a
# welded contact is still caught. `clear_fault` (reached by Treddy ResetFault)
# clears a latch only in PROXY, outside the window, with the contacts OBSERVED
# at rest.
#
# ONE recovery path (the merge of the 3yk design with the earlier
# health-gated recovery-entry draft): ResetFault is the only
# acknowledgement. A motion command, Start or Resume never clears a latch, and
# the clear also needs a qualified bypass run observed after the release and
# a healthy machine (TREAD_OK, a fresh console, an idle-low TX line). Clearing
# never moves the belt; the next command enters emulate the ordinary way.
#
# repro: env -C tools/qemu_scenarios python3 -m pytest \
#          test_ble_attacks.py -k test_e_ -q -s
# ---------------------------------------------------------------------------


def test_e_a_lease_expiry_does_not_latch_a_fault(qemu):
    s = boot(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    idx0 = s.audit_events()[-1][0]

    wait_guest_time_delta(s, 6_000_000, timeout=90)  # no app: the 4 s lease expires
    after = st(s)
    events = [t for i, t in s.audit_events() if i > idx0 and t != "complete_console_frame"]
    print(f"\nATTACK E-A: frame={after}\n            audit(non-frame)={events[:30]}")
    # Since safety sweep H4 the expiry HOLDS the belt at zero with K1 closed.
    assert "hold_zero:lease_expired" in events, events
    assert "proxy_feedback_invalid" not in events, events
    assert not after["flags"] & FLAG_FAULT, after
    assert s.state()["fault"] == 0, s.state()

    # And the belt can be driven again straight away, exactly as the app would.
    # BLE contract (ruling R11): the expiry safety-paused the app's manual run,
    # and over BLE a speed never resumes a safety-paused run; only an explicit
    # Resume does. So the speed is refused, exactly INHIBITED, and moves
    # nothing; then Resume and the speed drive the belt. That nothing latched
    # is what lets them, which is this attack's point.
    tx_refused = len(s.tx_bytes())
    rc = set_speed(s, CONN, 20)
    assert rc == ATT_ERR_INHIBITED, f"{rc:#x}"
    refused = st(s)
    assert refused["emu_speed_tenths"] == 0 and not refused["flags"] & FLAG_FAULT, refused
    hardware = s.state()
    assert hardware["speed"] == 0 and hardware["fault"] == 0, hardware
    # The refused speed moved nothing: the held belt's wire carries a fresh
    # zero after it, and no nonzero speed up to the Resume.
    s.wait_tx_contains(WIRE_0, timeout=20, offset=tx_refused)
    refused_window = s.tx_bytes()[tx_refused:]
    assert not nonzero_speed_frames(refused_window), refused_window
    assert stop_op(s, CONN, OP_RESUME) == 0
    tx_go = len(s.tx_bytes())
    assert set_speed(s, CONN, 20) == 0
    wire_wait(s, CONN, WIRE_2, timeout=20, offset=tx_go)
    s.stop_pacer()


def test_e_a_console_takeover_release_does_not_latch_a_fault(qemu):
    """The 3yk regression on the release path that is still a NORMAL relay
    release after the hand-back hold: a console press while emulating opens
    K1 (`emergency:console_takeover`). The release-settle window must not
    false-latch `proxy_feedback_invalid` on that ordinary release."""
    s = boot(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    idx0 = s.audit_events()[-1][0]

    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))  # the human presses 2.0
    s.wait_audit("emergency:console_takeover", since=idx0 + 1, timeout=30)
    wait_guest_time_delta(s, 3_000_000, timeout=90)  # past the release settle
    after = st(s)
    events = [t for i, t in s.audit_events() if i > idx0 and t != "complete_console_frame"]
    print(f"\nATTACK E-A2: frame={after}\n             audit(non-frame)={events[:30]}")
    assert after["mode"] == MODE_PROXY and not after["flags"] & FLAG_RELAY, after
    assert "proxy_feedback_invalid" not in events, events
    assert not after["flags"] & FLAG_FAULT, after
    assert s.state()["fault"] == 0, s.state()
    s.stop_pacer()


def test_e_b_a_welded_relay_stays_latched_until_it_releases_then_reset_clears_it(qemu):
    s = boot(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    s.cmd_ok("QT k1 stuck")  # the contacts weld where they are: energised

    # A console press releases K1 (a lease expiry now HOLDS the belt with K1
    # closed, safety sweep H4, so it no longer exercises a release): the relay
    # is commanded off but stays closed.
    idx0 = s.audit_events()[-1][0] + 1
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", since=idx0, timeout=30)
    s.wait_audit("proxy_feedback_invalid", since=idx0, timeout=30)
    latched = st(s)
    assert latched["flags"] & FLAG_FAULT, latched
    assert s.state()["fault"] == 1, s.state()
    assert "proxy_feedback_invalid" in [t for _, t in s.audit_events()], "a weld must still latch"

    rc = stop_op(s, CONN, OP_RESET_FAULT)
    print(f"\nATTACK E-B: reset while welded -> {rc:#x}")
    assert rc == ATT_ERR_FAULT_LATCHED, f"{rc:#x}"
    assert st(s)["flags"] & FLAG_FAULT
    assert s.state()["fault"] == 1, s.state()

    s.cmd_ok("QT k1 auto")  # the contacts release
    # Past the 50 ms settle window, with a bypass run long enough to qualify.
    wait_guest_time_delta(s, 500_000, timeout=60)
    rc = stop_op(s, CONN, OP_RESET_FAULT)
    print(f"            reset once released -> {rc:#x}")
    assert rc == 0, f"{rc:#x}"
    assert not st(s)["flags"] & FLAG_FAULT
    assert s.state()["fault"] == 0, s.state()
    assert "fault_cleared" in [t for _, t in s.audit_events()]

    # BLE contract (ruling R11): POST /api/reset also cleared the program;
    # ResetFault clears only the latch. The console press that exposed the
    # weld paused the app's manual run as a console takeover, and that claim
    # outlives the reset, so a speed is refused as the console's until an
    # explicit Resume takes the belt back (Task 2's F4).
    tx_refused = len(s.tx_bytes())
    rc = set_speed(s, CONN, 20)
    assert rc == ATT_ERR_CONSOLE_HAS_BELT, f"{rc:#x}"
    # The refused speed moved nothing: the console still has the belt (Proxy,
    # K1 open, TX off) and no nonzero speed reached the wire up to the Resume.
    assert_state(s, mode="PROXY", relay=0, tx=0, fault=0)
    refused_window = s.tx_bytes()[tx_refused:]
    assert not nonzero_speed_frames(refused_window), refused_window
    assert stop_op(s, CONN, OP_RESUME) == 0
    tx_go = len(s.tx_bytes())
    assert set_speed(s, CONN, 20) == 0
    wire_wait(s, CONN, WIRE_2, timeout=20, offset=tx_go)  # after the reset the belt drives again
    s.stop_pacer()


# An FTMS peer on its own handle: Set Target Speed 4.83 km/h = 3.0 mph.
FTMS_CONN = 2
FTMS_KMH_3 = (0xE3, 0x01)


def test_e_c_a_motion_command_never_acknowledges_a_latched_fault(qemu):
    # BLE contract (ruling R11): a speed never resumes a SAFETY-PAUSED run, so
    # with the app's manual run paused by the fault the speed would be refused
    # (ATT_ERR_INHIBITED) before the controller is ever asked, and this attack
    # would prove nothing about the latch. The belt is therefore taken by an
    # FTMS peer, which owns the manual lease and creates no program: when the
    # fault latches there is no run to pause, and the app's fresh speed below
    # is a new manual-run entry that the controller itself must refuse.
    s = boot(qemu)

    def ftms_takes_the_belt():
        reply = ble_cp(s, FTMS_CONN, OP_SET_TARGET_SPEED, *FTMS_KMH_3)
        assert reply == (OP_SET_TARGET_SPEED, RESULT_SUCCESS), reply

    fault_idx = inject_relay_feedback_fault(s, ftms_takes_the_belt)
    wait_for_qualified_bypass(s)
    assert_proxy_fault_stop(s)
    assert not st(s)["flags"] & FLAG_RUNNING, "a program would make the speed a Resume"

    # Every physical prerequisite is restored, and a fresh positive speed is
    # still refused: it is a command, not an acknowledgement.
    request_from = s.audit_events()[-1][0] + 1
    tx0 = len(s.tx_bytes())
    rc = set_speed(s, CONN, 20)
    print(f"\nATTACK E-C: speed against a latch -> {rc:#x}")
    # BLE: the HTTP 409 for a controller refusal is ATT_ERR_REFUSED.
    assert rc == ATT_ERR_REFUSED, f"{rc:#x}"
    s.wait_audit("entry_rejected:fault_latched", since=request_from, timeout=15)
    assert_proxy_fault_stop(s)
    s.assert_no_audit(
        lambda text: text == "fault_cleared" or text == "relay_cmd_on",
        since=fault_idx + 1,
        label="before the explicit reset",
    )
    refused_window = s.tx_bytes()[tx0:]
    assert WIRE_2 not in refused_window
    assert not nonzero_speed_frames(refused_window), refused_window

    # The reset clears the latch and moves nothing.
    reset_from = s.audit_events()[-1][0] + 1
    tx_reset = len(s.tx_bytes())
    assert stop_op(s, CONN, OP_RESET_FAULT) == 0
    s.wait_audit("fault_cleared", since=reset_from, timeout=15)
    cleared = st(s)
    assert not cleared["flags"] & FLAG_FAULT, cleared
    assert s.state()["fault"] == 0, s.state()
    assert cleared["mode"] == MODE_PROXY and not cleared["flags"] & FLAG_RELAY, cleared
    s.assert_no_audit(
        lambda text: text == "relay_cmd_on",
        since=reset_from,
        label="a reset that only clears",
    )

    # The next command enters emulate through the complete normal choreography.
    entry_from = s.audit_events()[-1][0] + 1
    tx_go = len(s.tx_bytes())
    reset_window = s.tx_bytes()[tx_reset:tx_go]
    assert not nonzero_speed_frames(reset_window), reset_window
    assert set_speed(s, CONN, 20) == 0
    s.wait_audit_sequence(ENTRY_SEQUENCE, since=entry_from, timeout=45)
    wire_wait(s, CONN, WIRE_2, timeout=45, offset=tx_go)
    after = st(s)
    assert after["mode"] == MODE_EMULATE and after["flags"] & FLAG_RELAY, after
    assert after["emu_speed_tenths"] == 20 and not after["flags"] & FLAG_FAULT, after
    assert s.state()["fault"] == 0, s.state()
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK F — AN UNHEALTHY RESET NEVER CLEARS THE LATCH.
#
# A reset is an attempt, not a reset button. With the contacts proven at rest
# but TREAD_OK held low, every ResetFault must answer ATT_ERR_FAULT_LATCHED,
# keep the bridge in Proxy at zero with relay/TX off, and leave the original
# relay-feedback fault latched. Once TREAD_OK is restored the same request
# clears it.
# ---------------------------------------------------------------------------


def test_f_unhealthy_resets_keep_the_fault_latched(qemu):
    s = boot(qemu)
    fault_idx = inject_relay_feedback_fault(s)
    tx0 = len(s.tx_bytes())
    wait_for_qualified_bypass(s)
    s.cmd_ok("QT tread 0")

    rejected = []
    for attempt in range(3):
        request_from = s.audit_events()[-1][0] + 1
        rc = stop_op(s, CONN, OP_RESET_FAULT)
        rejected.append(rc)
        assert rc == ATT_ERR_FAULT_LATCHED, (attempt, f"{rc:#x}")
        s.wait_audit("fault_clear_refused:tread_not_ok", since=request_from, timeout=15)
        assert_proxy_fault_stop(s)

    s.assert_no_audit(
        lambda text: text == "fault_cleared" or text == "relay_cmd_on",
        since=fault_idx + 1,
        label="across unhealthy resets",
    )
    assert WIRE_2 not in s.tx_bytes()[tx0:]
    print(f"\nATTACK F: rejected resets={[hex(r) for r in rejected]}")

    s.cmd_ok("QT tread 1")
    reset_from = s.audit_events()[-1][0] + 1
    assert stop_op(s, CONN, OP_RESET_FAULT) == 0
    s.wait_audit("fault_cleared", since=reset_from, timeout=15)
    assert not st(s)["flags"] & FLAG_FAULT
    assert s.state()["fault"] == 0, s.state()
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK G — INCLINE CONVERSION IS TOTAL AND REJECTION IS ATOMIC.
#
# The edge converts parsed hundredths to half-percent units with total `/ 50`
# arithmetic, then leaves range enforcement to the safety controller. A
# rejected extreme value must be atomic: refused, unchanged status, and no
# wire frame carrying any newly derived incline.
#
# BLE: SetIncline carries half-percent units as an i16, so there is no text
# conversion to wrap; the most extreme value the wire can carry is i16::MIN.
#
# repro: ...::test_g_incline_conversion_does_not_wrap -q -s
# ---------------------------------------------------------------------------

INCLINE_I16_MIN = -32768


def test_g_incline_conversion_does_not_wrap(qemu):
    s = boot(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    assert set_incline(s, CONN, 10) == 0
    wire_wait(s, CONN, WIRE_INC_5, timeout=30)
    before = st(s)

    tx_from = len(s.tx_bytes())
    rc = set_incline(s, CONN, INCLINE_I16_MIN)
    after = st(s)
    hold_guest(s, CONN, 1, timeout=60)
    post_rejection = s.tx_bytes()[tx_from:]
    incline_tokens = re.findall(rb"\[inc:([0-9A-F]+)\]", post_rejection)
    print(f"\nATTACK G: reply={rc:#x}")
    print(f"          before={before['emu_incline_half']}  after={after['emu_incline_half']}")
    print(f"          post-rejection incline wire={incline_tokens}")
    assert rc == ATT_ERR_REFUSED, f"{rc:#x}"
    assert after["emu_incline_half"] == before["emu_incline_half"], (before, after)
    assert incline_tokens, "no post-rejection motor cycle was captured"
    assert set(incline_tokens) == {b"A"}, (
        f"rejected incline changed the motor wire: {incline_tokens}"
    )
    s.stop_pacer()
