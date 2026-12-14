#!/usr/bin/env python3
"""Pure-stdlib wire codec and crypto primitives for TRDY-GATT v1 and TRDY-BRIDGE v1.

All multi-byte integers are little-endian everywhere, matching
`ble_core::treddy` (Rust) and `TreddyBleProtocol.kt` (Kotlin).
"""

from __future__ import annotations

import hashlib
import hmac
import struct
import zlib
from dataclasses import dataclass
from typing import Iterable

# ---------------------------------------------------------------------------
# TRDY-GATT v1 UUIDs & characteristic IDs
# ---------------------------------------------------------------------------

SERVICE_UUID = "74726564-6479-4001-8000-00805f9b34fb"

CHAR_CMD_STOP_PAUSE = 1
CHAR_CMD_CONTROL = 2
CHAR_STATE_NOTIFY = 3
CHAR_BULK_STREAM = 4
CHAR_OTA_CTRL = 5
CHAR_OTA_DATA = 6

UUID_CMD_STOP_PAUSE = "74726564-6479-4002-8000-00805f9b34fb"
UUID_CMD_CONTROL = "74726564-6479-4003-8000-00805f9b34fb"
UUID_STATE_NOTIFY = "74726564-6479-4004-8000-00805f9b34fb"
UUID_BULK_STREAM = "74726564-6479-4005-8000-00805f9b34fb"
UUID_OTA_CTRL = "74726564-6479-4006-8000-00805f9b34fb"
UUID_OTA_DATA = "74726564-6479-4007-8000-00805f9b34fb"

CHAR_ID_TO_UUID: dict[int, str] = {
    CHAR_CMD_STOP_PAUSE: UUID_CMD_STOP_PAUSE,
    CHAR_CMD_CONTROL: UUID_CMD_CONTROL,
    CHAR_STATE_NOTIFY: UUID_STATE_NOTIFY,
    CHAR_BULK_STREAM: UUID_BULK_STREAM,
    CHAR_OTA_CTRL: UUID_OTA_CTRL,
    CHAR_OTA_DATA: UUID_OTA_DATA,
}

UUID_TO_CHAR_ID: dict[str, int] = {u.lower(): cid for cid, u in CHAR_ID_TO_UUID.items()}

NOTIFY_CHAR_IDS: tuple[int, ...] = (
    CHAR_STATE_NOTIFY,
    CHAR_BULK_STREAM,
    CHAR_OTA_CTRL,
)

# ---------------------------------------------------------------------------
# ATT application error codes (0x00 OK, 0x80..0x8B)
# ---------------------------------------------------------------------------

ATT_OK = 0x00
ATT_BAD_FORMAT = 0x80
ATT_NOT_OWNER = 0x81
ATT_INHIBITED = 0x82
ATT_REFUSED = 0x83
ATT_EXITING = 0x84
ATT_GEN_EXHAUSTED = 0x85
ATT_PROXY_ONLY = 0x86
ATT_CONSOLE_HAS_BELT = 0x87
ATT_AUTH_REQUIRED = 0x88
ATT_BUSY = 0x89
ATT_NO_PAUSED_PROG = 0x8A
ATT_FAULT_LATCHED = 0x8B

# Bridge-local transport error codes (outside 0x80..0x8F ATT application range)
ATT_BLE_DISCONNECTED = 0xFE
ATT_BRIDGE_ERROR = 0xFF

ATT_STATUS_NAMES: dict[int, str] = {
    ATT_OK: "OK",
    ATT_BAD_FORMAT: "BAD_FORMAT",
    ATT_NOT_OWNER: "NOT_OWNER",
    ATT_INHIBITED: "INHIBITED",
    ATT_REFUSED: "REFUSED",
    ATT_EXITING: "EXITING",
    ATT_GEN_EXHAUSTED: "GEN_EXHAUSTED",
    ATT_PROXY_ONLY: "PROXY_ONLY",
    ATT_CONSOLE_HAS_BELT: "CONSOLE_HAS_BELT",
    ATT_AUTH_REQUIRED: "AUTH_REQUIRED",
    ATT_BUSY: "BUSY",
    ATT_NO_PAUSED_PROG: "NO_PAUSED_PROG",
    ATT_FAULT_LATCHED: "FAULT_LATCHED",
    ATT_BLE_DISCONNECTED: "BLE_DISCONNECTED",
    ATT_BRIDGE_ERROR: "BRIDGE_ERROR",
}


def att_status_name(code: int) -> str:
    return ATT_STATUS_NAMES.get(code, f"ATT_0x{code:02X}")


# ---------------------------------------------------------------------------
# Crypto & checksum primitives
# ---------------------------------------------------------------------------


