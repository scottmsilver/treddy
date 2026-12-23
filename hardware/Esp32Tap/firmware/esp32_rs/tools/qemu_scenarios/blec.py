"""Shared BLE test helpers for the QEMU scenarios.

Everything here drives the board through the QEMU-test-only verbs
(`QT ble_gatt_w`, `QT ble_gatt_r`, `QT ble_cp`) that call the same dispatch
functions the radio path calls, so a BLE scenario needs no radio and no
network.

Each name is defined once, here. Scenario files import from this module.
"""

from __future__ import annotations

import hashlib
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
OP_PROXY_HANDBACK = 0x05
OP_RESET_FAULT = 0x06

# CMD_CONTROL ops
OP_HEARTBEAT = 0x01
OP_SET_SPEED = 0x02
OP_SET_INCLINE = 0x03
OP_SET_EMULATE = 0x04
OP_SET_USER_METRICS = 0x05
OP_QUICK_START = 0x06
OP_PROG_BEGIN = 0x07
OP_PROG_CHUNK = 0x08
OP_PROG_COMMIT = 0x09
OP_INTERVAL_OP = 0x0A
OP_HRM_OP = 0x0B

# OP_HRM_OP sub-ops (`ble_core::treddy::HRM_OP_*`): the BLE twins of
# POST /api/hrm/scan, /api/hrm/forget and /api/hrm/select.
HRM_OP_SCAN = 1
HRM_OP_FORGET = 2
HRM_OP_SELECT = 3

# OP_INTERVAL_OP sub-ops
INTERVAL_OP_SKIP = 1
INTERVAL_OP_PREV = 2
INTERVAL_OP_EXTEND = 3
INTERVAL_OP_ADJUST_DURATION = 4
INTERVAL_OP_START_LOADED = 5

# ATT application error codes (`ble_core::treddy`)
ATT_ERR_BAD_FORMAT = 0x80  # 128
ATT_ERR_NOT_OWNER = 0x81  # 129
ATT_ERR_INHIBITED = 0x82  # 130
ATT_ERR_REFUSED = 0x83  # 131
ATT_ERR_EXITING = 0x84  # 132: `Reject::ExitInProgress`, a normal exit is in flight
ATT_ERR_CONSOLE_HAS_BELT = 0x87  # 135
ATT_ERR_NO_PAUSED_PROG = 0x8A  # 138
ATT_ERR_FAULT_LATCHED = 0x8B  # 139: ResetFault refused, the latch stays

# STATE_NOTIFY `mode` byte. A latched fault reads MODE_FAULT whatever the
# controller mode (QTSTATE still says PROXY).
MODE_PROXY = 0
MODE_EMULATE = 1
MODE_EXITING = 2
MODE_FAULT = 3

PROG_COMMIT_LOAD_ONLY = 0
PROG_COMMIT_LOAD_AND_START = 1

# ProgBegin flags (`ble_core::treddy::PROG_FLAG_MANUAL`): a manual run.
PROG_FLAG_MANUAL = 0x01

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
FLAG_FAULT = 1 << 1
FLAG_PAUSED = 1 << 5
FLAG_COMPLETED = 1 << 6
FLAG_LAST_RUN_PENDING = 1 << 8
FLAG_MANUAL = 1 << 9
# The app's FTMS-override setting (`STATE_FLAG_FTMS_OVERRIDE`), as last set by
# OP_SET_USER_METRICS.
FLAG_FTMS_OVERRIDE = 1 << 12
# The safety controller's own console-freshness rule says the console is fresh
# (`STATE_FLAG_CONSOLE_FRESH`, owner decision bd precor-9_3x-2bxg). The app shows
# "treadmill connected" only with both this and FLAG_TREAD_OK.
FLAG_CONSOLE_FRESH = 1 << 13

_GATT_W_RE = re.compile(r"QTOK ble_gatt_w conn=(\d+) char_id=(\d+) status=(\d+)")
_GATT_R_RE = re.compile(
    r"QTOK ble_gatt_r conn=(\d+) char_id=(\d+) status=(\d+) len=(\d+) hex=([0-9a-f]*)"
)
_BLE_CP_RE = re.compile(r"QTOK ble_cp op=(\d+) result=(\d+)")

# CMD_* sequence numbers for `stop_op`; the board only needs them to differ
# from one write to the next within a test.
_stop_seq = [200]

#: The EXACT line `ble::run` prints when bring-up is refused or fails (QEMU
#: has no radio). Matched as a whole so a future edit that quietly drops the
#: "unaffected" promise from the message has to come through the tests.
BLE_UNAVAILABLE = (
    r"ble: unavailable \(err -?\d+\) — the belt and the console are unaffected"
)

#: The guest fact that boot finished (`app_main` returned), on a NIC-less image.
BOOT_DONE = r"Returned from app_main\(\)"
#: Printed once per boot, before any task that can reach the belt starts.
BOOT_BANNER = r"esp32tap phase-1 safety core started"


