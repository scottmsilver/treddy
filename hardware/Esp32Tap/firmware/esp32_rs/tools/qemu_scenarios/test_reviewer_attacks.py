"""SECOND-PASS adversarial review — attacks the existing suite does not make.

Every test here states the SAFE behaviour as its assertion. A failure is a
claim about the device, reproducible with the command in the docstring.
Nothing here retries, sleeps for a guest fact, or loosens a bound.
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10

WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_2 = b"[hmph:C8]"  # 2.00 mph
WIRE_0 = b"[hmph:0]"
WIRE_INC_5 = b"[inc:A]"  # 5.0% = 10 half-percent units
WIRE_INC_0 = b"[inc:0]"

ENTRY_SEQUENCE = [
    "command_zero",
    "configure_inverted_uart",
    "verify_physical_idle_low",
    "tx_enable_on",
    "wait_entry_gap",
    "relay_cmd_on",
    "feedback_candidate",
    "feedback_emulate_stable",
]

ROUTE_SOURCE_FILES = (
    "http.rs", "api.rs", "program.rs", "profile.rs", "records.rs", "hrm.rs", "coach.rs", "debug.rs", "gpx.rs",
)
BODY_READER_ROUTES = {
    # Wildcard registrations need branch-level coverage too: a route can have
    # a legitimate body on its valid shape while an invalid suffix/id returns
    # before reaching that reader. Attack C names those early-return branches.
    ("POST", "/api/speed"),
    ("POST", "/api/incline"),
    ("POST", "/api/program/load"),
    ("POST", "/api/program/start"),
    ("POST", "/api/program/extend"),
    ("POST", "/api/program/adjust-duration"),
    ("POST", "/api/program/quick-start"),
    ("POST", "/api/profile/select"),
    ("PUT", "/api/user"),
    ("PUT", "/api/profiles/*"),
    ("POST", "/api/workouts"),
    ("PUT", "/api/workouts/*"),
    ("POST", "/api/hrm/select"),
    ("POST", "/api/tool"),
    ("POST", "/api/emulate"),
    ("POST", "/api/proxy"),
    ("POST", "/api/device-log"),
    ("POST", "/api/gpx/upload"),
}
IMMEDIATE_DECLINE_ROUTES = {
    # App compatibility and offboarded-coach endpoints intentionally return
    # their existing/501 payload while shutting the read side without consuming
    # unsupported input.
    ("POST", "/api/profiles"),
    ("POST", "/api/profile/guest"),
    ("POST", "/api/profile/guest/convert"),
    ("POST", "/api/profiles/*"),
    ("DELETE", "/api/profiles/*"),
    ("POST", "/api/chat"),
    ("POST", "/api/coach/key"),
    ("POST", "/api/coach/url"),
    ("POST", "/api/voice/extract-intent"),
    ("POST", "/api/program/generate"),
}
BODYLESS_ROUTES = {
    ("GET", "/"),
    ("GET", "/ws"),
    ("GET", "/api/status"),
    ("GET", "/api/program"),
    ("POST", "/api/program/stop"),
    ("POST", "/api/program/pause"),
    ("POST", "/api/program/skip"),
    ("POST", "/api/program/prev"),
    ("POST", "/api/reset"),
    ("GET", "/api/profiles"),
    ("GET", "/api/profile/active"),
    ("GET", "/api/user"),
    ("GET", "/api/programs/history"),
    ("GET", "/api/workouts"),
    ("GET", "/api/runs"),
    ("POST", "/api/programs/history/*"),
    ("POST", "/api/workouts/*"),
    ("DELETE", "/api/workouts/*"),
    ("GET", "/api/hrm"),
    ("POST", "/api/hrm/forget"),
    ("POST", "/api/hrm/scan"),
    ("GET", "/api/chat"),
    ("GET", "/api/coach"),
    ("GET", "/api/config"),
    ("GET", "/api/log"),
    ("GET", "/api/session"),
}


def assert_http_route_body_policy_is_complete():
    """Every registered route must opt into exactly one request-body policy."""
    net = HERE.parents[1] / "esp32tap" / "src" / "net"
    tuple_route = re.compile(
        r'\(\s*c"([^"]+)",\s*sys::http_method_HTTP_(GET|POST|PUT|DELETE),'
        r"\s*[A-Za-z_][A-Za-z0-9_]*",
        re.S,
    )
    struct_route = re.compile(
        r'uri:\s*c"([^"]+)"\.as_ptr\(\),\s*'
        r"method:\s*sys::http_method_HTTP_(GET|POST|PUT|DELETE),\s*"
        r"handler:\s*Some\(",
        re.S,
    )
    registered = set()
    for name in ROUTE_SOURCE_FILES:
        source = (net / name).read_text()
        registered.update((m.group(2), m.group(1)) for m in tuple_route.finditer(source))
        registered.update((m.group(2), m.group(1)) for m in struct_route.finditer(source))

    policies = (BODY_READER_ROUTES, IMMEDIATE_DECLINE_ROUTES, BODYLESS_ROUTES)
    assert all(a.isdisjoint(b) for i, a in enumerate(policies) for b in policies[i + 1 :])
    inventoried = set().union(*policies)
    assert registered == inventoried, {
        "registered_without_policy": sorted(registered - inventoried),
        "stale_policy": sorted(inventoried - registered),
    }


def test_http_route_body_policy_is_complete():
    assert_http_route_body_policy_is_complete()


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
    return s


def status(s):
    st, body = http(s, "GET", "/api/status")
    assert st == 200, body
    return body


def program(s):
    st, body = http(s, "GET", "/api/program")
    assert st == 200, body
    return body


def wait_program(s, predicate, what: str, timeout: float = 90.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = program(s)
        if predicate(last):
            return last
        time.sleep(0.2)
    raise AssertionError(f"never observed {what}; last state was {last!r}")


def wait_guest_time_delta(s, delta_us: int, timeout: float):
    """Wait on the controller's direct monotonic timestamp from QTSTATE."""
    start = s.state()["t_us"]
    last = start
    deadline = time.monotonic() + timeout
    while last - start < delta_us:
        if time.monotonic() > deadline:
            raise AssertionError(
                f"guest monotonic advanced only {last - start}us; wanted {delta_us}us"
            )
        time.sleep(0.05)
        last = s.state()["t_us"]
    return start, last