def crc32_ieee(data: bytes) -> int:
    """Standard IEEE 802.3 CRC-32 (poly 0xEDB88320)."""
    return zlib.crc32(data) & 0xFFFFFFFF


def crc16_ccitt_nonzero(data: bytes) -> int:
    """CRC-16-CCITT-FALSE (poly 0x1021, init 0xFFFF); maps 0 -> 1."""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return 1 if crc == 0 else crc


def derive_ota_key(raw_32b_token: bytes) -> bytes:
    """K_ota = SHA256(b"treddy-ble-ota-v1" || raw_32b_token)."""
    if len(raw_32b_token) != 32:
        raise ValueError(f"raw_32b_token must be 32 bytes, got {len(raw_32b_token)}")
    return hashlib.sha256(b"treddy-ble-ota-v1" + raw_32b_token).digest()


def ota_begin_hmac(
    k_ota: bytes,
    nonce: bytes,
    total_size: int,
    image_sha256: bytes,
) -> bytes:
    """HMAC-SHA256(k_ota, nonce || total_size_le32 || image_sha256)."""
    if len(k_ota) != 32:
        raise ValueError(f"k_ota must be 32 bytes, got {len(k_ota)}")
    if len(nonce) != 16:
        raise ValueError(f"nonce must be 16 bytes, got {len(nonce)}")
    if len(image_sha256) != 32:
        raise ValueError(f"image_sha256 must be 32 bytes, got {len(image_sha256)}")
    if not (0 <= total_size <= 0xFFFFFFFF):
        raise ValueError(f"total_size out of u32 range: {total_size}")
    msg = nonce + struct.pack("<I", total_size) + image_sha256
    return hmac.new(k_ota, msg, hashlib.sha256).digest()


def ctrl_auth_hmac(k_ctrl: bytes, nonce: bytes) -> bytes:
    """HMAC-SHA256(k_ctrl, nonce || b"treddy-ctrl-v1")."""
    if len(k_ctrl) != 32:
        raise ValueError(f"k_ctrl must be 32 bytes, got {len(k_ctrl)}")
    if len(nonce) != 16:
        raise ValueError(f"nonce must be 16 bytes, got {len(nonce)}")
    return hmac.new(k_ctrl, nonce + b"treddy-ctrl-v1", hashlib.sha256).digest()


# ---------------------------------------------------------------------------
# STATE_NOTIFY (char_id=3, fixed 44 bytes)
# ---------------------------------------------------------------------------

STATE_FRAME_MAGIC = b"TS"
STATE_FRAME_VER = 1
STATE_FRAME_LEN = 44
_STATE_STRUCT = struct.Struct("<2sBBHHBBHhhhBBHIIIIHHH")
assert _STATE_STRUCT.size == STATE_FRAME_LEN

FLAG_RELAY = 1 << 0
FLAG_FAULT = 1 << 1
FLAG_INHIBITED = 1 << 2
FLAG_TREAD_OK = 1 << 3
FLAG_RUNNING = 1 << 4
FLAG_PAUSED = 1 << 5
FLAG_COMPLETED = 1 << 6
FLAG_HRM_CONNECTED = 1 << 7
FLAG_LAST_RUN_PENDING = 1 << 8


