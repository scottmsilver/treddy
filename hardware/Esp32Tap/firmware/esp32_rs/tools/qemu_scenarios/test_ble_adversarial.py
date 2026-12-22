"""ADVERSARIAL review scenarios — belt-safety and memory attacks.

Written by the safety/memory reviewer. Every assertion here is a claim about
the DEVICE, observed through the guest's own audit ring, wire capture and HTTP
surface. Nothing sleeps on wall time for a guest fact.
"""

# BLE twin of the belt-safety half of `test_adversarial.py`. The app is a
# Treddy GATT peer on CONN. No NIC, no HTTP: `blec.boot(qemu)`.
#
# Mapping: /api/program/start is a staged program committed with Start (over a
# running program, the commit action is the test's parameter, see
# test_switching_workouts_with_start_body_works), /api/program/quick-start is
# QuickStart, /api/speed and /api/incline are SetSpeed / SetIncline,
# /api/program/stop is the Stop op. GET /api/status is STATE_NOTIFY plus
# QTSTATE (lesson 13: a fault is FLAG_FAULT and QTSTATE `fault` both), GET
# /api/program is the ProgJson bulk read. HTTP 200 is ATT status 0 (the
# reply's `ok: true`; its `running: true` is FLAG_RUNNING on the next read);
# HTTP 409 is the specific ATT code (0x83, `Reject::Refused`).
#
# The app's open /ws is the Treddy peer's HEARTBEAT, about once a guest
# second. Only test_clamps_are_the_controllers_and_are_not_pre_validated_away
# holds one for the whole test; elsewhere the port heartbeats only while it
# waits for the setup's first wire frame, then sends none, so the 4 s app
# deadman runs as it did over HTTP.
#
# Ported with their HTTP framing left out:
#   * test_hammering_accepted_and_rejected_writes_does_not_degrade_the_device:
#     the accepted overrides and the rejected (oversized, malformed) loads,
#     60 rounds, as BLE writes; the lying-Content-Length case and GET
#     /api/profiles are HTTP-only.
#   * test_repeated_program_loads_do_not_accumulate: 80 maximal loads and a
#     rejected one, as BLE staging (a duration is a u16 on the wire, so the
#     longest interval is 65535 s, not 86400 s).
#
# Not ported (HTTP/TLS/NIC request handling, not a BLE surface; each is gone
# with the NIC):
#   * test_connection_churn_and_abrupt_disconnects: TLS handshakes.
#   * test_idle_sockets_graded_denial_of_the_stop_button: httpd sockets.
#   * test_one_idle_socket_blocks_the_server_for_the_handshake_timeout: TLS.
#   * test_free_heap_converges_under_a_sustained_request_storm: HTTP and /ws
#     request storms.

from __future__ import annotations

import itertools
import re
import struct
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
    ATT_ERR_REFUSED,
    CHAR_CMD_CONTROL,
    FLAG_FAULT,
    FLAG_RELAY,
    FLAG_RUNNING,
    FLAG_TREAD_OK,
    MODE_EMULATE,
    OP_PROG_BEGIN,
    OP_PROG_CHUNK,
    OP_PROG_COMMIT,
    OP_SET_SPEED,
    OP_STOP,
    PROG_COMMIT_LOAD_AND_START,
    PROG_COMMIT_LOAD_ONLY,
    assert_driving_now,
    beat,
    boot,
    boots,
    control_write,
    frame,
    gatt_write,
    next_audit,
    nonzero_speed_frames,
    quick_start,
    read_prog,
    set_incline,
    set_speed,
    stage_and_start_program,
    stage_program,
    stop_op,
    texts_since,
    wire_wait,
)

#: The Treddy tablet (the app).
CONN = 1

PROGRAM_NAME = b"Adversarial"
PROGRAM = [
    (600, 30, 0, b"A"),  # 3.0 mph
    (600, 40, 2, b"B"),  # 4.0 mph, 1.0 %
]

WIRE_3 = b"[hmph:12C]"  # 3.00 mph -> 300 -> 0x12C
WIRE_2 = b"[hmph:C8]"  # 2.00 mph
WIRE_0 = b"[hmph:0]"

#: `ble_core::treddy::PROG_COMMIT_REPLACE_ACTIVE`: stop the running program,
#: then load and start the new one.
PROG_COMMIT_REPLACE_ACTIVE = 2

_req = itertools.count(1)