def boot(qemu, console_tenths: int = 0, armed: bool = True):
    """A booted guest with the hardware preconditions for emulate entry met:
    tread poles closed, k1 auto, console pacer running (at `console_tenths`,
    the console's own speed setpoint), and one complete console frame seen.

    `armed=False` returns as soon as boot finished, with none of the hardware
    preconditions scripted and NO console pacer: for a scenario whose original
    booted a bare device (`served`/`booted`), and for one that reboots the
    guest (console bytes share UART0 with the bootloader under `qemu-test`,
    and rebooting into that stream hangs the guest before the banner)."""
    s = qemu()
    # Boot is guest-CPU-bound. A test that starts commanding the belt while the
    # guest is still starving for cycles trips the 1.5 s console-staleness and
    # 4 s deadman guards for a reason that has nothing to do with the claim
    # under test. Wait on the guest fact that boot finished, not on a sleep.
    s.wait_log(BOOT_DONE, timeout=180)
    if not armed:
        return s
    arm(s, console_tenths)
    return s


def arm(s, console_tenths: int = 0) -> None:
    """The hardware preconditions for emulate entry, on a booted guest: tread
    poles closed, k1 auto, console pacer running (at `console_tenths`), and
    one complete console frame seen. For a scenario that has to reboot first
    (`boot(armed=False)`), and `boot`'s own armed case."""
    s.cmd_ok("QT tread 1", timeout=180)
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(console_tenths, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)


def nonzero_speed_frames(wire: bytes) -> list[bytes]:
    """Every `[hmph:...]` token on `wire` that commands the belt to move."""
    return [t for t in re.findall(rb"\[hmph:([0-9A-F]+)\]", wire) if int(t, 16) != 0]


def assert_wire_zeroed_since(
    s, tx0: int, what: str, *, fresh_from: int, guest_us: int = 1_000_000, min_zero_frames: int = 3
) -> None:
    """After a Stop, over `guest_us` more of guest time, the motor wire must
    carry POSITIVE evidence that the belt was zeroed by the Stop:

    - from `tx0` (taken just BEFORE the Stop was sent) on, nothing nonzero
      after the first `[hmph:0]` (frames already in flight when the Stop
      landed may precede it), so resumed motion anywhere after the Stop fails;
    - from `fresh_from` (taken right AFTER the Stop was answered SUCCESS) on,
      at least `min_zero_frames` `[hmph:0]` frames. Zeros sent between the
      snapshot and the processing of the command do not count.

    An empty capture, or one with no zero frame, fails: it proves nothing
    about the belt."""
    assert fresh_from >= tx0, (tx0, fresh_from)
    wait_guest_time_delta(s, guest_us, timeout=120)
    full = s.tx_bytes()
    wire = full[tx0:]
    first_zero = wire.find(b"[hmph:0]")
    assert first_zero >= 0, f"{what}: no zero speed frame on the motor wire after the Stop ({len(wire)} bytes): {wire[-200:]!r}"
    after = wire[first_zero:]
    assert not nonzero_speed_frames(after), f"{what}: motion after the first zero: {nonzero_speed_frames(after)}"
    fresh = full[fresh_from:]
    zeros = fresh.count(b"[hmph:0]")
    assert zeros >= min_zero_frames, (
        f"{what}: only {zeros} zero frames after the Stop was answered ({len(fresh)} bytes): {fresh[-200:]!r}"
    )


def texts_since(s, idx: int) -> list[str]:
    """Audit texts at ring index >= `idx`, console frames left out."""
    return [t for i, t in s.audit_events() if i >= idx and t != "complete_console_frame"]


def next_audit(s) -> int:
    """The audit-ring index the next event will get."""
    events = s.audit_events()
    return events[-1][0] + 1 if events else 0


#: `qemu_test::motor_tap::CMD_MAX`: the guest drops a longer QT line whole,
#: with no reply, so an over-long write would read as a hung device.
QT_CMD_MAX = 256


def gatt_write(s, conn: int, char_id: int, payload: bytes) -> int:
    cmd = f"QT ble_gatt_w {conn} {char_id} {payload.hex()}"
    assert len(cmd) <= QT_CMD_MAX, (
        f"a {len(payload)}-byte write does not fit one QT line ({len(cmd)} > {QT_CMD_MAX})"
    )
    line = s.cmd_ok(cmd)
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


