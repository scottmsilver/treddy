"""The program owns treddy motion (Pi-parity plan v2, WP-A).

`server.py::_apply_speed` / `_apply_incline`, on the device:

  * a positive speed with nothing running starts a "60-Min Manual" program
    (`ensure_manual`): every workout has a program;
  * a speed or incline during a MANUAL run splits it (`split_for_manual`), so
    the run records the course actually walked;
  * during a STRUCTURED program it overrides the current interval until the
    next boundary;
  * speed 0 is a Stop (critic A1): the program and the session end, the
    session as `user_stop`;
  * none of it takes a lease from the executor or cycles the relay.

The commands run under the treddy's heartbeat, as the treddy does, so the
manual runs' 4 s deadman (test_ble_deadman.py) is renewed throughout.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ble_program_motion.py -q -s
"""

# BLE twin of `test_program_motion.py`. No NIC, no HTTP: `blec.boot(qemu)`.
# The app is a Treddy GATT peer on CONN.
#
# Mapping: POST /api/speed and /api/incline are Treddy SetSpeed / SetIncline,
# /api/program/start is a staged program committed with Start,
# /api/program/stop is the Stop op, /api/program/pause is the Pause op and its
# resume half the Resume op. GET /api/status is STATE_NOTIFY (the commanded
# `emu_*`, mode, FLAG_RELAY) plus QTSTATE; GET /api/program is the ProgJson
# bulk read; the /ws `session` frame's `end_reason` is the run latched when
# the session ends (LastRunJson). HTTP 409 is the specific ATT code: 0x83 for
# a controller/range refusal, 0x87 when the console has the belt.
#
# The app's /ws (open in every original test: `armed` opened one) is the
# Treddy HEARTBEAT about once a guest second (`wire_wait`, `hold_guest`,
# `heartbeat_until`); a `ws.collect(n)` of n seconds is `hold_guest(n)`.

from __future__ import annotations

import itertools
import struct
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import synth  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from blec import (  # noqa: E402
    ATT_ERR_CONSOLE_HAS_BELT,
    ATT_ERR_REFUSED,
    FLAG_LAST_RUN_PENDING,
    FLAG_PAUSED,
    FLAG_RELAY,
    FLAG_RUNNING,
    MODE_EMULATE,
    MODE_PROXY,
    OP_PAUSE,
    OP_RESUME,
    OP_SET_SPEED,
    OP_STOP,
    beat,
    boot,
    control_write,
    frame,
    heartbeat_until,
    hold_guest,
    next_audit,
    nonzero_speed_frames,
    read_last_run,
    read_prog,
    set_incline,
    set_speed,
    stage_and_start_program,
    stop_op,
    texts_since,
    wire_wait,
)

#: The Treddy tablet (the app).
CONN = 1

_req = itertools.count(1)


def wire(mph: float) -> bytes:
    return f"[hmph:{round(mph * 100):X}]".encode()


def armed(qemu):
    s = boot(qemu)
    # The app's /ws hello: its first heartbeat.
    beat(s, CONN)
    return s


def st(s) -> dict:
    return frame(s, CONN)


def prog(s) -> dict:
    return read_prog(s, CONN, next(_req) & 0xFF)


def wait_frame(s, predicate, what: str, timeout: float = 90.0) -> dict:
    try:
        return heartbeat_until(s, CONN, predicate, timeout=timeout)
    except AssertionError as e:
        raise AssertionError(f"never observed {what}: {e}") from None


def no_lease_churn(s, since: int, label: str) -> None:
    events = texts_since(s, since)
    bad = [
        t
        for t in events
        if t.startswith("emergency:") or t.startswith("relay_cmd") or t.startswith("lease_acquired:")
    ]
    assert not bad, f"{label}: {bad} in {events[:40]}"


def final_run(s, timeout: float = 120.0) -> dict:
    """The run latched when its session ended (LastRunJson). A fresh boot has
    latched none (`run_seq` 0), so the first one seen is this test's."""
    deadline = time.monotonic() + timeout
    while True:
        r = read_last_run(s, CONN, next(_req) & 0xFF)
        if r["run_seq"] > 0:
            return r
        assert time.monotonic() < deadline, f"the run never finalised: {r}"
        beat(s, CONN)
        time.sleep(0.3)