def armed(qemu):
    return boot(qemu)


def prog(s) -> dict:
    return read_prog(s, CONN, next(_req) & 0xFF)


def start_program(s) -> None:
    """/api/program/start PROGRAM, then the wait for its first moving frame.
    The Treddy heartbeats only while it waits (setup)."""
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60)


def assert_mode_emulate(s) -> None:
    """GET /api/status `mode == "emulate"`."""
    f = frame(s, CONN)
    hw = s.state()
    assert f["mode"] == MODE_EMULATE and hw["mode"] == "EMULATING", (f, hw)


def assert_no_fault(s) -> None:
    """GET /api/status `fault is False`: the BLE flag and the controller's own."""
    f = frame(s, CONN)
    hw = s.state()
    assert not f["flags"] & FLAG_FAULT and hw["fault"] == 0, (f, hw)


def raw_speed(s, conn: int, value: int) -> int:
    """SetSpeed with the 16-bit field written as given (two's complement for a
    negative), so a value the app's float could carry but a u16 cannot is
    still sent rather than refused by the test's own `struct.pack`."""
    return control_write(s, conn, OP_SET_SPEED, struct.pack("<H", value & 0xFFFF))


def tokens(wire: bytes, key: bytes) -> set[bytes]:
    return set(re.findall(rb"\[" + key + rb":([0-9A-F]+)\]", wire))


#: `ble_core::treddy::MAX_STAGED_INTERVALS`.
MAX_STAGED_INTERVALS = 24


def begin(s, total: int, name: bytes, crc32: int = 0) -> int:
    """A raw ProgBegin (the staging header). Returns the ATT status."""
    payload = struct.pack("<BBBBIHHB", 1, OP_PROG_BEGIN, total, 0, crc32, 165, 10, len(name)) + name
    return gatt_write(s, CONN, CHAR_CMD_CONTROL, payload)


def load_oversized(s) -> int:
    """/api/program/load with more intervals than the device can hold: refused
    at Begin, before a byte is staged."""
    return begin(s, MAX_STAGED_INTERVALS + 1, b"x")


def load_malformed(s) -> int:
    """/api/program/load with a body that does not parse: a staged program
    whose CRC does not match its Begin, committed LOAD_ONLY. Begin and chunk
    are each well formed; the Commit's ATT status is returned."""
    assert begin(s, 1, b"bad crc") == 0
    chunk = struct.pack("<BBBB", 2, OP_PROG_CHUNK, 0, 1) + struct.pack("<HBbB", 10, 10, 0, 1) + b"x"
    assert gatt_write(s, CONN, CHAR_CMD_CONTROL, chunk) == 0
    return gatt_write(s, CONN, CHAR_CMD_CONTROL, struct.pack("<BBB", 3, OP_PROG_COMMIT, PROG_COMMIT_LOAD_ONLY))


# ---------------------------------------------------------------------------
# ATTACK 1 — quick-start while a program is already running.
#
# `post_impl` V_QUICK stops the running program with `release_belt=True`, which
# runs PLAN's normal EXIT (request_normal_exit -> ExitWaitGap). It then loads
# and starts the new program IN THE SAME LOCK HOLD and drives that plan — while
# the controller is still in ExitWaitGap. `control::command` accepts the motion
# (it is still the lease owner), but the exit continues to PROXY and nothing
# ever re-commands, so the Quick Start belt never moves.
# ---------------------------------------------------------------------------


def test_quick_start_over_a_running_program_actually_moves_the_belt(qemu):
    s = armed(qemu)

    start_program(s)
    assert_mode_emulate(s)

    tx0 = len(s.tx_bytes())
    n0 = next_audit(s)

    # The Lobby's Quick Start button, pressed while a workout runs.
    assert quick_start(s, CONN, 20, 0, 60) == 0
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    # Ruling R13: the BLE Quick Start program is named "Quick Start" (the
    # original pinned the Pi's `ensure_manual` name, "60-Min Manual").
    p = prog(s)
    assert p["program"]["name"] == "Quick Start", p

    # THE CLAIM UNDER TEST: a program the device reports as RUNNING must
    # actually be driving the belt.
    deadline = time.monotonic() + 60
    seen = False
    while time.monotonic() < deadline:
        if WIRE_2 in s.tx_bytes()[tx0:]:
            seen = True
            break
        time.sleep(0.25)
    st2 = (frame(s, CONN), s.state())
    assert seen, (
        "quick-start reported running=True but 2.0 mph never reached the motor "
        f"wire; status={st2}; audit tail={texts_since(s, n0)[:40]}"
    )
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK 2 — hammering accepted and rejected writes.
# ---------------------------------------------------------------------------