def stage_program(
    s,
    conn: int,
    name: bytes,
    intervals: list[tuple[int, int, int, bytes]],
    action: int | None = PROG_COMMIT_LOAD_AND_START,
    manual: bool = False,
    per_chunk: int | None = None,
    weight_lbs: int = 165,
    vest_lbs: int = 10,
) -> int:
    """Stage `intervals` = [(duration_s, speed_tenths, incline_half, iv_name), ...]
    and commit `action`. Begin and chunk must be accepted; the COMMIT's ATT
    status is returned, because a refused Start is data to a safety test.
    `action=None` stages without committing (returns 0), for a commit a
    test-image verb makes itself.
    `manual` sets PROG_FLAG_MANUAL (a manual run, `program["manual"]`).
    `per_chunk` splits the intervals into ProgChunks of at most that many
    (default: one chunk), for programs whose one chunk would pass the ATT
    write limit. `weight_lbs`/`vest_lbs` ride in ProgBegin; a commit applies
    them to the session's calorie mass unless the weight is 0 (keep what
    OP_SET_USER_METRICS set)."""
    flags = PROG_FLAG_MANUAL if manual else 0
    packed_list = []
    canonical = bytearray([len(intervals), flags, len(name)]) + bytearray(name)
    for dur_s, spd, inc, iv_name in intervals:
        entry = struct.pack("<HBbB", dur_s, spd, inc, len(iv_name)) + iv_name
        packed_list.append(entry)
        canonical.extend(entry)
    crc32 = zlib.crc32(canonical) & 0xFFFFFFFF

    begin_payload = (
        struct.pack(
            "<BBBBIHHB", 1, OP_PROG_BEGIN, len(intervals), flags, crc32, weight_lbs, vest_lbs, len(name)
        )
        + name
    )
    assert gatt_write(s, conn, CHAR_CMD_CONTROL, begin_payload) == 0

    step = per_chunk or len(packed_list)
    for start in range(0, len(packed_list), step):
        part = packed_list[start : start + step]
        chunk_payload = struct.pack("<BBBB", 2, OP_PROG_CHUNK, start, len(part)) + b"".join(part)
        assert gatt_write(s, conn, CHAR_CMD_CONTROL, chunk_payload) == 0

    if action is None:
        return 0
    commit_payload = struct.pack("<BBB", 3, OP_PROG_COMMIT, action)
    return gatt_write(s, conn, CHAR_CMD_CONTROL, commit_payload)


def stage_and_start_program(
    s, conn: int, name: bytes, intervals: list[tuple[int, int, int, bytes]]
) -> None:
    """Stage `intervals` and commit Start; the Start must be accepted."""
    assert stage_program(s, conn, name, intervals) == 0


_ctl_seq = [0]


def control_write(s, conn: int, op: int, body: bytes = b"") -> int:
    """One CMD_CONTROL write `[seq, op, body...]`. Returns the ATT status."""
    _ctl_seq[0] = (_ctl_seq[0] + 1) & 0xFF
    return gatt_write(s, conn, CHAR_CMD_CONTROL, bytes([_ctl_seq[0], op]) + body)


def hrm_op(s, conn: int, sub_op: int, addr: str = "") -> int:
    """OP_HRM_OP (Scan, Forget, Select `addr` as "AA:BB:CC:DD:EE:FF")."""
    return control_write(s, conn, OP_HRM_OP, bytes([sub_op]) + addr.encode())


def interval_op(s, conn: int, sub_op: int, delta_s: int = 0) -> int:
    """OP_INTERVAL_OP (Skip, Prev, Extend, AdjustDuration, StartLoaded)."""
    return control_write(s, conn, OP_INTERVAL_OP, struct.pack("<Bi", sub_op, delta_s))


def quick_start(
    s, conn: int, speed_tenths: int, incline_half: int, duration_min: int
) -> int:
    return control_write(
        s, conn, OP_QUICK_START, struct.pack("<HhHHH", speed_tenths, incline_half, duration_min, 0, 0)
    )


def set_speed(s, conn: int, speed_tenths: int) -> int:
    return control_write(s, conn, OP_SET_SPEED, struct.pack("<H", speed_tenths))


def set_incline(s, conn: int, incline_half: int) -> int:
    return control_write(s, conn, OP_SET_INCLINE, struct.pack("<h", incline_half))


def set_user_metrics(
    s, conn: int, weight_lbs: int = 0, vest_lbs: int = 0, ftms_override_allowed: bool = False
) -> int:
    """OP_SET_USER_METRICS: the user's weight and vest (0 = the default
    weight) and the app's FTMS-override setting. With the override off (the
    boot default, owner decision #3) an FTMS motion write during a
    Treddy-owned program is refused RESULT_FAILED; with it on the write goes
    through the program."""
    return control_write(
        s,
        conn,
        OP_SET_USER_METRICS,
        struct.pack("<HHB", weight_lbs, vest_lbs, 1 if ftms_override_allowed else 0),
    )


def heartbeat_until(
    s, conn: int, predicate, timeout: float, seq: int = 100, deadline: float | None = None
) -> dict:
    """Send a Treddy HEARTBEAT about once a second (as the tablet does) until
    the decoded STATE_NOTIFY frame satisfies `predicate`. Returns that frame.

    `deadline` (absolute `time.monotonic()`) replaces `timeout` and is a hard
    bound shared with the caller's other waits: it is checked before each
    write AND after the read that satisfied `predicate`, so a frame whose read
    returned past it fails instead of passing."""
    hard = deadline is not None
    if deadline is None:
        deadline = time.monotonic() + timeout
    st = None
    while time.monotonic() < deadline:
        assert gatt_write(s, conn, CHAR_CMD_CONTROL, bytes([seq & 0xFF, OP_HEARTBEAT])) == 0
        seq += 1
        st = frame(s, conn)
        if predicate(st):
            late = time.monotonic() - deadline
            assert not hard or late <= 0, f"heartbeat_until: frame read {late:.3f}s past the deadline: {st!r}"
            return st
        time.sleep(0.8)
    raise AssertionError(f"heartbeat_until timed out; last frame={st!r}")


