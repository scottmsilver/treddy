"""Session and /ws lifecycle (Pi-parity plan v2, WP-B).

What the Pi's `WorkoutSession` + `/ws` do that this device did not, one test
each:

* a user PAUSE is not the end of the session (gap #2): `session.active` stays
  true across a pause and the elapsed clock freezes, then continues, instead of
  closing the run and starting a second one on Resume;
* a state change is PUSHED, not left for the next 1 s tick (gap #13): the app
  discards every program-endpoint response body, so the push is the only way
  its screen follows a button;
* a new `/ws` client gets status, session and program at once, not up to a
  second later, and learns the treadmill's real connection state (A5);
* `connection:false` is sent when the console goes quiet, and `true` when it
  returns (A5);
* the safety side cutting the belt ends the session `disconnect` (gap #14);
* `GET /api/session` exists (A4) and has the `session` frame's shape.

Every wait is on a frame or a guest-observed fact. The one timing bound, the
push cadence, is a count over several samples against the recorder's 1 s
tick; see that test.
"""

# BLE twin of the safety half of `test_session_lifecycle.py`. The app is a
# Treddy GATT peer on CONN. No NIC, no HTTP: `blec.boot(qemu)`.
#
# Mapping: /api/program/start is a staged program committed with Start,
# /api/program/pause is the Pause op (its resume half the Resume op),
# /api/program/stop is the Stop op. A `/ws` `session` frame is two reads:
#   * the live half (active, elapsed, distance) is STATE_NOTIFY:
#     `session_elapsed_s`, `distance_mm`; the session is active while no run
#     has been latched for it;
#   * the end (`active: false`, `end_reason`) is the run the session recorder
#     latches when the session ends (LastRunJson; `FLAG_LAST_RUN_PENDING` and
#     the `session_runtime: ended` log line say it happened).
# The `connection` frame is what the BLE app shows as `treadmill_connected`:
# STATE_NOTIFY `FLAG_TREAD_OK && FLAG_CONSOLE_FRESH` (owner decision bd
# precor-9_3x-2bxg, superseding ruling R16; the app half is on
# feat/ble-only-app). FLAG_CONSOLE_FRESH is the safety controller's own
# console-freshness rule; see
# test_connection_false_when_the_console_goes_quiet_and_true_when_it_returns.
#
# The app's open /ws is the Treddy peer's HEARTBEAT, about once a guest
# second, wherever the original holds a WsClient open.
#
# Not ported (the /ws transport and the HTTP route, not a belt-safety claim;
# BLE notifications need a radio QEMU does not have):
#   * test_a_state_change_is_pushed_at_once_not_on_the_next_tick: the /ws push
#     cadence. STATE_NOTIFY is read on demand here; there is no notify to time.
#   * test_a_new_socket_gets_status_session_and_program_at_once: the /ws
#     handshake. A Treddy peer reads STATE_NOTIFY when it connects.
#   * test_get_api_session_has_the_session_frame_shape: the GET /api/session
#     route and its JSON field types. The session's clock and its user_stop
#     end are test_pause_and_resume_are_one_session's.
#
# New (Review focus 2): test_a_ble_link_loss_ends_the_session_as_disconnect.

from __future__ import annotations

import itertools
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
import synth  # noqa: E402
from blec import (  # noqa: E402
    ATT_ERR_REFUSED,
    FLAG_CONSOLE_FRESH,
    FLAG_LAST_RUN_PENDING,
    FLAG_PAUSED,
    FLAG_RELAY,
    FLAG_RUNNING,
    FLAG_TREAD_OK,
    MODE_EMULATE,
    OP_PAUSE,
    OP_RESUME,
    OP_SET_TARGET_SPEED,
    OP_STOP,
    PACER_INTERVAL,
    RESULT_INVALID_PARAM,
    beat,
    ble_cp,
    boot,
    frame,
    heartbeat_until,
    hold_guest,
    log_line_since,
    next_audit,
    nonzero_speed_frames,
    pin_manual_lease,
    read_last_run,
    set_speed,
    set_user_metrics,
    stage_and_start_program,
    stage_program,
    stop_op,
    wait_beating,
    wait_driving,
    wait_guest_time_delta,
    wait_last_run,
    wire_wait,
)

