"""QEMU behavioral gate for the custom Treddy GATT Service (`ble::treddy`).

Drives the exact `ble::treddy::dispatch_write`, `dispatch_read`, and
`ble::ftms::peer_disconnected_handle` functions via `QT ble_gatt_w`,
`QT ble_gatt_r`, and `QT ble_gatt_disc` with zero radio hardware:

  1. 44-byte `STATE_NOTIFY` binary frame readback.
  2. Multi-chunk `ProgBegin` / `ProgChunk` / `ProgCommit(Start)` staging.
  3. 1 Hz `Heartbeat` renewing the 4.0 s `AppDeadman` past expiry.
  4. `CMD_STOP_PAUSE` fast lane: `Pause`, `Resume`, and atomic `EmergencyStop`.
  5. `QT ble_gatt_disc <conn>` immediate deadman drop & safety-pause.
  6. Concurrent FTMS read-only refusal during Treddy programs + FTMS `STOP` honored.
  7. `BULK_STREAM` `LogJson` chunked readback matching `/api/log` JSON shape.
"""

from __future__ import annotations

import re
import struct
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
import synth  # noqa: E402
from blec import (  # noqa: E402
    PACER_INTERVAL,
    next_audit,
    set_speed,
    ATT_ERR_BAD_FORMAT,
    ATT_ERR_INHIBITED,
    ATT_ERR_REFUSED,
    CHAR_CMD_CONTROL,
    CHAR_CMD_STOP_PAUSE,
    CHAR_STATE_NOTIFY,
    FLAG_CONSOLE_FRESH,
    FLAG_INHIBITED,
    FLAG_PAUSED,
    FLAG_RUNNING,
    FLAG_TREAD_OK,
    OP_EMERGENCY_STOP,
    OP_HEARTBEAT,
    OP_PAUSE,
    OP_RESUME,
    OP_SET_EMULATE,
    OP_SET_SPEED,
    OP_STOP,
    ble_cp,
    boot,
    control_write,
    decode_state,
    frame,
    gatt_read,
    gatt_write,
    heartbeat_until,
    hold_guest,
    ota_state,
    read_last_run,
    read_log_json,
    set_incline,
    stage_and_start_program,
    stop_op,
)

#: The Treddy tablet (the app).
CONN = 1