def wait_driving(
    s,
    conn: int,
    speed_tenths: int,
    what: str,
    incline_half: int | None = None,
    timeout: float = 60.0,
    beating: bool = True,
) -> tuple[dict, dict]:
    """Wait until the device is DRIVING the belt at `speed_tenths` (and
    `incline_half`, if given): the BLE twin of an HTTP status `speed` check,
    which reports the commanded value only once the controller is emulating.
    STATE_NOTIFY's `emu_*` exists before entry completes and its MODE_EMULATE
    covers the entry phases, so QTSTATE must say EMULATING with the same
    values too. Heartbeats `conn` while it waits when `beating` (the app is
    there). Returns (STATE_NOTIFY frame, QTSTATE)."""
    deadline = time.monotonic() + timeout
    f = hw = None
    while True:
        if beating:
            assert control_write(s, conn, OP_HEARTBEAT) == 0
        f = frame(s, conn)
        hw = s.state()
        ok = (
            f["emu_speed_tenths"] == speed_tenths
            and hw["mode"] == "EMULATING"
            and hw["speed"] == speed_tenths
        )
        if ok and incline_half is not None:
            ok = f["emu_incline_half"] == incline_half and hw["incline"] == incline_half
        if ok:
            return f, hw
        if time.monotonic() > deadline:
            raise AssertionError(f"never observed {what}; last frame={f!r} qtstate={hw!r}")
        time.sleep(0.3)


def assert_driving_now(
    s, conn: int, speed_tenths: int, what: str, incline_half: int | None = None
) -> tuple[dict, dict]:
    """ONE reading, no polling: the BLE twin of asserting on an HTTP
    response's `speed` (and `incline`). Read straight after the command's
    answer; the device must already be driving at that value (zero for a
    stop), on STATE_NOTIFY and QTSTATE EMULATING alike."""
    f = frame(s, conn)
    hw = s.state()
    assert f["emu_speed_tenths"] == speed_tenths, f"{what}: {f!r}"
    assert hw["mode"] == "EMULATING" and hw["speed"] == speed_tenths, f"{what}: {hw!r}"
    if incline_half is not None:
        assert f["emu_incline_half"] == incline_half and hw["incline"] == incline_half, (
            f"{what}: frame={f!r} qtstate={hw!r}"
        )
    return f, hw


def beat(s, conn: int) -> None:
    """One Treddy HEARTBEAT: renews the leases `conn` owns."""
    assert control_write(s, conn, OP_HEARTBEAT) == 0


def wire_wait(s, conn: int, needle: bytes, timeout: float = 60.0, offset: int = 0) -> None:
    """Wait for `needle` on the motor wire, heartbeating `conn`'s lease while
    it does (the tablet does, once a second)."""
    deadline = time.monotonic() + timeout
    while True:
        beat(s, conn)
        try:
            s.wait_tx_contains(needle, timeout=0.7, offset=offset)
            return
        except AssertionError as e:
            if not str(e).startswith("UART1 TX never contained"):
                raise
            if time.monotonic() > deadline:
                # Name the state the belt is in while the evidence still
                # exists: the audit ring is 64 entries and console frames
                # evict the event that explains a silent wire within seconds.
                raise AssertionError(
                    f"{e}\n  STATE_NOTIFY: {frame(s, conn)}\n  QTSTATE: {s.state()}\n"
                    f"  non-console audit: {texts_since(s, 0)[-30:]}"
                ) from e


def hold_guest(s, conn: int, delta_s: float, timeout: float = 90.0) -> None:
    """Let the GUEST's own monotonic clock (QTSTATE `t_us`) advance `delta_s`,
    heartbeating `conn` throughout. Never wall time."""
    start = s.state()["t_us"]
    deadline = time.monotonic() + timeout
    while s.state()["t_us"] - start < delta_s * 1_000_000:
        assert time.monotonic() < deadline, f"guest clock stalled from {start}"
        beat(s, conn)
        time.sleep(0.4)
    # A final renewal: the caller's next (possibly blocking) shim command must
    # not start with the deadman already most of the way spent.
    beat(s, conn)


def wait_guest_time_delta(s, delta_us: int, timeout: float):
    """Wait on the controller's own monotonic clock (QTSTATE `t_us`) with NO
    peer traffic: for claims about what happens when the app is gone.
    Returns (start, end) readings."""
    start = s.state()["t_us"]
    last = start
    deadline = time.monotonic() + timeout
    while last - start < delta_us:
        if time.monotonic() > deadline:
            raise AssertionError(f"guest monotonic advanced only {last - start}us; wanted {delta_us}us")
        time.sleep(0.05)
        last = s.state()["t_us"]
    return start, last


def race_report(out: str) -> tuple[int, int | None]:
    """`QTOK treddy_race ... raced=N prog_at=T` -> (N, T or None)."""
    n = int(re.search(r"raced=(\d+)", out).group(1))
    at = int(re.search(r"prog_at=(-?\d+)", out).group(1))
    return n, (None if at == -1 else at)


def raced_at(s, op, target: str = "1"):
    """Run `op()` with the event-synchronized race window armed (`target` "1":
    the shim's own Treddy/FTMS writes; "exec": the interval executor's tick).
    Each armed path stops right BEFORE it takes `guarded` (after `program`, when
    it holds one) until the serial engine has stamped a complete console frame
    newer than the latest clock reading it holds. A decision time sampled before
    `guarded` would then be OLDER than that frame (negative age). Asserts the
    interleaving really happened, so a pass cannot be a window that never
    opened. Returns (op's result, the program-lock reading of the last window
    that held the program lock, or None)."""
    s.cmd_ok(f"QT treddy_race {target}")
    try:
        result = op()
    finally:
        out = s.cmd_ok("QT treddy_race 0")
    n, prog_at = race_report(out)
    assert n >= 1, f"no console frame landed inside the race window: {out!r}"
    return result, prog_at