#: The Treddy tablet (the app).
CONN = 1
#: An FTMS Control Point peer: a different device, on its own connection.
FTMS = 2
#: 4.83 km/h, decodes to exactly 3.0 mph (see test_ble_control_point).
KMH_3 = (0xE3, 0x01)

PROGRAM_NAME = b"Lifecycle"
PROGRAM = [
    (600, 30, 2, b"A"),  # 3.0 mph, 1.0 %
    (600, 40, 4, b"B"),  # 4.0 mph, 2.0 %
]

WIRE_3 = b"[hmph:12C]"  # 3.00 mph

#: The session recorder's line when a session ends (`session_runtime`).
SESSION_ENDED = r"session_runtime: ended "

_req = itertools.count(1)


def armed(qemu):
    return boot(qemu)


def guest_us(s) -> int:
    return s.state()["t_us"]


def sample(s, guest_s: float, timeout: float = 120.0) -> list[dict]:
    """STATE_NOTIFY about every 0.8 s for `guest_s` of GUEST time, the Treddy
    heartbeating throughout: the BLE twin of `ws.collect(guest_s)` (the /ws
    `session` frame comes once a second)."""
    start = guest_us(s)
    deadline = time.monotonic() + timeout
    out = []
    while True:
        beat(s, CONN)
        out.append(frame(s, CONN))
        if guest_us(s) - start >= guest_s * 1_000_000:
            return out
        assert time.monotonic() < deadline, f"guest clock stalled from {start}"
        time.sleep(0.8)


def assert_session_open(frames: list[dict], what: str) -> None:
    """`active is True and end_reason is None` on every frame: the program is
    still running and no run has been latched for the session."""
    for f in frames:
        assert f["flags"] & FLAG_RUNNING, f"{what}: the program stopped: {f}"
        assert not f["flags"] & FLAG_LAST_RUN_PENDING, f"{what} ended the session: {f}"


def test_pause_and_resume_are_one_session(qemu):
    s = armed(qemu)
    beat(s, CONN)  # hello
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    heartbeat_until(s, CONN, lambda f: f["session_elapsed_s"] >= 3, timeout=40)

    mark = s.line_count()
    assert stop_op(s, CONN, OP_PAUSE) == 0
    sess = sample(s, 6)
    assert sess
    assert_session_open(sess, "a user pause")
    assert all(f["flags"] & FLAG_PAUSED for f in sess[1:]), sess
    assert log_line_since(s, SESSION_ENDED, mark) is None, "a user pause ended the session"
    assert read_last_run(s, CONN, next(_req) & 0xFF)["run_seq"] == 0, "a user pause latched a run"
    # The clock freezes while paused (allow the one frame already in
    # flight when the pause landed).
    settled = [f["session_elapsed_s"] for f in sess[2:]]
    # BLE: `session_elapsed_s` is whole seconds, so "< 0.5 s apart" is "equal".
    assert len(settled) >= 2 and max(settled) - min(settled) < 0.5, settled

    assert stop_op(s, CONN, OP_RESUME) == 0  # resume
    sess2 = sample(s, 5)
    assert sess2
    assert_session_open(sess2, "a resume")
    assert log_line_since(s, SESSION_ENDED, mark) is None, "the resume ended the session"
    assert sess2[-1]["session_elapsed_s"] > settled[-1] + 1, (
        settled,
        [f["session_elapsed_s"] for f in sess2],
    )

    stop_op(s, CONN, OP_STOP)
    last = wait_last_run(s, CONN, _req, timeout=15)
    assert last["end_reason"] == "user_stop", last
    assert not frame(s, CONN)["flags"] & FLAG_RUNNING
    s.stop_pacer()


