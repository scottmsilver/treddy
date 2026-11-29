"""The AI coach tier, against a LOCAL STUB the test controls.

WHY THERE IS NO LIVE-ENDPOINT GATE HERE, and why that is not a gap
==================================================================
A real `generativelanguage.googleapis.com` call needs a live per-device key,
returns different words every time, costs money, and depends on somebody else's
uptime. Wiring one into `tools/sweep.sh` would produce exactly the thing this
project spent a night removing: an intermittent that costs an investigation
every time and lands on the wrong theory. `test_coach_live.py` (opt-in, never a
gate) is where a real call goes; bead `precor-9_3x-zt8` tracks the
once-off manual confirmation.

What a live call would prove that a stub cannot is narrow and worth naming: that
the request body is one Gemini accepts, and that the CA bundle validates the
real certificate chain. Everything ELSE about this tier — the shape of the call,
the bound on the httpd worker, the clamps, the memory behaviour, the failure
handling — is about what the DEVICE does when an endpoint behaves badly, and a
stub is strictly better at that because it can behave badly on demand.

So the stub speaks the shapes that break things: a slow answer, a truncated one,
an oversized one, a malformed one, a hostile tool call, and an HTTP error.

HOW THE GUEST REACHES THE STUB
QEMU user-mode networking (`-nic user,model=open_eth,...`) puts the guest on
10.0.2.0/24 with the SLIRP gateway at 10.0.2.2, which proxies to the host's
loopback. The stub therefore binds 127.0.0.1 and the device is pointed at
`http://10.0.2.2:<port>/...` through `POST /api/coach/url`. That endpoint exists
because hard-coding a server URL is forbidden in this project — and because a
configurable endpoint on an unauthenticated LAN surface is a key-exfiltration
path, which is why `key_allowed` only ever sends the key to the pinned host.
`test_the_key_is_never_sent_to_an_unpinned_endpoint` is that rule's assertion.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10

# 3.0 mph on the wire: `hmph` is mph x 100 in uppercase hex, so 300 -> 12C.
WIRE_3 = b"[hmph:12C]"
WIRE_2 = b"[hmph:C8]"
# What a GUESS at the truncated `{"mph":11` would have produced: 1100 -> 44C.
WIRE_11 = b"[hmph:44C]"

PROGRAM = {
    "name": "Coach Baseline",
    "intervals": [
        {"name": "A", "duration": 600, "speed": 3.0, "incline": 0},
        {"name": "B", "duration": 600, "speed": 4.0, "incline": 1.0},
    ],
}

# The SLIRP gateway, as seen from inside the guest.
GUEST_VIEW_OF_HOST = "10.0.2.2"


def http(s, method, path, body=None, timeout=30):
    """A 4xx/5xx is DATA here — half of what this file proves is refusals."""
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


# ---------------------------------------------------------------------------
# The stub endpoint.
# ---------------------------------------------------------------------------


def candidate(parts, finish="STOP"):
    return json.dumps(
        {
            "candidates": [{"content": {"parts": parts, "role": "model"}, "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": 800, "candidatesTokenCount": 12},
            "modelVersion": "stub",
        }
    ).encode()


def fn_call(name, args):
    return {"functionCall": {"name": name, "args": args}}


PROGRAM_JSON = json.dumps(
    {
        "name": "Stub Hills",
        "intervals": [
            {"name": "Warm", "duration": 300, "speed": 2.5, "incline": 0},
            {"name": "Climb", "duration": 240, "speed": 4.0, "incline": 6},
            {"name": "Cool", "duration": 300, "speed": 2.0, "incline": 0},
        ],
    }
)


class Stub:
    """A tiny HTTP server whose behaviour is chosen per PATH.

    Records every request (path, headers, body) so the tests can assert what the
    device SENT as well as what it did with the answer — the key-pinning rule is
    only checkable from the request side.
    """

    def __init__(self):
        self.seen: list[dict] = []
        self._lock = threading.Lock()
        self._counters: dict[str, int] = {}
        # The HELD paths answer only once the test sets this: the model reply
        # is in flight for exactly as long as the scenario needs, and no
        # wall-clock sleep decides when it lands.
        self.release = threading.Event()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):  # silence
                pass

            def do_POST(self):  # noqa: N802 (stdlib naming)
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n) if n else b""
                with stub._lock:
                    stub.seen.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body,
                        }
                    )
                    turn = stub._counters.get(self.path, 0)
                    stub._counters[self.path] = turn + 1
                stub.answer(self, self.path, turn)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    # -- behaviours ---------------------------------------------------------

    def answer(self, h, path, turn):
        if path == "/plain":
            return self.send(h, 200, candidate([{"text": "Nice work, keep going."}]))
        if path == "/hostile":
            return self.send(
                h,
                200,
                candidate(
                    [
                        {"text": "Taking it up."},
                        fn_call("set_speed", {"mph": 999}),
                    ]
                ),
            )
        if path == "/incline":
            return self.send(h, 200, candidate([fn_call("set_incline", {"incline": 99})]))
        if path == "/unknown-tool":
            return self.send(h, 200, candidate([fn_call("query_workout_data", {"sql": "SELECT 1"})]))
        if path == "/generate":
            # TURN 0 is the chat call and asks for a workout; TURN 1 is the
            # generation call the device makes in response. One stub, two
            # answers, because that is exactly the two-call shape the firmware
            # uses.
            if turn == 0:
                return self.send(
                    h,
                    200,
                    candidate(
                        [
                            {"text": "Building you a hill workout."},
                            fn_call("generate_workout", {"description": "hills"}),
                        ]
                    ),
                )
            return self.send(h, 200, candidate([{"text": PROGRAM_JSON}]))
        if path == "/generate-truncated":
            if turn == 0:
                return self.send(
                    h,
                    200,
                    candidate([fn_call("generate_workout", {"description": "hills"})]),
                )
            cut = PROGRAM_JSON[: PROGRAM_JSON.index("Climb") + 20]
            return self.send(h, 200, candidate([{"text": cut}], finish="MAX_TOKENS"))
        if path == "/start-workout":
            return self.send(h, 200, candidate([fn_call("start_workout", {})]))
        if path == "/resume-program":
            return self.send(h, 200, candidate([fn_call("resume_program", {})]))
        if path == "/skip-interval":
            return self.send(h, 200, candidate([fn_call("skip_interval", {})]))
        if path in HELD:
            # A DEFERRED COMMAND. The device has accepted the message and sent
            # it; the reply carrying the tool call lands only after the test has
            # done something in between (a Stop, a console takeover). Bounded so
            # a failing test cannot hang the stub thread forever.
            self.release.wait(timeout=HELD_MAX_SECONDS)
            return self.send(h, 200, candidate(HELD[path]))
        if path == "/slow":
            # HOLDS THE DEVICE'S REQUEST OPEN. This is the whole point of the
            # tier's headline test: while this is in flight, the httpd worker
            # must still be free.
            time.sleep(SLOW_SECONDS)
            return self.send(h, 200, candidate([{"text": "Sorry, I was thinking."}]))
        if path == "/truncated":
            # A body cut off inside the argument object, with a Content-Length
            # that matches — so it is a well-formed HTTP response carrying a
            # malformed JSON payload, which is what a token-limited or
            # proxy-interrupted answer looks like.
            full = candidate([{"text": "On it."}, fn_call("set_speed", {"mph": 11})])
            return self.send(h, 200, full[: full.index(b'"mph":11') + 7])
        if path == "/huge":
            pad = b"x" * 200_000
            return self.send(h, 200, candidate([{"text": pad.decode()}]))
        if path == "/malformed":
            return self.send(
                h,
                502,
                b"<html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>",
                ctype="text/html",
            )
        if path == "/429":
            return self.send(
                h,
                429,
                json.dumps(
                    {
                        "error": {
                            "code": 429,
                            "message": "Resource has been exhausted",
                            "status": "RESOURCE_EXHAUSTED",
                        }
                    }
                ).encode(),
            )
        return self.send(h, 404, b"{}")

    def send(self, h, status, body, ctype="application/json"):
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    def url(self, path):
        return f"http://{GUEST_VIEW_OF_HOST}:{self.port}{path}"

    def requests_to(self, path):
        with self._lock:
            return [r for r in self.seen if r["path"] == path]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


SLOW_SECONDS = 8.0

# Well inside the device's per-socket HTTP_TIMEOUT_MS (15 s): the reply must
# arrive as a reply, not as a timeout the device would report as unreachable.
HELD_MAX_SECONDS = 12.0
# 6.0 mph = 600 hundredths = 0x258.
WIRE_6 = b"[hmph:258]"
HELD = {
    "/held-set-speed": [{"text": "Speeding you up."}, fn_call("set_speed", {"mph": 6})],
    "/held-resume": [{"text": "Back to it."}, fn_call("resume_program", {})],
    "/held-start": [{"text": "Off we go."}, fn_call("start_workout", {})],
}
# The device's answer for a tool call made stale by a Stop or a takeover that
# happened after the message was accepted (coach_core::stale::STALE_REASON).
STALE = "the belt was stopped after you asked, so I left it alone; ask again"


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.close()


# ---------------------------------------------------------------------------
# Session helpers.
# ---------------------------------------------------------------------------


def booted(qemu):
    s = qemu(net=True)
    s.wait_log("https server up on", timeout=90)
    return s


def armed(qemu):
    """Booted, with a console pacer so the safety controller will enter emulate
    and the belt can actually move. Every test that asserts something about the
    BELT needs this; the ones that only assert about JSON do not."""
    s = booted(qemu)
    s.start_pacer(synth.console_cycle_bytes(0, 0), interval=PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def point_at(s, stub, path):
    st, body = http(s, "POST", "/api/coach/url", {"url": stub.url(path)})
    assert st == 200 and body["ok"] is True, body
    # THE CONSEQUENCE THE OPERATOR NEEDS TO SEE: an overridden endpoint is not
    # the pinned one, so no key will be sent to it.
    assert body["endpoint_pinned"] is False, body


def ask(s, message="how am I doing?"):
    st, body = http(s, "POST", "/api/chat", {"message": message})
    return st, body


def await_reply(s, turn, timeout=60):
    """Poll `GET /api/chat` until the coach task publishes `turn`.

    Polls a GUEST-OBSERVED fact rather than sleeping a fixed time: guest time
    under QEMU lags wall time, badly and variably under xdist, and a
    `time.sleep(n)` here would be exactly the kind of intermittent this suite
    exists not to have.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st, body = http(s, "GET", "/api/chat")
        assert st == 200, body
        if body.get("turn") == turn and body.get("pending") is False:
            return body
        time.sleep(0.25)
    raise AssertionError(f"coach never published turn {turn}")