@dataclass(frozen=True)
class StateFrame:
    mode: int = 0
    flags: int = 0
    state_seq: int = 0
    last_cmd_seq_ack: int = 0
    motor_err: int = 0
    emu_spd: int = 0
    emu_inc: int = 0
    bus_spd: int = -1
    bus_inc: int = 0
    hr_bpm: int = 0
    cur_iv: int = 0
    iv_elap: int = 0
    tot_elap: int = 0
    tot_dur: int = 0
    sess_elap: int = 0
    dist_mm: int = 0
    vert_tenths: int = 0
    cals: int = 0
    prog_crc16: int = 0

    @property
    def relay(self) -> bool:
        return bool(self.flags & FLAG_RELAY)

    @property
    def fault(self) -> bool:
        return bool(self.flags & FLAG_FAULT)

    @property
    def inhibited(self) -> bool:
        return bool(self.flags & FLAG_INHIBITED)

    @property
    def tread_ok(self) -> bool:
        return bool(self.flags & FLAG_TREAD_OK)

    @property
    def running(self) -> bool:
        return bool(self.flags & FLAG_RUNNING)

    @property
    def paused(self) -> bool:
        return bool(self.flags & FLAG_PAUSED)

    @property
    def completed(self) -> bool:
        return bool(self.flags & FLAG_COMPLETED)

    @property
    def hrm_connected(self) -> bool:
        return bool(self.flags & FLAG_HRM_CONNECTED)

    @property
    def last_run_pending(self) -> bool:
        return bool(self.flags & FLAG_LAST_RUN_PENDING)

    def encode(self) -> bytes:
        return _STATE_STRUCT.pack(
            STATE_FRAME_MAGIC,
            STATE_FRAME_VER,
            self.mode,
            self.flags,
            self.state_seq,
            self.last_cmd_seq_ack,
            self.motor_err,
            self.emu_spd,
            self.emu_inc,
            self.bus_spd,
            self.bus_inc,
            self.hr_bpm,
            self.cur_iv,
            self.iv_elap,
            self.tot_elap,
            self.tot_dur,
            self.sess_elap,
            self.dist_mm,
            self.vert_tenths,
            self.cals,
            self.prog_crc16,
        )

    @classmethod
    def decode(cls, raw: bytes) -> "StateFrame":
        if len(raw) != STATE_FRAME_LEN:
            raise ValueError(f"STATE_NOTIFY must be {STATE_FRAME_LEN} bytes, got {len(raw)}")
        fields = _STATE_STRUCT.unpack(raw)
        magic, ver = fields[0], fields[1]
        if magic != STATE_FRAME_MAGIC:
            raise ValueError(f"bad STATE_NOTIFY magic: {magic!r}")
        if ver != STATE_FRAME_VER:
            raise ValueError(f"unsupported STATE_NOTIFY version: {ver}")
        return cls(*fields[2:])


def encode_state_notify(frame: StateFrame) -> bytes:
    return frame.encode()


def decode_state_notify(raw: bytes) -> StateFrame:
    return StateFrame.decode(raw)


# ---------------------------------------------------------------------------
# CMD_STOP_PAUSE (char_id=1)
# ---------------------------------------------------------------------------

STOP_OP_STOP = 0x01
STOP_OP_EMERGENCY_STOP = 0x02
STOP_OP_PAUSE = 0x03
STOP_OP_RESUME = 0x04
STOP_OP_PROXY_HANDBACK = 0x05
STOP_OP_RESET_FAULT = 0x06

VALID_STOP_OPS = frozenset(
    {
        STOP_OP_STOP,
        STOP_OP_EMERGENCY_STOP,
        STOP_OP_PAUSE,
        STOP_OP_RESUME,
        STOP_OP_PROXY_HANDBACK,
        STOP_OP_RESET_FAULT,
    }
)


@dataclass(frozen=True)
class StopPauseCmd:
    seq: int
    op: int


def encode_stop_pause(seq: int, op: int) -> bytes:
    if op not in VALID_STOP_OPS:
        raise ValueError(f"invalid CMD_STOP_PAUSE op: 0x{op:02X}")
    return struct.pack("<BB", seq & 0xFF, op)


def decode_stop_pause(raw: bytes) -> StopPauseCmd:
    if len(raw) < 2:
        raise ValueError(f"CMD_STOP_PAUSE too short: {len(raw)} bytes")
    seq, op = struct.unpack_from("<BB", raw, 0)
    if op not in VALID_STOP_OPS:
        raise ValueError(f"invalid CMD_STOP_PAUSE op: 0x{op:02X}")
    return StopPauseCmd(seq=seq, op=op)


# ---------------------------------------------------------------------------
# CMD_CONTROL (char_id=2)
# ---------------------------------------------------------------------------

CTRL_OP_HEARTBEAT = 0x01
CTRL_OP_SET_SPEED = 0x02
CTRL_OP_SET_INCLINE = 0x03
CTRL_OP_SET_EMULATE = 0x04
CTRL_OP_SET_USER_METRICS = 0x05
CTRL_OP_QUICK_START = 0x06
CTRL_OP_PROG_BEGIN = 0x07
CTRL_OP_PROG_CHUNK = 0x08
CTRL_OP_PROG_COMMIT = 0x09
CTRL_OP_INTERVAL_OP = 0x0A
CTRL_OP_HRM_OP = 0x0B
CTRL_OP_ACK_RUN = 0x0C
CTRL_OP_AUTH_SESSION = 0x0D

PROG_COMMIT_LOAD_ONLY = 0
PROG_COMMIT_LOAD_AND_START = 1
PROG_COMMIT_REPLACE_ACTIVE = 2

IV_OP_SKIP = 1
IV_OP_PREV = 2
IV_OP_EXTEND = 3
IV_OP_ADJUST_DURATION = 4
IV_OP_START_LOADED = 5

HRM_OP_SCAN = 1
HRM_OP_FORGET = 2
HRM_OP_SELECT = 3