def test_connection_false_when_the_console_goes_quiet_and_true_when_it_returns(qemu):
    # Owner decision bd precor-9_3x-2bxg (supersedes ruling R16): the app must
    # not show "connected" while the console has gone quiet. Over BLE the
    # app's "treadmill connected" is STATE_NOTIFY
    # `FLAG_TREAD_OK && FLAG_CONSOLE_FRESH` (feat/ble-only-app), and
    # FLAG_CONSOLE_FRESH is the safety controller's own freshness rule, the one
    # that refuses emulate entry `console_not_fresh`. So this port keeps the
    # original's meaning (`connection` false when the console goes quiet, true
    # when it returns) and its safety meaning: with the console quiet,
    #   (a) FLAG_CONSOLE_FRESH is clear (the app shows disconnected), while
    #       FLAG_TREAD_OK still reports the tread GPIO (closed: set);
    #   (b) a Treddy SetSpeed and an FTMS speed write are each refused with
    #       their exact codes, the controller does not emulate, and no moving
    #       frame reaches the motor;
    #   (c) once the console resumes, motion is accepted again: at once, even
    #       though the refused FTMS write minted a manual lease (bd
    #       precor-9_3x-6qs4 supersedes ruling R18's wait for its lapse), and
    #       FLAG_CONSOLE_FRESH is set again (the app shows connected).
    # The name is kept so the mapping to the original stays one-to-one.
    s = armed(qemu)
    beat(s, CONN)  # hello
    f = frame(s, CONN)
    assert f["flags"] & FLAG_TREAD_OK, f"not connected with the console talking: {f}"
    assert f["flags"] & FLAG_CONSOLE_FRESH, f"not connected with the console talking: {f}"
    sample(s, 1.5)
    s.stop_pacer()
    # The console is quiet for twice the 1.5 s freshness bound, on the guest
    # clock, and the guest sees no console byte in that window.
    cons0 = s.state()["cons_bytes"]
    hold_guest(s, CONN, 3)
    assert s.state()["cons_bytes"] == cons0, "console bytes still arriving"

    # (a) `connection` false: the console is stale by the controller's own
    # rule, so the app shows disconnected. The tread GPIO is still closed.
    # The original waited up to 60 s for the frame; three guest seconds of
    # silence are already twice the bound, so this asserts at once.
    f = frame(s, CONN)
    assert not f["flags"] & FLAG_CONSOLE_FRESH, f"connected with the console quiet: {f}"
    assert f["flags"] & FLAG_TREAD_OK, f

    # (b) Motion is refused with the console quiet. Each refusal is checked at
    # once (controller, app frame, wire), and the wire from tx0 is held to
    # "no nonzero speed" until the instant before (c)'s deliberate command.
    tx0 = len(s.tx_bytes())

    def assert_refused_now(what: str) -> None:
        hw = s.state()
        assert hw["mode"] != "EMULATING" and hw["speed"] == 0, (what, hw)
        f = frame(s, CONN)
        assert f["emu_speed_tenths"] == 0 and not f["flags"] & FLAG_RUNNING, (what, f)
        moving = nonzero_speed_frames(s.tx_bytes()[tx0:])
        assert not moving, (what, moving)

    st = set_speed(s, CONN, 30)
    assert st == ATT_ERR_REFUSED, f"Treddy SetSpeed with a quiet console: {st:#x}"
    assert_refused_now("straight after the Treddy SetSpeed refusal, before the FTMS write")
    # Lesson 15: the refused window carries no motion. Two guest seconds, the
    # Treddy heartbeating (the app is there).
    hold_guest(s, CONN, 2)
    assert_refused_now("two guest seconds after the Treddy refusal")
    # The FTMS peer is a linked device whose 1 Hz housekeeping runs
    # throughout (`QT ble_link`, `QT ble_tick`), as on the radio.
    s.cmd_ok(f"QT ble_link up {FTMS}")

    # The refused FTMS write below still mints the shared manual lease, which
    # outlives the refusal at zero in Proxy (`control::command_via`). Nothing
    # renews a lease held in Proxy, not even its own peer's housekeeping
    # (`control::keep_ftms_lease`, the L3 contract,
    # test_ble_stop_and_lease::test_treddy_does_not_renew_a_treddy_lease_held_in_proxy),
    # so it lapses on its 4 s deadline.
    # Owner decision bd precor-9_3x-6qs4 ("tablet should be able to take
    # over") supersedes rulings R12 and R18: the Treddy SetSpeed in (c) takes
    # that lease over at once (`control::treddy_takeover`), so (c) no longer
    # waits for the lapse. The claim needs the lease still held at (c), and
    # the steps to get there are host-scheduled, so the test image PINS it
    # inside the guest (`QT ble_pin_manual_lease`): the shim's own tick
    # renews an FTMS-held manual lease while the pin is armed. It is armed
    # before the write mints the lease and released only once the takeover
    # is recorded, so no host gap anywhere in between can lose it.
    pinned = pin_manual_lease(s, "on")
    assert pinned["pinned"] == "1" and pinned["owns"] == "0", pinned
    ftms_idx = next_audit(s)
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_3)
    assert (op, result) == (OP_SET_TARGET_SPEED, RESULT_INVALID_PARAM), (op, result)
    assert_refused_now("straight after the FTMS SetTargetSpeed refusal")

    def ftms_still_holds(what: str) -> None:
        s.cmd_ok("QT ble_tick")
        held = pin_manual_lease(s, "query")
        assert held["pinned"] == "1", (what, held)
        assert held["owns"] == "1" and held["via"] == f"ftms:{FTMS}", (what, held)
        assert held["mode"] == "PROXY", (what, held)

    ftms_still_holds("straight after the refused FTMS write")
    # The pin is the guest's own: six guest seconds, longer than the lease,
    # with NO renewal from the host, and the lease still holds.
    wait_guest_time_delta(s, 6_000_000, timeout=90)
    ftms_still_holds("six guest seconds later, nothing renewed from the host")

    # (c) The console returns: motion is accepted again.
    # `connection` true again within the original's ONE 60 s wait, which
    # starts when the pacer restarts: a single deadline bounds both waits
    # below, and the successful frame's read must return before it.
    fresh = next_audit(s)
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    recovery_deadline = time.monotonic() + 60
    s.wait_audit(
        "complete_console_frame",
        since=fresh,
        timeout=max(0.0, recovery_deadline - time.monotonic()),
    )
    f = heartbeat_until(
        s, CONN, lambda f: f["flags"] & FLAG_CONSOLE_FRESH, timeout=0, deadline=recovery_deadline
    )
    assert time.monotonic() <= recovery_deadline, f"`connection` true only after the 60 s wait: {f}"
    assert f["flags"] & FLAG_TREAD_OK, f
    beat(s, CONN)
    # The instant before the deliberate recovery command: the whole window
    # from tx0 (the quiet console, both refusals, the console returning)
    # carried no nonzero speed, and the controller is still idle.
    assert_refused_now("the instant before the recovery SetSpeed")
    tx1 = len(s.tx_bytes())
    window = s.tx_bytes()[tx0:tx1]
    assert not nonzero_speed_frames(window), nonzero_speed_frames(window)
    ftms_still_holds("the instant before the recovery SetSpeed")
    line1, idx1 = s.line_count(), next_audit(s)
    st = set_speed(s, CONN, 30)
    assert st == 0, f"Treddy SetSpeed after the console returned: {st:#x}"
    wire_wait(s, CONN, WIRE_3, timeout=60, offset=tx1)
    wait_driving(s, CONN, 30, "3.0 mph after the console returned")
    # The takeover, audited as one: the refused write's lease handed over
    # (not an owner loss, not an emergency) and the outcome recorded, with
    # the firmware log naming both peers.
    # The outcome is pushed last, in the takeover's own lock hold: once it is
    # drained, so is everything the takeover wrote.
    wait_beating(
        s,
        CONN,
        lambda: any(i >= idx1 and t.startswith("takeover:") for i, t in s.audit_events()),
        "the takeover's audit record",
        timeout=30,
    )
    events = [t for i, t in s.audit_events() if i >= idx1 and t != "complete_console_frame"]
    print("\nTreddy SetSpeed over the refused FTMS write's lease:", events[:40])
    assert "lease_handover:treddy_takeover" in events, events[:40]
    assert "takeover:treddy_from_ftms:accepted" in events, events[:40]
    since_ftms = [t for i, t in s.audit_events() if i >= ftms_idx]
    assert not [t for t in since_ftms if t.startswith("emergency:")], since_ftms[:60]
    assert "lease_expired" not in " ".join(since_ftms), since_ftms[:60]
    who = rf"control: Treddy BLE peer \(handle {CONN}\) took the belt from FTMS peer \(handle {FTMS}\)"
    assert log_line_since(s, who, line1), f"no takeover record for the refused FTMS write's lease: {who}"
    # The pin renews only an FTMS-held lease, so it has had nothing to do
    # since the takeover: the manual slot holds nothing now (the SetSpeed's
    # 60-Min Manual runs on the executor's lease). Released explicitly all
    # the same.
    released = pin_manual_lease(s, "off")
    assert released["pinned"] == "0" and released["via"] == "none", released
    assert "owns=1" in s.cmd_ok("QT program_owner")
    assert stop_op(s, CONN, OP_STOP) == 0
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_a_safety_cut_ends_the_session_as_disconnect(qemu):
    s = armed(qemu)
    beat(s, CONN)  # hello
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    heartbeat_until(
        s, CONN, lambda f: f["session_elapsed_s"] > 0 and f["distance_mm"] > 0, timeout=40
    )
    n0 = next_audit(s)
    s.stop_pacer()  # the console goes silent under a moving belt: stale console
    wait_beating(
        s,
        CONN,
        lambda: any(i >= n0 and t.startswith("emergency:") for i, t in s.audit_events()),
        "an emergency: after the console went silent",
        timeout=60,
    )
    stop_op(s, CONN, OP_STOP)
    last = wait_last_run(s, CONN, _req, timeout=30, beating=True)
    assert last["end_reason"] == "disconnect", last
    assert not frame(s, CONN)["flags"] & FLAG_RUNNING
    s.stop_pacer()