def assert_proxy_fault_stop(s):
    belt = status(s)
    assert belt["mode"] == "proxy", belt
    assert belt["relay"] is False, belt
    # The COMMANDED motion: in Proxy `speed`/`incline` are the motor's report
    # (null here, nothing decoded).
    assert belt["emu_speed_mph"] == 0.0, belt
    assert belt["emu_incline"] == 0.0, belt
    assert belt["fault"] is True, belt

    hardware = s.state()
    assert hardware["mode"] == "PROXY", hardware
    assert hardware["relay"] == 0 and hardware["io_relay"] == 0, hardware
    assert hardware["tx"] == 0 and hardware["io_tx"] == 0, hardware
    assert hardware["speed"] == 0 and hardware["incline"] == 0, hardware
    assert hardware["fault"] == 1, hardware


def inject_relay_feedback_fault(s):
    """Pin K1 to Bypass while Emulating and observe the fail-closed result."""
    assert http(s, "POST", "/api/speed", {"value": 3.0})[0] == 200
    s.wait_tx_contains(WIRE_3, timeout=60)
    idx0 = s.audit_events()[-1][0] + 1
    s.cmd_ok("QT k1 bypass")
    fault_idx = s.wait_audit("emergency:relay_feedback_invalid", since=idx0, timeout=30)
    assert_proxy_fault_stop(s)
    return fault_idx


def wait_for_qualified_bypass(s):
    """Restore the relay model, then give Bypass a measured guest-time hold."""
    s.cmd_ok("QT k1 auto")
    frame_from = s.audit_events()[-1][0] + 1
    wait_guest_time_delta(s, 1_000_000, timeout=60)
    s.wait_audit("complete_console_frame", since=frame_from, timeout=15)


# ---------------------------------------------------------------------------
# ATTACK A — A MANUAL COMMAND PERSISTS WITHOUT CLIENT TRAFFIC.
#
# `SafetyController::acquire` gives a non-Executor transport
# `LeaseExpiry::Manual(now + MANUAL_LEASE_US)` = 4 s, renewed only by an
# ACCEPTED `command_motion` or by `heartbeat()`. The owner decision for bd
# precor-9_3x-3yk (2026-11-28, after the first run on the real treadmill): the
# device renews the HTTP owner's lease every second WHILE AT LEAST ONE /ws
# CLIENT IS CONNECTED (net/session.rs -> control::keep_http_lease). The app
# holds /ws open for as long as it runs, so a user who set a speed and started
# walking keeps the belt; an app that goes away entirely stops it within the
# 4 s lease. On the treadmill, the version without that renewal ran 1.0 mph
# for ~4.5 s and dropped to Proxy.
#
# repro: env -C tools/qemu_scenarios python3 -m pytest \
#          test_reviewer_attacks.py -k test_a_ -q -s
# ---------------------------------------------------------------------------