def test_a_treddy_speed_starts_a_manual_program_and_changes_split_it(qemu):
    s = armed(qemu)
    assert set_speed(s, CONN, 30) == 0
    # The COMMANDED speed (STATE_NOTIFY `emu_speed_tenths`): the relay entry
    # has not completed when the write is answered.
    assert st(s)["emu_speed_tenths"] == 30, st(s)
    wire_wait(s, CONN, wire(3.0), timeout=60)
    p = prog(s)
    assert p["running"] is True and p["program"]["manual"] is True, p
    assert p["program"]["name"] == "60-Min Manual", p
    # Ruling R14: the Treddy manual program's first interval is named
    # "Manual" (HTTP and the Pi call it "Seg 1"); a split still adds "Seg 2".
    assert p["program"]["intervals"] == [
        {"name": "Manual", "duration": 3600, "speed": 3.0, "incline": 0.0}
    ], p

    hold_guest(s, CONN, 2.5)  # let Seg 1 run a couple of guest seconds
    n0 = next_audit(s)
    assert set_speed(s, CONN, 40) == 0
    assert st(s)["emu_speed_tenths"] == 40
    wire_wait(s, CONN, wire(4.0), timeout=60)
    hold_guest(s, CONN, 1.5)
    assert set_incline(s, CONN, 5) == 0  # 2.5 %
    assert st(s)["emu_incline_half"] == 5
    p = prog(s)
    ivs = p["program"]["intervals"]
    assert [iv["name"] for iv in ivs][:2] == ["Manual", "Seg 2"], ivs  # R14
    assert ivs[1]["speed"] == 4.0, ivs
    assert ivs[-1]["speed"] == 4.0 and ivs[-1]["incline"] == 2.5, ivs
    assert p["total_duration"] == 3600, f"a split changed the run's length: {p}"
    assert sum(iv["duration"] for iv in ivs[: p["current_interval"]]) <= p["total_elapsed"] + 1, p
    no_lease_churn(s, n0, "splitting a manual run")
    after = st(s)
    assert after["mode"] == MODE_EMULATE, after
    assert after["emu_speed_tenths"] == 40 and after["emu_incline_half"] == 5, after
    hw = s.state()
    assert hw["mode"] == "EMULATING" and hw["speed"] == 40 and hw["incline"] == 5, hw
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


def test_a_treddy_speed_overrides_a_structured_interval_until_its_boundary(qemu):
    s = armed(qemu)
    stage_and_start_program(s, CONN, b"Override", [(15, 30, 0, b"A"), (600, 20, 2, b"B")])
    assert st(s)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, wire(3.0), timeout=60)
    n0 = next_audit(s)
    assert set_speed(s, CONN, 50) == 0
    assert st(s)["emu_speed_tenths"] == 50
    wire_wait(s, CONN, wire(5.0), timeout=60)
    p = prog(s)
    assert p["program"]["intervals"][0]["speed"] == 3.0, f"an override rewrote the plan: {p}"
    assert p["running"] is True and p["current_interval"] == 0, p
    no_lease_churn(s, n0, "an override")

    # The boundary ends it: B's own speed, not the override.
    wait_frame(s, lambda f: f["cur_iv"] == 1, "interval B")
    tx0 = len(s.tx_bytes())
    wire_wait(s, CONN, wire(2.0), timeout=60, offset=tx0)
    assert st(s)["emu_speed_tenths"] == 20
    assert s.state()["speed"] == 20
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


def test_speed_zero_ends_the_program_and_the_session_as_user_stop(qemu):
    """Critic A1: `_apply_speed(0)` with a session active stops the program and
    ends the session `user_stop`. Through the ONE stop path: the belt is held
    at zero and the lease released, never a 'Seg N' at zero."""
    s = armed(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, wire(3.0), timeout=60)
    hold_guest(s, CONN, 7)  # past the recorder's 5 s minimum
    assert st(s)["session_elapsed_s"] >= 5, st(s)
    n0 = next_audit(s)
    assert set_speed(s, CONN, 0) == 0
    assert st(s)["emu_speed_tenths"] == 0
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=30)
    p = prog(s)
    assert p["running"] is False and p["completed"] is False, p
    assert len(p["program"]["intervals"]) == 1, f"speed 0 split the run: {p}"
    assert "owns=0" in s.cmd_ok("QT program_owner")
    rec = final_run(s)
    assert rec["end_reason"] == "user_stop", rec
    ended = st(s)
    # The session is over (`active: false`): nothing running, its run latched.
    assert not ended["flags"] & FLAG_RUNNING, ended
    assert ended["flags"] & FLAG_LAST_RUN_PENDING, ended
    s.stop_pacer()