# ---------------------------------------------------------------------------
# Review focus 2 (new): the BLE link IS the app's connection. Losing it ends
# the session `disconnect`, as the Pi does when its WebSocket drops; the same
# run ended by the person's own Stop is `user_stop`.
# ---------------------------------------------------------------------------


def test_a_ble_link_loss_ends_the_session_as_disconnect(qemu):
    """A Treddy program whose link drops (`QT ble_gatt_disc`, the radio-free
    half of the GAP disconnect) is cut by the link loss itself
    (`control::treddy_link_lost`: `hold_zero:owner_disconnect`, the app
    deadman expired). The run is held at zero and safety-paused, so its
    session is still open; when the app reconnects and the person presses
    Stop, the run is recorded `disconnect`, because the app going away is
    what ended it. The same program ended by that Stop with the link up is
    `user_stop`."""
    s = armed(qemu)

    # 1. A running Treddy program, its session open and the belt moving.
    beat(s, CONN)
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60)
    heartbeat_until(s, CONN, lambda f: f["session_elapsed_s"] >= 3, timeout=60)
    assert read_last_run(s, CONN, next(_req) & 0xFF)["run_seq"] == 0

    # 2. The link drops. The disconnect handler itself ends the run (lesson
    # 17: the disconnect-specific reason, not a deadman that ran out later).
    idx0, n0 = next_audit(s), s.line_count()
    s.cmd_ok(f"QT ble_gatt_disc {CONN}")
    s.wait_log(
        rf"Treddy BLE peer \(handle {CONN}\) gone; expiring app deadman", timeout=10, since_line=n0
    )
    s.wait_audit("hold_zero:owner_disconnect", since=idx0, timeout=30)
    assert not [t for i, t in s.audit_events() if i >= idx0 and "lease_expired" in t]

    # 3. The app reconnects (its next GATT operation on the handle). The belt
    # is held at zero in emulate and the program is safety-paused, so the
    # session is still open: nothing has been latched yet.
    deadline = time.monotonic() + 30
    while not frame(s, CONN)["flags"] & FLAG_PAUSED:
        assert time.monotonic() < deadline, "the executor never safety-paused the run"
        time.sleep(0.2)
    held = frame(s, CONN)
    assert held["emu_speed_tenths"] == 0 and held["flags"] & FLAG_RUNNING, held
    assert held["mode"] == MODE_EMULATE and held["flags"] & FLAG_RELAY, held
    hw = s.state()
    assert hw["mode"] == "EMULATING" and hw["speed"] == 0 and hw["relay"] == 1, hw
    assert read_last_run(s, CONN, next(_req) & 0xFF)["run_seq"] == 0, "the session ended before Stop"

    # The person presses Stop; the run still ended because the app went away.
    # Accepted departure from the brief's wording (Task 6 concern 4): the end
    # reason cannot be read at reconnect, because a safety-paused program
    # keeps its session live (`session_runtime::session_live`); the run is
    # latched by this Stop, as in test_ble_deadman's disconnect-record test.
    assert stop_op(s, CONN, OP_STOP) == 0
    dropped = wait_last_run(s, CONN, _req, timeout=30)
    assert dropped["end_reason"] == "disconnect", dropped

    # 4. The same program, the link up throughout, ended by the Treddy Stop.
    beat(s, CONN)
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60, offset=len(s.tx_bytes()))
    heartbeat_until(s, CONN, lambda f: f["session_elapsed_s"] >= 3, timeout=60)
    assert read_last_run(s, CONN, next(_req) & 0xFF)["run_seq"] == dropped["run_seq"]
    assert stop_op(s, CONN, OP_STOP) == 0
    stopped = wait_last_run(s, CONN, _req, after_seq=dropped["run_seq"], timeout=30, beating=True)
    assert stopped["end_reason"] == "user_stop", stopped
    assert stopped["run_seq"] == dropped["run_seq"] + 1, (dropped, stopped)
    s.stop_pacer()


