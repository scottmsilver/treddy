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

import json
import re
import struct
import sys
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import synth  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10

# Treddy GATT char_ids (`ble_core::treddy`)
CHAR_CMD_STOP_PAUSE = 1
CHAR_CMD_CONTROL = 2
CHAR_STATE_NOTIFY = 3
CHAR_BULK_STREAM = 4

# CMD_STOP_PAUSE ops
OP_STOP = 0x01
OP_EMERGENCY_STOP = 0x02
OP_PAUSE = 0x03
OP_RESUME = 0x04

# CMD_CONTROL ops
OP_HEARTBEAT = 0x01
OP_SET_SPEED = 0x02
OP_PROG_BEGIN = 0x07
OP_PROG_CHUNK = 0x08
OP_PROG_COMMIT = 0x09

# ATT application error codes (`ble_core::treddy`)
ATT_ERR_INHIBITED = 0x82  # 130
ATT_ERR_REFUSED = 0x83    # 131

PROG_COMMIT_LOAD_AND_START = 1

# STATE_NOTIFY flags
FLAG_RELAY = 1 << 0
FLAG_INHIBITED = 1 << 2
FLAG_TREAD_OK = 1 << 3
FLAG_RUNNING = 1 << 4
FLAG_PAUSED = 1 << 5

_GATT_W_RE = re.compile(r"QTOK ble_gatt_w conn=(\d+) char_id=(\d+) status=(\d+)")
_GATT_R_RE = re.compile(
    r"QTOK ble_gatt_r conn=(\d+) char_id=(\d+) status=(\d+) len=(\d+) hex=([0-9a-f]*)"
)
_BLE_CP_RE = re.compile(r"QTOK ble_cp op=(\d+) result=(\d+)")