def wait_state(s, predicate, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = s.state()
        if predicate(last):
            return last
        time.sleep(0.15)
    raise AssertionError(f"wait_state timed out; last state={last!r}")


def test_treddy_gatt_lifecycle_heartbeat_pause_resume_estop_and_bulk_log(qemu):
    s = boot(qemu)
    conn = 1

    # 1. Initial 44 B STATE_NOTIFY readback
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    assert status == 0
    st = decode_state(raw)
    assert st["flags"] & FLAG_TREAD_OK
    assert not (st["flags"] & FLAG_RUNNING)
    assert st["program_crc16"] == 0
    # bd precor-9_3x-2bxg: a booted board with the console pacer running
    # reports the console fresh (the app's "treadmill connected").
    assert st["flags"] & FLAG_CONSOLE_FRESH, st

    # 1b. Out-of-clamp SetSpeed(250) when idle must return 0x83 (ATT_ERR_REFUSED)
    assert (
        gatt_write(s, conn, CHAR_CMD_CONTROL, struct.pack("<BBH", 4, OP_SET_SPEED, 250))
        == ATT_ERR_REFUSED
    )

    # 2. ProgBegin / ProgChunk / ProgCommit(Start)
    stage_and_start_program(
        s,
        conn,
        b"Treddy BLE Test",
        [(60, 30, 4, b"Warmup"), (120, 50, 6, b"Tempo")],
    )
    wait_state(s, lambda q: q["mode"] == "EMULATING" and q["speed"] == 30, timeout=15)

    # Out-of-clamp SetSpeed(250) while running must also return 0x83 (ATT_ERR_REFUSED)
    assert (
        gatt_write(s, conn, CHAR_CMD_CONTROL, struct.pack("<BBH", 5, OP_SET_SPEED, 250))
        == ATT_ERR_REFUSED
    )

    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    assert status == 0
    st = decode_state(raw)
    assert st["flags"] & FLAG_RUNNING
    assert not (st["flags"] & FLAG_PAUSED)
    assert st["emu_speed_tenths"] == 30
    assert st["emu_incline_half"] == 4
    assert st["program_crc16"] != 0

    # 3. Heartbeat renews 4.0 s AppDeadman past expiry (> 5.0 s wall time)
    for seq in range(10, 15):
        time.sleep(1.2)
        assert gatt_write(s, conn, CHAR_CMD_CONTROL, bytes([seq, OP_HEARTBEAT])) == 0
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    assert status == 0
    st = decode_state(raw)
    assert st["flags"] & FLAG_RUNNING
    assert not (st["flags"] & FLAG_PAUSED)
    assert st["emu_speed_tenths"] == 30

    # 4. Pause -> Resume -> EmergencyStop on CMD_STOP_PAUSE fast lane
    assert gatt_write(s, conn, CHAR_CMD_STOP_PAUSE, bytes([20, OP_PAUSE])) == 0
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    st = decode_state(raw)
    assert st["flags"] & FLAG_PAUSED
    assert st["emu_speed_tenths"] == 0

    assert gatt_write(s, conn, CHAR_CMD_STOP_PAUSE, bytes([21, OP_RESUME])) == 0
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    st = decode_state(raw)
    assert st["flags"] & FLAG_RUNNING
    assert not (st["flags"] & FLAG_PAUSED)
    assert st["emu_speed_tenths"] == 30

    assert gatt_write(s, conn, CHAR_CMD_STOP_PAUSE, bytes([22, OP_EMERGENCY_STOP])) == 0
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    st = decode_state(raw)
    assert not (st["flags"] & FLAG_RUNNING)
    assert st["emu_speed_tenths"] == 0
    assert st["emu_incline_half"] == 0
    # bd precor-9_3x-2bxg: a stopped, idle board keeps reporting the console
    # fresh while console frames flow: at once, and after twice the 1.5 s
    # freshness bound of guest time (a stale flag would have cleared by then).
    assert st["flags"] & FLAG_CONSOLE_FRESH, st
    hold_guest(s, conn, 3)
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    assert status == 0
    st = decode_state(raw)
    assert not (st["flags"] & FLAG_RUNNING)
    assert st["flags"] & FLAG_CONSOLE_FRESH, st

    # 5. BULK_STREAM LogJson chunked readback matches GET /api/log JSON shape
    doc = read_log_json(s, conn, req_id=7)
    for key in (
        "lines",
        "dropped",
        "safety",
        "critical_events",
        "recent_events",
        "flight_dropped",
        "flight",
    ):
        assert key in doc, f"missing key {key!r} in BULK_STREAM LogJson"

    # 6. BULK_STREAM LastRunJson (kind=4) returns flat JSON (no "run" wrapper)
    lr_doc = read_last_run(s, conn, req_id=8)
    assert "run" not in lr_doc and "run_seq" in lr_doc
    if lr_doc["run_seq"] > 0:
        assert "calories_tenths" in lr_doc


def test_treddy_disconnect_deadman_and_ftms_readonly_arbitration(qemu):
    s = boot(qemu)
    conn = 1

    # Start a Treddy program at 3.0 mph
    stage_and_start_program(s, conn, b"Arbitration", [(120, 30, 2, b"Cruise")])
    wait_state(s, lambda q: q["mode"] == "EMULATING" and q["speed"] == 30, timeout=15)

    # FTMS SetTargetSpeed (4.0 mph = 644 = 0x0284) must be refused while Treddy owns program
    op, res = ble_cp(s, conn, 0x02, 0x84, 0x02)
    assert op == 0x02 and res == 4  # RESULT_FAILED
    assert s.state()["speed"] == 30

    # FTMS STOP (0x08 0x01) must always be honored immediately
    op, res = ble_cp(s, conn, 0x08, 0x01)
    assert op == 0x08 and res == 1  # RESULT_SUCCESS
    _, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    st = decode_state(raw)
    assert not (st["flags"] & FLAG_RUNNING)
    assert st["emu_speed_tenths"] == 0

    # Restart Treddy program, then drop the Treddy GATT link -> immediate deadman stop & safety pause
    stage_and_start_program(s, conn, b"DropTest", [(120, 30, 2, b"Cruise")])
    wait_state(s, lambda q: q["mode"] == "EMULATING" and q["speed"] == 30, timeout=15)

    s.cmd_ok(f"QT ble_gatt_disc {conn}")
    wait_state(s, lambda q: q["speed"] == 0, timeout=5)
    # Wait for the 1 Hz interval executor to latch safety-pause
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        _, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
        st = decode_state(raw)
        if (st["flags"] & FLAG_PAUSED) and (st["flags"] & FLAG_INHIBITED):
            break
        time.sleep(0.25)
    assert st["flags"] & FLAG_PAUSED
    assert st["flags"] & FLAG_INHIBITED
    assert st["emu_speed_tenths"] == 0

    # After safety-pause (FLAG_PAUSED | FLAG_INHIBITED), CMD_CONTROL(SetSpeed) must fail
    # closed with 0x82 (ATT_ERR_INHIBITED) and keep emu_speed_tenths == 0 until explicit
    # CMD_STOP_PAUSE(OP_RESUME) restores motion.
    assert (
        gatt_write(s, conn, CHAR_CMD_CONTROL, struct.pack("<BBH", 30, OP_SET_SPEED, 30))
        == ATT_ERR_INHIBITED
    )
    _, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    st = decode_state(raw)
    assert st["flags"] & FLAG_PAUSED
    assert st["flags"] & FLAG_INHIBITED
    assert st["emu_speed_tenths"] == 0

    assert gatt_write(s, conn, CHAR_CMD_STOP_PAUSE, bytes([31, OP_RESUME])) == 0
    wait_state(s, lambda q: q["mode"] == "EMULATING" and q["speed"] == 30, timeout=15)
    _, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    st = decode_state(raw)
    assert st["flags"] & FLAG_RUNNING
    assert not (st["flags"] & FLAG_PAUSED)
    assert not (st["flags"] & FLAG_INHIBITED)
    assert st["emu_speed_tenths"] == 30

    # Frozen-app 4 s deadman (no heartbeats) must zero the belt, safety-pause, increment
    # LogJson["safety"]["deadman_expiries"], and emit a deadman entry in LogJson["flight"].
    log_before = read_log_json(s, conn, req_id=20)
    expiries_before = log_before["safety"]["deadman_expiries"]

    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        _, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
        st = decode_state(raw)
        if (
            (st["flags"] & FLAG_PAUSED)
            and (st["flags"] & FLAG_INHIBITED)
            and st["emu_speed_tenths"] == 0
        ):
            break
        time.sleep(0.25)
    assert st["flags"] & FLAG_PAUSED
    assert st["flags"] & FLAG_INHIBITED
    assert st["emu_speed_tenths"] == 0

    # Give the 200 Hz serial engine a moment to push FlightEvent::Deadman into FlightRing.
    log_after = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        log_after = read_log_json(s, conn, req_id=21)
        if log_after["safety"]["deadman_expiries"] >= expiries_before + 1 and any(
            ":dm:" in entry for entry in log_after["flight"]
        ):
            break
        time.sleep(0.2)
    assert log_after is not None
    assert (
        log_after["safety"]["deadman_expiries"] >= expiries_before + 1
    ), f"deadman_expiries did not increment: before={expiries_before}, after={log_after['safety']}"
    assert any(
        ":dm:" in entry for entry in log_after["flight"]
    ), f"missing deadman entry in flight ring: {log_after['flight']!r}"


def _start_two_interval_treddy_program(s, conn: int) -> None:
    stage_and_start_program(
        s, conn, b"Two Step", [(4, 30, 4, b"Warm"), (120, 50, 6, b"Push")]
    )
    wait_state(s, lambda q: q["mode"] == "EMULATING" and q["speed"] == 30, timeout=15)
    # The board's own interval timer moves the program to its second interval.
    heartbeat_until(
        s, conn, lambda st: st["cur_iv"] == 1 and st["emu_speed_tenths"] == 50, timeout=60
    )


def test_treddy_heartbeats_keep_a_program_alive_past_an_interval_change(qemu):
    """precor-9_3x-o1u7: the interval change must not hand the program's lease
    to the app's /ws. Before the fix the board recorded the executor's own
    interval command as an APP command, so the Treddy peer's heartbeats stopped
    renewing it and the 4 s deadman safety-paused the belt."""
    s = boot(qemu)
    conn = 1
    _start_two_interval_treddy_program(s, conn)

    # Well past the 4 s deadman, with the peer heartbeating the whole time.
    stop_at = time.monotonic() + 8.0
    st = None
    seq = 150
    while time.monotonic() < stop_at:
        assert gatt_write(s, conn, CHAR_CMD_CONTROL, bytes([seq & 0xFF, OP_HEARTBEAT])) == 0
        seq += 1
        _, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
        st = decode_state(raw)
        assert st["flags"] & FLAG_RUNNING, f"program stopped after the interval change: {st!r}"
        assert not (st["flags"] & FLAG_PAUSED), f"belt safety-paused after the interval change: {st!r}"
        assert st["emu_speed_tenths"] == 50, st
        time.sleep(0.8)
    log = read_log_json(s, conn, req_id=40)
    assert log["safety"]["deadman_expiries"] == 0, log["safety"]


def test_treddy_disconnect_after_an_interval_change_stops_the_belt_at_once(qemu):
    """precor-9_3x-o1u7: after the interval change the program still answers to
    the Treddy link, so dropping that link stops the belt immediately
    (`treddy_link_lost`) instead of waiting out the 4 s deadman."""
    s = boot(qemu)
    conn = 1
    _start_two_interval_treddy_program(s, conn)

    s.cmd_ok(f"QT ble_gatt_disc {conn}")
    # The link loss itself ends the run, not a deadman that ran out later.
    s.wait_log(r"Treddy BLE peer \(handle 1\) gone; expiring app deadman", timeout=10)
    wait_state(s, lambda q: q["speed"] == 0, timeout=10)
    assert not any("app deadman expired" in line for line in s.lines()), (
        "the belt stopped on the deadman, not on the Treddy link loss"
    )


def test_log_json_keeps_the_console_takeover_and_filters_heartbeat_chatter(qemu):
    """test_debug_surface.py::
    test_log_exposes_safety_and_critical_events_and_filters_heartbeat_chatter,
    on the BLE twin of GET /api/log (BULK_STREAM LogJson). After a console
    takeover of an app-driven belt:
      * `critical_events` still holds `emergency:console_takeover`;
      * `safety.mode` is proxy, the console has the belt;
      * `recent_events` is non-empty and the flight recorder holds the boot,
        a mode change, a speed command and the takeover;
      * the 5 s `heartbeat uptime=` line reaches UART0 but not the log ring."""
    s = boot(qemu)
    assert set_speed(s, CONN, 20) == 0
    wait_state(s, lambda q: q["mode"] == "EMULATING" and q["speed"] == 20, timeout=30)

    # A console button press while emulating: the console's frames now carry
    # a speed of their own.
    idx0 = next_audit(s)
    s.stop_pacer()
    s.start_pacer(synth.console_cycle_bytes(10, 0), PACER_INTERVAL)
    s.wait_audit("emergency:console_takeover", since=idx0, timeout=30)

    mark = s.line_count()
    s.wait_log(r"heartbeat uptime=", timeout=30, since_line=mark)

    doc = read_log_json(s, CONN, req_id=9, max_lines=100)
    assert not [ln for ln in doc["lines"] if ln.startswith("heartbeat uptime=")], doc["lines"]
    assert isinstance(doc["safety"], dict) and doc["safety"]["mode"] == "proxy", doc["safety"]
    assert any("emergency:console_takeover" in ev for ev in doc["critical_events"]), doc["critical_events"]
    assert doc["recent_events"], doc
    flight = doc["flight"]
    assert isinstance(flight, list) and len(flight) >= 3, doc
    for tag in (":boot:", ":m:", ":spd:", ":tk:"):
        assert any(tag in ev for ev in flight), (tag, flight)
    s.stop_pacer()


#: `logring::RING_BYTES`: the text log ring never holds more than this.
LOG_RING_BYTES = 3584


def test_log_json_is_seeded_with_reset_reason_and_build_id_and_bounded(qemu):
    """test_debug_surface.py::test_log_is_the_pi_shape_and_seeded_with_reset_reason_and_build_id
    and the BLE-observable half of ::test_log_is_bounded_and_keeps_the_newest_lines.
    LogJson's `lines` are strings, seeded at boot with the reset reason and
    the build id, fed by the device's own log, and never more than the ring
    holds however many lines are asked for. Eviction of the oldest whole
    lines is logring.rs's own host test
    (`the_ring_is_bounded_and_evicts_the_oldest_whole_lines`); BLE has no
    path that injects a flood, which is what the HTTP test used."""
    s = boot(qemu, armed=False)
    doc = read_log_json(s, CONN, req_id=11, max_lines=200)
    lines = doc["lines"]
    assert isinstance(lines, list) and all(isinstance(x, str) for x in lines), doc
    text = "\n".join(lines)
    assert "reset reason:" in text, f"the ring was not seeded with the reset reason:\n{text}"
    build = doc["build"]
    assert re.fullmatch(r"[0-9a-f]{10}(-dirty)?", build["commit"]), build
    assert build["elf"] == ota_state(s)["build"], build
    assert f"build id: esp32tap {build['commit']}" in text, f"the ring was not seeded with the build id:\n{text}"
    assert any(x.startswith("ble: ") for x in lines), f"the device's own lines are missing:\n{text}"
    assert len(lines) <= 200, len(lines)
    assert sum(len(x) + 1 for x in lines) <= LOG_RING_BYTES, "LogJson returned more than the ring holds"


def test_log_json_lines_parameter_returns_only_the_tail(qemu):
    """test_debug_surface.py::test_log_lines_parameter_returns_only_the_tail,
    on LogJson's own line limit (`max_lines`, the BLE twin of `?lines=`):
    six markers are logged (`QT log_mark`, the stand-in for the
    /api/device-log POSTs), and asking for 3 lines returns exactly the newest
    three, in order, the last being the newest marker. (LogJson maps 0 to its
    50-line default, where /api/log returned none; that difference is the
    protocol's, not this test's.)"""
    s = boot(qemu, armed=False)
    for i in range(6):
        assert f"n={i}" in s.cmd_ok(f"QT log_mark {i}")
    tail = read_log_json(s, CONN, req_id=12, max_lines=3)["lines"]
    assert len(tail) == 3, tail
    assert [ln.endswith(f"qt-mark {i}") for i, ln in zip(range(3, 6), tail)] == [True] * 3, tail
    full = read_log_json(s, CONN, req_id=13, max_lines=200)["lines"]
    marks = [ln for ln in full if "qt-mark " in ln]
    assert [m.rsplit(" ", 1)[1] for m in marks] == [str(i) for i in range(6)], full[-10:]


def test_an_accepted_motion_command_requests_an_immediate_state_push(qemu):
    """test_debug_surface.py::test_speed_and_incline_posts_push_status_without_waiting_for_the_tick,
    the half QEMU can reach: every accepted Treddy command, a speed or an
    incline among them, raises the "push the state now" request that the BLE
    task takes on its next 50 ms slice instead of waiting for the 1 s tick.
    A refused (malformed, exactly ATT 0x80) command raises none, and an
    idle device with the app heartbeating raises none. The
    notify itself needs a radio (bead l0h); QEMU's BLE task never syncs, so
    `QT ble_push_taken` is the request's only consumer here."""
    s = boot(qemu)
    s.cmd_ok("QT ble_push_taken")  # whatever boot and arming left
    # Half a guest second of an idle device and the app's heartbeats: a
    # heartbeat is answered without a push (ble/treddy.rs), so nothing.
    hold_guest(s, CONN, 0.5)
    assert "v=0" in s.cmd_ok("QT ble_push_taken"), "an idle device or a heartbeat requested a push"
    for what, write, check in (
        ("3.0 mph", lambda: set_speed(s, CONN, 30), lambda f: f["emu_speed_tenths"] == 30),
        ("3.5 mph", lambda: set_speed(s, CONN, 35), lambda f: f["emu_speed_tenths"] == 35),
        ("2.0 %", lambda: set_incline(s, CONN, 4), lambda f: f["emu_incline_half"] == 4),
    ):
        assert write() == 0, what
        assert "v=1" in s.cmd_ok("QT ble_push_taken"), f"{what} requested no push"
        assert "v=0" in s.cmd_ok("QT ble_push_taken"), f"{what}: the request was not taken once"
        assert check(frame(s, CONN)), (what, frame(s, CONN))
    assert control_write(s, CONN, OP_SET_EMULATE, b"") == ATT_ERR_BAD_FORMAT  # malformed: refused
    assert "v=0" in s.cmd_ok("QT ble_push_taken"), "a refused command requested a push"
    assert stop_op(s, CONN, OP_STOP) == 0
    s.stop_pacer()


_SPAM = re.compile(r"^QTSPAM (\d+) abcdefghijklmnopqrstuvwxyz0123456789-abcdefghijklmnopqrstuvwxyz0123456789-end$")
_HEARTBEAT = re.compile(r"^heartbeat uptime=(\d+)s$")


def test_shim_lines_and_log_lines_never_land_inside_each_other(qemu):
    """test_socket_budget.py::test_shim_lines_and_log_lines_never_land_inside_each_other
    (bd dwbn). The console carries the shim's lines and the firmware's log
    lines; a line must never land inside another. The second writer here is
    the interval executor's `heartbeat uptime=` line, logged every 5 s
    through the firmware logger by its own task (the retired test used the
    httpd's refusal line). The shim prints `QTSPAM` lines without pause for
    6 s of guest time (`QT spam 6000`), so at least one heartbeat must land
    between two shim lines, and every line of both writers must arrive
    whole."""
    s = boot(qemu, armed=False)
    mark = s.line_count()
    s.cmd("QT spam 6000")
    done = s.wait_log(r"QTOK spam lines=(\d+)", timeout=120, since_line=mark)
    n = int(re.search(r"lines=(\d+)", done).group(1))
    lines = s.lines()[mark:]
    spam = [i for i, ln in enumerate(lines) if _SPAM.match(ln)]
    mixed = [
        ln
        for ln in lines
        if ("QTSPAM" in ln and not _SPAM.match(ln)) or ("heartbeat uptime" in ln and not _HEARTBEAT.match(ln))
    ]
    overlap = [ln for ln in lines[spam[0] : spam[-1]] if _HEARTBEAT.match(ln)] if spam else []
    assert not mixed, f"{len(mixed)} lines carry another inside them: {mixed[:5]}"
    assert overlap, f"no heartbeat landed while the shim printed {n} lines: the writers never overlapped"
    assert len(spam) == n, f"{len(spam)} of {n} shim lines arrived whole"