def prog_epoch(s) -> int:
    """The guest instant (us) the running program's clock read zero
    (`loop_start` plus accumulated pause), from `QT prog_epoch`."""
    n0 = s.line_count()
    s.cmd("QT prog_epoch")
    line = s.wait_log(r"QT(?:OK|ERR) prog_epoch", timeout=15, since_line=n0)
    m = re.search(r"epoch=(-?\d+)", line)
    assert m, f"no running, unpaused program to read the clock of: {line!r}"
    return int(m.group(1))


def qt_fields(line: str) -> dict:
    """The `key=value` tokens of a `QTOK` reply."""
    return {k: v for k, v in (tok.split("=", 1) for tok in line.split() if "=" in tok)}


def pin_manual_lease(s, action: str) -> dict:
    """`QT ble_pin_manual_lease on|off|query`: a TEST PRECONDITION PIN, held
    INSIDE THE GUEST. While armed (`on`, until `off`), the shim's own tick
    renews a manual lease an FTMS peer's command holds, whatever the mode
    (production renews nothing in Proxy, sweep L3), so a scenario step that
    needs that lease is independent of host scheduling (bd precor-9_3x-6qs4).
    Reports `pinned`, `owns`, `via` (`ftms:2`, `treddy:1`, `app`, `none`)
    and `mode`, all from one snapshot taken after `action`."""
    return qt_fields(s.cmd_ok(f"QT ble_pin_manual_lease {action}"))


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


def read_hrm_json(s, conn: int, req_id: int) -> dict:
    """BULK_STREAM HrmJson (kind 3), the BLE twin of GET /api/hrm."""
    return _read_bulk(s, conn, req_id, 3, 0)


def wait_last_run(
    s, conn: int, req_ids, after_seq: int = 0, timeout: float = 60.0, beating: bool = False
) -> dict:
    """The run latched when a session ended (LastRunJson) with a `run_seq`
    newer than `after_seq` (0: a fresh boot has latched none). `req_ids` is an
    iterator of BULK_STREAM request ids. Heartbeats `conn` while it waits when
    `beating`."""
    deadline = time.monotonic() + timeout
    while True:
        r = read_last_run(s, conn, next(req_ids) & 0xFF)
        if r["run_seq"] > after_seq:
            return r
        assert time.monotonic() < deadline, f"no run newer than {after_seq} was latched: {r}"
        if beating:
            beat(s, conn)
        time.sleep(0.3)


def wait_beating(s, conn: int, check, what: str, timeout: float = 60.0):
    """Poll `check()` until it returns something truthy, heartbeating `conn`
    about every 0.4 s meanwhile (the app is there). For a wait on a log line
    or an audit event that the original made with its /ws open: a plain
    `wait_log`/`wait_audit` would let the 4 s app deadman run out under it.
    Returns `check()`'s value."""
    deadline = time.monotonic() + timeout
    while True:
        beat(s, conn)
        got = check()
        if got:
            return got
        if time.monotonic() > deadline:
            raise AssertionError(f"never observed {what}")
        time.sleep(0.4)


def log_line_since(s, pattern: str, since_line: int):
    """The first UART log line at or after `since_line` matching `pattern`, or None."""
    rx = re.compile(pattern)
    return next((ln for ln in s.lines()[since_line:] if rx.search(ln)), None)


def boots(s) -> int:
    """How many times the guest has printed its boot banner in this session."""
    rx = re.compile(BOOT_BANNER)
    return sum(1 for ln in s.lines() if rx.search(ln))


def read_prog(s, conn: int, req_id: int) -> dict:
    """BULK_STREAM ProgJson (kind 2): the loaded program, in the Pi's
    `ProgramState.to_dict()` shape."""
    return _read_bulk(s, conn, req_id, 2, 0)


def assert_emulate_entry_completed(s, since: int, timeout: float = 30.0) -> None:
    """Wait for the guest fact that emulate entry FINISHED, not for its effects.

    `relay_cmd_on` proves only that entry BEGAN. The 10 ms relay feedback window
    is fail-closed: `entry_feedback_timeout` latches a fault and the belt never
    transmits a byte. A test that waits for wire bytes cannot tell that from a
    silent firmware, so assert the entry outcome at the entry, where the audit
    ring still names the mechanism.

    IF THIS FIRES, READ BEAD precor-9_3x-9aj BEFORE CHANGING ANYTHING: the 10 ms
    deadline runs on QEMU's wall-driven virtual clock while the poll loop runs on
    guest instruction time, so a descheduled QEMU process can spend the budget
    without advancing the loop. Do NOT raise the deadline, retry, sleep or lower
    -n: each hides the divergence and none removes it.
    """

    def entry_events():
        return [(i, t) for i, t in s.audit_events() if i >= since and t != "complete_console_frame"]

    deadline = time.monotonic() + timeout
    while True:
        events = entry_events()
        if "feedback_emulate_stable" in [t for _, t in events]:
            return
        bad = [(i, t) for i, t in events if t.startswith("emergency:") or t.startswith("entry_abort:")]
        if bad or time.monotonic() > deadline:
            raise AssertionError(
                "emulate entry did not complete: no `feedback_emulate_stable`.\n"
                f"  aborts seen: {bad or 'none'}\n"
                f"  transfer events since the command: {events[:40]}"
            )
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# BLE OTA (`ble::ota_ble`): OTA_CTRL (char 5) and OTA_DATA (char 6).
#
# The wire codec is the host tool's own (hardware/Esp32Tap/tools/
# treddy_ble_proto.py), and `QemuOtaTransport` lets the tool itself
# (ble_ota_deploy.ble_deploy) drive the guest. The guest side is the real
# handler path; the QEMU-only verbs are in qemu_test/ext/ota.rs.
# ---------------------------------------------------------------------------