MAX_PROG_NAME_BYTES = 64
MAX_IV_NAME_BYTES = 24
MAX_INTERVALS = 24


@dataclass(frozen=True)
class PackedInterval:
    duration_s: int
    speed_tenths: int
    incline_half: int
    name: str = ""

    def encode(self) -> bytes:
        name_b = self.name.encode("utf-8")
        if len(name_b) > MAX_IV_NAME_BYTES:
            raise ValueError(f"interval name too long ({len(name_b)} > {MAX_IV_NAME_BYTES})")
        return struct.pack("<HBbB", self.duration_s, self.speed_tenths, self.incline_half, len(name_b)) + name_b


def decode_packed_intervals(raw: bytes, count: int) -> list[PackedInterval]:
    pos = 0
    out: list[PackedInterval] = []
    for _ in range(count):
        if pos + 5 > len(raw):
            raise ValueError("truncated packed interval header")
        dur, spd, inc, nlen = struct.unpack_from("<HBbB", raw, pos)
        pos += 5
        if nlen > MAX_IV_NAME_BYTES or pos + nlen > len(raw):
            raise ValueError("invalid or truncated packed interval name")
        name = raw[pos : pos + nlen].decode("utf-8")
        pos += nlen
        out.append(PackedInterval(duration_s=dur, speed_tenths=spd, incline_half=inc, name=name))
    if pos != len(raw):
        raise ValueError(f"trailing bytes in packed intervals: {len(raw) - pos}")
    return out


def canonical_program_bytes(
    name: str,
    manual: bool,
    intervals: Iterable[PackedInterval],
) -> bytes:
    iv_list = list(intervals)
    name_b = name.encode("utf-8")
    if len(name_b) > MAX_PROG_NAME_BYTES:
        raise ValueError(f"program name too long ({len(name_b)} > {MAX_PROG_NAME_BYTES})")
    flags = 1 if manual else 0
    parts = [struct.pack("<BBB", len(iv_list), flags, len(name_b)), name_b]
    for iv in iv_list:
        parts.append(iv.encode())
    return b"".join(parts)


def program_crc32(name: str, manual: bool, intervals: Iterable[PackedInterval]) -> int:
    return crc32_ieee(canonical_program_bytes(name, manual, intervals))


def program_crc16(name: str, manual: bool, intervals: Iterable[PackedInterval]) -> int:
    return crc16_ccitt_nonzero(canonical_program_bytes(name, manual, intervals))


def encode_ctrl_heartbeat(seq: int) -> bytes:
    return struct.pack("<BB", seq & 0xFF, CTRL_OP_HEARTBEAT)


def encode_ctrl_set_speed(seq: int, speed_tenths: int) -> bytes:
    return struct.pack("<BBH", seq & 0xFF, CTRL_OP_SET_SPEED, speed_tenths)


def encode_ctrl_set_incline(seq: int, incline_half: int) -> bytes:
    return struct.pack("<BBh", seq & 0xFF, CTRL_OP_SET_INCLINE, incline_half)


def encode_ctrl_set_emulate(seq: int, enabled: bool) -> bytes:
    return struct.pack("<BBB", seq & 0xFF, CTRL_OP_SET_EMULATE, 1 if enabled else 0)


def encode_ctrl_set_user_metrics(
    seq: int,
    weight_lbs: int,
    vest_lbs: int,
    ftms_override_allowed: bool = False,
) -> bytes:
    return struct.pack(
        "<BBHHB",
        seq & 0xFF,
        CTRL_OP_SET_USER_METRICS,
        weight_lbs,
        vest_lbs,
        1 if ftms_override_allowed else 0,
    )


def encode_ctrl_quick_start(
    seq: int,
    speed_tenths: int,
    incline_half: int,
    duration_min: int,
    weight_lbs: int = 154,
    vest_lbs: int = 0,
) -> bytes:
    return struct.pack(
        "<BBHhHHH",
        seq & 0xFF,
        CTRL_OP_QUICK_START,
        speed_tenths,
        incline_half,
        duration_min,
        weight_lbs,
        vest_lbs,
    )


def encode_ctrl_prog_begin(
    seq: int,
    total_intervals: int,
    manual: bool,
    crc32_val: int,
    weight_lbs: int,
    vest_lbs: int,
    name: str,
) -> bytes:
    name_b = name.encode("utf-8")
    if len(name_b) > MAX_PROG_NAME_BYTES:
        raise ValueError(f"program name too long ({len(name_b)} > {MAX_PROG_NAME_BYTES})")
    return (
        struct.pack(
            "<BBBBIHHB",
            seq & 0xFF,
            CTRL_OP_PROG_BEGIN,
            total_intervals,
            1 if manual else 0,
            crc32_val & 0xFFFFFFFF,
            weight_lbs,
            vest_lbs,
            len(name_b),
        )
        + name_b
    )


