"""The voice surface (Pi-parity WP-F), against the coach tier's LOCAL STUB.

`GET /api/config`, `POST /api/tool`, `POST /api/voice/extract-intent` and
`POST /api/program/generate`. The properties, in the order they matter:

* nothing here holds the httpd worker for a network call: a token mint or a
  model call in flight never delays a request, Stop included;
* every tool call reaches the belt through the SAME gate and apply path as a
  coach reply (clamped, fenced, the one stop path);
* the ephemeral Live token is handed out once, never logged, and the device
  key never leaves for an unpinned endpoint.

See `test_coach.py` for how the guest reaches the stub (SLIRP, 10.0.2.2) and
why there is no live-endpoint gate.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_coach import (  # noqa: E402  (helpers only; no test_* names)
    PROGRAM,
    PROGRAM_JSON,
    WIRE_3,
    Stub,
    armed,
    await_reply,
    booted,
    candidate,
    fn_call,
    http,
    point_at,
)
from conftest import *  # noqa: F401,F403,E402

import pytest  # noqa: E402

TOKEN_PATH = "/v1alpha/auth_tokens"
# 12.0 mph = 1200 hundredths = 0x4B0.
WIRE_12 = b"[hmph:4B0]"


class VoiceStub(Stub):
    """The coach stub, plus the token endpoint and the voice-fallback paths."""

    def __init__(self):
        super().__init__()
        self.token_release = threading.Event()
        self.token_release.set()
        self.minted = 0

    def answer(self, h, path, turn):
        if path == TOKEN_PATH:
            # Bounded so a failing test cannot hang the stub thread forever.
            self.token_release.wait(timeout=20)
            self.minted += 1
            body = json.dumps(
                {
                    "name": f"auth_tokens/stub-token-{self.minted}",
                    "uses": 5,
                }
            ).encode()
            return self.send(h, 200, body)
        if path == "/extract":
            return self.send(h, 200, candidate([fn_call("set_speed", {"mph": 3})]))
        if path == "/gen-direct":
            # A direct generation (no chat turn first): the device's only call.
            return self.send(h, 200, candidate([{"text": PROGRAM_JSON}]))
        return super().answer(h, path, turn)


@pytest.fixture
def stub():
    s = VoiceStub()
    yield s
    s.close()


def timed(s, method, path, body=None):
    t0 = time.monotonic()
    st, got = http(s, method, path, body)
    return st, got, time.monotonic() - t0


def poll_program(s, name, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st, prog = http(s, "GET", "/api/program")
        if st == 200 and (prog.get("program") or {}).get("name") == name:
            return prog
        time.sleep(0.25)
    raise AssertionError(f"program {name!r} never loaded")


# ---------------------------------------------------------------------------
# GET /api/config
# ---------------------------------------------------------------------------


def test_config_answers_at_once_and_hands_a_minted_token_out_once(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/plain")
    stub.token_release.clear()  # the mint is held in flight

    st, cfg, took = timed(s, "GET", "/api/config")
    assert st == 200, cfg
    # NOTHING WAITED FOR THE MINT: no token yet, and the client is told one is
    # coming.
    assert cfg["gemini_api_key"] == "" and cfg["token_pending"] is True, cfg
    assert took < 2.0, f"/api/config took {took:.1f}s"
    # The Pi's shape: [{functionDeclarations:[...]}] and the coach's prompt.
    names = [d["name"] for d in cfg["tools"][0]["functionDeclarations"]]
    assert "set_speed" in names and "load_workout" in names, names
    assert cfg["system_prompt"].startswith("You are a warm"), cfg
    assert cfg["gemini_model"] and cfg["gemini_live_model"] and cfg["gemini_voice"], cfg

    # The mint is ON THE COACH TASK: while it is held, Stop is still served.
    deadline = time.monotonic() + 60
    while not stub.requests_to(TOKEN_PATH):
        assert time.monotonic() < deadline, "the device never asked for a token"
        time.sleep(0.05)
    st, body, took = timed(s, "POST", "/api/program/stop")
    assert st == 200, body
    assert took < 2.0, f"Stop took {took:.1f}s while a token mint was in flight"
    stub.token_release.set()

    deadline = time.monotonic() + 60
    token = ""
    while not token:
        assert time.monotonic() < deadline, "no token was ever handed out"
        time.sleep(0.5)
        st, cfg = http(s, "GET", "/api/config")
        assert st == 200, cfg
        token = cfg["gemini_api_key"]
    assert token.startswith("auth_tokens/stub-token-"), token
    # HANDED OUT ONCE: a Live token is single-use to the client.
    st, again = http(s, "GET", "/api/config")
    assert again["gemini_api_key"] != token, again

    # The stub is not the pinned host, so no key went to it, and the token is
    # never written to the log.
    for r in stub.requests_to(TOKEN_PATH):
        assert "x-goog-api-key" not in r["headers"], r["headers"]
        assert r["body"] == b'{"uses":5}', r["body"]
    log = "\n".join(s.lines())
    assert "stub-token" not in log
    assert "coach: live token ready" in log


def test_a_token_minted_under_an_old_endpoint_is_never_handed_out(qemu, stub):
    """Review finding: a token belongs to the configuration it was minted
    under. Changing the endpoint (or the key) drops it, so a stub's token is
    never handed to a client that will now talk to the real service."""
    s = booted(qemu)
    point_at(s, stub, "/plain")
    st, cfg = http(s, "GET", "/api/config")  # wanted: the coach mints one
    assert cfg["gemini_api_key"] == "", cfg
    s.wait_log(r"coach: live token ready", timeout=60)
    old = f"auth_tokens/stub-token-{stub.minted}"
    point_at(s, stub, "/extract")  # the configuration changes
    st, cfg = http(s, "GET", "/api/config")
    assert st == 200, cfg
    # The coach may legitimately have minted a NEW one under the new
    # configuration already; what must never come back is the old one.
    assert cfg["gemini_api_key"] != old, f"a token from the old endpoint was handed out: {cfg}"


def test_config_without_a_key_mints_nothing(qemu):
    s = booted(qemu)
    st, cfg = http(s, "GET", "/api/config")
    assert st == 200, cfg
    assert cfg["gemini_api_key"] == "" and cfg["token_pending"] is False, cfg
    assert cfg["tools"][0]["functionDeclarations"], cfg


# ---------------------------------------------------------------------------
# POST /api/tool
# ---------------------------------------------------------------------------


def test_a_tool_call_moves_the_belt_through_the_one_path_and_clamps(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/tool", {"name": "set_speed", "args": {"mph": 3}, "context": "faster"})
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
    st, body = http(s, "POST", "/api/tool", {"name": "set_speed", "args": {"mph": 3}, "x": [1, {"y": 2}]})
    assert st == 200, body  # extra members are tolerated (Postel)
    st, body = http(s, "POST", "/api/tool", {"name": "load_workout", "args": {"id": "nope", "start": False}})
    assert body["ok"] is False and "saved workout" in body["error"], body


def test_a_generate_workout_tool_call_is_queued_and_loads(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/gen-direct")
    st, body, took = timed(
        s, "POST", "/api/tool", {"name": "generate_workout", "args": {"description": "hills"}}
    )
    assert st == 202 and body["ok"] is True, body
    assert took < 2.0, f"a queued generation held the worker {took:.1f}s"
    prog = poll_program(s, "Stub Hills")
    assert prog["running"] is False, prog


# ---------------------------------------------------------------------------
# POST /api/voice/extract-intent and POST /api/program/generate
# ---------------------------------------------------------------------------


def test_extract_intent_is_queued_and_its_calls_go_through_the_coach_path(qemu, stub):
    s = armed(qemu)
    point_at(s, stub, "/extract")
    st, got, took = timed(
        s,
        "POST",
        "/api/voice/extract-intent",
        {"text": "OK, taking you to three mph now", "already_executed": ["set_incline"]},
    )
    assert st == 202 and got["actions"] == [] and got["pending"] is True, got
    assert took < 2.0, f"extract-intent held the worker {took:.1f}s"
    done = await_reply(s, got["turn"], timeout=90)
    a = done["actions"][0]
    assert a["name"] == "set_speed" and a["result"] == "speed set to 3.0 mph", done
    s.wait_tx_contains(WIRE_3, timeout=60)

    sent = stub.requests_to("/extract")[0]["body"].decode()
    json.loads(sent)
    assert "taking you to three mph now" in sent
    assert "ALREADY executed" in sent and "set_incline" in sent
    assert '"functionDeclarations"' in sent
    s.stop_pacer()


def test_an_extracted_call_live_already_made_is_not_made_twice(qemu, stub):
    """Review finding: `already_executed` is ENFORCED, not only asked for in
    the prompt. The stub ignores the exclusion (as a model may) and returns the
    very call Live already made; the device must not apply it again."""
    s = armed(qemu)
    point_at(s, stub, "/extract")
    tx0 = len(s.tx_bytes())
    st, got = http(
        s,
        "POST",
        "/api/voice/extract-intent",
        {"text": "taking you to three mph", "already_executed": ["set_speed"]},
    )
    assert st == 202, got
    done = await_reply(s, got["turn"], timeout=90)
    a = done["actions"][0]
    assert a["name"] == "set_speed" and "already done" in a["result"], done
    st, status = http(s, "GET", "/api/status")
    assert status["emu_speed"] == 0, status
    assert WIRE_3 not in s.tx_bytes()[tx0:]
    s.stop_pacer()


def test_extract_intent_without_text_is_refused(qemu):
    s = booted(qemu)
    st, body = http(s, "POST", "/api/voice/extract-intent", {"already_executed": []})
    assert st == 400, body


def test_program_generate_loads_through_the_coach_generation_path(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/gen-direct")
    st, body = http(s, "POST", "/api/program/generate", {"prompt": "hills"})
    assert st == 202 and body["ok"] is True, body
    done = await_reply(s, body["turn"], timeout=90)
    assert any("workout ready" in a["result"] for a in done["actions"]), done
    prog = poll_program(s, "Stub Hills")
    assert prog["running"] is False, prog
    st, hist = http(s, "GET", "/api/programs/history")
    entry = next((h for h in hist if h["program"]["name"] == "Stub Hills"), None)
    assert entry is not None and entry["prompt"] == "hills", hist
    # Unused here, imported for the module's shape: PROGRAM is the baseline.
    assert PROGRAM["intervals"]