def test_speed_out_of_the_program_range_changes_nothing(qemu):
    s = armed(qemu)
    tx0 = len(s.tx_bytes())
    for bad in (3, 125):  # 0.3 and 12.5 mph
        assert set_speed(s, CONN, bad) == ATT_ERR_REFUSED, bad
    # -1.0 mph: SetSpeed's field is a u16, so a client's -10 tenths arrives as
    # its two's-complement bytes.
    assert control_write(s, CONN, OP_SET_SPEED, struct.pack("<h", -10)) == ATT_ERR_REFUSED
    p = prog(s)
    assert p["program"] is None and p["running"] is False, p
    assert st(s)["mode"] == MODE_PROXY
    assert s.state()["mode"] == "PROXY"
    # Lesson 15: nothing reached the motor in the refused window.
    s.wait_audit("complete_console_frame", since=next_audit(s), timeout=15)
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:]), nonzero_speed_frames(s.tx_bytes()[tx0:])
    s.stop_pacer()


def test_while_paused_an_incline_is_recorded_and_a_speed_resumes(qemu):
    """Paused means held at zero. An incline is recorded into the run and
    moves nothing; a positive speed is "go" (the Pi's `_apply_speed` drives a
    paused belt): it resumes the run at that speed, with the recorded
    incline, through the ordinary entry."""
    s = armed(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, wire(3.0), timeout=60)
    hold_guest(s, CONN, 2.5)
    assert stop_op(s, CONN, OP_PAUSE) == 0
    assert st(s)["flags"] & FLAG_PAUSED
    tx0 = len(s.tx_bytes())
    assert set_incline(s, CONN, 4) == 0  # 2.0 %
    paused = st(s)
    assert paused["emu_speed_tenths"] == 0, f"an incline moved a paused run: {paused}"
    assert s.state()["speed"] == 0
    hold_guest(s, CONN, 2.0)
    assert wire(3.0) not in s.tx_bytes()[tx0:], "the belt moved while paused"
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:]), "the belt moved while paused"
    assert prog(s)["paused"] is True
    assert set_speed(s, CONN, 45) == 0
    wire_wait(s, CONN, wire(4.5), timeout=60, offset=tx0)
    wire_wait(s, CONN, b"[inc:4]", timeout=60, offset=tx0)
    p = prog(s)
    assert p["running"] is True and p["paused"] is False, p
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()


def test_after_a_console_takeover_a_speed_does_not_resume_the_run(qemu):
    """Owner decision: a console press that pauses a program gives the belt to
    the person on the treadmill. A treddy speed must not resume the run or take
    the belt back; it is refused with a 409 that says the console has it. Only
    an explicit Resume (the pause toggle, or the coach's resume) restarts the
    run. A USER pause is different: a speed there still resumes (above)."""
    s = armed(qemu)
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, wire(3.0), timeout=60)
    n0 = next_audit(s)
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))  # the human presses 2.0
    s.wait_audit("emergency:console_takeover", since=n0, timeout=30)
    wait_frame(s, lambda f: f["flags"] & FLAG_PAUSED, "the takeover pausing the run", timeout=30)

    n1, tx0 = next_audit(s), len(s.tx_bytes())
    # The 409 "the console has the belt" is ATT_ERR_CONSOLE_HAS_BELT.
    assert set_speed(s, CONN, 45) == ATT_ERR_CONSOLE_HAS_BELT
    hold_guest(s, CONN, 2.0)
    p = prog(s)
    assert p["running"] is True and p["paused"] is True, f"a speed resumed a taken-over run: {p}"
    after = st(s)
    assert after["mode"] == MODE_PROXY and not after["flags"] & FLAG_RELAY, after
    hw = s.state()
    assert hw["mode"] == "PROXY" and hw["relay"] == 0, hw
    sent = s.tx_bytes()[tx0:]
    assert wire(4.5) not in sent, "the device drove the motor after the takeover"
    assert not nonzero_speed_frames(sent), nonzero_speed_frames(sent)
    bad = [t for t in texts_since(s, n1) if t.startswith("lease_acquired:") or t == "relay_cmd_on"]
    assert not bad, f"a refused speed took the belt: {bad}"

    # The explicit Resume does restart it, at the run's own speed.
    s.set_pacer_payload(synth.console_cycle_bytes(0, 0))
    s.wait_audit("complete_console_frame", since=next_audit(s), timeout=15)
    assert stop_op(s, CONN, OP_RESUME) == 0
    assert not st(s)["flags"] & FLAG_PAUSED
    wire_wait(s, CONN, wire(3.0), timeout=60, offset=tx0)
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()