def encode_ctrl_prog_chunk(seq: int, start_idx: int, intervals: Iterable[PackedInterval]) -> bytes:
    iv_list = list(intervals)
    body = b"".join(iv.encode() for iv in iv_list)
    return struct.pack("<BBBB", seq & 0xFF, CTRL_OP_PROG_CHUNK, start_idx, len(iv_list)) + body


def encode_ctrl_prog_commit(seq: int, action: int) -> bytes:
    return struct.pack("<BBB", seq & 0xFF, CTRL_OP_PROG_COMMIT, action)


def encode_ctrl_interval_op(seq: int, sub_op: int, delta_s: int = 0) -> bytes:
    return struct.pack("<BBBi", seq & 0xFF, CTRL_OP_INTERVAL_OP, sub_op, delta_s)


def encode_ctrl_hrm_op(seq: int, sub_op: int, addr: bytes = b"") -> bytes:
    return struct.pack("<BBB", seq & 0xFF, CTRL_OP_HRM_OP, sub_op) + addr


def encode_ctrl_ack_run(seq: int, run_seq: int) -> bytes:
    return struct.pack("<BBI", seq & 0xFF, CTRL_OP_ACK_RUN, run_seq)


def encode_ctrl_auth_session(seq: int, mac: bytes) -> bytes:
    if len(mac) != 32:
        raise ValueError(f"auth hmac must be 32 bytes, got {len(mac)}")
    return struct.pack("<BB", seq & 0xFF, CTRL_OP_AUTH_SESSION) + mac


def decode_control_cmd(raw: bytes) -> dict:
    """Decode a CMD_CONTROL payload into a structured dict."""
    if len(raw) < 2:
        raise ValueError(f"CMD_CONTROL too short: {len(raw)} bytes")
    seq, op = struct.unpack_from("<BB", raw, 0)
    body = raw[2:]
    if op == CTRL_OP_HEARTBEAT:
        if body:
            raise ValueError("Heartbeat must have empty body")
        return {"seq": seq, "op": op, "name": "Heartbeat"}
    if op == CTRL_OP_SET_SPEED:
        (speed_tenths,) = struct.unpack("<H", body)
        return {"seq": seq, "op": op, "name": "SetSpeed", "speed_tenths": speed_tenths}
    if op == CTRL_OP_SET_INCLINE:
        (incline_half,) = struct.unpack("<h", body)
        return {"seq": seq, "op": op, "name": "SetIncline", "incline_half": incline_half}
    if op == CTRL_OP_SET_EMULATE:
        (enabled,) = struct.unpack("<B", body)
        return {"seq": seq, "op": op, "name": "SetEmulate", "enabled": bool(enabled)}
    if op == CTRL_OP_SET_USER_METRICS:
        w, v, ftms = struct.unpack("<HHB", body)
        return {
            "seq": seq,
            "op": op,
            "name": "SetUserMetrics",
            "weight_lbs": w,
            "vest_lbs": v,
            "ftms_override_allowed": bool(ftms),
        }
    if op == CTRL_OP_QUICK_START:
        spd, inc, dur, w, v = struct.unpack("<HhHHH", body)
        return {
            "seq": seq,
            "op": op,
            "name": "QuickStart",
            "speed_tenths": spd,
            "incline_half": inc,
            "duration_min": dur,
            "weight_lbs": w,
            "vest_lbs": v,
        }
    if op == CTRL_OP_PROG_BEGIN:
        if len(body) < 11:
            raise ValueError("ProgBegin truncated")
        n_iv, flags, c32, w, v, nlen = struct.unpack_from("<BBIHHB", body, 0)
        if nlen > MAX_PROG_NAME_BYTES or len(body) != 11 + nlen:
            raise ValueError("ProgBegin invalid name length")
        return {
            "seq": seq,
            "op": op,
            "name": "ProgBegin",
            "total_intervals": n_iv,
            "manual": bool(flags & 1),
            "crc32": c32,
            "weight_lbs": w,
            "vest_lbs": v,
            "prog_name": body[11:].decode("utf-8"),
        }
    if op == CTRL_OP_PROG_CHUNK:
        if len(body) < 2:
            raise ValueError("ProgChunk truncated")
        start_idx, count = struct.unpack_from("<BB", body, 0)
        intervals = decode_packed_intervals(body[2:], count)
        return {
            "seq": seq,
            "op": op,
            "name": "ProgChunk",
            "start_idx": start_idx,
            "count": count,
            "intervals": intervals,
        }
    if op == CTRL_OP_PROG_COMMIT:
        (action,) = struct.unpack("<B", body)
        return {"seq": seq, "op": op, "name": "ProgCommit", "action": action}
    if op == CTRL_OP_INTERVAL_OP:
        sub_op, delta_s = struct.unpack("<Bi", body)
        return {"seq": seq, "op": op, "name": "IntervalOp", "sub_op": sub_op, "delta_s": delta_s}
    if op == CTRL_OP_HRM_OP:
        if len(body) < 1:
            raise ValueError("HrmOp truncated")
        return {"seq": seq, "op": op, "name": "HrmOp", "sub_op": body[0], "addr": body[1:]}
    if op == CTRL_OP_ACK_RUN:
        (run_seq,) = struct.unpack("<I", body)
        return {"seq": seq, "op": op, "name": "AckRun", "run_seq": run_seq}
    if op == CTRL_OP_AUTH_SESSION:
        if len(body) != 32:
            raise ValueError(f"AuthSession hmac must be 32 bytes, got {len(body)}")
        return {"seq": seq, "op": op, "name": "AuthSession", "hmac": body}
    raise ValueError(f"unknown CMD_CONTROL op: 0x{op:02X}")