sys.path.insert(0, str(HERE.parents[3] / "tools"))  # hardware/Esp32Tap/tools
import ble_ota_deploy  # noqa: E402
import treddy_ble_proto as proto  # noqa: E402

CHAR_OTA_CTRL = proto.CHAR_OTA_CTRL
CHAR_OTA_DATA = proto.CHAR_OTA_DATA
ATT_ERR_AUTH_REQUIRED = 0x88  # 136: `ble_core::treddy::ATT_ERR_AUTH_REQUIRED`
ATT_ERR_BUSY = 0x89  # 137: `ble_core::treddy::ATT_ERR_BUSY`
# `ble_core::treddy::OTA_STATE_*` (the host tool names 2 and 3 "staged" and
# "restarting").
OTA_STATE_IDLE = 0
OTA_STATE_RECEIVING = 1
OTA_STATE_VERIFYING = 2
# `OtaCtrlRead.slot`: 0 = ota_0, 1 = ota_1, 2 = anything else (factory).
OTA_SLOT_FACTORY = 2

_OTA_ACK_RE = re.compile(r"QTOTAACK conn=(\d+) hex=([0-9a-f]{12}) nonce=([0-9a-f]{32})$")
_OTA_FEED_RE = re.compile(r"QTOK ota_feed packets=(\d+) fed=(\d+) status=(\d+)")
_OTA_AUTH_RE = re.compile(r"QTOTAAUTH conn=(\d+) t_us=(-?\d+) until=(-?\d+) verdict=(\w+)$")
_OTA_SEQ_RE = re.compile(r"QTOK ota_lockout_seq atts=(\d+),(\d+),(\d+),(\d+)")
#: Data bytes one `QT ble_gatt_w <conn> 6 <hex>` line can carry: the line is
#: at most QT_CMD_MAX, the hex doubles, and the packet's first 2 bytes are its
#: window offset.
OTA_HEX_PIECE = (QT_CMD_MAX - len("QT ble_gatt_w 1 6 ")) // 2 - 2


def ota_status(s, conn: int) -> "proto.OtaCtrlStatus":
    """The 24-byte OTA_CTRL read, decoded by the host tool's codec."""
    status, raw = gatt_read(s, conn, CHAR_OTA_CTRL)
    assert status == 0, f"OTA_CTRL read failed with ATT status {status:#x}"
    return proto.OtaCtrlStatus.decode(raw)


def ota_state(s) -> dict:
    """`QT ota_state`: what IDF itself says about the slots (test image only)."""
    return qt_fields(s.cmd_ok("QT ota_state"))


def ota_acks_since(s, line: int) -> list[tuple[int, "proto.OtaSyncAck"]]:
    """Every OTA_CTRL notification printed at or after UART line `line`, as
    (line index, decoded ack)."""
    out = []
    for i, ln in enumerate(s.lines()[line:], start=line):
        m = _OTA_ACK_RE.search(ln)
        if m:
            out.append((i, proto.decode_ota_ack(bytes.fromhex(m.group(2)))))
    return out


def ota_ack_nonce(s, since_line: int) -> bytes:
    """The challenge nonce the first OTA_CTRL notification at or after
    `since_line` carried (`QTOTAACK ... nonce=`): what the handler left, read
    with no request of its own."""
    for ln in s.lines()[since_line:]:
        m = _OTA_ACK_RE.search(ln)
        if m:
            return bytes.fromhex(m.group(3))
    raise AssertionError(f"no OTA_CTRL notification since line {since_line}")


def wait_ota_ack(s, since_line: int, timeout: float = 30.0) -> tuple[int, "proto.OtaSyncAck"]:
    """The first OTA_CTRL notification at or after `since_line`."""
    deadline = time.monotonic() + timeout
    while True:
        acks = ota_acks_since(s, since_line)
        if acks:
            return acks[0]
        assert time.monotonic() < deadline, f"no OTA_CTRL notification since line {since_line}"
        time.sleep(0.02)


def ota_ctrl(s, conn: int, payload: bytes, timeout: float = 30.0):
    """One OTA_CTRL write. Returns (ATT status, the ack it produced or None).
    The handler only queues the op for `ota_worker`, so an accepted write is
    followed by an acknowledgement, which is waited for; a refused write
    produces none, which is checked."""
    n0 = s.line_count()
    att = gatt_write(s, conn, CHAR_OTA_CTRL, payload)
    if att != 0:
        assert not ota_acks_since(s, n0), "a refused OTA_CTRL write was acknowledged"
        return att, None
    return att, wait_ota_ack(s, n0, timeout)[1]