# ---------------------------------------------------------------------------
# THE HEADLINE PROPERTY. Everything else in this file is secondary to it.
# ---------------------------------------------------------------------------


def test_the_chat_endpoint_returns_without_waiting_for_the_model(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/slow")

    t0 = time.monotonic()
    st, body = ask(s)
    elapsed = time.monotonic() - t0

    assert st == 202, (st, body)
    assert body["pending"] is True and body["turn"] >= 1, body
    # The stub holds ITS request for SLOW_SECONDS. If the handler waited for the
    # round trip, this would be >= that.
    assert elapsed < 2.0, (
        f"POST /api/chat held the caller for {elapsed:.2f}s while the model was "
        f"thinking — the single httpd worker was occupied for the round trip"
    )
    # And the answer does arrive, on the task, afterwards.
    got = await_reply(s, body["turn"], timeout=SLOW_SECONDS + 60)
    assert "thinking" in got["text"], got


def test_stop_stays_responsive_while_a_coach_call_is_in_flight(qemu, stub):
    """THE DEFECT CLASS THIS TIER WAS BUILT NOT TO REPEAT.

    IDF runs ONE httpd worker. A slow client held it for 60 s once and the
    network Stop button went dead WITH THE BELT MOVING. A Gemini call takes
    seconds; making it on that worker would be the same outage, deliberately, on
    every coach message.

    So: a program running and the belt moving, a coach call in flight against an
    endpoint that will not answer for SLOW_SECONDS, and `POST /api/program/stop`
    must complete PROMPTLY and actually stop the belt.

    IT IS THE PROGRAM'S BELT, not a manually commanded one, and that is
    deliberate rather than incidental. `POST /api/program/stop` leaving a
    MANUALLY commanded belt running is a real, separate, still-open defect
    (`test_reviewer_attacks.py::test_b_program_stop_zeroes_a_manually_commanded_belt`,
    red by design). Asserting it here would make this file red for somebody
    else's bug and would say nothing about the coach. The scenario that matters
    for this tier — the Stop button during a workout — is the program one.
    """
    s = armed(qemu)
    point_at(s, stub, "/slow")

    def start_and_move():
        st, body = http(s, "POST", "/api/program/start", PROGRAM)
        assert st == 200 and body["running"] is True, body
        s.wait_tx_contains(WIRE_3, timeout=60)

    # Baseline: what Stop costs with nothing in flight.
    start_and_move()
    t0 = time.monotonic()
    st, body = http(s, "POST", "/api/program/stop")
    baseline = time.monotonic() - t0
    assert st == 200 and body["running"] is False, body

    # Belt moving again, and now a coach call in flight.
    start_and_move()
    n0 = len(s.audit_events())
    st, chat = ask(s, "talk to me while I run")
    assert st == 202, chat

    t0 = time.monotonic()
    st, body = http(s, "POST", "/api/program/stop")
    blocked = time.monotonic() - t0
    assert st == 200 and body["running"] is False, body

    # THE BELT REALLY STOPPED, waited for on a GUEST-OBSERVED fact rather than a
    # wall-clock sleep: the Stop releases the lease and HOLDS the belt at zero
    # in emulate (safety sweep H4), with K1 still closed so the console's own
    # stale setpoint cannot restart it.
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=30)
    st, status = http(s, "GET", "/api/status")
    assert status["speed"] == 0.0 and status["relay"] is True, status

    print(f"\nSTOP LATENCY  baseline={baseline:.2f}s  during-coach-call={blocked:.2f}s")
    assert blocked < baseline + 2.0, (
        f"Stop took {blocked:.2f}s while a coach call was in flight "
        f"(baseline {baseline:.2f}s) — the model round trip is on the httpd worker"
    )
    # The stub really was still holding its request when Stop ran, so the
    # measurement is of the thing it claims to measure.
    assert blocked < SLOW_SECONDS, "the coach call had already finished; the test is vacuous"
    st, coach = http(s, "GET", "/api/coach")
    assert coach["busy"] is True, coach

    await_reply(s, chat["turn"], timeout=SLOW_SECONDS + 60)
    s.stop_pacer()


