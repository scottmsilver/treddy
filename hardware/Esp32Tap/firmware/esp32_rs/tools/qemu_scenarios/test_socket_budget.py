"""Two app clients and one more share the device, and Stop lands from either (critic A3).

The Android app holds three sessions: its `/ws` and two kept-alive REST lanes
(`REST_LANES = 2`). A phone and a tablet are six; one more client (an avatar
fetch, `ship_check`) is seven. With `max_open_sockets = 4` the second device's
sessions could only get in by the reaper evicting the first device's idle
lanes, every second, so each app's next request (Stop included) paid a fresh
TLS handshake behind a reaper tick.

Simulated here exactly as the app holds them: per app one WebSocket plus two
persistent TLS sessions that each carry several requests. Asserted about the
DEVICE: every session stays open and answers, both WebSockets keep pushing,
Stop on either app's pooled lane and on a brand-new connection is answered
within the bound with the belt moving, and the heap each session costs at rest.
"""

from __future__ import annotations

import contextlib
import json
import re
import socket
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

ESP32_RS = HERE.parents[1]
# The table size, read from the one constant that sets it (net/http.rs), so
# this test cannot silently describe a different device than the one it boots.
MAX_SESSIONS = int(
    re.search(r"pub const MAX_SESSIONS: usize = (\d+);",
              (ESP32_RS / "esp32tap" / "src" / "net" / "http.rs").read_text()).group(1)
)
APPS = 2
REST_LANES = 2  # kotlin AppModule: the app's kept-alive REST connections
PACER_INTERVAL = 0.10
WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_0 = b"[hmph:0]"
PROGRAM = {
    "name": "Two apps",
    "intervals": [{"name": "A", "duration": 600, "speed": 3.0, "incline": 0}],
}
# Same bound as test_socket_reaping.py: one phase budget or one reaper tick
# plus a second of idleness, with margin. A pooled lane needs neither.
STOP_BOUND_S = 6.0
# What one idle TLS session may hold, measured with QT heap. A REGRESSION
# bound: dynamic mbedtls buffers keep a session at rest to its context and
# transform (measured 3,730 B a session, 26,112 B for the seven, QEMU,
# 2026-11-29); a fixed 16 KB receive buffer per session would blow through it.
PER_SESSION_AT_REST_BYTES = 6 * 1024
_HEAP_RE = re.compile(r"QTOK heap free=(\d+)")


def heap(s) -> int:
    return int(_HEAP_RE.search(s.cmd_ok("QT heap", timeout=20)).group(1))


def tls_session(s, timeout=30):
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=timeout)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")


def call(tls, method, path, body=None):
    """One HTTP/1.1 keep-alive request on an open session -> (status, body)."""
    data = b"" if body is None else json.dumps(body).encode()
    head = f"{method} {path} HTTP/1.1\r\nHost: esp32tap\r\nContent-Length: {len(data)}\r\n"
    if body is not None:
        head += "Content-Type: application/json\r\n"
    tls.sendall(head.encode() + b"\r\n" + data)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = tls.recv(4096)
        if not chunk:
            raise ConnectionError(f"the device closed this session before answering {method} {path}")
        buf += chunk
    head_b, rest = buf.split(b"\r\n\r\n", 1)
    length = 0
    for line in head_b.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            length = int(v.strip())
    while len(rest) < length:
        chunk = tls.recv(4096)
        if not chunk:
            raise ConnectionError("closed mid-body")
        rest += chunk
    status = int(head_b.split(b" ", 2)[1])
    return status, json.loads(rest) if rest else {}


