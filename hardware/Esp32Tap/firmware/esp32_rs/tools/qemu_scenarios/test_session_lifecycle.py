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
push latency, is deliberately a MEDIAN of several samples against a tick of
1 s: a push that really happens on demand answers in tens of milliseconds, a
push that waits for the tick answers in 0-1000 ms uniformly.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10

PROGRAM = {
    "name": "Lifecycle",
    "intervals": [
        {"name": "A", "duration": 600, "speed": 3.0, "incline": 1.0},
        {"name": "B", "duration": 600, "speed": 4.0, "incline": 2.0},
    ],
}

SESSION_FIELDS = {
    "active": bool,
    "elapsed": (int, float),
    "distance": (int, float),
    "vert_feet": (int, float),
    "calories": (int, float),
    "wall_started_at": str,
}


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def armed(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def frames_of(frames, kind):
    return [f for f in frames if f.get("type") == kind]


def wait_frame(ws, kind, pred, timeout):
    """The first `kind` frame satisfying `pred`, and every frame read to get it."""
    seen = []
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            f = ws.frame(timeout=max(0.2, end - time.monotonic()))
        except TimeoutError:
            break
        if f is None:
            break
        seen.append(f)
        if f.get("type") == kind and pred(f):
            return f, seen
    raise AssertionError(f"no {kind} frame matched within {timeout}s; saw {seen[-8:]}")


def test_pause_and_resume_are_one_session(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)  # hello
        st, body = http(s, "POST", "/api/program/start", PROGRAM)
        assert st == 200 and body["running"] is True, body
        wait_frame(ws, "session", lambda f: f["active"] and f["elapsed"] >= 3, 40)

        st, body = http(s, "POST", "/api/program/pause")
        assert st == 200, body
        paused = ws.collect(6)
        sess = frames_of(paused, "session")
        assert sess, [f["type"] for f in paused]
        assert all(f["active"] is True and f["end_reason"] is None for f in sess), (
            "a user pause ended the session: " + str(sess)
        )
        # The clock freezes while paused (allow the one frame already in
        # flight when the pause landed).
        settled = [f["elapsed"] for f in sess[2:]]
        assert len(settled) >= 2 and max(settled) - min(settled) < 0.5, settled

        st, body = http(s, "POST", "/api/program/pause")  # resume
        assert st == 200, body
        resumed = ws.collect(5)
        sess2 = frames_of(resumed, "session")
        assert sess2 and all(f["active"] is True for f in sess2), sess2
        assert sess2[-1]["elapsed"] > settled[-1] + 1, (settled, [f["elapsed"] for f in sess2])

        http(s, "POST", "/api/program/stop")
        last, _ = wait_frame(ws, "session", lambda f: f["end_reason"] is not None, 15)
        assert last["end_reason"] == "user_stop" and last["active"] is False, last
    s.stop_pacer()


def test_a_state_change_is_pushed_at_once_not_on_the_next_tick(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        http(s, "POST", "/api/program/start", PROGRAM)
        wait_frame(ws, "program", lambda f: f["running"] and not f["paused"], 30)
        latencies = []
        want_paused = True
        for _ in range(5):
            ws.collect(1.3)  # drain, and move off the tick edge
            t0 = time.monotonic()
            st, _b = http(s, "POST", "/api/program/pause")
            assert st == 200
            wait_frame(ws, "program", lambda f, w=want_paused: f["paused"] is w, 5)
            latencies.append(time.monotonic() - t0)
            want_paused = not want_paused
        med = statistics.median(latencies)
        assert med < 0.25, f"pause reached /ws a median {med:.2f}s late (tick-bound?): {latencies}"
        http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_a_new_socket_gets_status_session_and_program_at_once(qemu):
    s = armed(qemu)
    http(s, "POST", "/api/program/start", PROGRAM)
    with wsc.WsClient(s) as ws:
        hello = ws.frame(timeout=20)
        assert hello == {"type": "connection", "connected": True}, hello
        first = ws.collect(0.5)
        kinds = {f["type"] for f in first}
        assert {"status", "session", "program"} <= kinds, (
            f"the handshake pushed only {sorted(kinds)} in 0.5 s"
        )
        conn = frames_of(first, "connection")
        assert conn and conn[0]["connected"] is True, conn
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_connection_false_when_the_console_goes_quiet_and_true_when_it_returns(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        ws.collect(1.5)
        s.stop_pacer()
        f, _ = wait_frame(ws, "connection", lambda f: f["connected"] is False, 60)
        assert f == {"type": "connection", "connected": False}, f
        st, status = http(s, "GET", "/api/status")
        assert st == 200 and status["treadmill_connected"] is False, status
        s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
        f, _ = wait_frame(ws, "connection", lambda f: f["connected"] is True, 60)
        assert f == {"type": "connection", "connected": True}, f
    s.stop_pacer()


def test_a_safety_cut_ends_the_session_as_disconnect(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)
        st, body = http(s, "POST", "/api/program/start", PROGRAM)
        assert st == 200 and body["running"] is True, body
        wait_frame(ws, "session", lambda f: f["active"] and f["distance"] > 0, 40)
        n0 = len(s.audit_events())
        s.stop_pacer()  # the console goes silent under a moving belt: stale console
        s.wait_audit("emergency:", since=n0, timeout=60, prefix=True)
        http(s, "POST", "/api/program/stop")
        last, _ = wait_frame(ws, "session", lambda f: f["end_reason"] is not None, 30)
        assert last["end_reason"] == "disconnect" and last["active"] is False, last
    s.stop_pacer()


def test_get_api_session_has_the_session_frame_shape(qemu):
    s = armed(qemu)
    st, idle = http(s, "GET", "/api/session")
    assert st == 200 and idle["type"] == "session" and idle["active"] is False, idle
    http(s, "POST", "/api/program/start", PROGRAM)
    deadline = time.monotonic() + 40
    live = idle
    while time.monotonic() < deadline:
        st, live = http(s, "GET", "/api/session")
        if st == 200 and live["active"] and live["elapsed"] >= 2:
            break
        time.sleep(0.5)
    for field, want in SESSION_FIELDS.items():
        assert field in live, f"/api/session is missing {field!r}: {live}"
        v = live[field]
        ok = isinstance(v, bool) if want is bool else (isinstance(v, want) and not isinstance(v, bool))
        assert ok, f"/api/session.{field} is {type(v).__name__}: {live}"
    assert live["active"] is True and live["end_reason"] is None, live
    http(s, "POST", "/api/program/stop")
    deadline = time.monotonic() + 30
    while True:
        st, done = http(s, "GET", "/api/session")
        if st == 200 and done["active"] is False:
            break
        assert time.monotonic() < deadline, f"the session never ended: {done}"
        time.sleep(0.5)
    assert done["end_reason"] == "user_stop", done
    s.stop_pacer()