def test_a_manual_speed_survives_ten_seconds_while_the_app_is_connected(qemu):
    s = armed(qemu)
    with wsc.WsClient(s) as ws:
        hello = ws.frame(timeout=20)
        assert hello == {"type": "connection", "connected": True}, hello
        st, body = http(s, "POST", "/api/speed", {"value": 3.0})
        assert st == 200, body
        s.wait_tx_contains(WIRE_3, timeout=60)
        assert status(s)["mode"] == "emulate"
        n0 = len(s.audit_events())

        # Do NOTHING for ten seconds but stay connected, exactly as the app
        # does while a user walks: no further request.
        t0 = time.monotonic()
        ws.collect(10)

        after = status(s)
        events = [t for _, t in s.audit_events()[n0:] if t != "complete_console_frame"]
        expired = [e for e in events if "lease_expired" in e]
        print(f"\nATTACK A: {time.monotonic()-t0:.1f}s connected -> status={after}")
        print(f"          audit(non-frame): {events[:40]}")
        assert not expired, (
            "the belt was emergency-stopped by the 4 s manual lease with the app still "
            f"connected: {expired}; status={after}"
        )
        assert after["mode"] == "emulate", after
        assert after["speed"] == 3.0, after
        assert after["relay"] is True, after
    s.stop_pacer()


def test_a_with_no_app_connected_the_lease_still_stops_the_belt(qemu):
    # The deadman half of the same decision: renewal is tied to a connected
    # app, not unconditional. No /ws client, no renewal, and the belt stops
    # within the lease. It is HELD at zero in emulate rather than handed back
    # to the console's own stale setpoint (safety sweep H4).
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    assert status(s)["mode"] == "emulate"
    n0 = len(s.audit_events())

    # Eight seconds of the GUEST clock, the one that drives the lease: twice
    # the 4 s lease, and nothing renews it.
    t0 = time.monotonic()
    guest_start, guest_end = wait_guest_time_delta(s, 8_000_000, timeout=90)
    assert guest_end - guest_start >= 8_000_000

    after = status(s)
    events = [t for _, t in s.audit_events()[n0:] if t != "complete_console_frame"]
    print(f"\nATTACK A': 8 guest seconds ({time.monotonic()-t0:.1f}s wall) with no app -> status={after}")
    print(f"           audit(non-frame): {events[:40]}")
    assert "hold_zero:lease_expired" in events, events
    assert after["mode"] == "emulate", after
    assert after["relay"] is True, after
    assert after["speed"] == 0.0, after
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK B — STOP MUST STOP.
#
# Stop is one public contract regardless of who owns the belt: command BOTH
# axes to zero, put those zeros on the motor wire, release ownership, and HOLD
# the belt at zero in emulate (safety sweep H4: handing K1 back to the console
# would restart the belt at the console's stale setpoint). This exercises the
# easy-to-miss manual case where ProgramState itself has no running plan to
# stop.
#
# repro: ...::test_b_program_stop_zeroes_a_manually_commanded_belt -q -s
# ---------------------------------------------------------------------------


