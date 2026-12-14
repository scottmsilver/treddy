"""The program owns HTTP motion (Pi-parity plan v2, WP-A).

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

The commands run under the app's /ws, as the app does, so the manual runs'
4 s deadman (test_deadman.py) is renewed throughout.

repro: env -C tools/qemu_scenarios python3 -m pytest test_program_motion.py -q -s
"""

from __future__ import annotations

import json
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


def wire(mph: float) -> bytes:
    return f"[hmph:{round(mph * 100):X}]".encode()


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def armed(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=240)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    ws = wsc.WsClient(s).__enter__()
    assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
    s._app_ws = ws
    return s


def status(s):
    st, body = http(s, "GET", "/api/status")
    assert st == 200, body
    return body


def prog(s):
    st, body = http(s, "GET", "/api/program")
    assert st == 200, body
    return body


def next_index(s) -> int:
    ev = s.audit_events()
    return ev[-1][0] + 1 if ev else 0


def texts_since(s, idx: int) -> list[str]:
    return [t for i, t in s.audit_events() if i >= idx and t != "complete_console_frame"]


def no_lease_churn(s, since: int, label: str) -> None:
    events = texts_since(s, since)
    bad = [
        t
        for t in events
        if t.startswith("emergency:") or t.startswith("relay_cmd") or t.startswith("lease_acquired:")
    ]
    assert not bad, f"{label}: {bad} in {events[:40]}"