# ---------------------------------------------------------------------------
# Task 7 fix round 1: the surviving halves of deleted HTTP/ws tests.
# ---------------------------------------------------------------------------


def test_a_user_stop_latches_user_stop_with_its_elapsed_time_and_metrics(qemu):
    """test_records.py::test_a_run_is_created_checkpointed_in_place_and_finalised
    and test_ws.py::test_the_last_session_frame_carries_the_end_reason, the
    part that survives the record store: a run the user stops is latched with
    the REAL reason, `user_stop`, and with the elapsed time, distance and
    calories it actually ran (LastRunJson). The persisted checkpoints and the
    reboot went with the store."""
    s = armed(qemu)
    assert set_user_metrics(s, CONN, 180, 0) == 0  # calories need a weight
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    wait_driving(s, CONN, 30, "the program at 3.0 mph")
    ran = heartbeat_until(s, CONN, lambda f: f["session_elapsed_s"] >= 8, timeout=120)
    assert ran["flags"] & FLAG_RUNNING and ran["distance_mm"] > 0, ran
    crc = ran["program_crc16"]

    assert stop_op(s, CONN, OP_STOP) == 0
    rec = wait_last_run(s, CONN, _req, timeout=15)
    assert rec["end_reason"] == "user_stop", rec
    assert rec["program_crc16"] == crc, (crc, rec)
    assert rec["elapsed_s"] >= ran["session_elapsed_s"] >= 8, (ran, rec)
    assert rec["distance_mm"] >= ran["distance_mm"] > 0, (ran, rec)
    assert rec["calories_tenths"] > 0, rec
    ended = frame(s, CONN)
    assert not ended["flags"] & FLAG_RUNNING and ended["flags"] & FLAG_LAST_RUN_PENDING, ended
    s.stop_pacer()


