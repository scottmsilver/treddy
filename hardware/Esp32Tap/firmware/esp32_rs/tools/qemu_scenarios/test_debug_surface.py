"""The Pi's debug surface on the ESP32: /api/log, /api/device-log,
/api/emulate, /api/proxy, GET /api/session, and the status fields the Debug
screen reads (Pi-parity plan v2, WP-D; gaps 13, 16, 18, 19, 20, 38).

What each route promises, and why the answer here differs from the Pi's where
it does:

* `/api/log` is a fixed RAM ring fed by every `logi!/logw!/loge!` line, seeded
  at first use with the reset reason and a build id. It answers the Pi's shape,
  `{"lines": [...]}`, and it is BOUNDED: a flood evicts the oldest lines, it
  never grows.
* `/api/device-log` takes a client's debug line into that ring. Oversize is
  413, not a truncation that hides the loss.
* `/api/proxy true` runs the ONE stop path. On this device a stop in emulate
  does not hand the belt to the console: it HOLDS at zero until a console
  press (safety sweep H4), so the answer says `held_at_zero`, not "console has
  the belt". `proxy false` has no meaning here and is refused.
* `/api/emulate true` enters emulate at ZERO through the control path.
* `status.speed` / `status.incline` are the MOTOR'S report while the console
  drives; with no decoded report they are JSON null (the Pi's own value for
  "unknown"), never the commanded number. `status.motor` is an object.
* A speed/incline POST asks `/ws` for an immediate push instead of waiting for
  the next one-second tick.
"""

from __future__ import annotations

import http.client as httpclient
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