def test_b_program_stop_zeroes_a_manually_commanded_belt(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    st, body = http(s, "POST", "/api/incline", {"value": 5.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_INC_5, timeout=30)

    audit_from = s.audit_events()[-1][0] + 1
    tx_from = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    # The Stop, or the 4 s manual lease if it ran out first: either way HELD.
    s.wait_audit("hold_zero:", since=audit_from, timeout=45, prefix=True)
    s.wait_tx_contains(WIRE_0, timeout=20, offset=tx_from)
    s.wait_tx_contains(WIRE_INC_0, timeout=20, offset=tx_from)
    after = status(s)
    print(f"\nATTACK B: after /api/program/stop -> {after}")
    assert after["speed"] == 0.0 and after["incline"] == 0.0, after
    assert after["mode"] == "emulate" and after["relay"] is True, after
    hardware = s.state()
    assert hardware["mode"] == "EMULATING", hardware
    assert hardware["relay"] == 1 and hardware["tx"] == 1, hardware
    assert hardware["io_relay"] == 1 and hardware["io_tx"] == 1, hardware
    assert hardware["speed"] == 0 and hardware["incline"] == 0, hardware
    s.assert_no_audit(lambda t: t.startswith("relay_cmd_off"), since=audit_from, label="after Stop")
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK C — ADMISSION IS NOT UNIVERSAL.
#
# Program stop/pause/skip/prev, stored-program/workout load, and HRM actions
# have no request-body contract. Profile select DOES carry `{"id":...}`, but
# this single-profile implementation used to ignore rather than drain it. If a
# handler answers without consuming or explicitly rejecting its declared body,
# IDF purges the unread bytes on the sole HTTP worker.
#
# One byte followed by silence is not the attack: IDF's per-receive timeout
# ends that connection after about a second. This client sends one byte every
# 400 ms, before each timeout, while a DIFFERENT client presses Stop. Each
# bodyless route must bound that abuse without changing its empty-body API.
#
# repro: ...::test_c_an_unread_declared_body_cannot_park_the_worker -q -s
# ---------------------------------------------------------------------------


def test_c_an_unread_declared_body_cannot_park_the_worker(qemu):
    assert_http_route_body_policy_is_complete()
    s = armed(qemu)

    def probe_stop(timeout=8):
        t0 = time.monotonic()
        try:
            http(s, "POST", "/api/program/stop", timeout=timeout)
            return time.monotonic() - t0, "ok"
        except Exception as e:  # noqa: BLE001
            return time.monotonic() - t0, repr(e)

    base, r0 = probe_stop()
    assert r0 == "ok", r0
    assert http(s, "POST", "/api/speed", {"value": 3.0})[0] == 200
    s.wait_tx_contains(WIRE_3, timeout=60)

    periodic_body_cases = (
        ("POST", "/api/profile/select", 1_000_000, 0.4, "profile select oversized"),
        ("POST", "/api/program/stop", 1_000_000, 0.4, "program stop"),
        ("POST", "/api/program/pause", 1_000_000, 0.4, "program pause"),
        ("POST", "/api/program/skip", 1_000_000, 0.4, "program skip"),
        ("POST", "/api/program/prev", 1_000_000, 0.4, "program prev"),
        ("POST", "/api/programs/history/missing/load", 1_000_000, 0.4, "history load"),
        ("POST", "/api/programs/history/missing/resume", 1_000_000, 0.4, "history resume"),
        ("POST", "/api/workouts/missing/load", 1_000_000, 0.4, "workout load"),
        ("GET", "/api/status", 1_000_000, 0.4, "representative GET"),
        ("DELETE", "/api/workouts/missing", 1_000_000, 0.4, "workout delete"),
        ("PUT", "/api/profiles/non-local", 1_000_000, 0.4, "unknown profile update"),
        (
            "PUT",
            "/api/workouts/missing/invalid-suffix",
            1_000_000,
            0.4,
            "invalid workout update suffix",
        ),
        ("POST", "/api/workouts", 1_000_000, 0.4, "workout oversized rejection"),
        # Let the first records receive time out, then refresh IDF's unread
        # body purge. This reaches read_slot_body's short-read exit rather than
        # its size refusal.
        ("POST", "/api/workouts", 128, 1.3, "workout short delivery"),
        # Already uses respond_and_close; kept in the inventory so that working
        # reference cannot silently regress while the other routes converge.
        ("POST", "/api/hrm/forget", 1_000_000, 0.4, "HRM forget"),
        ("POST", "/api/hrm/scan", 1_000_000, 0.4, "HRM scan"),
        ("POST", "/api/chat", 1_000_000, 0.4, "offboarded chat 501"),
    )
    outcomes = []
    for method, path, declared, first_periodic, label in periodic_body_cases:
        raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=10)
        tls = httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")
        stopped = threading.Event()
        sender_errors = []

        def keep_each_receive_alive():
            next_send = time.monotonic() + first_periodic
            while not stopped.wait(max(0.0, next_send - time.monotonic())):
                try:
                    tls.sendall(b"X")
                except (OSError, ssl.SSLError) as e:
                    sender_errors.append(repr(e))
                    return
                next_send += 0.4

        try:
            tls.sendall(
                f"{method} {path} HTTP/1.1\r\nHost: x\r\n"
                f"Content-Length: {declared}\r\n\r\nX".encode()
            )
            sender = threading.Thread(target=keep_each_receive_alive, daemon=True)
            sender.start()
            held, result = probe_stop()
            outcomes.append((label, held, result, list(sender_errors)))
        finally:
            stopped.set()
            try:
                tls.close()
            except (OSError, ssl.SSLError):
                pass
            if "sender" in locals():
                sender.join(timeout=2)
                del sender

        assert result == "ok", (
            f"{label} let an unread declared body make Stop unreachable: {result}; "
            f"sender={sender_errors}"
        )
        assert held < base + 3.0, (
            f"{label} let a periodic-body peer park the sole HTTP worker for "
            f"{held:.1f}s (Stop baseline {base:.1f}s)"
        )

    print(f"\nATTACK C: timeout-refreshing dribbler outcomes={outcomes}")
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK D — CONSOLE TAKEOVER MUST STICK.
#
# A physical console button press emergency-stops and drops to PROXY
# (`emergency:console_takeover`). The safety loss must also become a sticky
# program pause. Otherwise, at the next interval boundary the executor can
# mint a fresh generation, re-acquire the free lease and re-enter emulate —
# taking the belt back from the human who just grabbed it.
#
# Two minimum-duration 10-second intervals put two boundaries inside the
# 25-second guest-time observation window.
#
# repro: ...::test_d_console_takeover_is_not_undone_by_the_running_program -q -s
# ---------------------------------------------------------------------------


def test_d_console_takeover_is_not_undone_by_the_running_program(qemu):
    s = armed(qemu)
    workout = {
        "name": "Takeover",
        "intervals": [
            {"name": "A", "duration": 10, "speed": 3.0, "incline": 0},
            {"name": "B", "duration": 10, "speed": 4.0, "incline": 0},
            {"name": "C", "duration": 600, "speed": 5.0, "incline": 0},
        ],
    }
    st, body = http(s, "POST", "/api/program/start", workout)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    ev = s.audit_events()
    idx0 = ev[-1][0] if ev else 0
    # Console button press: hmph 0 -> 2.0 mph at unchanged cadence.
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    takeover_idx = s.wait_audit("emergency:console_takeover", since=idx0, timeout=15)
    # Baseline at the takeover event itself, before waiting for the executor's
    # paused observation; otherwise a one-tick reacquisition can hide inside
    # the observation wait.
    tx0 = len(s.tx_bytes())
    took = status(s)
    assert took["mode"] == "proxy" and took["relay"] is False, took

    # The executor observes the loss on its next 1 s iteration. It must keep
    # the workout loaded/running for explicit Resume, but pause its clock at
    # the exact interval position where control was lost.
    paused = wait_program(
        s,
        lambda p: p["running"] is True and p["paused"] is True,
        "safety pause",
        timeout=15,
    )
    held = (
        paused["current_interval"],
        paused["interval_elapsed"],
        paused["total_elapsed"],
    )
    # Observe 25 s of GUEST time — more than two complete 10 s intervals,
    # even though QEMU wall time is elastic. Poll throughout so a forbidden
    # audit event cannot roll out of the fixed-size ring under console traffic.
    takeover_t_us = s.state()["t_us"]
    observed_t_us = takeover_t_us
    deadline = time.monotonic() + 180
    next_audit = takeover_idx + 1
    observed_events = [(takeover_idx, "emergency:console_takeover")]
    samples = []
    sampled_second = -1
    forbidden = []
    reclaimed = None
    while observed_t_us - takeover_t_us < 25_000_000:
        st = status(s)
        if st["mode"] != "proxy" or st["relay"] is not False:
            reclaimed = st
            break
        hw = s.state()
        observed_t_us = hw["t_us"]
        guest_second = hw["t_us"] // 1_000_000
        if guest_second > sampled_second:
            sampled_second = guest_second
            p = program(s)
            samples.append(
                (
                    guest_second,
                    st["mode"],
                    st["relay"],
                    p["paused"],
                    p["current_interval"],
                    p["interval_elapsed"],
                    p["total_elapsed"],
                )
            )
        for idx, text in s.audit_events():
            if idx >= next_audit:
                next_audit = idx + 1
                if text != "complete_console_frame":
                    observed_events.append((idx, text))
                if text.startswith("lease_acquired:EXECUTOR") or text == "relay_cmd_on":
                    forbidden.append((idx, text))
        if time.monotonic() > deadline:
            raise AssertionError("guest did not advance 25 s while observing console takeover")
        time.sleep(0.2)

    after = program(s)
    assert observed_t_us - takeover_t_us >= 25_000_000
    post_takeover_wire = s.tx_bytes()[tx0:]
    nonzero_motor = [
        token
        for token in re.findall(rb"\[hmph:([0-9A-F]+)\]", post_takeover_wire)
        if int(token, 16) != 0
    ]
    print(f"\nATTACK D: reclaimed={reclaimed}")
    print(f"          program={after}")
    print(f"          forbidden audit={forbidden}")
    print(f"          nonzero motor frames={nonzero_motor}")
    print(f"          indexed audit={observed_events}")
    print(f"          guest samples={samples}")
    print(f"          guest monotonic delta_us={observed_t_us - takeover_t_us}")
    assert reclaimed is None, f"the running program took the belt back: {reclaimed}"
    assert after["running"] is True and after["paused"] is True, after
    assert (
        after["current_interval"],
        after["interval_elapsed"],
        after["total_elapsed"],
    ) == held, (
        f"safety-paused program advanced: {held} -> "
        f"{(after['current_interval'], after['interval_elapsed'], after['total_elapsed'])}"
    )
    assert not forbidden, f"executor reacquired control after takeover: {forbidden}"
    assert not nonzero_motor, f"nonzero motor frames after takeover: {nonzero_motor}"

    # Restoring healthy console intent is still insufficient by itself. The
    # one user action below is the explicit Resume (pause is a toggle), and it
    # must continue from the exact safety-paused position.
    s.set_pacer_payload(synth.console_cycle_bytes(0, 0))
    frame_from = s.audit_events()[-1][0] + 1
    s.wait_audit("complete_console_frame", since=frame_from, timeout=15)
    entry_from = s.audit_events()[-1][0] + 1
    tx1 = len(s.tx_bytes())
    st, resumed = http(s, "POST", "/api/program/pause")
    assert st == 200 and resumed["paused"] is False, resumed
    assert (
        resumed["current_interval"],
        resumed["interval_elapsed"],
        resumed["total_elapsed"],
    ) == held, (
        f"explicit Resume changed the held position: {held} -> "
        f"{(resumed['current_interval'], resumed['interval_elapsed'], resumed['total_elapsed'])}"
    )
    s.wait_audit_sequence(ENTRY_SEQUENCE, since=entry_from, timeout=45)
    requested_speed = workout["intervals"][held[0]]["speed"]
    requested_wire = f"[hmph:{int(requested_speed * 100):X}]".encode()
    assert requested_wire != WIRE_0
    s.wait_tx_contains(requested_wire, timeout=45, offset=tx1)
    resumed_belt = status(s)
    assert resumed_belt["mode"] == "emulate" and resumed_belt["relay"] is True, resumed_belt
    assert resumed_belt["speed"] == requested_speed, resumed_belt
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK E — IS A LATCHED FAULT PERMANENT, AND IS IT LATCHED FOR NOTHING?
#
# Before bd precor-9_3x-3yk: an ordinary 4 s lease expiry was followed by
# `proxy_feedback_invalid` (the contacts had not released by the time the mode
# was already PROXY), which latched a fault that NOTHING cleared, so one
# ordinary event disabled the belt until a power cycle. Reproduced on the real
# treadmill, Rev E board 1, 2026-11-28.
#
# The owner-approved contract change: a non-BYPASS feedback inside the 50 ms
# release settle window after an emergency stop does not latch
# (`proxy_feedback_settling`); past the window it latches as before, so a
# welded contact is still caught. `clear_fault` (reached by POST /api/reset)
# clears a latch only in PROXY, outside the window, with the contacts OBSERVED
# at rest.
#
# ONE recovery path (the merge of the 3yk design with the earlier
# health-gated recovery-entry draft): POST /api/reset is the only
# acknowledgement. A motion command, Start or Resume never clears a latch, and
# the clear also needs a qualified bypass run observed after the release and
# a healthy machine (TREAD_OK, a fresh console, an idle-low TX line). Clearing
# never moves the belt; the next command enters emulate the ordinary way.
#
# repro: env -C tools/qemu_scenarios python3 -m pytest \
#          test_reviewer_attacks.py -k test_e_ -q -s
# ---------------------------------------------------------------------------


def test_e_a_lease_expiry_does_not_latch_a_fault(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    idx0 = s.audit_events()[-1][0]

    wait_guest_time_delta(s, 6_000_000, timeout=90)  # no app: the 4 s lease expires
    after = status(s)
    events = [t for i, t in s.audit_events() if i > idx0 and t != "complete_console_frame"]
    print(f"\nATTACK E-A: status={after}\n            audit(non-frame)={events[:30]}")
    # Since safety sweep H4 the expiry HOLDS the belt at zero with K1 closed.
    assert "hold_zero:lease_expired" in events, events
    assert "proxy_feedback_invalid" not in events, events
    assert after["fault"] is False, after

    # And the belt can be driven again straight away, exactly as the app would.
    tx0 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_2, timeout=20, offset=tx0)
    s.stop_pacer()


def test_e_a_console_takeover_release_does_not_latch_a_fault(qemu):
    """The 3yk regression on the release path that is still a NORMAL relay
    release after the hand-back hold: a console press while emulating opens
    K1 (`emergency:console_takeover`). The release-settle window must not
    false-latch `proxy_feedback_invalid` on that ordinary release."""
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    idx0 = s.audit_events()[-1][0]

    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))  # the human presses 2.0
    s.wait_audit("emergency:console_takeover", since=idx0 + 1, timeout=30)
    wait_guest_time_delta(s, 3_000_000, timeout=90)  # past the release settle
    after = status(s)
    events = [t for i, t in s.audit_events() if i > idx0 and t != "complete_console_frame"]
    print(f"\nATTACK E-A2: status={after}\n             audit(non-frame)={events[:30]}")
    assert after["mode"] == "proxy" and after["relay"] is False, after
    assert "proxy_feedback_invalid" not in events, events
    assert after["fault"] is False, after
    s.stop_pacer()