#: Flat and under 4.5 mph: the ACSM walking equation with no grade term,
#: VO2 = 3.5 + 0.1*S, so the burn is bracketed by distance and time alone.
FLAT_NAME = b"Flat Walk"
FLAT = [(600, 30, 0, b"Flat")]
#: metrics.rs: cal_acc = VO2(micro) x grams x ms, read out / 1.2e18 x 1000.
_CAL_DIV = 1_200_000_000_000_000
_S_PER_TENTH = 268_224  # 0.1*S in micro-units per mph tenth (26.8224 m/min/mph)


def _acsm_bracket(rec: dict, lbs: int, max_tenths: int = 30) -> tuple[int, int]:
    """The calories (tenths) a flat walking run with `rec`'s distance and
    elapsed time can have burned at `lbs` total body mass, from metrics.rs's
    own terms (`Metrics::tick`, lines 82-108: VO2 = 3.5 + 0.1*S per moving
    millisecond, times grams, / 1.2e15).

    The speed term is fixed by the distance: sum(tenths x ms). The 3.5
    resting term runs only while the belt moves, for at least
    distance / `max_tenths` (the belt never exceeds the program's 3.0 mph)
    and at most the whole elapsed time. Both bounds carry the rounding of
    distance to a milli-mile and time to a second."""
    grams = lbs * 45_359 // 100
    milli = round(rec["distance_mm"] / 1_609.344)
    speed_lo, speed_hi = milli * 36_000, (milli + 1) * 36_000  # sum(tenths x ms)
    moving_lo_ms = speed_lo // max_tenths
    lo = (3_500_000 * grams * moving_lo_ms + _S_PER_TENTH * grams * speed_lo) // _CAL_DIV
    hi = (3_500_000 * grams * (rec["elapsed_s"] + 1) * 1000 + _S_PER_TENTH * grams * speed_hi) // _CAL_DIV + 1
    return lo, hi