# ---------------------------------------------------------------------------
# BULK_STREAM (char_id=4)
# ---------------------------------------------------------------------------

BULK_KIND_LOG_JSON = 1
BULK_KIND_PROG_JSON = 2
BULK_KIND_HRM_JSON = 3
BULK_KIND_LAST_RUN_JSON = 4
BULK_FLAG_EOF = 0x01


@dataclass(frozen=True)
class BulkRequest:
    req_id: int
    kind: int
    arg: int = 0


@dataclass(frozen=True)
class BulkChunk:
    req_id: int
    chunk_idx: int
    flags: int
    payload: bytes

    @property
    def eof(self) -> bool:
        return bool(self.flags & BULK_FLAG_EOF)


def encode_bulk_request(req_id: int, kind: int, arg: int = 0) -> bytes:
    return struct.pack("<BBH", req_id & 0xFF, kind & 0xFF, arg & 0xFFFF)


def decode_bulk_request(raw: bytes) -> BulkRequest:
    if len(raw) != 4:
        raise ValueError(f"BULK_STREAM request must be 4 bytes, got {len(raw)}")
    req_id, kind, arg = struct.unpack("<BBH", raw)
    return BulkRequest(req_id=req_id, kind=kind, arg=arg)


def encode_bulk_chunk(req_id: int, chunk_idx: int, eof: bool, payload: bytes) -> bytes:
    flags = BULK_FLAG_EOF if eof else 0
    return struct.pack("<BHB", req_id & 0xFF, chunk_idx & 0xFFFF, flags) + payload


def decode_bulk_chunk(raw: bytes) -> BulkChunk:
    if len(raw) < 4:
        raise ValueError(f"BULK_STREAM chunk too short: {len(raw)} bytes")
    req_id, chunk_idx, flags = struct.unpack_from("<BHB", raw, 0)
    return BulkChunk(req_id=req_id, chunk_idx=chunk_idx, flags=flags, payload=raw[4:])


# ---------------------------------------------------------------------------
# OTA_CTRL (char_id=5) & OTA_DATA (char_id=6)
# ---------------------------------------------------------------------------

OTA_CTRL_READ_LEN = 24
_OTA_CTRL_READ_STRUCT = struct.Struct("<BBBBI16s")
assert _OTA_CTRL_READ_STRUCT.size == OTA_CTRL_READ_LEN

OTA_STATE_IDLE = 0
OTA_STATE_RECEIVING = 1
OTA_STATE_STAGED = 2
OTA_STATE_RESTARTING = 3
OTA_STATE_ERROR = 4

OTA_STATE_NAMES: dict[int, str] = {
    OTA_STATE_IDLE: "idle",
    OTA_STATE_RECEIVING: "receiving",
    OTA_STATE_STAGED: "staged",
    OTA_STATE_RESTARTING: "restarting",
    OTA_STATE_ERROR: "error",
}

OTA_OP_BEGIN = 0x01
OTA_OP_SYNC_WINDOW = 0x02
OTA_OP_COMMIT = 0x03
OTA_OP_ABORT = 0x04

OTA_NOTIFY_BEGIN_ACK = 0x81
OTA_NOTIFY_SYNC_ACK = 0x82
OTA_NOTIFY_COMMIT_ACK = 0x83
OTA_NOTIFY_ABORT_ACK = 0x84
OTA_WINDOW_SIZE = 4096
OTA_DATA_CHUNK_MAX = 240