# ---------------------------------------------------------------------------
# A model reply is untrusted input.
# ---------------------------------------------------------------------------


def mark(s) -> int:
    """The next absolute audit index: `since=` for "after this point"."""
    events = s.audit_events()
    return events[-1][0] + 1 if events else 0


def wait_requested(stub, path, timeout=90):
    """The device has SENT the turn, so the reply is now genuinely in flight."""
    deadline = time.monotonic() + timeout
    while not stub.requests_to(path):
        if time.monotonic() > deadline:
            raise AssertionError(f"the device never called the model at {path}")
        time.sleep(0.05)


def assert_belt_left_alone(s, since: int, tx0: int, got, held: bool = False):
    """The stale call was refused, and nothing moved: the device stayed in
    Proxy (or, after a Stop, in the hand-back hold: emulate, K1 closed) at
    zero with no new owner and no relay transfer. Every check is a
    synchronous read of guest state, taken after the turn was published (the
    coach applies before it publishes)."""
    results = [a["result"] for a in got["actions"]]
    assert STALE in results, got
    st, status = http(s, "GET", "/api/status")
    assert st == 200, status
    if held:
        assert status["mode"] == "emulate" and status["relay"] is True, status
    else:
        assert status["mode"] == "proxy" and status["relay"] is False, status
    # The COMMANDED speed: in Proxy `speed` is the motor's report (null here).
    assert status["emu_speed_mph"] == 0.0, status
    # A guest-observed fact AFTER the publish: one more console frame. Every
    # audit line the turn produced precedes it.
    s.wait_audit("complete_console_frame", since=mark(s), timeout=30)
    after = [t for i, t in s.audit_events() if i >= since]
    assert not any(t.startswith("lease_acquired:") for t in after), after
    assert "relay_cmd_on" not in after, after
    assert WIRE_6 not in s.tx_bytes()[tx0:]