#: The boot default `session_runtime` burns for when nothing was sent.
DEFAULT_LBS = 154


def test_the_users_weight_and_vest_feed_the_calorie_burn(qemu):
    """test_profiles.py::test_the_settings_sheet_can_read_and_write_the_weight,
    the part that survives the profile store: the weight AND the vest the app
    sends are the mass the session's ACSM accumulator burns calories for, by
    both routes the app has. Two flat 3.0 mph runs of 30 s in one boot, body
and vest UNEQUAL in each so no field can stand in for the other:

    1. 250 lb with a 90 lb vest (340 lb), sent in the program's ProgBegin.
    2. 120 lb with a 300 lb vest (420 lb), sent by OP_SET_USER_METRICS; its
       program's ProgBegin weight is 0, which keeps them.

    Before each run the device's own metrics (`QT ble_user_metrics`) must
    read back what was sent. Each run's latched calories must sit inside the
    bracket for its own mass, distance and time, and OUTSIDE the bracket of
    every mass a broken accounting would use instead: the 154 lb default
    (the stored weight ignored), the body alone (the vest dropped), the vest
    alone (the body dropped), twice the body and twice the vest (one field
    copied into the other), and for run 2 run 1's 340 lb (the update
    ignored). The test first asserts, for each run's own distance and time,
    that none of those brackets overlaps the run's own."""
    s = armed(qemu)
    seq, previous = 0, None
    problems = []
    for weight, vest, by_metrics_op in ((250, 90, False), (120, 300, True)):
        if by_metrics_op:
            assert set_user_metrics(s, CONN, weight, vest) == 0
            assert stage_program(s, CONN, FLAT_NAME, FLAT, weight_lbs=0, vest_lbs=0) == 0
        else:
            assert stage_program(s, CONN, FLAT_NAME, FLAT, weight_lbs=weight, vest_lbs=vest) == 0
        held = s.cmd_ok("QT ble_user_metrics")
        if f"weight={weight} vest={vest}" not in held:
            problems.append(f"{weight}+{vest} lb was not what the device holds: {held}")
        wait_driving(s, CONN, 30, f"the flat walk at {weight}+{vest} lb")
        heartbeat_until(s, CONN, lambda f: f["session_elapsed_s"] >= 30, timeout=120)
        assert stop_op(s, CONN, OP_STOP) == 0
        rec = wait_last_run(s, CONN, _req, after_seq=seq, timeout=15)
        seq = rec["run_seq"]
        assert rec["end_reason"] == "user_stop" and rec["distance_mm"] > 0, rec
        cal, mass = rec["calories_tenths"], weight + vest
        lo, hi = _acsm_bracket(rec, mass)
        if not lo <= cal <= hi:
            problems.append(f"{weight}+{vest} lb: {cal} outside its bracket [{lo}, {hi}]: {rec}")
        wrong: dict[int, str] = {}
        for other, what in (
            (DEFAULT_LBS, "the stored weight ignored (default)"),
            (weight, "the vest dropped (body only)"),
            (vest, "the body dropped (vest only)"),
            (2 * weight, "the body counted twice (weight copied into the vest)"),
            (2 * vest, "the vest counted twice (vest copied into the weight)"),
            (previous, "the update ignored (the previous run's mass)"),
        ):
            if other is not None:
                wrong[other] = f"{wrong[other]} / {what}" if other in wrong else what
        for other, what in wrong.items():
            olo, ohi = _acsm_bracket(rec, other)
            assert ohi < lo or hi < olo, f"{other} lb [{olo}, {ohi}] overlaps {mass} lb [{lo}, {hi}]: the test cannot tell {what}"
            if olo <= cal <= ohi:
                problems.append(f"{weight}+{vest} lb burned {cal}, inside {other} lb's [{olo}, {ohi}]: {what}")
        previous = mass
    assert not problems, "\n".join(problems)
    s.stop_pacer()