def armed_and_moving(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    st, body = httpc.request(s, "POST", "/api/program/start", PROGRAM, 20)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    return s


def timed(fn):
    t0 = time.monotonic()
    out = fn()
    return time.monotonic() - t0, out


def test_two_apps_and_one_more_client_are_all_served_and_stop_lands_from_either(qemu):
    # No precondition on MAX_SESSIONS: what the device does with the sessions
    # is the assertion (with 4 it evicted app A's lanes to admit app B).
    print(f"A3 MAX_SESSIONS={MAX_SESSIONS}")
    s = armed_and_moving(qemu)
    with contextlib.ExitStack() as stack:
        free0 = heap(s)
        curve = [("boot", free0)]
        apps = []
        for name in "AB":
            ws = stack.enter_context(wsc.WsClient(s))
            lanes = []
            for k in range(REST_LANES):
                t = tls_session(s)
                stack.callback(t.close)
                st, status = call(t, "GET", "/api/status")
                assert st == 200 and "speed" in status, status
                lanes.append(t)
                curve.append((f"{name}.lane{k}", heap(s)))
            apps.append((name, ws, lanes))
        extra = tls_session(s)
        stack.callback(extra.close)
        assert call(extra, "GET", "/api/status")[0] == 200
        free_all = heap(s)
        curve.append(("all", free_all))
        opened = APPS * (1 + REST_LANES) + 1
        per_session = (free0 - free_all) / opened
        print(f"A3 heap: {curve}; {opened} sessions at rest cost {free0 - free_all} B, "
              f"{per_session:.0f} B each")

        # Let several reaper ticks pass (1 s each, 1 s of idleness evicts on a
        # full table). Guest time, not host time.
        mark = s.line_count()
        s.wait_guest_uptime_delta(5, timeout=120)
        # Every session is still the one it was, and still answers.
        for name, _ws, lanes in apps:
            for k, t in enumerate(lanes):
                try:
                    st, status = call(t, "GET", "/api/status")
                except (ConnectionError, OSError) as e:
                    raise AssertionError(f"app {name}'s pooled lane {k} was closed: {e}") from e
                assert st == 200 and status["speed"] > 0, status
        assert call(extra, "GET", "/api/status")[0] == 200
        evicted = [ln for ln in s.lines()[mark:] if "closing idle session" in ln]
        assert not evicted, f"the device evicted sessions to fit two apps: {evicted}"
        for name, ws, _lanes in apps:
            frames = ws.collect(2.5)
            assert any(f.get("type") == "status" for f in frames), f"app {name}'s /ws stopped: {frames}"

        # Stop from app B's pooled lane, then from app A's, belt moving each time.
        for name, _ws, lanes in (apps[1], apps[0]):
            tx0 = len(s.tx_bytes())
            dt, (st, _) = timed(lambda: call(lanes[0], "POST", "/api/program/stop"))
            print(f"A3 Stop from app {name}'s lane: {dt:.2f}s -> {st}")
            assert st == 200 and dt < STOP_BOUND_S, (name, st, dt)
            s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)
            st, body = call(lanes[1], "POST", "/api/program/start", PROGRAM)
            assert st == 200 and body["running"] is True, body
            s.wait_tx_contains(WIRE_3, timeout=60, offset=tx0)

        # And from a brand-new connection: the slot the reaper keeps free.
        tx0 = len(s.tx_bytes())
        dt, (st, _) = timed(lambda: httpc.request(s, "POST", "/api/program/stop", None, 20))
        print(f"A3 Stop on a new connection with {opened} sessions open: {dt:.2f}s -> {st}")
        assert st == 200 and dt < STOP_BOUND_S, (st, dt)
        s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)

        assert per_session <= PER_SESSION_AT_REST_BYTES, (
            f"an idle TLS session holds {per_session:.0f} B (bound {PER_SESSION_AT_REST_BYTES}): {curve}"
        )
    s.stop_pacer()


def test_short_of_heap_an_idle_rest_lane_is_shed_so_a_new_stop_lands(qemu):
    """Integration (WP-I2 x the board's heap). HEAP, NOT THE TABLE, runs out
    first: board 1 has ~30 KB free after BLE (893bb68), a session at rest
    holds ~3.7 KB and a handshake needs ~12 KB on top, so two apps' six
    sessions leave no room for the handshake a Stop on a NEW connection needs,
    with the table still showing free slots. `QT heap_leave` stands in for that
    heap. The reaper must then treat the table as full and shed idle REST lanes
    (never a /ws) until a handshake fits (`reqbudget::conn::reap_capacity`)."""
    s = armed_and_moving(qemu)
    with contextlib.ExitStack() as stack:
        apps = []
        for name in "AB":
            ws = stack.enter_context(wsc.WsClient(s))
            for _ in range(REST_LANES):
                t = tls_session(s)
                stack.callback(t.close)
                assert call(t, "GET", "/api/status")[0] == 200
            apps.append((name, ws))
        free = heap(s)
        # Below the 24 KB a new session needs, above the ~10 KB at which QEMU's
        # emulated EMAC can no longer allocate receive buffers (measured: the
        # whole network stack, not just TLS, starves there).
        line = s.cmd_ok(f"QT heap_leave {13 * 1024}", timeout=30)
        print(f"A3 heap: {free} B free with two apps; {line}")
        assert int(re.search(r"free=(\d+)", line).group(1)) < 15 * 1024, line
        mark = s.line_count()
        s.wait_guest_uptime_delta(5, timeout=120)  # one lane shed a tick; three are needed

        tx0 = len(s.tx_bytes())
        dt, (st, _) = timed(lambda: httpc.request(s, "POST", "/api/program/stop", None, 20))
        print(f"A3 Stop on a new connection short of heap: {dt:.2f}s -> {st}")
        assert st == 200 and dt < STOP_BOUND_S, (st, dt)
        s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)
        shed = [ln for ln in s.lines()[mark:] if "closing idle session" in ln]
        assert shed, "short of heap, the reaper shed nothing"
        for name, ws in apps:
            frames = ws.collect(2.5)
            assert any(f.get("type") == "status" for f in frames), f"app {name}'s /ws was shed: {frames}"
        s.cmd_ok("QT heap_release")
    s.stop_pacer()