def ota_auth_decisions(s, conn: int, since_line: int) -> list[dict]:
    """How `handle_begin` decided each of `conn`'s BEGINs at or after UART
    line `since_line` (`QTOTAAUTH`, test image only), in order: `verdict`
    (lockout / no_token / bad_mac / authenticated), `t_us` (the guest clock
    it decided with) and `until` (the lockout deadline as that branch left
    it)."""
    out = []
    for ln in s.lines()[since_line:]:
        m = _OTA_AUTH_RE.search(ln)
        if m and int(m.group(1)) == conn:
            out.append({"t_us": int(m.group(2)), "until": int(m.group(3)), "verdict": m.group(4)})
    return out


def ota_lockout_seq(
    s, conn: int, abort_conn: int | None, total_size: int, image_sha256: bytes, bad_mac: bytes
) -> list[int]:
    """`QT ota_lockout_seq`: inside the guest, back to back, each written
    only once `ota_worker` acknowledged the one before: BEGIN(`bad_mac`)
    twice from `conn`, ABORT from `abort_conn` (if given), then a BEGIN from
    `conn` whose MAC the guest makes from its own K_ota over the nonce of that
    moment. Returns the four writes' ATT statuses (255: not reached)."""
    other = "-" if abort_conn is None else str(abort_conn)
    line = s.cmd_ok(
        f"QT ota_lockout_seq {conn} {other} {total_size} {image_sha256.hex()} {bad_mac.hex()}", timeout=60
    )
    m = _OTA_SEQ_RE.search(line)
    assert m, f"unexpected ota_lockout_seq reply: {line!r}"
    return [int(g) for g in m.groups()]


def ota_begin(s, conn: int, k_ota: bytes, total_size: int, image_sha256: bytes, nonce: bytes | None = None):
    """BEGIN, its HMAC over the board's current nonce (or `nonce`). Returns
    (ATT status, ack)."""
    if nonce is None:
        nonce = ota_status(s, conn).nonce
    mac = proto.ota_begin_hmac(k_ota, nonce, total_size, image_sha256)
    return ota_ctrl(s, conn, proto.encode_ota_begin(total_size, image_sha256, mac))


def ota_deliver_window(s, conn: int, factory: bytes, offset: int, packets) -> None:
    """Deliver one window's OTA_DATA packets `[(win_rel, data), ...]`, as the
    host tool wrote them, to `ble::ota_ble::write_data`.

    A run of packets whose bytes ARE the factory image's at `offset + win_rel`
    goes through `QT ota_feed`, which reads them from the guest's own
    `factory` partition and makes the same `write_data` calls, packet for
    packet (the tool's 240-byte packets, so a run is coalesced only while its
    packets are full). Any other packet goes as ordinary `QT ble_gatt_w`
    OTA_DATA writes of at most OTA_HEX_PIECE bytes each. Either way the
    window's CRC, checked by the guest at SYNC_WINDOW against what the tool
    computed, decides whether these were the bytes the tool meant."""
    step = proto.OTA_DATA_CHUNK_MAX
    run: list[int] = []  # [win_rel, length]

    def flush() -> None:
        if not run:
            return
        rel, length = run
        line = s.cmd_ok(f"QT ota_feed {conn} {offset + rel} {length} {rel} {step}")
        m = _OTA_FEED_RE.search(line)
        assert m, f"unexpected ota_feed reply: {line!r}"
        assert int(m.group(3)) == 0 and int(m.group(2)) == length, f"ota_feed refused: {line!r}"
        run.clear()

    for rel, data in packets:
        src = offset + rel
        if factory[src : src + len(data)] == data:
            if run and run[0] + run[1] == rel and run[1] % step == 0:
                run[1] += len(data)
                continue
            flush()
            run.extend([rel, len(data)])
            continue
        flush()
        for i in range(0, len(data), OTA_HEX_PIECE):
            piece = data[i : i + OTA_HEX_PIECE]
            st = gatt_write(s, conn, CHAR_OTA_DATA, struct.pack("<H", rel + i) + piece)
            assert st == 0, f"OTA_DATA write at window {offset} + {rel + i} refused: {st:#x}"
    flush()


def ota_packets(window: bytes) -> list[tuple[int, bytes]]:
    """`window` as the host tool packetizes it: (win_rel, data) of 240 bytes."""
    step = proto.OTA_DATA_CHUNK_MAX
    return [(r, window[r : r + step]) for r in range(0, len(window), step)]


def ota_send_window(s, conn: int, factory: bytes, image: bytes, offset: int):
    """One whole window of `image` at `offset`, in the tool's packets, then
    its SYNC_WINDOW. Returns (ATT status, ack)."""
    window = image[offset : offset + proto.OTA_WINDOW_SIZE]
    ota_deliver_window(s, conn, factory, offset, ota_packets(window))
    return ota_ctrl(s, conn, proto.encode_ota_sync_window(offset, proto.crc32_ieee(window)))