def test_hammering_accepted_and_rejected_writes_does_not_degrade_the_device(qemu):
    # BLE: the accepted override is a Treddy SetSpeed, the oversized load a
    # Begin past MAX_STAGED_INTERVALS, the malformed load a CRC-mismatched
    # Commit, the read-only endpoints STATE_NOTIFY and ProgJson. The lying
    # Content-Length (d) and GET /api/profiles are HTTP framing and are not
    # ported. The Treddy heartbeats once a round: the app is there.
    s = armed(qemu)
    start_program(s)

    boots0 = boots(s)
    codes = {}

    def bump(c):
        codes[c] = codes.get(c, 0) + 1

    for i in range(60):
        beat(s, CONN)
        # a) app speed during a structured program: an override under the
        #    executor's own lease (WP-A), accepted every time, never a fight
        bump(("speed", set_speed(s, CONN, 50)))
        # b) oversized program -> refused at admission, before parsing
        bump(("big", load_oversized(s)))
        # c) malformed program -> refused by the parser
        bump(("malformed", load_malformed(s)))
        # e) read-only endpoints
        frame(s, CONN)
        prog(s)

    # The device is ALIVE and the workout it was given is still running on its
    # own clock, unaffected by the hammering.
    p = prog(s)
    assert p["running"] is True, p
    assert p["program"]["name"] == "Adversarial", p
    assert_mode_emulate(s)
    assert_no_fault(s)

    # No reboot: the boot banner must not appear a second time.
    assert boots(s) == boots0, f"the device REBOOTED under load: {s.lines()[-40:]}"

    # Refusals must be refusals with their exact codes, not hangs.
    assert codes.get(("big", ATT_ERR_BAD_FORMAT), 0) == 60, codes
    assert codes.get(("malformed", ATT_ERR_BAD_FORMAT), 0) == 60, codes
    assert codes.get(("speed", 0), 0) == 60, codes
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK 3 — repeated program loads. Resident memory must not grow with the
# number of stored programs, and a rejected load must not disturb the stored
# one.
# ---------------------------------------------------------------------------


def test_repeated_program_loads_do_not_accumulate(qemu):
    # BLE: /api/program/load is a staged program committed LOAD_ONLY, and the
    # load's response body is the ProgJson read after it. A wire duration is a
    # u16, so the maximal interval is 65535 s (the original's 86400 s does not
    # fit); 12.0 mph and 15 % are 120 tenths and 30 half-percent. The 24
    # intervals go in chunks of 8 (84 bytes): one `QT ble_gatt_w` line is 256
    # bytes (`qemu_test::motor_tap::CMD_MAX`), so a test write is at most 119 bytes.
    s = armed(qemu)
    boots0 = boots(s)

    name = b"M" * 48
    maximal = [(65535, 120, 30, f"seg{i:02d}".encode()) for i in range(MAX_STAGED_INTERVALS)]
    for i in range(80):
        st = stage_program(s, CONN, name, maximal, action=PROG_COMMIT_LOAD_ONLY, per_chunk=8)
        assert st == 0, (i, f"{st:#x}")
        body = prog(s)
        assert len(body["program"]["intervals"]) == 24, body

    # A rejected load must leave the stored program untouched.
    assert load_malformed(s) == ATT_ERR_BAD_FORMAT
    after = prog(s)
    assert len(after["program"]["intervals"]) == 24, after
    assert after["program"]["name"] == name.decode(), after

    assert boots(s) == boots0, f"the device REBOOTED under repeated loads: {s.lines()[-40:]}"
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK 7 — clamps and lease, straight at the endpoints.
# ---------------------------------------------------------------------------