def test_e_b_a_welded_relay_stays_latched_until_it_releases_then_reset_clears_it(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    s.cmd_ok("QT k1 stuck")  # the contacts weld where they are: energised

    # A console press releases K1 (a lease expiry now HOLDS the belt with K1
    # closed, safety sweep H4, so it no longer exercises a release): the relay
    # is commanded off but stays closed.
    idx0 = s.audit_events()[-1][0] + 1
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", since=idx0, timeout=30)
    s.wait_audit("proxy_feedback_invalid", since=idx0, timeout=30)
    latched = status(s)
    assert latched["fault"] is True, latched
    assert "proxy_feedback_invalid" in [t for _, t in s.audit_events()], "a weld must still latch"

    st, body = http(s, "POST", "/api/reset")
    print(f"\nATTACK E-B: reset while welded -> {st} {body}")
    assert st == 409, (st, body)
    assert status(s)["fault"] is True

    s.cmd_ok("QT k1 auto")  # the contacts release
    # Past the 50 ms settle window, with a bypass run long enough to qualify.
    wait_guest_time_delta(s, 500_000, timeout=60)
    st, body = http(s, "POST", "/api/reset")
    print(f"            reset once released -> {st} {body}")
    assert st == 200 and body.get("ok") is True, (st, body)
    assert status(s)["fault"] is False
    assert "fault_cleared" in [t for _, t in s.audit_events()]

    tx0 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_2, timeout=20, offset=tx0)  # after the reset the belt drives again
    s.stop_pacer()


