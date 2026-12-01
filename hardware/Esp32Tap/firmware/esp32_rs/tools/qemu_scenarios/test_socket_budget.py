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
import ssl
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
        # The reaper (a lane a tick) or admission itself (bd 2ge4/t18x: lane
        # after lane before the Stop's handshake) made the room.
        shed = [ln for ln in s.lines()[mark:] if "closing idle session" in ln or "tls: shed idle session" in ln]
        assert shed, "short of heap, nothing was shed"
        for name, ws in apps:
            frames = ws.collect(2.5)
            assert any(f.get("type") == "status" for f in frames), f"app {name}'s /ws was shed: {frames}"
        s.cmd_ok("QT heap_release")
    s.stop_pacer()


# ---------------------------------------------------------------------------
# Bead rjlb: two apps, a coach turn and a Stop on a new connection, in the
# BOARD's heap rather than QEMU's.
# ---------------------------------------------------------------------------

REPO = ESP32_RS.parents[3]
APP_MODULE = REPO / "kotlin/app/src/main/java/com/precor/treadmill/di/AppModule.kt"


def app_rest_lanes() -> int:
    """The Android app's pooled REST sessions, read from the constant that sets
    them (kotlin AppModule.REST_LANES), so this scenario holds exactly what the
    shipped app holds. Before bead rjlb it was `MAX_CONNECTIONS_PER_DEVICE - 1`."""
    src = APP_MODULE.read_text()
    m = re.search(r"const val REST_LANES = (\d+)\b", src)
    if m:
        return int(m.group(1))
    assert re.search(r"const val REST_LANES = MAX_CONNECTIONS_PER_DEVICE - 1", src), "REST_LANES moved"
    return int(re.search(r"const val MAX_CONNECTIONS_PER_DEVICE = (\d+)", src).group(1)) - 1


# Board 1's free internal heap with BLE advertising, Wi-Fi joined and nothing
# connected: MEASURED on board 1 running dc92cbc, "heap: idle at 30 s: free
# 68152 B, largest block 31744 B" (net/heap.rs), rounded down to whole KB.
# The parts, against 893bb68's 30,324 B after advertising: main's 16 KB stack
# freed once app_main returns, the audit ring 256 -> 64 (18 KB of static RAM),
# Wi-Fi static RX 6 -> 4 and NimBLE msys_2 24 -> 12.
BOARD_IDLE_FREE_BYTES = 68_152 // 1024 * 1024
# What the coach's HTTPS call to Google holds while its reply streams in: the
# 16 KB IN record buffer (CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN, + 341 B overhead)
# and the session around it. The scenario's coach talks plain HTTP to a stub,
# so `QT heap_block` holds it for the coach, as ONE contiguous block
# (`hold_coach_block`).
COACH_TLS_BYTES = 16_384 + 341 + 3_700
# The lowest the free heap may fall while the Stop is admitted. QEMU's emulated
# EMAC stops receiving below ~10 KB free (d61a8a4); the board's Wi-Fi driver
# likewise allocates a dynamic RX buffer per frame. Below this the next frame,
# not the next handshake, is what fails.
HEAP_MARGIN_BYTES = 8 * 1024
# A failed allocation anywhere on the path: a session with no memory, mbedtls'
# dynamic buffer ("Dynamic Impl: alloc(N bytes) failed"), the coach's own
# buffers, or a handshake refused with MBEDTLS_ERR_SSL_ALLOC_FAILED (-0x7F00).
# A peer reset ("Dynamic Impl: mbedtls_ssl_fetch_input error=80") and a probe
# refused for silence (rc -26880) are not memory and are not counted.
_NO_MEMORY = ("tls: no memory", "alloc(", "has no memory", "short of memory", "rc -32512")


def no_allocation_failed(s, mark):
    failed = [ln for ln in s.lines()[mark:] if any(k in ln for k in _NO_MEMORY)]
    assert not failed, f"an allocation failed for lack of heap: {failed}"