def test_clamps_are_the_controllers_and_are_not_pre_validated_away(qemu):
    s = armed(qemu)

    # Hold /ws open for the whole test, exactly as the app does. A manual lease
    # is 4 s and only a connected app renews it (bd precor-9_3x-3yk); fourteen
    # TLS requests under a loaded QEMU host can outlast it, and an expiry is
    # not what this test is about.
    # BLE: the open /ws is a Treddy heartbeat before every command below.
    beat(s, CONN)
    # The /ws hello's `connected: True` (ruling R16: FLAG_TREAD_OK).
    assert frame(s, CONN)["flags"] & FLAG_TREAD_OK, "not connected at the start"

    # Get into emulate with a legal manual command first.
    assert set_speed(s, CONN, 30) == 0
    wire_wait(s, CONN, WIRE_3, timeout=60)
    assert_mode_emulate(s)

    # SPEED: 0..120 tenths. 12.0 is legal, 12.1 and anything above is not.
    beat(s, CONN)
    assert set_speed(s, CONN, 120) == 0
    tx0 = len(s.tx_bytes())
    # BLE: SetSpeed is a u16 of tenths; -1.0 and -0.1 mph go out as their
    # two's-complement encodings (0xFFF6, 0xFFFF), out of range either way.
    for bad in (121, 130, 990, 10000, -10, -1):
        beat(s, CONN)
        st = raw_speed(s, CONN, bad)
        assert st == ATT_ERR_REFUSED, f"speed {bad} tenths was not refused 0x83: {st:#x}"
    beat(s, CONN)
    assert_driving_now(s, CONN, 120, "speed after the refusals")

    # INCLINE: 0..30 half-percent (0..15%) at the application clamp.
    beat(s, CONN)
    assert set_incline(s, CONN, 30) == 0
    tx1 = len(s.tx_bytes())
    for bad in (31, 32, 198, -1, -2):
        beat(s, CONN)
        st = set_incline(s, CONN, bad)
        assert st == ATT_ERR_REFUSED, f"incline {bad} half-% was not refused 0x83: {st:#x}"
    beat(s, CONN)
    assert_driving_now(s, CONN, 120, "incline after the refusals", incline_half=30)

    # A refused command must not have disturbed the accepted one on the wire.
    assert_no_fault(s)
    # Lesson 15: nothing a refusal asked for reached the motor. Only the
    # accepted 12.0 mph (0x4B0), or a 3.0 frame already queued before it.
    wire = s.tx_bytes()
    assert set(nonzero_speed_frames(wire[tx0:])) <= {b"4B0", b"12C"}, nonzero_speed_frames(wire[tx0:])
    assert tokens(wire[tx1:], b"inc") <= {b"0", b"1E"}, tokens(wire[tx1:], b"inc")
    s.stop_pacer()


def test_a_manual_command_during_a_program_overrides_without_stealing_the_lease(qemu):
    """WP-A (Pi parity): an app speed during a structured program overrides
    the current interval under the EXECUTOR's lease. It never takes the lease
    (which would emergency-stop the program) and the program keeps running."""
    s = armed(qemu)
    start_program(s)

    n0 = next_audit(s)
    for _ in range(20):
        st = set_speed(s, CONN, 90)
        assert st == 0, f"an app override was refused: {st:#x}"

    # Cheap: no emergency stop, no relay cycle, no new lease, no fault.
    events = texts_since(s, n0)
    assert not [e for e in events if e.startswith("emergency:")], events[:40]
    assert not [e for e in events if e == "relay_cmd_off"], events[:40]
    assert not [e for e in events if e.startswith("lease_acquired:")], events[:40]
    f, hw = assert_driving_now(s, CONN, 90, "the override")
    assert f["mode"] == MODE_EMULATE and f["flags"] & FLAG_RELAY and not f["flags"] & FLAG_FAULT, f
    assert hw["relay"] == 1 and hw["fault"] == 0, hw
    p = prog(s)
    assert p["running"] is True and p["program"]["name"] == "Adversarial", p

    # ...and stopping the program HANDS THE LEASE BACK, with the belt held at
    # zero in emulate (safety sweep H4).
    assert stop_op(s, CONN, OP_STOP) == 0
    # BLE: the poll FAILS on its deadline rather than falling through to the
    # next command (the original fell through), and the held zero is checked
    # before that command is sent.
    deadline = time.monotonic() + 30
    while True:
        f = frame(s, CONN)
        if f["emu_speed_tenths"] == 0:
            break
        assert time.monotonic() < deadline, f"Stop never brought the belt to zero: {f} {s.state()}"
        time.sleep(0.2)
    f = frame(s, CONN)
    hw = s.state()
    assert (
        f["mode"] == MODE_EMULATE
        and f["flags"] & FLAG_RELAY
        and f["emu_speed_tenths"] == 0
        and not f["flags"] & FLAG_RUNNING
        and not f["flags"] & FLAG_FAULT
    ), f"not held at zero in emulate after Stop: {f}"
    assert hw["mode"] == "EMULATING" and hw["relay"] == 1 and hw["speed"] == 0 and hw["fault"] == 0, hw
    st = set_speed(s, CONN, 20)
    assert st == 0, f"the belt was never handed back: {st:#x}"
    s.stop_pacer()