def test_e_c_a_motion_command_never_acknowledges_a_latched_fault(qemu):
    s = armed(qemu)
    fault_idx = inject_relay_feedback_fault(s)
    wait_for_qualified_bypass(s)
    assert_proxy_fault_stop(s)

    # Every physical prerequisite is restored, and a fresh positive speed is
    # still refused: it is a command, not an acknowledgement.
    request_from = s.audit_events()[-1][0] + 1
    tx0 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    print(f"\nATTACK E-C: speed against a latch -> {st} {body}")
    assert st == 409 and body["ok"] is False, (st, body)
    s.wait_audit("entry_rejected:fault_latched", since=request_from, timeout=15)
    assert_proxy_fault_stop(s)
    s.assert_no_audit(
        lambda text: text == "fault_cleared" or text == "relay_cmd_on",
        since=fault_idx + 1,
        label="before the explicit reset",
    )
    assert WIRE_2 not in s.tx_bytes()[tx0:]

    # The reset clears the latch and moves nothing.
    reset_from = s.audit_events()[-1][0] + 1
    st, body = http(s, "POST", "/api/reset")
    assert st == 200 and body.get("ok") is True, (st, body)
    s.wait_audit("fault_cleared", since=reset_from, timeout=15)
    cleared = status(s)
    assert cleared["fault"] is False, cleared
    assert cleared["mode"] == "proxy" and cleared["relay"] is False, cleared
    s.assert_no_audit(
        lambda text: text == "relay_cmd_on",
        since=reset_from,
        label="a reset that only clears",
    )

    # The next command enters emulate through the complete normal choreography.
    entry_from = s.audit_events()[-1][0] + 1
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200 and body["ok"] is True, (st, body)
    s.wait_audit_sequence(ENTRY_SEQUENCE, since=entry_from, timeout=45)
    s.wait_tx_contains(WIRE_2, timeout=45, offset=tx0)
    after = status(s)
    assert after["mode"] == "emulate" and after["relay"] is True, after
    assert after["speed"] == 2.0 and after["fault"] is False, after
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK F — AN UNHEALTHY RESET NEVER CLEARS THE LATCH.
#
# A reset is an attempt, not a reset button. With the contacts proven at rest
# but TREAD_OK held low, every POST /api/reset must answer 409, keep the bridge
# in Proxy at zero with relay/TX off, and leave the original relay-feedback
# fault latched. Once TREAD_OK is restored the same request clears it.
# ---------------------------------------------------------------------------