def ota_upload(s, conn: int, factory: bytes, image: bytes) -> None:
    """Every window of `image` (after an accepted BEGIN), each acknowledged OK
    with the running total."""
    for off in range(0, len(image), proto.OTA_WINDOW_SIZE):
        att, ack = ota_send_window(s, conn, factory, image, off)
        want = min(off + proto.OTA_WINDOW_SIZE, len(image))
        assert att == 0 and ack is not None, f"SYNC_WINDOW at {off} refused: {att:#x}"
        assert (ack.op_ack, ack.status, ack.received) == (proto.OTA_NOTIFY_SYNC_ACK, 0, want), (off, ack)


class QemuOtaTransport:
    """The host tool's `BleOtaTransport` (ble_ota_deploy.py) over the QT shim,
    so `ble_ota_deploy.ble_deploy` itself drives the guest: its safety check,
    HMAC, window loop, retries, COMMIT and confirmation poll all run as they
    do against a board.

    * reads and OTA_CTRL writes are `QT ble_gatt_r` / `QT ble_gatt_w`;
    * OTA_DATA writes (Write Without Response) are held until the window's
      SYNC_WINDOW and delivered by `ota_deliver_window`;
    * notifications are the guest's `QTOTAACK` lines, in order;
    * `wait_for_reconnect` is the reboot: the next boot banner, then boot
      done. A peer can reconnect only once the board advertises, and
      production confirms the boot exactly then (`ble::on_sync`); so with
      `radio=True` it then sends `QT ota_confirm_request`, which calls that
      same `request_confirm_boot`. `radio=False` is a board whose radio never
      comes up: the boot is never confirmed. `before_confirm` is the OTA_CTRL
      read taken after the reboot and before that edge."""

    def __init__(self, s, conn: int, factory: bytes, radio: bool = True, boot_timeout: float = 240.0):
        self.s = s
        self.conn = conn
        self.factory = factory
        self.radio = radio
        self.boot_timeout = boot_timeout
        self.cursor = s.line_count()
        self.window: list[tuple[int, bytes]] = []
        self.commit_line: int | None = None
        self.before_confirm = None

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def read_char(self, char_id: int, timeout: float = 15.0) -> bytes:
        status, raw = gatt_read(self.s, self.conn, char_id)
        if status:
            raise ble_ota_deploy.BleAttStatusError(char_id, status, "read")
        return raw

    async def write_char(self, char_id: int, data: bytes, response: bool = True, timeout: float = 15.0) -> None:
        if char_id == CHAR_OTA_DATA:
            self.window.append((struct.unpack_from("<H", data)[0], bytes(data[2:])))
            return
        if char_id == CHAR_OTA_CTRL and data[:1] == bytes([proto.OTA_OP_SYNC_WINDOW]):
            offset = struct.unpack_from("<I", data, 1)[0]
            ota_deliver_window(self.s, self.conn, self.factory, offset, self.window)
            self.window = []
        if char_id == CHAR_OTA_CTRL and data[:1] == bytes([proto.OTA_OP_COMMIT]):
            self.commit_line = self.s.line_count()
        status = gatt_write(self.s, self.conn, char_id, bytes(data))
        if status:
            raise ble_ota_deploy.BleAttStatusError(char_id, status, "write")

    async def read_bulk(self, request: bytes, req_id: int, timeout: float = 15.0) -> bytes:
        _, kind, arg = struct.unpack("<BBH", request)
        return json.dumps(_read_bulk(self.s, self.conn, req_id, kind, arg)).encode()

    async def wait_ota_notify(self, timeout: float = 15.0) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            for i, ln in enumerate(self.s.lines()[self.cursor :], start=self.cursor):
                m = _OTA_ACK_RE.search(ln)
                if m:
                    self.cursor = i + 1
                    return bytes.fromhex(m.group(2))
            if time.monotonic() > deadline:
                raise ble_ota_deploy.DeployError(f"no OTA_CTRL notification within {timeout:.0f}s")
            time.sleep(0.02)

    async def wait_for_reconnect(self, timeout: float = 120.0) -> None:
        assert self.commit_line is not None, "reconnect before any COMMIT"
        self.s.wait_log(BOOT_BANNER, timeout=self.boot_timeout, since_line=self.commit_line)
        self.s.wait_log(BOOT_DONE, timeout=self.boot_timeout, since_line=self.commit_line)
        self.cursor = self.s.line_count()
        self.before_confirm = ota_status(self.s, self.conn)
        if self.radio:
            self.s.cmd_ok("QT ota_confirm_request")


def with_new_build_id(image: bytes) -> bytes:
    """The same image under a different build id, still a valid image."""
    d = bytearray(image)
    at = ble_ota_deploy.checksum_offset(bytes(d))
    assert ble_ota_deploy.image_checksum(bytes(d)) == d[at], "checksum walk disagrees with the image"
    i = ble_ota_deploy.ELF_SHA_OFFSET
    old = d[i]
    d[i] ^= 0x5A
    d[at] ^= old ^ d[i]
    if d[23] == 1:
        d[at + 1 : at + 33] = hashlib.sha256(bytes(d[: at + 1])).digest()
    out = bytes(d)
    ble_ota_deploy.parse_image(out)  # verifies checksum and digest as the tool does
    return out