def _belt_reaches(s, needle, tx0, timeout=45):
    """Wait for `needle` on the motor wire, but give up IMMEDIATELY on a
    latched fault.

    A latched fault is TERMINAL: `enforce_due_safety` refuses every subsequent
    motion, so once `/api/status` reports `fault: true` no amount of further
    waiting can succeed and the remaining timeout only delays the report. Worse,
    it delays it past the point where the evidence still exists — the device's
    audit ring is `EVENT_CAPACITY` (64) entries and `complete_console_frame`
    fires at the pacer's rate, so the event that LATCHED the fault is evicted by
    console-frame traffic within seconds. That is exactly the eviction hazard
    `tasks/serial_engine.rs` already calls out for VBUS_PRESENT_N.

    So: check the fault flag on every poll and raise naming it while the ring
    may still hold the cause. Not a tolerance and not a shortened bound — it
    fails EARLIER and more loudly than before.
    """
    # BLE: `fault: true` is FLAG_FAULT or QTSTATE `fault` (lesson 13).
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if needle in s.tx_bytes()[tx0:]:
            return True
        f = frame(s, CONN)
        hw = s.state()
        if f["flags"] & FLAG_FAULT or hw["fault"]:
            interesting = [
                (i, t) for i, t in s.audit_events() if t != "complete_console_frame"
            ]
            raise AssertionError(
                "the controller has a LATCHED FAULT, so the belt can never "
                f"reach {needle!r} — every further motion is refused.\n"
                f"  status: {f} {hw}\n"
                f"  non-console audit events: {interesting[-30:] or 'NONE LEFT — '
                'the ring was flushed by complete_console_frame before the dump'}\n"
                "  A latched fault under QEMU is most often the 10 ms "
                "RELAY_FEEDBACK_DEADLINE window failing closed "
                "(`entry_feedback_timeout`) because the host descheduled the "
                "guest mid-transfer — see bead precor-9_3x-9aj. Confirm from "
                "the audit events above before treating it as a firmware "
                "regression, and do NOT widen the deadline."
            )
        time.sleep(0.25)
    return False


def test_quick_start_from_idle_works(qemu):
    """Scope the quick-start defect: from IDLE it must be fine."""
    s = armed(qemu)
    tx0 = len(s.tx_bytes())
    assert quick_start(s, CONN, 20, 0, 60) == 0
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    # The app types quick-start as GenericOkResponse, whose `ok` has no
    # kotlinx default: without it the decode throws and the user is told
    # "Failed to start workout" while standing on a belt that just started.
    # BLE: `ok` is the ATT status 0 asserted above.
    assert _belt_reaches(s, WIRE_2, tx0), f"idle quick-start never moved the belt; {frame(s, CONN)}"
    s.stop_pacer()


@pytest.mark.parametrize(
    "action",
    [PROG_COMMIT_LOAD_AND_START, PROG_COMMIT_REPLACE_ACTIVE],
    ids=["load_and_start", "replace_active"],
)
def test_switching_workouts_with_start_body_works(qemu, action):
    """The NEIGHBOURING path — `POST /api/program/start` with a new body over a
    running program — must still drive the belt. It does not release the
    lease, which is exactly why it survives where quick-start does not."""
    # BLE: two commits switch workouts. LOAD_AND_START is the wire twin of the
    # HTTP start (it loads over the running program without stopping it);
    # REPLACE_ACTIVE is what the app sends when a program is running
    # (`BleTreadmillApi.startProgramWithBody`), and it DOES stop the running
    # program first, the quick-start shape above. Both must reach the belt.
    s = armed(qemu)
    start_program(s)
    tx0 = len(s.tx_bytes())

    st = stage_program(s, CONN, b"Other", [(600, 20, 0, b"X")], action=action)
    assert st == 0, f"switching workouts was refused: {st:#x}"
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    assert prog(s)["program"]["name"] == "Other"
    assert _belt_reaches(s, WIRE_2, tx0), f"switching workouts never moved the belt; {frame(s, CONN)}"
    s.stop_pacer()