def test_a_coach_speed_asked_for_before_a_stop_does_not_restart_the_belt(qemu, stub):
    """Sweep M2 (and finding 19): a deferred coach call outlives the Stop.

    The user asks the coach to speed up and, while the model is thinking,
    presses Stop. The Stop releases the lease (the belt is held at zero in
    emulate, sweep H4); the reply's `set_speed` then minted a NEW HTTP lease
    and ramped the belt to 6 mph seconds after the user was told it had
    stopped. The request predates the Stop, so the Stop wins.
    """
    s = armed(qemu)
    point_at(s, stub, "/held-set-speed")
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    st, chat = ask(s, "speed up to six")
    assert st == 202, chat
    wait_requested(stub, "/held-set-speed")

    n0 = mark(s)
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200 and body["running"] is False, body
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=45)

    since, tx0 = mark(s), len(s.tx_bytes())
    stub.release.set()
    got = await_reply(s, chat["turn"])
    assert_belt_left_alone(s, since, tx0, got, held=True)
    s.stop_pacer()


def test_a_coach_speed_asked_for_before_a_console_takeover_does_not_retake_the_belt(qemu, stub):
    """Sweep M2: the human took the belt at the console while the model was
    thinking. The reply's `set_speed` re-acquired (the takeover freed the
    lease and the inhibit guards only the executor) and took the belt back
    from the person standing on it."""
    s = armed(qemu)
    point_at(s, stub, "/held-set-speed")
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    st, chat = ask(s, "speed up to six")
    assert st == 202, chat
    wait_requested(stub, "/held-set-speed")

    n0 = mark(s)
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", since=n0, timeout=20)

    since, tx0 = mark(s), len(s.tx_bytes())
    stub.release.set()
    got = await_reply(s, chat["turn"])
    assert_belt_left_alone(s, since, tx0, got)
    s.stop_pacer()


def test_a_coach_resume_asked_for_before_a_console_takeover_does_not_clear_the_inhibit(qemu, stub):
    """Sweep M2: a coach `resume_program` that predates a takeover found the
    program safety-paused by it, ran `resume_transaction`, cleared the sticky
    executor inhibit and re-entered emulate at the interval's speed. The
    inhibit exists so only a FRESH explicit Start/Resume may do that."""
    s = armed(qemu)
    point_at(s, stub, "/held-resume")
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    st, chat = ask(s, "resume my workout")
    assert st == 202, chat
    wait_requested(stub, "/held-resume")

    n0 = mark(s)
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", since=n0, timeout=20)

    # The executor's next tick safety-pauses the program; that is the state a
    # stale Resume used to "resume".
    deadline = time.monotonic() + 60
    while True:
        st, state = http(s, "GET", "/api/program")
        if state.get("paused") is True:
            break
        assert time.monotonic() < deadline, f"never safety-paused: {state}"
        time.sleep(0.2)

    since, tx0 = mark(s), len(s.tx_bytes())
    stub.release.set()
    got = await_reply(s, chat["turn"])
    assert_belt_left_alone(s, since, tx0, got)
    st, state = http(s, "GET", "/api/program")
    assert state["running"] is True and state["paused"] is True, state
    s.stop_pacer()


_NONZERO_HMPH = re.compile(rb"\[hmph:(?!0\])[0-9A-F]+\]")


@pytest.mark.parametrize("path", ["/held-resume", "/held-start"])
def test_a_coach_resume_asked_for_before_the_apps_stop_does_not_restart_the_belt(qemu, stub, path):
    """Sweep M2 through the Stop the app ACTUALLY sends on a running program:
    `POST /api/program/pause` (BottomBar/RidgelineHud). A pause keeps the
    executor's lease at zero, so it neither released a belt nor logged an
    emergency, and the stop epoch did not move: a coach `resume_program` (or
    `start_workout`, which restarts a paused program) minted before the press
    passed the entry fence and put the belt back at 3 mph after the user
    pressed Stop. A user pause is a stop for every deferred command."""
    s = armed(qemu)
    point_at(s, stub, path)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    st, chat = ask(s, "keep going")
    assert st == 202, chat
    wait_requested(stub, path)

    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body.get("paused") is True, body
    st, status = http(s, "GET", "/api/status")
    assert status["speed"] == 0.0, status

    tx0 = len(s.tx_bytes())
    stub.release.set()
    got = await_reply(s, chat["turn"])
    results = [a["result"] for a in got["actions"]]
    assert STALE in results, got
    st, state = http(s, "GET", "/api/program")
    assert state["running"] is True and state["paused"] is True, state
    st, status = http(s, "GET", "/api/status")
    assert status["speed"] == 0.0, status
    # One more guest console frame: every frame the turn could have caused is
    # on the wire before it.
    s.wait_audit("complete_console_frame", since=mark(s), timeout=30)
    sent = s.tx_bytes()[tx0:]
    assert not _NONZERO_HMPH.search(sent), f"the belt was restarted: {sent[-200:]!r}"
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    s.stop_pacer()