# net/debug.rs. Keep in step.
DEVICE_LOG_BODY_MAX = 512
LOG_RING_BYTES = 3584  # logring::RING_BYTES


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def booted(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    return s


def armed(qemu):
    s = booted(qemu)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def wait_mode(s, mode, timeout=30):
    """Poll /api/status until `mode`: entry is a multi-step transfer, and a
    stop that lands mid-entry ABORTS it (relay off), which is not the hold."""
    end = time.monotonic() + timeout
    body = {}
    while time.monotonic() < end:
        st, body = http(s, "GET", "/api/status")
        if st == 200 and body.get("mode") == mode:
            return body
        time.sleep(0.2)
    raise AssertionError(f"mode never became {mode!r}: {body}")


# ---------------------------------------------------------------- /api/log


def test_log_is_the_pi_shape_and_seeded_with_reset_reason_and_build_id(qemu):
    s = booted(qemu)
    st, body = http(s, "GET", "/api/log")
    assert st == 200, body
    lines = body["lines"]
    assert isinstance(lines, list) and all(isinstance(x, str) for x in lines), body
    text = "\n".join(lines)
    assert "reset reason:" in text, f"the ring was not seeded with the reset reason:\n{text}"
    assert "build id:" in text, f"the ring was not seeded with a build id:\n{text}"
    # The ring is fed by the device's own log lines, not only by the seed.
    assert any("https server up" in x for x in lines), text


def test_log_lines_parameter_returns_only_the_tail(qemu):
    s = booted(qemu)
    for i in range(6):
        st, _ = http(s, "POST", "/api/device-log", {"message": f"tail-{i}", "category": "t"})
        assert st == 200
    st, body = http(s, "GET", "/api/log?lines=3")
    assert st == 200, body
    assert len(body["lines"]) == 3, body
    assert body["lines"][-1].endswith("tail-5"), body
    st, body = http(s, "GET", "/api/log?lines=0")
    assert st == 200 and body["lines"] == [], body


def test_log_is_bounded_and_keeps_the_newest_lines(qemu):
    s = booted(qemu)
    msg = "x" * 150
    for i in range(80):  # ~13 KB through a 2.5 KB ring
        st, _ = http(s, "POST", "/api/device-log", {"message": f"{i:03d}{msg}", "category": "flood"})
        assert st == 200
    st, body = http(s, "GET", "/api/log?lines=1000")
    assert st == 200, body
    lines = body["lines"]
    total = sum(len(x) + 1 for x in lines)
    assert total <= LOG_RING_BYTES, f"the ring grew past its bound: {total} bytes of lines"
    # The newest FLOOD line survives. Not `lines[-1]`: the device's own 5 s
    # heartbeat can land between the last POST and the GET, and is newer.
    flood = [x for x in lines if "flood" in x]
    assert flood and "079" in flood[-1], (flood[-1:] or lines[-1:])[0][:60]
    assert not any("000xxx" in x for x in lines), "the oldest line survived a flood that must have evicted it"


def test_log_escapes_json_and_survives_hostile_text(qemu):
    s = booted(qemu)
    st, _ = http(s, "POST", "/api/device-log", {"message": 'quote " back \\ tab \t end', "category": "esc"})
    assert st == 200
    st, body = http(s, "GET", "/api/log?lines=1")
    # httpc json-decodes the body: reaching here at all means it was valid JSON.
    assert st == 200 and len(body["lines"]) == 1, body
    # The message survives its own escaped quote and backslash, and the tab is
    # a space rather than a way to forge a line.
    assert body["lines"][0].endswith('quote " back \\ tab   end'), body


# ----------------------------------------------------------- /api/device-log


def test_device_log_lands_in_the_ring_with_its_category(qemu):
    s = booted(qemu)
    st, body = http(s, "POST", "/api/device-log", {"message": "hello from the tablet", "category": "ui"})
    assert st == 200 and body.get("ok") is True, body
    st, body = http(s, "GET", "/api/log?lines=1")
    assert "hello from the tablet" in body["lines"][-1], body
    assert "ui" in body["lines"][-1], body


def test_device_log_tolerates_a_missing_message_like_the_pi(qemu):
    s = booted(qemu)
    st, body = http(s, "POST", "/api/device-log", {"category": "ui"})
    assert st == 200 and body.get("ok") is True, body


def test_device_log_oversize_body_is_413_and_not_logged(qemu):
    s = booted(qemu)
    st, body = http(s, "POST", "/api/device-log", {"message": "Z" * (DEVICE_LOG_BODY_MAX + 100)})
    assert st == 413, (st, body)
    st, body = http(s, "GET", "/api/log?lines=1000")
    assert not any("ZZZZZZZZ" in x for x in body["lines"]), "a refused body reached the log"
    # ...and the worker is still serving.
    st, _ = http(s, "GET", "/api/status")
    assert st == 200


# ------------------------------------------------------------ /api/session


def test_session_get_is_the_session_frame(qemu):
    s = booted(qemu)
    st, body = http(s, "GET", "/api/session")
    assert st == 200, body
    assert body["type"] == "session", body
    assert body["active"] is False, body
    for k in ("elapsed", "distance", "vert_feet", "calories"):
        assert isinstance(body[k], (int, float)) and not isinstance(body[k], bool), (k, body)
    assert isinstance(body["wall_started_at"], str), body
    assert body["end_reason"] is None, body


# ---------------------------------------------------------- status fields


def test_status_speed_is_the_motors_report_so_null_when_nothing_is_decoded(qemu):
    s = armed(qemu)
    st, body = http(s, "GET", "/api/status")
    assert st == 200 and body["mode"] == "proxy", body
    assert body["speed"] is None, f"proxy speed must be the motor's report (null if unknown): {body}"
    assert body["incline"] is None, body
    assert isinstance(body["motor"], dict), f"status.motor must be an object: {body}"
    # The commanded numbers stay where the app reads them.
    assert body["emu_speed"] == 0 and body["emu_incline"] == 0, body
    s.stop_pacer()


# ------------------------------------------------- /api/emulate, /api/proxy


def test_emulate_true_enters_emulate_at_zero(qemu):
    s = armed(qemu)
    n0 = len(s.audit_events())
    st, body = http(s, "POST", "/api/emulate", {"enabled": True})
    assert st == 200 and body["ok"] is True, body
    s.wait_audit("relay_cmd_on", since=n0, timeout=30)
    s.wait_tx_contains(b"[hmph:0]", timeout=20)
    st, body = http(s, "GET", "/api/status")
    assert body["mode"] == "emulate" and body["emulate"] is True and body["proxy"] is False, body
    assert body["emu_speed"] == 0, body
    s.stop_pacer()


def test_proxy_true_stops_the_belt_and_says_it_is_held_not_handed_back(qemu):
    s = armed(qemu)
    n0 = len(s.audit_events())
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_audit("relay_cmd_on", since=n0, timeout=30)
    wait_mode(s, "emulate")

    st, body = http(s, "POST", "/api/proxy", {"enabled": True})
    assert st == 200 and body["ok"] is True, body
    # THE TRUTH: the device holds at zero in emulate until a console press. It
    # does not claim the console has the belt.
    assert body["held_at_zero"] is True, body
    assert body["emu_speed"] == 0, body
    st, body = http(s, "GET", "/api/status")
    assert body["emu_speed"] == 0 and body["relay"] is True, body
    s.stop_pacer()


def test_proxy_true_in_proxy_is_a_noop_that_does_not_claim_a_hold(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/proxy", {"enabled": True})
    assert st == 200 and body["ok"] is True, body
    assert body["held_at_zero"] is False, body
    assert body["mode"] == "proxy", body
    s.stop_pacer()


def test_proxy_false_and_emulate_false_follow_the_one_stop_path(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/proxy", {"enabled": False})
    assert st == 409 and body["ok"] is False, (st, body)
    n0 = len(s.audit_events())
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200, body
    s.wait_audit("relay_cmd_on", since=n0, timeout=30)
    wait_mode(s, "emulate")
    st, body = http(s, "POST", "/api/emulate", {"enabled": False})
    assert st == 200 and body["ok"] is True and body["held_at_zero"] is True, body
    assert body["emu_speed"] == 0, body
    s.stop_pacer()


def test_mode_toggles_reject_a_missing_or_malformed_body(qemu):
    s = armed(qemu)
    for path in ("/api/emulate", "/api/proxy"):
        for bad in ({}, {"enabled": "maybe"}, {"enabled": 7}):
            st, body = http(s, "POST", path, bad)
            assert st == 400 and body["ok"] is False, (path, bad, st, body)
    st, body = http(s, "GET", "/api/status")
    assert body["mode"] == "proxy", f"a refused toggle changed the mode: {body}"
    s.stop_pacer()


def test_emulate_is_refused_while_a_program_owns_the_belt(qemu):
    s = armed(qemu)
    program = {"name": "dbg", "intervals": [{"name": "a", "duration": 600, "speed": 3.0, "incline": 1.0}]}
    st, body = http(s, "POST", "/api/program/start", program)
    assert st == 200 and body["running"] is True, body
    st, body = http(s, "POST", "/api/emulate", {"enabled": True})
    assert st == 409 and body["ok"] is False, (st, body)
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_proxy_true_stops_a_running_program(qemu):
    s = armed(qemu)
    program = {"name": "dbg", "intervals": [{"name": "a", "duration": 600, "speed": 3.0, "incline": 1.0}]}
    st, body = http(s, "POST", "/api/program/start", program)
    assert st == 200 and body["running"] is True, body
    wait_mode(s, "emulate")
    st, body = http(s, "POST", "/api/proxy", {"enabled": True})
    assert st == 200 and body["held_at_zero"] is True, body
    st, body = http(s, "GET", "/api/program")
    assert body["running"] is False, body
    st, body = http(s, "GET", "/api/status")
    assert body["emu_speed"] == 0, body
    s.stop_pacer()


# ------------------------------------------------------- the /ws push


def test_speed_and_incline_posts_push_status_without_waiting_for_the_tick(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 1.0})
    assert st == 200, body
    wait_mode(s, "emulate")
    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)  # the connection hello
        # The tick period, MEASURED: QEMU does not promise wall-clock seconds.
        stamps = [_tick_end(ws) for _ in range(3)]
        period = (stamps[-1] - stamps[0]) / 2
        # A frame carrying the new value this soon after the POST was PUSHED:
        # the next tick is a whole period away.
        window = max(0.15, 0.3 * period)
        for i, (path, key, value, want) in enumerate(
            (
                ("/api/speed", "emu_speed", 3.0, 30),
                ("/api/speed", "emu_speed", 3.5, 35),
                ("/api/incline", "emu_incline", 2.0, 2.0),
            )
        ):
            # Handshake FIRST, so the request itself takes milliseconds and not
            # a TLS setup that would swallow the window.
            conn = httpclient.HTTPSConnection(
                "127.0.0.1", s.http_port, timeout=20, context=httpc.tls_context()
            )
            conn.connect()
            try:
                _tick_end(ws)
                conn.request(
                    "POST",
                    path,
                    body=json.dumps({"value": value}).encode(),
                    headers={"Content-Type": "application/json", "Connection": "close"},
                )
                r = conn.getresponse()
                assert r.status == 200, r.read()
                r.read()
            finally:
                conn.close()
            frames = ws.collect(window)
            got = [f[key] for f in frames if f["type"] == "status"]
            assert want in got, (
                f"round {i}: no status frame with {key}={want} within {window:.2f} s of the POST "
                f"(tick period {period:.2f} s): {frames}"
            )
    s.stop_pacer()


def _tick_end(ws, timeout=20):
    """Block until the `hr` frame, the last of a tick's frames; returns its
    arrival time."""
    deadline = time.monotonic() + timeout
    while True:
        f = ws.frame(timeout=max(0.5, deadline - time.monotonic()))
        assert f is not None, "socket closed"
        if f["type"] == "hr":
            return time.monotonic()


def test_log_exposes_safety_and_critical_events_and_filters_heartbeat_chatter(qemu):
    """Flight-recorder contract on GET /api/log:
    - Exposes structured `safety`, `critical_events`, and `recent_events`.
    - Filters periodic `heartbeat uptime=` lines from `/api/log` ring (UART0 still gets them).
    - Preserves `emergency:console_takeover` in `critical_events` after a console takeover.
    """
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200, body
    wait_mode(s, "emulate")

    # Simulate a console button press while emulating -> emergency:console_takeover
    s.stop_pacer()
    s.start_pacer(synth.console_cycle_bytes(10, 0), PACER_INTERVAL)
    s.wait_audit("emergency:console_takeover", timeout=30)

    # Wait for a UART0 heartbeat so we prove heartbeat is still on UART0 yet excluded from /api/log
    n_lines = len(s.lines())
    s.wait_log(r"heartbeat uptime=", timeout=30, since_line=n_lines)

    st, log_body = http(s, "GET", "/api/log?lines=100")
    assert st == 200, log_body
    assert not any(x.startswith("heartbeat uptime=") for x in log_body["lines"]), log_body["lines"]
    assert "safety" in log_body and isinstance(log_body["safety"], dict), log_body
    assert log_body["safety"]["mode"] == "proxy", log_body["safety"]
    assert "critical_events" in log_body and any(
        "emergency:console_takeover" in ev for ev in log_body["critical_events"]
    ), log_body["critical_events"]
    assert "recent_events" in log_body and len(log_body["recent_events"]) > 0, log_body
    flight = log_body.get("flight", [])
    assert isinstance(flight, list) and len(flight) >= 3, log_body
    assert any(":boot:" in ev for ev in flight), flight
    assert any(":m:" in ev for ev in flight), flight
    assert any(":spd:" in ev for ev in flight), flight
    assert any(":tk:" in ev for ev in flight), flight
    s.stop_pacer()