def test_an_app_speed_starts_a_manual_program_and_changes_split_it(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        # The COMMANDED speed. `speed` is what the belt is doing (WP-C): the
        # motor's report, null in QEMU, until this device is driving, and this
        # response is rendered before the relay entry completes.
        assert st == 200 and body["ok"] is True and body["emu_speed_mph"] == 3.0, body
        s.wait_tx_contains(wire(3.0), timeout=60)
        p = prog(s)
        assert p["running"] is True and p["program"]["manual"] is True, p
        assert p["program"]["name"] == "60-Min Manual", p
        assert p["program"]["intervals"] == [
            {"name": "Seg 1", "duration": 3600, "speed": 3.0, "incline": 0.0}
        ], p

        ws.collect(2.5)  # let Seg 1 run a couple of guest seconds
        n0 = next_index(s)
        st, body = http(s, "POST", "/api/speed", {"value": 4.0})
        assert st == 200 and body["speed"] == 4.0, body
        s.wait_tx_contains(wire(4.0), timeout=60)
        ws.collect(1.5)
        st, body = http(s, "POST", "/api/incline", {"value": 2.5})
        assert st == 200 and body["incline"] == 2.5, body
        p = prog(s)
        ivs = p["program"]["intervals"]
        assert [iv["name"] for iv in ivs][:2] == ["Seg 1", "Seg 2"], ivs
        assert ivs[1]["speed"] == 4.0, ivs
        assert ivs[-1]["speed"] == 4.0 and ivs[-1]["incline"] == 2.5, ivs
        assert p["total_duration"] == 3600, f"a split changed the run's length: {p}"
        assert sum(iv["duration"] for iv in ivs[: p["current_interval"]]) <= p["total_elapsed"] + 1, p
        no_lease_churn(s, n0, "splitting a manual run")
        after = status(s)
        assert after["mode"] == "emulate" and after["speed"] == 4.0 and after["incline"] == 2.5, after
    s.stop_pacer()


def test_an_app_speed_overrides_a_structured_interval_until_its_boundary(qemu):
    s = armed(qemu)
    program = {
        "name": "Override",
        "intervals": [
            {"name": "A", "duration": 15, "speed": 3.0, "incline": 0},
            {"name": "B", "duration": 600, "speed": 2.0, "incline": 1.0},
        ],
    }
    st, body = http(s, "POST", "/api/program/start", program)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(wire(3.0), timeout=60)
    n0 = next_index(s)
    st, body = http(s, "POST", "/api/speed", {"value": 5.0})
    assert st == 200 and body["speed"] == 5.0, body
    s.wait_tx_contains(wire(5.0), timeout=60)
    p = prog(s)
    assert p["program"]["intervals"][0]["speed"] == 3.0, f"an override rewrote the plan: {p}"
    assert p["running"] is True and p["current_interval"] == 0, p
    no_lease_churn(s, n0, "an override")

    # The boundary ends it: B's own speed, not the override.
    deadline = time.monotonic() + 90
    while prog(s)["current_interval"] != 1:
        assert time.monotonic() < deadline, "never reached interval B"
        time.sleep(0.2)
    tx0 = len(s.tx_bytes())
    s.wait_tx_contains(wire(2.0), timeout=60, offset=tx0)
    assert status(s)["speed"] == 2.0
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_speed_zero_ends_the_program_and_the_session_as_user_stop(qemu):
    """Critic A1: `_apply_speed(0)` with a session active stops the program and
    ends the session `user_stop`. Through the ONE stop path: the belt is held
    at zero and the lease released, never a 'Seg N' at zero."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(wire(3.0), timeout=60)
        ws.collect(7)  # past the recorder's 5 s minimum
        n0 = next_index(s)
        st, body = http(s, "POST", "/api/speed", {"value": 0})
        assert st == 200 and body["ok"] is True and body["speed"] == 0.0, body
        s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=30)
        p = prog(s)
        assert p["running"] is False and p["completed"] is False, p
        assert len(p["program"]["intervals"]) == 1, f"speed 0 split the run: {p}"
        assert "owns=0" in s.cmd_ok("QT program_owner")
        frames = ws.collect(6)
    ended = [f for f in frames if f.get("type") == "session" and f.get("end_reason") is not None]
    assert ended and ended[0]["end_reason"] == "user_stop", frames[-6:]
    assert ended[0]["active"] is False, ended[0]
    s.stop_pacer()


def test_speed_out_of_the_program_range_changes_nothing(qemu):
    s = armed(qemu)
    for bad in (0.3, 12.5, -1.0):
        st, body = http(s, "POST", "/api/speed", {"value": bad})
        assert st == 409 and body["ok"] is False, (bad, st, body)
    p = prog(s)
    assert p["program"] is None and p["running"] is False, p
    assert status(s)["mode"] == "proxy"
    s.stop_pacer()


def test_while_paused_an_incline_is_recorded_and_a_speed_resumes(qemu):
    """Paused means held at zero. An incline is recorded into the run and
    moves nothing; a positive speed is "go" (the Pi's `_apply_speed` drives a
    paused belt): it resumes the run at that speed, with the recorded
    incline, through the ordinary entry."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(wire(3.0), timeout=60)
        ws.collect(2.5)
        st, body = http(s, "POST", "/api/program/pause")
        assert st == 200 and body["paused"] is True, body
        tx0 = len(s.tx_bytes())
        st, body = http(s, "POST", "/api/incline", {"value": 2.0})
        assert st == 200 and body["speed"] == 0.0, f"an incline moved a paused run: {body}"
        ws.collect(2.0)
        assert wire(3.0) not in s.tx_bytes()[tx0:], "the belt moved while paused"
        assert prog(s)["paused"] is True
        st, body = http(s, "POST", "/api/speed", {"value": 4.5})
        assert st == 200 and body["ok"] is True, body
        s.wait_tx_contains(wire(4.5), timeout=60, offset=tx0)
        s.wait_tx_contains(b"[inc:4]", timeout=60, offset=tx0)
        p = prog(s)
        assert p["running"] is True and p["paused"] is False, p
        http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_after_a_console_takeover_a_speed_does_not_resume_the_run(qemu):
    """Owner decision: a console press that pauses a program gives the belt to
    the person on the treadmill. An app speed must not resume the run or take
    the belt back; it is refused with a 409 that says the console has it. Only
    an explicit Resume (the pause toggle, or the coach's resume) restarts the
    run. A USER pause is different: a speed there still resumes (above)."""
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(wire(3.0), timeout=60)
        n0 = next_index(s)
        s.set_pacer_payload(synth.console_cycle_bytes(20, 0))  # the human presses 2.0
        s.wait_audit("emergency:console_takeover", since=n0, timeout=30)
        deadline = time.monotonic() + 30
        while not prog(s)["paused"]:
            assert time.monotonic() < deadline, "the takeover never paused the run"
            ws.collect(0.2)

        n1, tx0 = next_index(s), len(s.tx_bytes())
        st, body = http(s, "POST", "/api/speed", {"value": 4.5})
        assert st == 409 and body["ok"] is False, (st, body)
        assert "console" in body["error"], f"the refusal does not say the console has the belt: {body}"
        ws.collect(2.0)
        p = prog(s)
        assert p["running"] is True and p["paused"] is True, f"a speed resumed a taken-over run: {p}"
        after = status(s)
        assert after["mode"] == "proxy" and after["relay"] is False, after
        assert wire(4.5) not in s.tx_bytes()[tx0:], "the device drove the motor after the takeover"
        bad = [t for t in texts_since(s, n1) if t.startswith("lease_acquired:") or t == "relay_cmd_on"]
        assert not bad, f"a refused speed took the belt: {bad}"

        # The explicit Resume does restart it, at the run's own speed.
        s.set_pacer_payload(synth.console_cycle_bytes(0, 0))
        s.wait_audit("complete_console_frame", since=next_index(s), timeout=15)
        st, body = http(s, "POST", "/api/program/pause")
        assert st == 200 and body["paused"] is False, body
        s.wait_tx_contains(wire(3.0), timeout=60, offset=tx0)
        http(s, "POST", "/api/program/stop")
    s.stop_pacer()