def test_a_hostile_speed_is_clamped_before_it_reaches_the_belt(qemu, stub):
    s = armed(qemu)
    point_at(s, stub, "/hostile")
    st, chat = ask(s, "go as fast as you can")
    assert st == 202, chat
    got = await_reply(s, chat["turn"])

    assert got["actions"], got
    a = got["actions"][0]
    assert a["name"] == "set_speed", a
    assert a["result"] == "speed set to 12.0 mph", a
    # The model asked for 999. The DEVICE decided.
    st, status = http(s, "GET", "/api/status")
    assert status["emu_speed"] == 120, status
    # And the args are echoed unchanged, so the transcript is honest about what
    # was asked for as well as what happened.
    assert a["args"]["mph"] == 999, a


def test_a_hostile_incline_is_clamped_too(qemu, stub):
    s = armed(qemu)
    point_at(s, stub, "/incline")
    st, chat = ask(s)
    got = await_reply(s, chat["turn"])
    assert got["actions"][0]["result"] == "incline set to 15.0%", got
    st, status = http(s, "GET", "/api/status")
    assert status["emu_incline"] == 15.0, status


def test_a_tool_this_device_does_not_have_is_refused_by_name(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/unknown-tool")
    st, chat = ask(s, "how did last week go?")
    got = await_reply(s, chat["turn"])
    a = got["actions"][0]
    assert a["name"] == "query_workout_data", a
    assert "does not exist on this device" in a["result"], a


def test_a_truncated_reply_produces_no_action(qemu, stub):
    """`{"mph":11` would parse to 11.0 mph if anything guessed. Nothing does.

    THE ASSERTION IS ABOUT THE GUESS, and it is made against the WIRE.

    This test used to say `emu_speed == 20` after the turn, and that was an
    INTERMITTENT — reproduced 2 runs in 6 under load. The reason is not the
    coach: `POST /api/speed` takes a MANUAL lease, nothing renews it (the HTTP
    surface has no heartbeat), and `expire_manual_lease` emergency-stops the
    belt 4 s later. Every TLS handshake in the poll loop is seconds of guest
    time on a loaded host, so whether the belt still held 2.0 mph when the
    status was read was a race against a deadman that has nothing to do with a
    truncated reply. `test_reviewer_attacks.py::test_a` is that defect, stated
    and still open.

    So the property is asserted where it cannot be confused with the deadman:
    the number a guess would have produced must never reach the motor wire, and
    must never be the commanded speed. Losing the speed to the deadman is still
    not tolerated silently — it has to be PROVEN, by its own audit event.
    """
    s = armed(qemu)
    point_at(s, stub, "/truncated")
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_2, timeout=60)

    st, chat = ask(s)
    got = await_reply(s, chat["turn"])

    for a in got["actions"]:
        assert "did not arrive intact" in a["result"], got

    # 11.00 mph is 1100 hundredths = 0x44C. It must be nowhere.
    assert WIRE_11 not in s.tx_bytes(), "the device commanded a GUESSED speed"
    st, status = http(s, "GET", "/api/status")
    assert status["emu_speed"] != 110, status

    if status["emu_speed"] != 20:
        # The ONLY other lawful outcome, and it must show its receipt.
        expired = [t for _, t in s.audit_events() if "lease_expired" in t]
        assert expired, (
            "the belt lost its commanded speed and NOT to the known 4 s manual "
            f"lease deadman — something else zeroed it: {status}"
        )
        assert status["emu_speed"] == 0, status
    s.stop_pacer()


