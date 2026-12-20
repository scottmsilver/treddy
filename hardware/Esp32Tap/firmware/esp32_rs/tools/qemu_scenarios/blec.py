"""Shared BLE test helpers for the QEMU scenarios.

Everything here drives the board through the QEMU-test-only verbs
(`QT ble_gatt_w`, `QT ble_gatt_r`, `QT ble_cp`) that call the same dispatch
functions the radio path calls, so a BLE scenario needs no radio and no
network.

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
    r"ble: unavailable \(err -?\d+\) — HTTPS, /ws, the belt and the console are unaffected"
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
    s.cmd_ok("QT tread 1", timeout=180)
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(console_tenths, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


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