class HeldCoach:
    """A Gemini stand-in that holds each request until released, so a coach turn
    is IN FLIGHT (its buffers held on the device) for exactly as long as the
    scenario needs, with no wall-clock sleep deciding when it lands."""

    HELD_MAX_SECONDS = 12.0  # inside the coach's 15 s per-socket timeout

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.arrived = threading.Event()
        self.release = threading.Event()
        coach = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                if n:
                    self.rfile.read(n)
                coach.arrived.set()
                coach.release.wait(timeout=HeldCoach.HELD_MAX_SECONDS)
                part = {"text": "Steady, good pace."}
                body = json.dumps(
                    {"candidates": [{"content": {"parts": [part], "role": "model"}, "finishReason": "STOP"}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://10.0.2.2:{self.httpd.server_address[1]}/held"

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def qt_strict(s, command: str, timeout: float = 20) -> str:
    """`cmd_ok`, but a QTERR answer fails at once WITH its text. `cmd_ok`
    waits for QTOK only, so a refusal read as "log pattern not seen" and a
    device that answered looked like one that never did (bd pwcl)."""
    verb = command.split()[1]
    n0 = s.line_count()
    s.cmd(command)
    line = s.wait_log(rf"QT(OK|ERR) {re.escape(verb)} ", timeout=timeout, since_line=n0)
    assert line.startswith("QTOK"), f"{command}: {line}"
    return line


def hold_coach_block(s) -> str:
    """Hold the coach's record buffer as ONE block, with the free heap it
    leaves exactly as if it had been taken in place (bd pwcl).

    Taking it straight out of the scenario's heap depended on layout luck:
    the largest free block there is 25,600 B in most runs and 19,456 B in
    some (QEMU, base 0b234ea and branch alike), and 20,425 B does not fit the
    second. So the ballast is let go, the block taken from the open heap,
    and the ballast taken again down to the free heap the block alone would
    have left. The bytes held, and so every assertion after, are unchanged."""
    target = heap(s) - COACH_TLS_BYTES
    s.cmd_ok("QT heap_release", timeout=20)
    block = qt_strict(s, f"QT heap_block {COACH_TLS_BYTES}")
    # heap_leave stops within its 1 KB step ABOVE what it is asked for, so it
    # is asked for 1 KB less: never lighter than taking the block in place.
    leave = s.cmd_ok(f"QT heap_leave {target - 1024}", timeout=30)
    left = int(re.search(r"free=(\d+)", leave).group(1))
    assert left <= target, f"the ballast could not be taken back: {leave} (target {target})"
    return f"{block}; {leave}"


def coach_turn_in_flight(s, coach) -> int:
    coach.arrived.clear()
    coach.release.clear()
    st, chat = httpc.request(s, "POST", "/api/chat", {"message": "how am I doing?"}, 20)
    assert st == 202, chat
    assert coach.arrived.wait(timeout=30), "the coach never reached its endpoint"
    return chat["turn"]


def coach_turn_lands(s, coach, turn):
    coach.release.set()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        _st, body = httpc.request(s, "GET", "/api/chat", None, 20)
        if body.get("turn") == turn and body.get("pending") is False:
            assert "Steady" in json.dumps(body), f"the coach turn did not get its reply: {body}"
            return
        time.sleep(0.25)
    raise AssertionError(f"coach turn {turn} never landed")


def stop_on_a_new_connection(s, label):
    tx0 = len(s.tx_bytes())
    s.cmd_ok("QT heap_watch start", timeout=20)
    dt, (st, _) = timed(lambda: httpc.request(s, "POST", "/api/program/stop", None, 20))
    low = int(re.search(r"lowest=(\d+)", s.cmd_ok("QT heap_watch stop", timeout=20)).group(1))
    print(f"rjlb {label}: Stop on a new connection {dt:.2f}s -> {st}; lowest free {low} B")
    assert st == 200 and dt < STOP_BOUND_S, (label, st, dt)
    s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)
    return low


def test_two_apps_a_coach_turn_and_a_stop_on_a_new_connection_fit_the_boards_heap(qemu):
    """The heap budget, end to end (bead rjlb). QEMU's ~130 KB is held down to
    the board's idle figure; then two Android apps hold what the shipped app
    holds (a /ws and `REST_LANES` pooled sessions each), a coach turn is in
    flight, and a Stop arrives on a NEW connection, twice: while the coach waits
    on the model, and while its reply streams in. Each time the Stop must be
    admitted with no allocation failing anywhere. While the coach waits (most
    of a turn) no session may be shed and HEAP_MARGIN_BYTES must stay
    untouched; while its reply streams in, the reaper may shed idle REST lanes."""
    lanes_per_app = app_rest_lanes()
    coach = HeldCoach()
    s = armed_and_moving(qemu)
    try:
        st, body = httpc.request(s, "POST", "/api/coach/url", {"url": coach.url}, 20)
        assert st == 200 and body["ok"] is True, body
        line = s.cmd_ok(f"QT heap_leave {BOARD_IDLE_FREE_BYTES}", timeout=30)
        print(f"rjlb board idle {BOARD_IDLE_FREE_BYTES} B; {line}")
        mark = s.line_count()
        with contextlib.ExitStack() as stack:
            apps = []
            for name in "AB":
                ws = stack.enter_context(wsc.WsClient(s))
                lanes = []
                for _ in range(lanes_per_app):
                    t = tls_session(s)
                    stack.callback(t.close)
                    assert call(t, "GET", "/api/status")[0] == 200
                    lanes.append(t)
                apps.append((name, ws, lanes))
            print(f"rjlb two apps ({2 * (1 + lanes_per_app)} sessions): {heap(s)} B free")

            # 1. The coach waiting on the model (most of a turn: seconds), its
            # job buffers and HTTP client held. Everything fits, with margin:
            # nothing fails, nothing is shed, every session still answers.
            turn = coach_turn_in_flight(s, coach)
            print(f"rjlb coach turn in flight: {heap(s)} B free")
            low_waiting = stop_on_a_new_connection(s, "coach waiting")
            coach_turn_lands(s, coach, turn)
            no_allocation_failed(s, mark)
            shed = [ln for ln in s.lines()[mark:] if "closing idle session" in ln]
            assert not shed, f"an app's session was shed to make room: {shed}"
            for name, ws, lanes in apps:
                for t in lanes:
                    assert call(t, "GET", "/api/status")[0] == 200, f"app {name}'s lane stopped answering"
                frames = ws.collect(2.5)
                assert any(f.get("type") == "status" for f in frames), f"app {name}'s /ws stopped: {frames}"
            assert low_waiting >= HEAP_MARGIN_BYTES, (
                f"the Stop's handshake left {low_waiting} B at its lowest; the margin is {HEAP_MARGIN_BYTES} B"
            )

            st, body = call(apps[0][2][0], "POST", "/api/program/start", PROGRAM)
            assert st == 200 and body["running"] is True, body
            s.wait_tx_contains(WIRE_3, timeout=60)

            # 2. The reply streaming in (the last moment of a turn), the 16 KB
            # record buffer held as well. The Stop must still be admitted with
            # no allocation failing; the reaper may shed idle REST lanes to make
            # that room (reqbudget::conn::reap_capacity), which the app reopens,
            # and never a /ws.
            mark = s.line_count()
            turn = coach_turn_in_flight(s, coach)
            print(f"rjlb {hold_coach_block(s)}")
            s.wait_guest_uptime_delta(3, timeout=120)  # reaper ticks, as a streaming reply gives them
            low_streaming = stop_on_a_new_connection(s, "coach reply streaming")
            s.cmd_ok("QT heap_release", timeout=20)
            coach_turn_lands(s, coach, turn)
            no_allocation_failed(s, mark)
            shed = [ln for ln in s.lines()[mark:] if "closing idle session" in ln]
            print(f"rjlb coach reply streaming: {len(shed)} REST lane(s) shed; lowest free {low_streaming} B")
            for name, ws, _lanes in apps:
                frames = ws.collect(2.5)
                assert any(f.get("type") == "status" for f in frames), f"app {name}'s /ws was shed: {frames}"
    finally:
        coach.close()
    s.stop_pacer()


# ---------------------------------------------------------------------------
# Bead 2ge4: heap is checked BEFORE a new session allocates anything.
#
# Board 1 (soak 0532): the router's mDNS storm pinned ~25 KB of Wi-Fi buffers,
# a handshake started anyway, and the heap fell to 348 B; the failure landed on
# whatever allocated next. The once-a-second reaper cannot see a transient, so
# `net::http::open_impl` checks first (`reqbudget::conn::admit_handshake`):
# short of heap it sheds ONE idle REST lane at once (never a /ws or a stop
# lane), else it refuses the connection before mbedtls allocates.
# ---------------------------------------------------------------------------

SHORT_OF_HEAP_REFUSED = "tls: handshake refused: short of heap"

# Where the scenarios put the heap, by the bands in reqbudget::conn
# (reserve 24 KB, floor 14 KB). Each sits a few KB inside its band: the free
# heap admission samples differs from the one `QT heap_leave` answers by up
# to ~2 KB (ws pushes and lwIP buffers between the two), and a 13 KB or 21 KB
# setting crossed a band edge in some runs (e0c57fe, a974e49).
SHORT_LEAVE_BYTES = 11 * 1024  # below the floor; above QEMU's ~10 KB EMAC starvation
TIGHT_LEAVE_BYTES = 18 * 1024  # between floor and reserve


def test_short_of_heap_with_nothing_to_shed_a_new_connection_is_refused_before_it_allocates(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    with wsc.WsClient(s) as ws:
        line = s.cmd_ok(f"QT heap_leave {SHORT_LEAVE_BYTES}", timeout=30)
        print(f"2ge4 nothing to shed: {line}")
        assert int(re.search(r"free=(\d+)", line).group(1)) < 15 * 1024, line
        mark = s.line_count()
        try:
            t = tls_session(s, timeout=15)
            with contextlib.closing(t):
                got = call(t, "GET", "/api/status")
        except (OSError, ConnectionError) as e:
            got = e
        print(f"2ge4 a new connection short of heap -> {got!r}")
        refused = [ln for ln in s.lines()[mark:] if SHORT_OF_HEAP_REFUSED in ln]
        assert refused, f"short of heap, the new connection was not refused before its handshake: {got!r}"
        no_allocation_failed(s, mark)
        s.cmd_ok("QT heap_release", timeout=20)
        # The /ws was never touched, and with the heap back a connection is served.
        frames = ws.collect(2.5)
        assert any(f.get("type") == "status" for f in frames), f"the /ws stopped: {frames}"
    assert httpc.request(s, "GET", "/api/status", None, 20)[0] == 200


def test_short_of_heap_a_new_stop_lands_and_the_stop_lane_and_the_ws_are_never_shed(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    with contextlib.ExitStack() as stack:
        ws = stack.enter_context(wsc.WsClient(s))
        # Opened FIRST, so it is the longest idle: the session a heap-short
        # reaper used to pick.
        stop_lane = tls_session(s)
        stack.callback(stop_lane.close)
        assert call(stop_lane, "POST", "/api/program/stop")[0] == 200
        rest = tls_session(s)
        stack.callback(rest.close)
        assert call(rest, "GET", "/api/status")[0] == 200
        s.wait_guest_uptime_delta(2, timeout=60)  # both idle past FULL_EVICT_IDLE_US
        # Short of a handshake, but one idle session's TLS state away from it.
        # Marked BEFORE the heap drops: the reaper may shed in the very tick
        # after it, before the QTOK reaches us (cc7b8d3 local run).
        mark = s.line_count()
        line = s.cmd_ok(f"QT heap_leave {TIGHT_LEAVE_BYTES}", timeout=30)
        print(f"2ge4 one lane short: {line}")
        assert int(re.search(r"free=(\d+)", line).group(1)) < 20 * 1024, line
        dt, (st, _) = timed(lambda: httpc.request(s, "POST", "/api/program/stop", None, 20))
        print(f"2ge4 Stop on a new connection one lane short of heap: {dt:.2f}s -> {st}")
        assert st == 200 and dt < STOP_BOUND_S, (st, dt)
        # Waited for, not snapshotted: the reaper may have shed the lane a
        # moment before the Stop arrived, and its line can reach the UART
        # reader after the Stop's answer reached us (7a53b51 / 6f4793b runs).
        try:
            shed = s.wait_log(r"closing idle session|tls: shed idle session", timeout=10, since_line=mark)
        except Exception as e:  # noqa: BLE001 - re-raised with the reason
            raise AssertionError("short of heap, nothing was shed for the new connection") from e
        print(f"2ge4 shed: {shed}")
        no_allocation_failed(s, mark)
        s.wait_guest_uptime_delta(3, timeout=60)  # reaper ticks, still short of heap
        # The stop lane survived every tick and still answers a Stop; the /ws pushes.
        assert call(stop_lane, "POST", "/api/program/stop")[0] == 200, "the stop lane was shed"
        frames = ws.collect(2.5)
        assert any(f.get("type") == "status" for f in frames), f"the /ws was shed: {frames}"
        s.cmd_ok("QT heap_release", timeout=20)


def test_short_of_heap_admission_itself_sheds_an_idle_rest_lane_and_frees_it_at_once(qemu):
    """Codex review (bd 2ge4): with the reaper paused, the ONLY thing that can
    make room is admission. It must shed the idle REST lane (not the stop lane,
    not the /ws), free its TLS state before the new handshake, and IDF must
    then tear that session down: its client sees the connection end."""
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    with contextlib.ExitStack() as stack:
        ws = stack.enter_context(wsc.WsClient(s))
        stop_lane = tls_session(s)
        stack.callback(stop_lane.close)
        assert call(stop_lane, "POST", "/api/program/stop")[0] == 200
        rest = tls_session(s)
        stack.callback(rest.close)
        assert call(rest, "GET", "/api/status")[0] == 200
        s.cmd_ok("QT reap off", timeout=20)
        stack.callback(lambda: s.cmd_ok("QT reap on", timeout=20))
        s.wait_guest_uptime_delta(2, timeout=60)  # both idle past FULL_EVICT_IDLE_US
        line = s.cmd_ok(f"QT heap_leave {TIGHT_LEAVE_BYTES}", timeout=30)
        print(f"2ge4 reaper paused, one lane short: {line}")
        assert int(re.search(r"free=(\d+)", line).group(1)) < 20 * 1024, line
        mark = s.line_count()
        st, _ = httpc.request(s, "POST", "/api/program/stop", None, 20)
        assert st == 200, st
        shed = s.wait_log(r"tls: shed idle session fd \d+ to admit fd \d+", timeout=10, since_line=mark)
        print(f"2ge4 {shed}")
        assert not [ln for ln in s.lines()[mark:] if "closing idle session" in ln], "the paused reaper ran"
        no_allocation_failed(s, mark)
        # The shed lane is gone; the stop lane and the /ws are not.
        try:
            got = call(rest, "GET", "/api/status")
        except (OSError, ConnectionError) as e:
            got = e
        assert not isinstance(got, tuple), f"the shed REST lane still answered: {got!r}"
        assert call(stop_lane, "POST", "/api/program/stop")[0] == 200, "the stop lane was shed"
        frames = ws.collect(2.5)
        assert any(f.get("type") == "status" for f in frames), f"the /ws was shed: {frames}"
        s.cmd_ok("QT heap_release", timeout=20)


# ---------------------------------------------------------------------------
# Bead q0ho: a refused connection's descriptor is closed exactly once.
#
# IDF v5.5.4: when open_fn fails, httpd_sess_new deletes the session, which
# close()s the fd (httpd_sess.c:216-222 -> httpd_sess_delete), and then
# httpd_accept_conn's exit path close()s the same fd number again
# (httpd_main.c:136-138). lwIP hands out the lowest free descriptor, so a
# socket another task opened in between is the one the second close kills.
# `QT fdsteal` opens that socket from the DISCONNECTED event, between the two.
# ---------------------------------------------------------------------------


def test_a_refused_connection_never_closes_another_tasks_socket(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    with wsc.WsClient(s) as ws:
        line = s.cmd_ok(f"QT heap_leave {SHORT_LEAVE_BYTES}", timeout=30)
        assert int(re.search(r"free=(\d+)", line).group(1)) < 15 * 1024, line
        s.cmd_ok("QT fdsteal arm", timeout=20)
        mark = s.line_count()
        try:
            t = tls_session(s, timeout=15)
            with contextlib.closing(t):
                call(t, "GET", "/api/status")
        except (OSError, ConnectionError):
            pass
        refused = s.wait_log(SHORT_OF_HEAP_REFUSED + r" \(fd (\d+)", timeout=10, since_line=mark)
        refused_fd = int(re.search(r"short of heap \(fd (\d+)", refused).group(1))
        s.cmd_ok("QT heap_release", timeout=20)
        check = s.cmd_ok("QT fdsteal check", timeout=20)
        print(f"q0ho refused fd {refused_fd}; {check}")
        m = re.search(r"dropped=(-?\d+) open_at_event=(\d) stolen=(-?\d+) port=(\d+) alive=(\d)", check)
        assert m and int(m.group(3)) >= 0, f"the disconnect hook never ran: {check}"
        # The probe ran for THIS refusal, not some other disconnect, and inside
        # the window: while the refused fd was still open (the fix: only the
        # accept path's close is left), or on that very number (the bug: the
        # first close had freed it). Anything else exercised nothing.
        assert int(m.group(1)) == refused_fd, f"the probe saw another disconnect: {check}"
        assert m.group(2) == "1" or int(m.group(3)) == refused_fd, f"the probe missed the window: {check}"
        assert m.group(5) == "1", f"the refused connection's second close took another socket: {check}"
        # The server itself is unharmed.
        frames = ws.collect(2.5)
        assert any(f.get("type") == "status" for f in frames), f"the /ws stopped: {frames}"
    assert httpc.request(s, "GET", "/api/status", None, 20)[0] == 200


# ---------------------------------------------------------------------------
# A /ws that stopped answering PINGs is closed (load test on board 1: eight
# such clients halved Stop-on-a-new-connection success and drove 86
# allocation failures). The window is read from the one constant that sets it.
# ---------------------------------------------------------------------------

_UNHEARD = re.search(r"pub const WS_UNHEARD_REAP_US: i64 = ([\d_]+);",
                     (ESP32_RS / "reqbudget" / "src" / "conn.rs").read_text())
# 15 s where the firmware has no such window yet (the RED run): the scenario
# still requires the close within that window plus 10 s.
WS_UNHEARD_REAP_S = int(_UNHEARD.group(1).replace("_", "")) / 1e6 if _UNHEARD else 15.0
MUTE_CLIENTS = 4


def closed_by_device(ws, deadline: float) -> bool:
    """Whether the device ends this /ws (CLOSE or EOF) before `deadline`
    (time.monotonic())."""
    while time.monotonic() < deadline:
        try:
            if ws.frame(timeout=max(0.05, deadline - time.monotonic())) is None:
                return True
        except TimeoutError:
            continue
        except (OSError, ConnectionError, ssl.SSLError):
            return True
    return False


_UNANSWERING_CLOSED = re.compile(r"http: closing unanswering /ws fd \d+ \((\d+) ms unheard")


def test_websockets_that_stop_answering_pings_are_closed_and_the_app_and_stop_are_not(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    free0 = heap(s)
    with contextlib.ExitStack() as stack:
        app = stack.enter_context(wsc.WsClient(s))
        mark = s.line_count()
        mutes = [stack.enter_context(wsc.WsClient(s, answer_pings=False)) for _ in range(MUTE_CLIENTS)]
        free_mutes = heap(s)
        print(f"ws reap: {free0} B free, {free_mutes} B with the app and {MUTE_CLIENTS} mute /ws")
        # Each mute client keeps READING (pushes to it succeed) and never PONGs.
        # One deadline for all of them, from when they opened.
        deadline = time.monotonic() + WS_UNHEARD_REAP_S + 10
        closed = [closed_by_device(m, deadline) for m in mutes]
        print(f"ws reap: closed by the device within {WS_UNHEARD_REAP_S + 10:.0f} s: {closed}")
        assert all(closed), f"a /ws that never answered a PING was kept open: {closed}"
        # Closed for THIS reason, after the window, not for pressure or doom.
        reasons = [int(m.group(1)) for ln in s.lines()[mark:] if (m := _UNANSWERING_CLOSED.search(ln))]
        print(f"ws reap: unheard ms at close: {reasons}")
        assert len(reasons) >= MUTE_CLIENTS and min(reasons) >= WS_UNHEARD_REAP_S * 1000, reasons
        # The app's /ws answers its PINGs: still open, and pushing NOW.
        app.collect(0.2)  # what was queued before
        frames = app.collect(2.5)
        assert any(f.get("type") == "status" for f in frames), f"the answering app's /ws stopped: {frames}"
        assert not closed_by_device(app, time.monotonic() + 2.0), "the answering app's /ws was closed"
        dt, (st, _) = timed(lambda: httpc.request(s, "POST", "/api/program/stop", None, 20))
        print(f"ws reap: Stop on a new connection {dt:.2f}s -> {st}; heap {heap(s)} B")
        assert st == 200 and dt < STOP_BOUND_S, (st, dt)
        no_allocation_failed(s, mark)


# ---------------------------------------------------------------------------
# Bead dwbn: the console carries the shim's lines (QTAUDIT, QTSTATE, QTOK) and
# the firmware's log lines; a line must never land inside another. Seen in
# stored gate logs: "QTAUDIT 664 compleW (34558) httpd_ws: ..." and
# "E (10083) opencoQTAUDIT 181 res.emac: ...". A log line split that way is a
# line wait_log never sees, and a split QTSTATE is "no QTSTATE reply".
# ---------------------------------------------------------------------------

_SPAM = re.compile(r"^QTSPAM (\d+) abcdefghijklmnopqrstuvwxyz0123456789-abcdefghijklmnopqrstuvwxyz0123456789-end$")


def test_shim_lines_and_log_lines_never_land_inside_each_other(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    mark = s.line_count()
    s.cmd("QT spam 2500")  # the shim prints for 2.5 s; meanwhile the httpd task logs
    probes = 0
    end = time.monotonic() + 2.5
    while time.monotonic() < end:
        c = socket.create_connection(("127.0.0.1", s.http_port), timeout=10)
        c.close()  # refused: the httpd task logs a "tls: handshake refused" line
        probes += 1
        time.sleep(0.01)
    done = s.wait_log(r"QTOK spam lines=(\d+)", timeout=30, since_line=mark)
    n = int(re.search(r"lines=(\d+)", done).group(1))
    time.sleep(2)
    lines = s.lines()[mark:]
    intact = [ln for ln in lines if _SPAM.match(ln)]
    mixed = [ln for ln in lines if ("QTSPAM" in ln and not _SPAM.match(ln)) or ("handshake refused" in ln and not ln.startswith("tls: handshake refused: "))]
    refused = [ln for ln in lines if ln.startswith("tls: handshake refused: ")]
    print(f"dwbn: {n} shim lines printed, {len(intact)} intact; {probes} probes, {len(refused)} intact refusals; {len(mixed)} mixed")
    for ln in mixed[:10]:
        print(f"dwbn mixed: {ln!r}")
    # Both tasks wrote DURING the spam: an intact refusal between the first and
    # last intact shim line, or the check proved nothing (codex).
    spam_at = [i for i, ln in enumerate(lines) if _SPAM.match(ln)]
    overlap = [ln for ln in lines[spam_at[0]:spam_at[-1]] if ln.startswith("tls: handshake refused: ")] if spam_at else []
    print(f"dwbn: {len(overlap)} intact refusals logged while the shim was printing")
    assert overlap, "no refusal was logged while the shim printed: the two writers never overlapped"
    assert not mixed and len(intact) == n, f"{len(mixed)} lines carry another inside them; {len(intact)} of {n} shim lines intact"


# ---------------------------------------------------------------------------
# Bead t18x: admitting a Stop short of the reserve must not take the heap the
# network driver and the apps' /ws need. Repeat runs (de89c76): admission shed
# ONE lane, reached ~15.7 KB ("tight"), admitted, and in 2 of 12 runs the
# handshake and request took the heap to ~0: the belt stopped, but the Stop's
# answer never left (EMAC "no mem for receive buffer" x18k) and the apps' /ws
# died. Every run admitted at >= 17.3 KB survived.
# ---------------------------------------------------------------------------

_RESERVE_BYTES = int(
    re.search(r"pub const HANDSHAKE_RESERVE_BYTES: u32 = (\d+) \* 1024;",
              (ESP32_RS / "reqbudget" / "src" / "conn.rs").read_text()).group(1)
) * 1024
_ADMIT_SHED = re.compile(r"tls: shed idle session fd \d+ to admit fd \d+ \(heap free \d+ -> (\d+) B\)")


def test_short_of_heap_admission_sheds_toward_the_reserve_so_the_apps_ws_survive_a_stop(qemu):
    s = armed_and_moving(qemu)
    with contextlib.ExitStack() as stack:
        apps = []
        lanes = []
        for name in "AB":
            ws = stack.enter_context(wsc.WsClient(s))
            for _ in range(REST_LANES):
                t = tls_session(s)
                stack.callback(t.close)
                assert call(t, "GET", "/api/status")[0] == 200
                lanes.append(t)
            apps.append((name, ws))
        # Admission alone decides: the reaper would shed toward the reserve
        # by itself, a lane a second, and hide what admission does.
        s.cmd_ok("QT reap off", timeout=20)
        stack.callback(lambda: s.cmd_ok("QT reap on", timeout=20))
        s.wait_guest_uptime_delta(2, timeout=60)  # every REST lane idle past FULL_EVICT_IDLE_US
        line = s.cmd_ok(f"QT heap_leave {13 * 1024}", timeout=30)
        print(f"t18x: {line}")
        mark = s.line_count()
        tx0 = len(s.tx_bytes())
        dt, (st, _) = timed(lambda: httpc.request(s, "POST", "/api/program/stop", None, 20))
        print(f"t18x: Stop on a new connection {dt:.2f}s -> {st}")
        assert st == 200 and dt < STOP_BOUND_S, (st, dt)
        s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)
        shed = [int(m.group(1)) for ln in s.lines()[mark:] if (m := _ADMIT_SHED.search(ln))]
        print(f"t18x: admission shed {len(shed)} session(s), heap after each: {shed}")
        # Shed until the reserve, or until no idle REST lane was left to shed.
        assert shed and (shed[-1] >= _RESERVE_BYTES or len(shed) == len(lanes)), shed
        for name, ws in apps:
            frames = ws.collect(2.5)
            assert any(f.get("type") == "status" for f in frames), f"app {name}'s /ws died with the Stop: {frames}"
        bad = [ln for ln in s.lines()[mark:] if "no mem for receive buffer" in ln or "alloc(" in ln]
        assert not bad, f"the heap ran out around the Stop: {len(bad)} lines, e.g. {bad[:3]}"


# ---------------------------------------------------------------------------
# Bead xv60: the /ws push never aborts the board for want of heap.
# ---------------------------------------------------------------------------
# The push builds each TLS record in a buffer on the httpd task, once a second,
# exactly when the heap is lowest (board 1: the router's mDNS storm over a
# handshake took the free heap to 348 B). A Rust allocation that fails is
# `handle_alloc_error`, an abort and a reboot, so the push's buffer must be
# reserved fallibly: short of heap the push skips or backs off its tick and the
# board carries on.

#: Heap left free at each step: around the push's record buffer (up to 2 KB).
LEAVE_BYTES = (3072, 2048, 1024)
#: Pushes to let run at each level (one a second).
HOLD_S = 6.0
#: What a restart or an abort prints on the console.
RESTART_MARKS = ("abort() was called", "memory allocation of", "Rebooting...", "rst:0x", "ESP-ROM:")


def test_the_ws_push_never_aborts_the_board_short_of_heap(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    with wsc.WsClient(s) as ws:
        assert any(f.get("type") == "status" for f in ws.collect(3.0)), "no /ws push before the hold"
        first = s.line_count()
        for leave in LEAVE_BYTES:
            mark = s.line_count()
            line = s.cmd_ok(f"QT heap_leave {leave}", timeout=30)
            print(f"xv60 hold: {line}")
            # Host time: the shim is not asked anything while the heap is held.
            time.sleep(HOLD_S)
            s.cmd_ok("QT heap_release", timeout=30)
            restarts = [ln for ln in s.lines()[mark:] if any(m in ln for m in RESTART_MARKS)]
            assert not restarts, f"the board restarted short of heap (left {leave} B): {restarts[:6]}"
        # Not a vacuous pass (codex): the push did run short of heap during
        # the holds and held back instead of writing. (The ballast cannot
        # always reach its level, so the level itself is not the proof.)
        held = [ln for ln in s.lines()[first:] if "held back a tick" in ln]
        assert held, "the holds never made the push hold a record back: nothing was exercised"
        # Was the app's /ws held back rather than lost? Printed, not required:
        # at 1 KB the emulated NIC itself starves.
        try:
            kept = any(f.get("type") == "status" for f in ws.collect(3.0))
        except (OSError, ConnectionError):
            kept = False
        print(f"xv60: the app's /ws {'kept pushing' if kept else 'was lost'} after the holds")
    st, _ = httpc.request(s, "GET", "/api/status", None, 30)
    assert st == 200, st
    # The board serves a fresh /ws: pushing again, not merely up.
    with wsc.WsClient(s) as ws2:
        assert any(f.get("type") == "status" for f in ws2.collect(5.0)), "no /ws push after the holds"