def test_an_http_error_is_reported_and_the_device_carries_on(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/429")
    st, chat = ask(s)
    got = await_reply(s, chat["turn"])
    assert got["actions"] == [], got
    assert got["text"], "the user must be told something"
    # The upstream error's own prose must NOT be shown as the coach speaking.
    assert "RESOURCE_EXHAUSTED" not in got["text"], got
    assert "exhausted" not in got["text"].lower(), got
    # The device is still serving.
    st, _ = http(s, "GET", "/api/status")
    assert st == 200


def test_a_non_json_reply_is_survivable(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/malformed")
    st, chat = ask(s)
    got = await_reply(s, chat["turn"])
    assert got["actions"] == [], got
    st, _ = http(s, "GET", "/api/status")
    assert st == 200


def test_an_oversized_reply_does_not_reboot_or_grow_the_device(qemu, stub):
    """200 KB of answer through a device whose text sink is 2 KB.

    The property is not "it truncates" — it is that the DEVICE does not care how
    large the answer was. The reply is streamed through a 512-byte chunk that is
    reused, so a body a hundred times the buffer costs the buffer.
    """
    s = booted(qemu)
    boot_lines = len(s.lines())
    point_at(s, stub, "/huge")
    for _ in range(3):
        st, chat = ask(s)
        assert st == 202, chat
        await_reply(s, chat["turn"], timeout=90)
    reboots = [ln for ln in s.lines()[boot_lines:] if "phase-1 safety core started" in ln]
    assert not reboots, f"the device REBOOTED on an oversized reply: {reboots}"
    st, _ = http(s, "GET", "/api/status")
    assert st == 200


# ---------------------------------------------------------------------------
# A generated workout has to become real intervals.
# ---------------------------------------------------------------------------


def test_a_generated_workout_lands_through_the_existing_program_path(qemu, stub):
    s = armed(qemu)
    point_at(s, stub, "/generate")
    st, chat = ask(s, "give me a hill workout")
    got = await_reply(s, chat["turn"], timeout=90)

    assert any("workout ready" in a["result"] for a in got["actions"]), got

    st, prog = http(s, "GET", "/api/program")
    assert st == 200
    assert prog["program"]["name"] == "Stub Hills", prog
    assert len(prog["program"]["intervals"]) == 3, prog
    # LOADED, NOT STARTED — the Pi's `generate_workout` does not start either,
    # and a belt that starts because a sentence was ambiguous is not a thing
    # this device will do.
    assert prog["running"] is False, prog

    # It is a REAL program: start it and the belt follows.
    st, body = http(s, "POST", "/api/program/start")
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(b"[hmph:", timeout=60)

    # And it went into history through the SAME writer every other load uses —
    # with the description the model asked for as its prompt, so the lobby entry
    # says where the workout came from.
    st, hist = http(s, "GET", "/api/programs/history")
    assert st == 200, hist
    entry = next((h for h in hist if h["program"]["name"] == "Stub Hills"), None)
    assert entry is not None, hist
    assert entry["prompt"] == "hills", entry


# The coach task's stack must keep this much FREE after its deepest QEMU path.
# QEMU's stub is plain HTTP; on hardware the same call is HTTPS, and the
# mbedtls client handshake (certificate parse + bundle verify) sits underneath
# `post` where QEMU's lwip path sits. Measured statically from the hw image,
# that handshake is ~3.5 KB deeper than the plain-HTTP path, plus a level-1
# interrupt frame on top: 4096 is that reserve, not a guess at a margin.
COACH_STACK_FLOOR = 4096
STACK_LINE = re.compile(r"coach: task stack low-water (\d+) bytes free of (\d+)")


def coach_stack_low_water(s) -> int:
    s.wait_log(STACK_LINE.pattern, timeout=60)
    seen = [int(m.group(1)) for ln in s.lines() if (m := STACK_LINE.search(ln))]
    assert seen, "the coach task never reported its stack"
    return min(seen)


def test_the_coach_task_keeps_stack_headroom_on_its_deepest_path(qemu, stub, record_property):
    """A coach-task stack overflow REBOOTS the device, which drops the relay
    mid-run. It was seen once in the generation scenario under load. The
    deepest path the guest can drive is a chat turn whose tool call generates
    a workout: the chat round trip, the generation round trip, parse_program,
    the history write, and the first publish (which lazily creates its mutex).
    Measured, not inferred: the task reports its own watermark."""
    s = armed(qemu)
    point_at(s, stub, "/generate")
    st, chat = ask(s, "give me a hill workout")
    assert st == 202, chat
    got = await_reply(s, chat["turn"], timeout=90)
    assert any("workout ready" in a["result"] for a in got["actions"]), got
    free = coach_stack_low_water(s)
    # In the junit report, so a passing run still states the number.
    record_property("coach_stack_free_bytes", free)
    assert free >= COACH_STACK_FLOOR, (
        f"coach task stack low-water {free} B free, floor {COACH_STACK_FLOOR} B"
    )


def test_coach_start_reports_safety_refusal_without_committing_running(qemu, stub):
    s = armed(qemu)
    st, loaded = http(s, "POST", "/api/program/load", json.loads(PROGRAM_JSON))
    assert st == 200 and loaded["running"] is False, loaded
    s.cmd_ok("QT tread 0")
    point_at(s, stub, "/start-workout")

    st, chat = ask(s, "start it")
    assert st == 202, chat
    got = await_reply(s, chat["turn"], timeout=90)
    assert any("refused" in a["result"] for a in got["actions"]), got
    st, state = http(s, "GET", "/api/program")
    assert st == 200 and state["running"] is False, state
    s.stop_pacer()


def test_coach_resume_uses_the_same_successful_transaction_as_http(qemu, stub):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", json.loads(PROGRAM_JSON))
    assert st == 200 and body["running"] is True, body
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is True, body
    point_at(s, stub, "/resume-program")

    st, chat = ask(s, "resume it")
    assert st == 202, chat
    got = await_reply(s, chat["turn"], timeout=90)
    assert got["actions"] and "resumed" in got["actions"][0]["result"], got
    st, state = http(s, "GET", "/api/program")
    assert st == 200 and state["running"] is True and state["paused"] is False, state
    s.stop_pacer()


def test_coach_skip_while_paused_repositions_without_driving_the_belt(qemu, stub):
    """Sweep H2, coach half: `skip_interval` on a PAUSED workout moves the
    cursor and leaves the belt at zero. Before the fix it commanded interval
    B's 4.0 mph while the program still reported paused."""
    s = armed(qemu)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    st, body = http(s, "POST", "/api/program/pause")
    assert st == 200 and body["paused"] is True, body
    s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=len(s.tx_bytes()))
    tx0 = len(s.tx_bytes())
    point_at(s, stub, "/skip-interval")

    st, chat = ask(s, "next interval")
    assert st == 202, chat
    got = await_reply(s, chat["turn"], timeout=90)
    assert got["actions"] and "skipped" in got["actions"][0]["result"], got
    st, state = http(s, "GET", "/api/program")
    assert st == 200 and state["current_interval"] == 1, state
    assert state["running"] is True and state["paused"] is True, state
    st, belt = http(s, "GET", "/api/status")
    assert st == 200 and belt["speed"] == 0.0, f"coach skip while paused moved the belt: {belt}"
    assert b"[hmph:190]" not in s.tx_bytes()[tx0:], "4.0 mph reached the motor while paused"
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_a_workout_truncated_by_the_token_limit_is_salvaged_or_refused(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/generate-truncated")
    st, chat = ask(s, "give me a hill workout")
    got = await_reply(s, chat["turn"], timeout=90)

    st, prog = http(s, "GET", "/api/program")
    assert st == 200
    loaded = prog.get("program")
    if loaded is None:
        # Refused: acceptable, and it must SAY so rather than silently doing
        # nothing.
        assert any("could use" in a["result"] for a in got["actions"]), got
        return
    # Salvaged: every interval that survived must be a COMPLETE one, and the
    # partial one must be gone rather than guessed at.
    assert loaded["intervals"], loaded
    for iv in loaded["intervals"]:
        assert 0 <= iv["speed"] <= 12.0, iv
        assert 0 <= iv["incline"] <= 15.0, iv
        assert iv["duration"] >= 10, iv


# ---------------------------------------------------------------------------
# The key is a per-device secret.
# ---------------------------------------------------------------------------

FAKE_KEY = "NOT-A-REAL-KEY-0123456789abcdef"


def test_the_key_is_never_echoed_logged_or_returned(qemu, stub):
    s = booted(qemu)
    boot_lines = len(s.lines())

    st, body = http(s, "POST", "/api/coach/key", {"key": FAKE_KEY})
    assert st == 200 and body["ok"] is True, body
    assert FAKE_KEY not in json.dumps(body), body

    st, body = http(s, "GET", "/api/coach")
    assert st == 200 and body["configured"] is True, body
    # WHETHER, NEVER WHAT.
    assert FAKE_KEY not in json.dumps(body), body

    st, body = http(s, "GET", "/api/chat")
    assert FAKE_KEY not in json.dumps(body), body

    # Not on the console either — not whole, and not as a prefix.
    console = "\n".join(s.lines()[boot_lines:])
    assert FAKE_KEY not in console, console
    assert FAKE_KEY[:12] not in console, console


def test_the_key_is_never_sent_to_an_unpinned_endpoint(qemu, stub):
    """The exfiltration path that a configurable endpoint would otherwise be.

    `POST /api/coach/url` is unauthenticated, like every endpoint on this
    device. Without the pinning rule, anyone on the LAN could point the device
    at their own server and collect the key on the next message.
    """
    s = booted(qemu)
    http(s, "POST", "/api/coach/key", {"key": FAKE_KEY})
    point_at(s, stub, "/plain")

    st, chat = ask(s)
    await_reply(s, chat["turn"])

    reqs = stub.requests_to("/plain")
    assert reqs, "the device never called the stub"
    for r in reqs:
        assert "x-goog-api-key" not in r["headers"], r["headers"]
        assert FAKE_KEY.encode() not in r["body"], "the key was in the request BODY"
        # And nowhere in the raw header block either, under any name.
        joined = " ".join(f"{k}: {v}" for k, v in r["headers"].items())
        assert FAKE_KEY not in joined, joined


def test_the_request_carries_the_prompt_the_history_and_no_timestamp(qemu, stub):
    """The device has NO RTC and NO SNTP. It must not invent a clock."""
    s = booted(qemu)
    point_at(s, stub, "/plain")

    st, chat = ask(s, "first message")
    await_reply(s, chat["turn"])
    st, chat = ask(s, "second message")
    await_reply(s, chat["turn"])

    reqs = stub.requests_to("/plain")
    assert len(reqs) == 2, reqs
    second = json.loads(reqs[1]["body"])

    # The conversation is carried, oldest first, with the pending message last.
    texts = [p["text"] for c in second["contents"] for p in c["parts"]]
    assert texts[-1] == "second message", texts
    assert "first message" in texts, texts

    # The system instruction says what the device cannot do.
    sysi = second["systemInstruction"]["parts"][0]["text"]
    assert "NO CLOCK" in sysi.upper(), sysi
    assert "Right now: belt" in sysi, sysi

    # TEN tools, and none of them is the Pi's SQL surface.
    names = [d["name"] for t in second["tools"] for d in t["functionDeclarations"]]
    assert "query_workout_data" not in names, names
    assert "set_speed" in names and "generate_workout" in names, names
    assert "load_workout" in names, names


def test_the_coach_is_told_the_interval_and_the_time_left(qemu, stub):
    """Gap #42: the Pi tells Gemini the interval's NAME and the time remaining
    (and the heart rate, which needs a strap QEMU does not have; its wording
    is a host test in coach_core). This device used to give the index and the
    elapsed time only."""
    s = armed(qemu)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    point_at(s, stub, "/plain")
    st, chat = ask(s, "how long is left?")
    await_reply(s, chat["turn"])
    sent = json.loads(stub.requests_to("/plain")[0]["body"])
    sysi = sent["systemInstruction"]["parts"][0]["text"]
    assert "on interval 1 of 2 (A)" in sysi, sysi
    assert "s left in this interval" in sysi, sysi
    assert re.search(r"\b\d+s left in the workout\.", sysi), sysi
    assert "heart rate" not in sysi, "no strap, so no heart rate is claimed"
    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_a_second_message_while_busy_is_refused_rather_than_queued(qemu, stub):
    """ONE turn in flight, by construction.

    A queue would make memory a function of how fast somebody types, and a queue
    of stale questions answered minutes later is worse than a refusal.
    """
    s = booted(qemu)
    point_at(s, stub, "/slow")
    st, first = ask(s, "one")
    assert st == 202, first
    st, second = ask(s, "two")
    assert st == 429, (st, second)
    assert second["actions"] == [], second
    await_reply(s, first["turn"], timeout=SLOW_SECONDS + 60)
    # And afterwards the coach is available again.
    st, third = ask(s, "three")
    assert st == 202, third


def test_the_history_window_is_capped(qemu, stub):
    """`coach_core::hist::TURNS` = 6 entries — three exchanges. Resident memory
    must not be a function of how long somebody has been talking."""
    s = booted(qemu)
    point_at(s, stub, "/plain")
    for i in range(8):
        st, chat = ask(s, f"message number {i}")
        assert st == 202, chat
        await_reply(s, chat["turn"], timeout=90)

    last = json.loads(stub.requests_to("/plain")[-1]["body"])
    # 6 remembered turns + the pending user message.
    assert len(last["contents"]) <= 7, len(last["contents"])
    texts = [p["text"] for c in last["contents"] for p in c["parts"]]
    assert "message number 0" not in texts, texts
    assert "message number 7" in texts, texts


def test_the_coach_endpoints_answer_before_a_key_is_configured(qemu):
    """A 404 reads to a client as much older firmware; an honest sentence reads
    as the truth. Same rule the HRM routes follow on a build with no radio."""
    s = booted(qemu)
    st, body = http(s, "GET", "/api/coach")
    assert st == 200 and body["configured"] is False, body
    assert body["endpoint_pinned"] is True, body

    st, body = http(s, "POST", "/api/chat", {"message": "hello"})
    assert st == 200, (st, body)
    assert body["actions"] == [], body
    assert "not set up" in body["text"], body


# ---------------------------------------------------------------------------
# The live push. The app feeds its whole running screen from `/ws`, so an
# answer that only exists behind a poll is an answer most clients never see.
# ---------------------------------------------------------------------------


def test_the_answer_is_pushed_down_ws_exactly_once(qemu, stub):
    s = booted(qemu)
    point_at(s, stub, "/plain")
    with wsc.WsClient(s) as ws:
        hello = ws.frame(timeout=20)
        assert hello == {"type": "connection", "connected": True}, hello

        st, chat = ask(s, "how am I doing?")
        assert st == 202, chat
        frames = ws.collect(12)

    coach = [f for f in frames if f.get("type") == "coach"]
    assert coach, f"no coach frame in {sorted({f.get('type') for f in frames})}"
    assert coach[0]["text"] == "Nice work, keep going.", coach[0]
    assert coach[0]["turn"] == chat["turn"], coach[0]
    # EXACTLY ONCE. status/program/session are STATE and are re-sent every tick
    # so a client that connected late catches up; a coach reply is an EVENT, and
    # repeating it would grow the app's transcript by an identical line a second
    # forever and spend the single worker's send budget on nothing.
    assert len(coach) == 1, f"the coach frame was pushed {len(coach)} times"


def test_a_client_that_arrives_after_the_answer_still_receives_it(qemu, stub):
    """The other half of "once", and the reason it is not simply "once".

    The pushed-turn counter only advances when a frame is actually SENT, and
    `push_frames` returns early when no socket is open — so an answer that
    landed while nobody was listening is still waiting for the first client to
    arrive. Without this the app would have to poll after every reconnect to
    find out whether it had missed anything.
    """
    s = booted(qemu)
    point_at(s, stub, "/plain")
    st, chat = ask(s, "nobody is listening yet")
    assert st == 202, chat
    got = await_reply(s, chat["turn"])  # completes with no WS client attached
    assert got["text"], got

    with wsc.WsClient(s) as ws:
        ws.frame(timeout=20)  # the connection greeting
        frames = ws.collect(8)
    coach = [f for f in frames if f.get("type") == "coach"]
    assert coach, "a client that connected after the answer never saw it"
    assert coach[0]["turn"] == chat["turn"], coach[0]
    assert coach[0]["pending"] is False, coach[0]