def test_program_elapsed_advances_once_per_guest_second(qemu):
    """test_ws.py::test_ws_program_elapsed_advances_monotonically_without_duplicate_seconds.
    Read once per GUEST second (the /ws push cadence), a running program's
    `iv_elapsed_s` and `total_elapsed_s` never go back, never repeat (the
    old drift between the session and executor loops showed as a repeated
    second then a +2 s jump), never jump more than 2 s, and keep pace with
    the guest clock."""
    s = armed(qemu)
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    heartbeat_until(s, CONN, lambda f: f["total_elapsed_s"] >= 1, timeout=60)
    frames = []
    for _ in range(10):
        hold_guest(s, CONN, 1.0)
        frames.append(frame(s, CONN))
    assert all(f["flags"] & FLAG_RUNNING and not f["flags"] & FLAG_PAUSED for f in frames), frames
    assert all(f["cur_iv"] == 0 for f in frames), "the sample crossed an interval boundary"
    for label in ("iv_elapsed_s", "total_elapsed_s"):
        seq = [f[label] for f in frames]
        for prev, curr in zip(seq, seq[1:]):
            assert curr > prev, f"{label} repeated or went back across guest seconds: {seq}"
            assert curr - prev <= 2, f"{label} jumped more than 2 s in a guest second: {seq}"
        assert seq[-1] - seq[0] >= len(seq) - 1, f"{label} fell behind the guest clock: {seq}"
    stop_op(s, CONN, OP_STOP)
    s.stop_pacer()