def test_f_unhealthy_resets_keep_the_fault_latched(qemu):
    s = armed(qemu)
    fault_idx = inject_relay_feedback_fault(s)
    tx0 = len(s.tx_bytes())
    wait_for_qualified_bypass(s)
    s.cmd_ok("QT tread 0")

    rejected = []
    for attempt in range(3):
        request_from = s.audit_events()[-1][0] + 1
        st, body = http(s, "POST", "/api/reset")
        rejected.append((st, body))
        assert st == 409 and body["ok"] is False, (attempt, st, body)
        s.wait_audit("fault_clear_refused:tread_not_ok", since=request_from, timeout=15)
        assert_proxy_fault_stop(s)

    s.assert_no_audit(
        lambda text: text == "fault_cleared" or text == "relay_cmd_on",
        since=fault_idx + 1,
        label="across unhealthy resets",
    )
    assert WIRE_2 not in s.tx_bytes()[tx0:]
    print(f"\nATTACK F: rejected resets={rejected}")

    s.cmd_ok("QT tread 1")
    reset_from = s.audit_events()[-1][0] + 1
    st, body = http(s, "POST", "/api/reset")
    assert st == 200 and body.get("ok") is True, (st, body)
    s.wait_audit("fault_cleared", since=reset_from, timeout=15)
    assert status(s)["fault"] is False
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK G — INCLINE CONVERSION IS TOTAL AND REJECTION IS ATOMIC.
#
# The edge converts parsed hundredths to half-percent units with total `/ 50`
# arithmetic, then leaves range enforcement to the safety controller. A
# rejected extreme value must be atomic: 409, unchanged status, and no wire
# frame carrying any newly derived incline.
#
# repro: ...::test_g_incline_conversion_does_not_wrap -q -s
# ---------------------------------------------------------------------------


def test_g_incline_conversion_does_not_wrap(qemu):
    s = armed(qemu)
    assert http(s, "POST", "/api/speed", {"value": 3.0})[0] == 200
    s.wait_tx_contains(WIRE_3, timeout=60)
    assert http(s, "POST", "/api/incline", {"value": 5.0})[0] == 200
    s.wait_tx_contains(WIRE_INC_5, timeout=30)
    before = status(s)

    tx_from = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/incline", {"value": -21474835.98})
    after = status(s)
    wait_guest_time_delta(s, 1_000_000, timeout=60)
    post_rejection = s.tx_bytes()[tx_from:]
    incline_tokens = re.findall(rb"\[inc:([0-9A-F]+)\]", post_rejection)
    print(f"\nATTACK G: reply={st} body={body}")
    print(f"          before={before['incline']}  after={after['incline']}")
    print(f"          post-rejection incline wire={incline_tokens}")
    assert st == 409, (st, body)
    assert after["incline"] == before["incline"], (before, after)
    assert incline_tokens, "no post-rejection motor cycle was captured"
    assert set(incline_tokens) == {b"A"}, (
        f"rejected incline changed the motor wire: {incline_tokens}"
    )
    s.stop_pacer()