@dataclass(frozen=True)
class OtaCtrlStatus:
    state: int
    refusal: int
    slot: int
    confirmed: int
    received: int
    nonce: bytes

    def encode(self) -> bytes:
        if len(self.nonce) != 16:
            raise ValueError(f"nonce must be 16 bytes, got {len(self.nonce)}")
        return _OTA_CTRL_READ_STRUCT.pack(
            self.state,
            self.refusal,
            self.slot,
            self.confirmed,
            self.received,
            self.nonce,
        )

    @classmethod
    def decode(cls, raw: bytes) -> "OtaCtrlStatus":
        if len(raw) != OTA_CTRL_READ_LEN:
            raise ValueError(f"OTA_CTRL read must be {OTA_CTRL_READ_LEN} bytes, got {len(raw)}")
        state, refusal, slot, confirmed, received, nonce = _OTA_CTRL_READ_STRUCT.unpack(raw)
        return cls(
            state=state,
            refusal=refusal,
            slot=slot,
            confirmed=confirmed,
            received=received,
            nonce=nonce,
        )

    def to_dict(self) -> dict:
        return {
            "state": OTA_STATE_NAMES.get(self.state, f"state_{self.state}"),
            "state_code": self.state,
            "refusal": self.refusal,
            "slot": f"ota_{self.slot}",
            "slot_code": self.slot,
            "confirmed": bool(self.confirmed),
            "received": self.received,
            "nonce_hex": self.nonce.hex(),
        }


def encode_ota_begin(total_size: int, image_sha256: bytes, mac: bytes) -> bytes:
    if len(image_sha256) != 32:
        raise ValueError(f"image_sha256 must be 32 bytes, got {len(image_sha256)}")
    if len(mac) != 32:
        raise ValueError(f"mac must be 32 bytes, got {len(mac)}")
    return struct.pack("<BI", OTA_OP_BEGIN, total_size) + image_sha256 + mac


def encode_ota_sync_window(window_offset: int, window_crc32: int) -> bytes:
    return struct.pack("<BII", OTA_OP_SYNC_WINDOW, window_offset, window_crc32 & 0xFFFFFFFF)


def encode_ota_commit() -> bytes:
    return struct.pack("<B", OTA_OP_COMMIT)


def encode_ota_abort() -> bytes:
    return struct.pack("<B", OTA_OP_ABORT)


def decode_ota_ctrl_cmd(raw: bytes) -> dict:
    if not raw:
        raise ValueError("empty OTA_CTRL command")
    op = raw[0]
    if op == OTA_OP_BEGIN:
        if len(raw) != 1 + 4 + 32 + 32:
            raise ValueError(f"OTA BEGIN must be 69 bytes, got {len(raw)}")
        (total_size,) = struct.unpack_from("<I", raw, 1)
        return {
            "op": op,
            "name": "BEGIN",
            "total_size": total_size,
            "image_sha256": raw[5:37],
            "hmac": raw[37:69],
        }
    if op == OTA_OP_SYNC_WINDOW:
        if len(raw) != 9:
            raise ValueError(f"OTA SYNC_WINDOW must be 9 bytes, got {len(raw)}")
        window_offset, window_crc32 = struct.unpack_from("<II", raw, 1)
        return {
            "op": op,
            "name": "SYNC_WINDOW",
            "window_offset": window_offset,
            "window_crc32": window_crc32,
        }
    if op == OTA_OP_COMMIT:
        if len(raw) != 1:
            raise ValueError(f"OTA COMMIT must be 1 byte, got {len(raw)}")
        return {"op": op, "name": "COMMIT"}
    if op == OTA_OP_ABORT:
        if len(raw) != 1:
            raise ValueError(f"OTA ABORT must be 1 byte, got {len(raw)}")
        return {"op": op, "name": "ABORT"}
    raise ValueError(f"unknown OTA_CTRL op: 0x{op:02X}")


@dataclass(frozen=True)
class OtaSyncAck:
    op_ack: int
    status: int
    received: int


OtaCtrlAck = OtaSyncAck


def encode_ota_ack(op_ack: int, status: int, received: int) -> bytes:
    return struct.pack("<BBI", op_ack & 0xFF, status & 0xFF, received & 0xFFFFFFFF)


def decode_ota_ack(raw: bytes) -> OtaSyncAck:
    if len(raw) != 6:
        raise ValueError(f"OTA notify ack must be 6 bytes, got {len(raw)}")
    op_ack, status, received = struct.unpack("<BBI", raw)
    return OtaSyncAck(op_ack=op_ack, status=status, received=received)


