"""Shared BLE test helpers for the QEMU scenarios.

Everything here drives the board through the QEMU-test-only verbs
(`QT ble_gatt_w`, `QT ble_gatt_r`, `QT ble_cp`) that call the same dispatch
functions the radio path calls, so a BLE scenario needs no radio and, when
booted with `net=False`, no network either.

Each name is defined once, here. Scenario files import from this module.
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
ATT_ERR_REFUSED = 0x83  # 131

PROG_COMMIT_LOAD_AND_START = 1

# FTMS result codes (spec Table 4.24), as `ble_core::ftms` defines them.
RESULT_SUCCESS = 1
RESULT_NOT_SUPPORTED = 2
RESULT_INVALID_PARAM = 3
RESULT_FAILED = 4  # also `result_for_reject(NotOwner)`: a program owns the belt

# FTMS Control Point opcodes.
OP_REQUEST_CONTROL = 0x00
OP_SET_TARGET_SPEED = 0x02
OP_SET_TARGET_INCLINATION = 0x03
OP_START_OR_RESUME = 0x07
OP_STOP_OR_PAUSE = 0x08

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

# CMD_* sequence numbers for `stop_op`; the board only needs them to differ
# from one write to the next within a test.
_stop_seq = [200]


def boot(qemu, net: bool = False):
    """A booted guest with the hardware preconditions for emulate entry met:
    tread poles closed, k1 auto, console pacer running, and one complete
    console frame seen.

    `net` is kept until the Wi-Fi removal lands; with `net=False` there is no
    NIC and no HTTPS wait, so the only way in is BLE."""
    s = qemu(net=net)
    if net:
        s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1", timeout=180)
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


def ble_cp(s, conn: int, *octets: int) -> tuple[int, int]:
    """One FTMS Control Point write on connection `conn`. Returns
    (echoed opcode, result code). `conn` is the handle the test linked with
    `QT ble_link up <conn>`; the lease is taken, and renewed, for that handle."""
    args = " ".join(f"{b:02X}" for b in octets)
    line = s.cmd_ok(f"QT ble_cp {conn} {args}".rstrip(), timeout=30)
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


def frame(s, conn: int) -> dict:
    """The decoded 44-byte STATE_NOTIFY."""
    status, raw = gatt_read(s, conn, CHAR_STATE_NOTIFY)
    assert status == 0, f"STATE_NOTIFY read failed with ATT status {status}"
    return decode_state(raw)


def stage_and_start_program(
    s, conn: int, name: bytes, intervals: list[tuple[int, int, int, bytes]]
) -> None:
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


def heartbeat_until(s, conn: int, predicate, timeout: float, seq: int = 100) -> dict:
    """Send a Treddy HEARTBEAT about once a second (as the tablet does) until
    the decoded STATE_NOTIFY frame satisfies `predicate`. Returns that frame."""
    deadline = time.monotonic() + timeout
    st = None
    while time.monotonic() < deadline:
        assert gatt_write(s, conn, CHAR_CMD_CONTROL, bytes([seq & 0xFF, OP_HEARTBEAT])) == 0
        seq += 1
        st = frame(s, conn)
        if predicate(st):
            return st
        time.sleep(0.8)
    raise AssertionError(f"heartbeat_until timed out; last frame={st!r}")


def stop_op(s, conn: int, op: int) -> int:
    """One CMD_STOP_PAUSE write (`OP_STOP`, `OP_PAUSE`, ...). Returns the ATT status."""
    _stop_seq[0] = (_stop_seq[0] + 1) & 0xFF
    return gatt_write(s, conn, CHAR_CMD_STOP_PAUSE, bytes([_stop_seq[0], op]))


def _read_bulk(s, conn: int, req_id: int, kind: int, arg: int) -> dict:
    assert gatt_write(s, conn, CHAR_BULK_STREAM, struct.pack("<BBH", req_id, kind, arg)) == 0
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
        raise AssertionError("BULK_STREAM did not terminate with EOF")
    return json.loads(assembled.decode("utf-8"))


def read_log_json(s, conn: int, req_id: int, max_lines: int = 20) -> dict:
    """BULK_STREAM LogJson (kind 1), the BLE twin of GET /api/log."""
    return _read_bulk(s, conn, req_id, 1, max_lines)


def read_last_run(s, conn: int, req_id: int) -> dict:
    """BULK_STREAM LastRunJson (kind 4): flat JSON, no "run" wrapper."""
    return _read_bulk(s, conn, req_id, 4, 0)