def wait_state(s, predicate, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = s.state()
        if predicate(last):
            return last
        time.sleep(0.15)
    raise AssertionError(f"wait_state timed out; last state={last!r}")


def armed(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def gatt_write(s, conn: int, char_id: int, payload: bytes) -> int:
    line = s.cmd_ok(f"QT ble_gatt_w {conn} {char_id} {payload.hex()}")
    m = _GATT_W_RE.search(line)
    assert m, f"unexpected ble_gatt_w reply: {line!r}"
    assert int(m.group(1)) == conn and int(m.group(2)) == char_id
    return int(m.group(3))


def gatt_read(s, conn: int, char_id: int) -> tuple[int, bytes]:
    line = s.cmd_ok(f"QT ble_gatt_r {conn} {char_id}")
    m = _GATT_R_RE.search(line)
    assert m, f"unexpected ble_gatt_r reply: {line!r}"
    assert int(m.group(1)) == conn and int(m.group(2)) == char_id
    status = int(m.group(3))
    length = int(m.group(4))
    data = bytes.fromhex(m.group(5))
    assert len(data) == length
    return status, data


def ble_cp(s, *octets: int) -> tuple[int, int]:
    hexs = " ".join(f"{b:02x}" for b in octets)
    line = s.cmd_ok(f"QT ble_cp {hexs}")
    m = _BLE_CP_RE.search(line)
    assert m, f"unexpected ble_cp reply: {line!r}"
    return int(m.group(1)), int(m.group(2))


def decode_state(raw: bytes) -> dict:
    assert len(raw) == 44, f"expected 44 B StateFrame, got {len(raw)}"
    assert raw[:2] == b"TS" and raw[2] == 1
    (
        mode,
        flags,
        state_seq,
        last_ack,
        motor_err,
        emu_spd,
        emu_inc,
        bus_spd,
        bus_inc,
        hr_bpm,
        cur_iv,
        iv_el,
        tot_el,
        tot_dur,
        sess_el,
        dist_mm,
        vert_ft10,
        cals,
        prog_crc16,
    ) = struct.unpack("<BHHBBHhhhBBHIIIIHHH", raw[3:])
    return {
        "mode": mode,
        "flags": flags,
        "state_seq": state_seq,
        "last_cmd_seq_ack": last_ack,
        "motor_err": motor_err,
        "emu_speed_tenths": emu_spd,
        "emu_incline_half": emu_inc,
        "bus_speed_tenths": bus_spd,
        "bus_incline_half": bus_inc,
        "hr_bpm": hr_bpm,
        "cur_iv": cur_iv,
        "iv_elapsed_s": iv_el,
        "total_elapsed_s": tot_el,
        "total_duration_s": tot_dur,
        "session_elapsed_s": sess_el,
        "distance_mm": dist_mm,
        "vert_tenths_ft": vert_ft10,
        "calories": cals,
        "program_crc16": prog_crc16,
    }


def stage_and_start_program(s, conn: int, name: bytes, intervals: list[tuple[int, int, int, bytes]]) -> None:
    """Stage `intervals` = [(duration_s, speed_tenths, incline_half, iv_name), ...] and commit Start."""
    flags = 0
    packed_list = []
    canonical = bytearray([len(intervals), flags, len(name)]) + bytearray(name)
    for dur_s, spd, inc, iv_name in intervals:
        entry = struct.pack("<HBbB", dur_s, spd, inc, len(iv_name)) + iv_name
        packed_list.append(entry)
        canonical.extend(entry)
    crc32 = zlib.crc32(canonical) & 0xFFFFFFFF

    begin_payload = (
        struct.pack("<BBBBIHHB", 1, OP_PROG_BEGIN, len(intervals), flags, crc32, 165, 10, len(name))
        + name
    )
    assert gatt_write(s, conn, CHAR_CMD_CONTROL, begin_payload) == 0

    chunk_body = b"".join(packed_list)
    chunk_payload = struct.pack("<BBBB", 2, OP_PROG_CHUNK, 0, len(intervals)) + chunk_body
    assert gatt_write(s, conn, CHAR_CMD_CONTROL, chunk_payload) == 0

    commit_payload = struct.pack("<BBB", 3, OP_PROG_COMMIT, PROG_COMMIT_LOAD_AND_START)
    assert gatt_write(s, conn, CHAR_CMD_CONTROL, commit_payload) == 0


def read_log_json(s, conn: int, req_id: int, max_lines: int = 20) -> dict:
    bulk_req = struct.pack("<BBH", req_id, 1, max_lines)
    assert gatt_write(s, conn, CHAR_BULK_STREAM, bulk_req) == 0

    assembled = bytearray()
    expected_idx = 0
    for _ in range(64):
        st_code, chunk = gatt_read(s, conn, CHAR_BULK_STREAM)
        assert st_code == 0
        assert len(chunk) >= 4
        c_req, c_idx, c_flags = struct.unpack("<BHB", chunk[:4])
        assert c_req == req_id
        assert c_idx == expected_idx
        expected_idx += 1
        assembled.extend(chunk[4:])
        if c_flags & 0x01:
            break
    else:
        raise AssertionError("BULK_STREAM LogJson did not terminate with EOF")
    return json.loads(assembled.decode("utf-8"))


def test_treddy_gatt_lifecycle_heartbeat_pause_resume_estop_and_bulk_log(qemu):
    s = armed(qemu)
    conn = 1

    # 1. Initial 44 B STATE_NOTIFY readback
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    assert status == 0
    st = decode_state(raw)
    assert st["flags"] & FLAG_TREAD_OK
    assert not (st["flags"] & FLAG_RUNNING)
    assert st["program_crc16"] == 0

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

    # 5. BULK_STREAM LogJson chunked readback matches GET /api/log JSON shape
    req_id = 7
    bulk_req = struct.pack("<BBH", req_id, 1, 20)
    assert gatt_write(s, conn, CHAR_BULK_STREAM, bulk_req) == 0

    assembled = bytearray()
    expected_idx = 0
    for _ in range(64):
        st_code, chunk = gatt_read(s, conn, CHAR_BULK_STREAM)
        assert st_code == 0
        assert len(chunk) >= 4
        c_req, c_idx, c_flags = struct.unpack("<BHB", chunk[:4])
        assert c_req == req_id
        assert c_idx == expected_idx
        expected_idx += 1
        assembled.extend(chunk[4:])
        if c_flags & 0x01:
            break
    else:
        raise AssertionError("BULK_STREAM LogJson did not terminate with EOF")

    doc = json.loads(assembled.decode("utf-8"))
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
    assert gatt_write(s, conn, CHAR_BULK_STREAM, struct.pack("<BBH", 8, 4, 0)) == 0
    lr_bytes = bytearray()
    for _ in range(16):
        st_code, chunk = gatt_read(s, conn, CHAR_BULK_STREAM)
        assert st_code == 0 and len(chunk) >= 4
        lr_bytes.extend(chunk[4:])
        if chunk[3] & 0x01:
            break
    lr_doc = json.loads(lr_bytes.decode("utf-8"))
    assert "run" not in lr_doc and "run_seq" in lr_doc
    if lr_doc["run_seq"] > 0:
        assert "calories_tenths" in lr_doc


def test_treddy_disconnect_deadman_and_ftms_readonly_arbitration(qemu):
    s = armed(qemu)
    conn = 1

    # Start a Treddy program at 3.0 mph
    stage_and_start_program(s, conn, b"Arbitration", [(120, 30, 2, b"Cruise")])
    wait_state(s, lambda q: q["mode"] == "EMULATING" and q["speed"] == 30, timeout=15)

    # FTMS SetTargetSpeed (4.0 mph = 644 = 0x0284) must be refused while Treddy owns program
    op, res = ble_cp(s, 0x02, 0x84, 0x02)
    assert op == 0x02 and res == 4  # RESULT_FAILED
    assert s.state()["speed"] == 30

    # FTMS STOP (0x08 0x01) must always be honored immediately
    op, res = ble_cp(s, 0x08, 0x01)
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


def heartbeat_until(s, conn: int, predicate, timeout: float, seq: int = 100) -> dict:
    """Send a Treddy HEARTBEAT about once a second (as the tablet does) until
    the decoded STATE_NOTIFY frame satisfies `predicate`. Returns that frame."""
    deadline = time.monotonic() + timeout
    st = None
    while time.monotonic() < deadline:
        assert gatt_write(s, conn, CHAR_CMD_CONTROL, bytes([seq & 0xFF, OP_HEARTBEAT])) == 0
        seq += 1
        _, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
        st = decode_state(raw)
        if predicate(st):
            return st
        time.sleep(0.8)
    raise AssertionError(f"heartbeat_until timed out; last frame={st!r}")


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
    s = armed(qemu)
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
    s = armed(qemu)
    conn = 1
    _start_two_interval_treddy_program(s, conn)

    s.cmd_ok(f"QT ble_gatt_disc {conn}")
    # The link loss itself ends the run, not a deadman that ran out later.
    s.wait_log(r"Treddy BLE peer \(handle 1\) gone; expiring app deadman", timeout=10)
    wait_state(s, lambda q: q["speed"] == 0, timeout=10)
    assert not any("app deadman expired" in line for line in s.lines()), (
        "the belt stopped on the deadman, not on the Treddy link loss"
    )
