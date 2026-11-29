"""SECOND-PASS adversarial review — attacks the existing suite does not make.

Every test here states the SAFE behaviour as its assertion. A failure is a
claim about the device, reproducible with the command in the docstring.
Nothing here retries, sleeps for a guest fact, or loosens a bound.
"""

from __future__ import annotations

import json
import socket
import ssl
import sys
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


# ---------------------------------------------------------------------------
# ATTACK A — THE MANUAL LEASE DEADMAN.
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
    # within the lease.
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    assert status(s)["mode"] == "emulate"
    n0 = len(s.audit_events())

    time.sleep(8.0)

    after = status(s)
    events = [t for _, t in s.audit_events()[n0:] if t != "complete_console_frame"]
    print(f"\nATTACK A': 8 s with no app -> status={after}")
    print(f"           audit(non-frame): {events[:40]}")
    assert any("lease_expired" in e for e in events), events
    assert after["mode"] == "proxy", after
    assert after["relay"] is False, after
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK B — STOP MUST STOP.
#
# `python/server.py::_apply_stop` unconditionally does `_hw_set_speed(0)` /
# `_hw_set_incline(0)` whether or not a program was running. Here
# `POST /api/program/stop` drives `ProgramState::stop()`'s plan (empty when no
# program is loaded) and then `control::release(Surface::Executor)`, which is a
# no-op when the EXECUTOR does not hold the lease. A belt commanded manually is
# owned by `Surface::Http`, so nothing touches it.
#
# The Android `emergencyStop()` fires setSpeed(0) alongside stopProgram(), but
# the running screen's plain Stop calls `stopProgram()` ALONE
# (TreadmillViewModel.kt:518).
#
# repro: ...::test_b_program_stop_zeroes_a_manually_commanded_belt -q -s
# ---------------------------------------------------------------------------


def test_b_program_stop_zeroes_a_manually_commanded_belt(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200, body
    after = status(s)
    print(f"\nATTACK B: after /api/program/stop -> {after}")
    assert after["speed"] == 0.0, "STOP left the belt commanded at a nonzero speed: " f"{after}"
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK C — ADMISSION IS NOT UNIVERSAL.
#
# `net/api.rs` claims "Every body-bearing endpoint calls `reqbudget::admit()`
# first". Six POST routes never read a body and never admit one:
# /api/program/{stop,pause,skip,prev} and /api/profile/select. IDF must then
# PURGE the undeclared-but-declared body itself, on the single httpd worker,
# before the connection can be reused or closed.
#
# So: declare a 1 MB body on /api/program/stop, send one byte, and never send
# another. Measure how long a DIFFERENT client waits for GET /api/status.
#
# repro: ...::test_c_an_unread_declared_body_cannot_park_the_worker -q -s
# ---------------------------------------------------------------------------


def test_c_an_unread_declared_body_cannot_park_the_worker(qemu):
    s = armed(qemu)

    def probe():
        t0 = time.monotonic()
        try:
            http(s, "GET", "/api/status", timeout=30)
            return time.monotonic() - t0, "ok"
        except Exception as e:  # noqa: BLE001
            return time.monotonic() - t0, repr(e)

    base, r0 = probe()
    assert r0 == "ok", r0

    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=10)
    tls = httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")
    try:
        tls.sendall(b"POST /api/program/stop HTTP/1.1\r\nHost: x\r\n" b"Content-Length: 1000000\r\n\r\nX")
        held, r1 = probe()
        print(f"\nATTACK C: baseline={base:.2f}s  with 1MB-declared dribbler={held:.2f}s ({r1})")
    finally:
        try:
            tls.close()
        except (OSError, ssl.SSLError):
            pass

    assert r1 == "ok", f"an unread declared body made the server unreachable: {r1}"
    assert held < base + 3.0, (
        f"one client declaring a body nobody reads parked the single httpd "
        f"worker for {held:.1f}s (baseline {base:.1f}s) — the Stop button is on "
        "this worker"
    )
    s.stop_pacer()


# ---------------------------------------------------------------------------
# ATTACK D — CONSOLE TAKEOVER MUST STICK.
#
# A physical console button press emergency-stops and drops to PROXY
# (`emergency:console_takeover`). But `ProgramState` knows nothing about it and
# keeps running; at the next interval boundary the executor calls
# `control::command`, `hold_lease` sees `controller.owner() != Some(id)`, mints
# a FRESH generation, re-acquires the free lease and re-enters emulate — taking
# the belt back from the human who just grabbed it.
#
# Two 6-second intervals make the boundary arrive inside the test.
#
# repro: ...::test_d_console_takeover_is_not_undone_by_the_running_program -q -s
# ---------------------------------------------------------------------------


