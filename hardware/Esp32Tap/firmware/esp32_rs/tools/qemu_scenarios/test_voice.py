"""The voice & tool surface (`GET /api/config`, `POST /api/tool`, and the
offboarded 501 endpoints `POST /api/voice/extract-intent` and
`POST /api/program/generate`).

Gemini Live and voice intent extraction run on the companion app; the ESP32
still owns:
* `GET /api/config`: immediate 200 JSON with `coach_offboarded: true`, empty
  `gemini_api_key`, `has_token: false`, `token_pending: false`, plus model,
  voice, system prompt, and tool declarations;
* `POST /api/tool`: local, synchronous, zero-network tool execution for the
  companion app's `FunctionBridge`, gated by `coach_core::tool::validate`
  clamps and the stop-epoch fence (`generate_workout` returns 501);
* `POST /api/voice/extract-intent` and `POST /api/program/generate`: 501
  `{"ok":false,"error":"coach runs on companion app"}`.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_coach import (  # noqa: E402  (helpers only; no test_* names)
    OFFBOARDED_BODY,
    WIRE_3,
    armed,
    booted,
    http,
)
from conftest import *  # noqa: F401,F403,E402

# 12.0 mph = 1200 hundredths = 0x4B0.
WIRE_12 = b"[hmph:4B0]"


def timed(s, method, path, body=None):
    t0 = time.monotonic()
    st, got = http(s, method, path, body)
    return st, got, time.monotonic() - t0


# ---------------------------------------------------------------------------
# GET /api/config
# ---------------------------------------------------------------------------


def test_config_answers_at_once_with_offboarded_metadata(qemu):
    s = booted(qemu)
    st, cfg, took = timed(s, "GET", "/api/config")
    assert st == 200, cfg
    assert took < 2.0, f"/api/config took {took:.1f}s"
    assert cfg["gemini_api_key"] == "", cfg
    assert cfg["has_token"] is False, cfg
    assert cfg["token_pending"] is False, cfg
    assert cfg["coach_offboarded"] is True, cfg
    # The Pi's shape: [{functionDeclarations:[...]}] and the coach's prompt.
    names = [d["name"] for d in cfg["tools"][0]["functionDeclarations"]]
    assert "set_speed" in names and "load_workout" in names, names
    assert cfg["system_prompt"].startswith("You are a warm"), cfg
    assert cfg["gemini_model"] and cfg["gemini_live_model"] and cfg["gemini_voice"], cfg


# ---------------------------------------------------------------------------
# POST /api/tool (local, zero network)
# ---------------------------------------------------------------------------


def test_a_tool_call_moves_the_belt_through_the_one_path_and_clamps(qemu):
    s = armed(qemu)
    st, body = http(
        s,
        "POST",
        "/api/tool",
        {"name": "set_speed", "args": {"mph": 3}, "context": "faster"},
    )
    assert st == 200 and body == {"ok": True, "result": "speed set to 3.0 mph"}, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    st, status = http(s, "GET", "/api/status")
    assert status["emu_speed"] == 30, status

    # Out of range CLAMPS (owner decision): the device says what it did.
    st, body = http(s, "POST", "/api/tool", {"name": "set_speed", "args": {"mph": 999}})
    assert body == {"ok": True, "result": "speed set to 12.0 mph"}, body
    s.wait_tx_contains(WIRE_12, timeout=60)

    # Stop through the tool is the one stop path, and it is never refused.
    tx0 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/tool", {"name": "stop_treadmill", "args": {}})
    assert body == {"ok": True, "result": "treadmill stopped"}, body
    s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=tx0)
    st, status = http(s, "GET", "/api/status")
    assert status["speed"] == 0.0, status
    s.stop_pacer()


def test_tool_refusals_are_answers_not_crashes(qemu):
    s = booted(qemu)
    st, body = http(s, "POST", "/api/tool", {"name": "query_workout_data", "args": {"sql": "x"}})
    assert st == 200 and body["ok"] is False and "does not exist" in body["error"], body
    st, body = http(s, "POST", "/api/tool", {"args": {}})
    assert st == 400 and body["ok"] is False, body
    st, body = http(s, "POST", "/api/tool", {"name": "pause_program"})
    assert body == {"ok": False, "error": "no workout is running"}, body
    st, body = http(
        s,
        "POST",
        "/api/tool",
        {"name": "set_speed", "args": {"mph": 3}, "x": [1, {"y": 2}]},
    )
    assert st == 200, body  # extra members are tolerated (Postel)
    st, body = http(
        s,
        "POST",
        "/api/tool",
        {"name": "load_workout", "args": {"id": "nope", "start": False}},
    )
    assert body["ok"] is False and "saved workout" in body["error"], body


def test_generate_workout_and_offboarded_voice_routes_return_501(qemu):
    s = booted(qemu)
    st, body = http(
        s,
        "POST",
        "/api/tool",
        {"name": "generate_workout", "args": {"description": "hills"}},
    )
    assert st == 501 and body == OFFBOARDED_BODY, (st, body)

    st, body = http(
        s,
        "POST",
        "/api/voice/extract-intent",
        {"text": "go 3 mph", "already_executed": []},
    )
    assert st == 501 and body == OFFBOARDED_BODY, (st, body)

    st, body = http(s, "POST", "/api/program/generate", {"prompt": "hills"})
    assert st == 501 and body == OFFBOARDED_BODY, (st, body)
