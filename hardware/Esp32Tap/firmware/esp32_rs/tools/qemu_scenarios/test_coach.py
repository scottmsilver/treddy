"""Offboarded AI coach contract (`net/coach.rs`).

Gemini runs on the companion app rather than on the ESP32-S3:
* no background `coach` task is spawned and no outbound TLS/HTTP client runs;
* `GET /api/coach` answers 200 with `offboarded: true, configured: false`;
* `GET /api/config` answers 200 with `coach_offboarded: true`, empty
  `gemini_api_key`, `has_token: false`, `token_pending: false`, and the full
  model/voice/prompt/tools payload so the companion app's client decodes it;
* `POST /api/chat`, `GET /api/chat`, `POST /api/coach/key`, `POST /api/coach/url`,
  `POST /api/voice/extract-intent`, and `POST /api/program/generate` answer
  `501 Not Implemented` with `{"ok":false,"error":"coach runs on companion app"}`;
* belt motion and `POST /api/program/stop` stay completely unaffected.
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
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10
WIRE_3 = b"[hmph:12C]"  # 3.00 mph

PROGRAM = {
    "name": "Coach Base",
    "intervals": [{"name": "A", "duration": 600, "speed": 3.0, "incline": 0}],
}

OFFBOARDED_BODY = {"ok": False, "error": "coach runs on companion app"}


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
    s.wait_log(r"https server up on :8000", timeout=240)
    return s


def armed(qemu):
    s = booted(qemu)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def test_coach_status_and_config_report_offboarded(qemu):
    s = booted(qemu)

    # No background coach task is spawned on boot.
    boot_lines = "\n".join(s.lines())
    assert "coach: task started" not in boot_lines
    assert "coach: ready" not in boot_lines

    st, body = http(s, "GET", "/api/coach")
    assert st == 200, body
    assert body == {
        "ok": True,
        "configured": False,
        "offboarded": True,
        "busy": False,
        "turn": 0,
    }, body

    st, cfg = http(s, "GET", "/api/config")
    assert st == 200, cfg
    assert cfg["gemini_api_key"] == "", cfg
    assert cfg["has_token"] is False, cfg
    assert cfg["token_pending"] is False, cfg
    assert cfg["coach_offboarded"] is True, cfg
    assert cfg["gemini_model"], cfg
    assert cfg["gemini_live_model"], cfg
    assert cfg["gemini_voice"], cfg
    names = [d["name"] for d in cfg["tools"][0]["functionDeclarations"]]
    assert "set_speed" in names and "load_workout" in names, names
    assert cfg["system_prompt"].startswith("You are a warm"), cfg


def test_offboarded_coach_routes_answer_501(qemu):
    s = booted(qemu)
    cases = (
        ("POST", "/api/chat", {"message": "hello"}),
        ("GET", "/api/chat", None),
        ("POST", "/api/coach/key", {"key": "test-secret"}),
        ("POST", "/api/coach/url", {"url": "http://10.0.2.2:1/stub"}),
        ("POST", "/api/voice/extract-intent", {"text": "go 3 mph", "already_executed": []}),
        ("POST", "/api/program/generate", {"prompt": "hills"}),
    )
    for method, path, payload in cases:
        st, body = http(s, method, path, payload)
        assert st == 501, f"{method} {path} -> {st} {body}"
        assert body == OFFBOARDED_BODY, f"{method} {path} -> {body}"


def test_offboarded_routes_leave_stop_and_belt_unaffected(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    for method, path, payload in (
        ("POST", "/api/chat", {"message": "change speed"}),
        ("POST", "/api/coach/key", {"key": "secret"}),
        ("POST", "/api/program/generate", {"prompt": "intervals"}),
    ):
        st, body = http(s, method, path, payload)
        assert st == 501 and body == OFFBOARDED_BODY, (method, path, st, body)

    tx0 = len(s.tx_bytes())
    t0 = time.monotonic()
    st, body = http(s, "POST", "/api/program/stop")
    dt = time.monotonic() - t0
    assert st == 200, body
    assert dt < 2.0, f"Stop took {dt:.2f}s"
    s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=tx0)
    s.stop_pacer()