def encode_ota_sync_ack(status: int, received: int) -> bytes:
    return encode_ota_ack(OTA_NOTIFY_SYNC_ACK, status, received)


def decode_ota_sync_ack(raw: bytes) -> OtaSyncAck:
    return decode_ota_ack(raw)


@dataclass(frozen=True)
class OtaDataChunk:
    win_rel_offset: int
    data: bytes


def encode_ota_data_chunk(win_rel_offset: int, data: bytes) -> bytes:
    if not (0 <= win_rel_offset < OTA_WINDOW_SIZE):
        raise ValueError(f"win_rel_offset out of range: {win_rel_offset}")
    if len(data) > OTA_DATA_CHUNK_MAX:
        raise ValueError(f"OTA_DATA chunk exceeds {OTA_DATA_CHUNK_MAX} bytes: {len(data)}")
    return struct.pack("<H", win_rel_offset) + data


def decode_ota_data_chunk(raw: bytes) -> OtaDataChunk:
    if len(raw) < 2:
        raise ValueError(f"OTA_DATA chunk too short: {len(raw)} bytes")
    (win_rel_offset,) = struct.unpack_from("<H", raw, 0)
    data = raw[2:]
    if len(data) > OTA_DATA_CHUNK_MAX:
        raise ValueError(f"OTA_DATA payload exceeds {OTA_DATA_CHUNK_MAX} bytes: {len(data)}")
    return OtaDataChunk(win_rel_offset=win_rel_offset, data=data)


# ---------------------------------------------------------------------------
# TRDY-BRIDGE v1 binary WebSocket framing
# ---------------------------------------------------------------------------

BRIDGE_REQ_WRITE_RSP = 0x01
BRIDGE_REQ_WRITE_NO_RSP = 0x02
BRIDGE_REQ_READ = 0x03
BRIDGE_REQ_PING = 0x04

BRIDGE_RSP_WRITE_RSP = 0x81
BRIDGE_RSP_WRITE_NO_RSP = 0x82
BRIDGE_RSP_READ = 0x83
BRIDGE_RSP_PONG = 0x84

BRIDGE_ASYNC_NOTIFY = 0x90
BRIDGE_ASYNC_LINK = 0x91

_BRIDGE_HDR = struct.Struct("<BHB")


@dataclass(frozen=True)
class BridgeFrame:
    msg_type: int
    req_id: int
    arg: int  # char_id for requests & 0x90 notify; status or ble_connected for 0x81..0x84 & 0x91
    payload: bytes = b""


def encode_bridge_frame(msg_type: int, req_id: int, arg: int, payload: bytes = b"") -> bytes:
    return _BRIDGE_HDR.pack(msg_type & 0xFF, req_id & 0xFFFF, arg & 0xFF) + payload


def decode_bridge_frame(raw: bytes) -> BridgeFrame:
    if len(raw) < _BRIDGE_HDR.size:
        raise ValueError(f"TRDY-BRIDGE frame too short: {len(raw)} bytes")
    msg_type, req_id, arg = _BRIDGE_HDR.unpack_from(raw, 0)
    return BridgeFrame(msg_type=msg_type, req_id=req_id, arg=arg, payload=raw[_BRIDGE_HDR.size :])


def encode_bridge_write_rsp(req_id: int, char_id: int, payload: bytes) -> bytes:
    return encode_bridge_frame(BRIDGE_REQ_WRITE_RSP, req_id, char_id, payload)


def encode_bridge_write_no_rsp(req_id: int, char_id: int, payload: bytes) -> bytes:
    return encode_bridge_frame(BRIDGE_REQ_WRITE_NO_RSP, req_id, char_id, payload)


def encode_bridge_read(req_id: int, char_id: int) -> bytes:
    return encode_bridge_frame(BRIDGE_REQ_READ, req_id, char_id)


def encode_bridge_ping(req_id: int) -> bytes:
    return encode_bridge_frame(BRIDGE_REQ_PING, req_id, 0)


def encode_bridge_reply(msg_type: int, req_id: int, status_or_connected: int, data: bytes = b"") -> bytes:
    return encode_bridge_frame(msg_type, req_id, status_or_connected, data)


def encode_bridge_notify(char_id: int, payload: bytes) -> bytes:
    return encode_bridge_frame(BRIDGE_ASYNC_NOTIFY, 0, char_id, payload)


def encode_bridge_link_state(ble_connected: bool) -> bytes:
    return encode_bridge_frame(BRIDGE_ASYNC_LINK, 0, 1 if ble_connected else 0)