def test_d_console_takeover_is_not_undone_by_the_running_program(qemu):
    s = armed(qemu)
    prog = {
        "name": "Takeover",
        "intervals": [
            {"name": "A", "duration": 6, "speed": 3.0, "incline": 0},
            {"name": "B", "duration": 6, "speed": 4.0, "incline": 0},
            {"name": "C", "duration": 600, "speed": 5.0, "incline": 0},
        ],
    }
    st, body = http(s, "POST", "/api/program/start", prog)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    ev = s.audit_events()
    n0 = len(ev)
    idx0 = ev[-1][0] if ev else 0
    # Console button press: hmph 0 -> 2.0 mph at unchanged cadence.
    s.set_pacer_payload(synth.console_cycle_bytes(20, 0))
    s.wait_audit("emergency:console_takeover", since=idx0, timeout=15)
    took = status(s)
    assert took["mode"] == "proxy" and took["relay"] is False, took

    # The human now owns the belt. Watch for 20 s — long enough for two
    # interval boundaries of the still-"running" program.
    t0 = time.monotonic()
    reclaimed = None
    while time.monotonic() - t0 < 20.0:
        st = status(s)
        if st["mode"] != "proxy" or st["relay"] is not False:
            reclaimed = (round(time.monotonic() - t0, 1), st)
            break
        time.sleep(0.5)

    events = [t for _, t in s.audit_events()[n0:]]
    print(f"\nATTACK D: reclaimed={reclaimed}")
    print(f"          audit: {events[:40]}")
    assert reclaimed is None, (
        "the running program took the belt BACK from the physical console "
        f"{reclaimed[0]}s after the takeover: {reclaimed[1]}"
    )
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
# repro: env -C tools/qemu_scenarios python3 -m pytest \
#          test_reviewer_attacks.py -k test_e_ -q -s
# ---------------------------------------------------------------------------


def test_e_a_lease_expiry_does_not_latch_a_fault(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    idx0 = s.audit_events()[-1][0]

    time.sleep(6.0)  # no app connected: the 4 s manual lease expires
    after = status(s)
    events = [t for i, t in s.audit_events() if i > idx0 and t != "complete_console_frame"]
    print(f"\nATTACK E-A: status={after}\n            audit(non-frame)={events[:30]}")
    assert any("lease_expired" in e for e in events), events
    assert "proxy_feedback_invalid" not in events, events
    assert after["fault"] is False, after

    # And the belt can be driven again straight away, exactly as the app would.
    tx0 = len(s.tx_bytes())
    st, body = http(s, "POST", "/api/speed", {"value": 2.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_2, timeout=20, offset=tx0)
    s.stop_pacer()


def test_e_b_a_welded_relay_stays_latched_until_it_releases_then_reset_clears_it(qemu):
    s = armed(qemu)
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    s.cmd_ok("QT k1 stuck")  # the contacts weld where they are: energised

    time.sleep(6.0)  # the lease expires; the relay is commanded off but stays closed
    latched = status(s)
    assert latched["fault"] is True, latched
    assert "proxy_feedback_invalid" in [t for _, t in s.audit_events()], "a weld must still latch"

    st, body = http(s, "POST", "/api/reset")
    print(f"\nATTACK E-B: reset while welded -> {st} {body}")
    assert st == 409, (st, body)
    assert status(s)["fault"] is True

    s.cmd_ok("QT k1 auto")  # the contacts release
    time.sleep(0.5)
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


# ---------------------------------------------------------------------------
# ATTACK F — determinism of the lease-expiry fault latch. Three runs.
# An intermittent here would be worse than a hard failure.
# ---------------------------------------------------------------------------


def test_f_lease_expiry_fault_latch_is_deterministic(qemu):
    outcomes = []
    for _ in range(3):
        s = armed(qemu)
        assert http(s, "POST", "/api/speed", {"value": 3.0})[0] == 200
        s.wait_tx_contains(WIRE_3, timeout=60)
        time.sleep(6.0)
        st = status(s)
        ev = [t for _, t in s.audit_events() if t not in ("complete_console_frame",)]
        outcomes.append(
            (st["mode"], st["fault"], "emergency:lease_expired" in ev, "proxy_feedback_invalid" in ev)
        )
        s.stop_pacer()
    print(f"\nATTACK F: (mode, fault, lease_expired, proxy_feedback_invalid) x3 = {outcomes}")
    assert len(set(outcomes)) == 1, f"NON-DETERMINISTIC outcome across 3 runs: {outcomes}"


# ---------------------------------------------------------------------------
# ATTACK G — INTEGER OVERFLOW IN THE INCLINE CONVERSION.
#
# `net/api.rs::motion_handler` does `InclineHalfPct::new(hundredths * 2 / 100)`.
# `parse_value_hundredths` bounds `hundredths` to +-i32::MAX, so `* 2` overflows
# i32. `[profile.release]` in esp32tap/Cargo.toml sets no `overflow-checks`, so
# release wraps (and a build that ever turned them ON would PANIC -> abort ->
# reboot -> relay drop mid-run).
#
# -21474835.98 -> hundredths = -2147483598 -> *2 wraps to +100 -> /100 = 1 ->
# 0.5% incline. A request asking for a wildly out-of-range NEGATIVE incline is
# answered 200 and MOVES THE INCLINE, instead of being rejected 409 by the
# controller's 0..=30 half-percent clamp.
#
# repro: ...::test_g_incline_conversion_does_not_wrap -q -s
# ---------------------------------------------------------------------------


def test_g_incline_conversion_does_not_wrap(qemu):
    s = armed(qemu)
    assert http(s, "POST", "/api/speed", {"value": 3.0})[0] == 200
    s.wait_tx_contains(WIRE_3, timeout=60)
    assert http(s, "POST", "/api/incline", {"value": 5.0})[0] == 200
    before = status(s)

    st, body = http(s, "POST", "/api/incline", {"value": -21474835.98})
    after = status(s)
    print(f"\nATTACK G: reply={st} body={body}")
    print(f"          before={before['incline']}  after={after['incline']}")
    assert st == 409, (
        "an out-of-range incline was ACCEPTED after the i32 conversion wrapped: "
        f"{st} {body}; incline {before['incline']} -> {after['incline']}"
    )
    s.stop_pacer()
