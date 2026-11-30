"""The single httpd worker must stay reachable for Stop (safety sweep root R7).

IDF serves every socket of the app-facing server from ONE task, and the app's
Stop button is behind that task. These scenarios hold the worker the ways the
sweep found, with the belt moving, and measure whether `POST /api/program/stop`
still lands.

* H6. Completed keep-alive sessions that go quiet take every slot.
  `max_open_sockets` (MAX_SESSIONS, 4 then, 8 now) and LRU purge is off, so
  httpd stops accepting, and
  nothing closed an idle session. A Wi-Fi blip that leaves the app's pooled
  sockets behind produces the same state on the device with no attacker.
* M3. A peer that sends one byte at a time, each inside the 1 s per-recv
  timeout, held the worker for minutes to hours. It works in the TLS
  handshake, in the request headers and in a WebSocket frame.

Each scenario also pins what must NOT happen: the app's /ws is never closed to
make room, and a healthy keep-alive client is never cut.

Assertions are about the DEVICE: the Stop answer, the wire capture and the
frames that arrive. Python sleeps only to pace its own dribbling.
"""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import sys
import threading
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
# The table size, read from the one constant that sets it (net/http.rs). The
# H6 scenarios fill the table, so they must fill the table the device has.
MAX_SESSIONS = int(
    re.search(r"pub const MAX_SESSIONS: usize = (\d+);",
              (HERE.parents[1] / "esp32tap" / "src" / "net" / "http.rs").read_text()).group(1)
)

PROGRAM = {
    "name": "Reaping",
    "intervals": [
        {"name": "A", "duration": 600, "speed": 3.0, "incline": 0},
        {"name": "B", "duration": 600, "speed": 4.0, "incline": 1.0},
    ],
}

WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_0 = b"[hmph:0]"

# How long the Stop request may take while the worker is being held. The fixed
# device frees it within one phase budget (3 s) or one reaper tick plus one
# second of idleness. The broken device never answers at all.
STOP_BOUND_S = 6.0
# How long the test waits for an answer before calling it unreachable.
STOP_TIMEOUT_S = 15.0
# One byte this often: inside the 1 s per-recv timeout, so a per-recv bound
# alone never fires.
DRIBBLE_S = 0.5


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def armed_and_moving(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    return s


def timed_stop(s):
    """POST Stop and return (seconds, status or exception repr)."""
    t0 = time.monotonic()
    try:
        st, _ = http(s, "POST", "/api/program/stop", timeout=STOP_TIMEOUT_S)
        return time.monotonic() - t0, st
    except Exception as e:  # noqa: BLE001 — an unreachable Stop IS the finding
        return time.monotonic() - t0, repr(e)


def assert_stop_landed(s, dt, res, tx0, what):
    assert res == 200, (
        f"{what}: POST /api/program/stop never landed with the belt moving "
        f"({res} after {dt:.1f}s)"
    )
    assert dt < STOP_BOUND_S, f"{what}: Stop took {dt:.1f}s (bound {STOP_BOUND_S}s)"
    s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)
    st, prog = http(s, "GET", "/api/program")
    assert st == 200 and prog["running"] is False, prog


def tls_session(s, timeout=20):
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=timeout)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")


def keepalive_get(tls, path="/"):
    """One HTTP/1.1 keep-alive GET on an open session; returns the body."""
    tls.sendall(f"GET {path} HTTP/1.1\r\nHost: esp32tap\r\n\r\n".encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = tls.recv(4096)
        if not chunk:
            raise ConnectionError("closed before the response head")
        buf += chunk
    head, body = buf.split(b"\r\n\r\n", 1)
    length = 0
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            length = int(v.strip())
    while len(body) < length:
        chunk = tls.recv(4096)
        if not chunk:
            raise ConnectionError("closed mid-body")
        body += chunk
    assert b"200" in head.split(b"\r\n", 1)[0], head
    return body


def closed_by_peer(tls, timeout=0.2):
    """True if the device has closed this session (EOF or reset)."""
    tls.settimeout(timeout)
    try:
        return tls.recv(1) == b""
    except (socket.timeout, TimeoutError):
        return False
    except ssl.SSLWantReadError:
        return False
    except (OSError, ssl.SSLError):
        return True


class Dribbler(threading.Thread):
    """Send `payload` one byte every DRIBBLE_S on an already open socket."""

    def __init__(self, sock, payload: bytes):
        super().__init__(daemon=True)
        self.sock = sock
        self.payload = payload
        self.halt = threading.Event()
        self.sent = 0
        self.cut = False

    def run(self):
        for b in self.payload:
            if self.halt.wait(DRIBBLE_S):
                return
            try:
                self.sock.sendall(bytes([b]))
            except (OSError, ssl.SSLError):
                self.cut = True  # the device closed it on us
                return
            self.sent += 1

    def stop(self):
        self.halt.set()
        self.join(timeout=5)
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# H6 — idle completed sessions are never reaped.
# ---------------------------------------------------------------------------


def test_a_table_of_idle_keepalive_sessions_does_not_lock_out_stop(qemu):
    s = armed_and_moving(qemu)
    held = []
    try:
        for _ in range(MAX_SESSIONS):
            tls = tls_session(s)
            keepalive_get(tls)  # a real, completed request; then silence
            held.append(tls)
        # Let them go idle: a session one request old is not stale yet.
        time.sleep(1.5)
        tx0 = len(s.tx_bytes())
        dt, res = timed_stop(s)
        print(f"H6 {MAX_SESSIONS}-idle Stop: {dt:.2f}s -> {res}")
        assert_stop_landed(s, dt, res, tx0, f"{MAX_SESSIONS} idle keep-alive sessions")
        # The slot came from an idle session the device closed, not from luck.
        assert any(closed_by_peer(t) for t in held), "no idle session was closed"
    finally:
        for t in held:
            t.close()
    s.stop_pacer()


def test_the_ws_is_never_evicted_and_stop_still_lands(qemu):
    """The benign H6: the app's /ws plus stale pooled sockets filling the table."""
    s = armed_and_moving(qemu)
    held = []
    with wsc.WsClient(s) as ws:
        assert ws.collect(2.5), "the /ws pushed nothing before the test began"
        try:
            for _ in range(MAX_SESSIONS - 1):
                tls = tls_session(s)
                keepalive_get(tls)
                held.append(tls)
            time.sleep(1.5)
            tx0 = len(s.tx_bytes())
            dt, res = timed_stop(s)
            print(f"H6 ws+{MAX_SESSIONS - 1}-idle Stop: {dt:.2f}s -> {res}")
            assert_stop_landed(s, dt, res, tx0, f"/ws + {MAX_SESSIONS - 1} idle keep-alive sessions")
            # The /ws is the app's view of the belt and its lease. It must have
            # survived the reaping and still be pushing.
            frames = ws.collect(3.0)
            assert frames, "the /ws stopped receiving frames: it was evicted"
            assert any(f.get("type") == "status" for f in frames), frames
        finally:
            for t in held:
                t.close()
    s.stop_pacer()


def test_a_healthy_keepalive_client_is_never_cut(qemu):
    """The guard on the fix: a client reusing one session is left alone."""
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    tls = tls_session(s)
    try:
        end = time.monotonic() + 8.0
        n = 0
        while time.monotonic() < end:
            keepalive_get(tls)  # raises if the device closed the session
            n += 1
            time.sleep(0.4)
        assert n >= 10, n
    finally:
        tls.close()


def test_a_tls_record_header_split_across_segments_still_reads(qemu):
    """The guard on the non-blocking sockets: a record header may arrive in
    pieces.

    TCP owes the device no record boundaries. With non-blocking sockets the
    device can be handed 2 of a record header's 5 bytes and asked to wait for
    the rest, and IDF's dynamic RX buffer keeps a partial header in a stack
    array that does not survive that wait (esp_mbedtls_dynamic_impl.c,
    `esp_mbedtls_add_rx_buffer`). Both the handshake's first record and a
    request's record are split here, with a pause between the halves.
    """
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = httpc.tls_context().wrap_bio(inc, out, server_hostname="esp32tap")

    def send_split(data: bytes):
        raw.sendall(data[:2])
        time.sleep(0.3)  # the device sees 2 header bytes, then nothing
        raw.sendall(data[2:])

    first = True
    while True:
        try:
            tls.do_handshake()
            break
        except ssl.SSLWantReadError:
            pending = out.read()
            if pending:
                if first:
                    send_split(pending)
                    first = False
                else:
                    raw.sendall(pending)
            chunk = raw.recv(16384)
            if not chunk:
                raise AssertionError("the device closed the split handshake")
            inc.write(chunk)
    pending = out.read()
    if pending:
        raw.sendall(pending)

    tls.write(b"GET / HTTP/1.1\r\nHost: esp32tap\r\n\r\n")
    send_split(out.read())
    body = b""
    deadline = time.monotonic() + 10
    while b"precor-treadmill" not in body and time.monotonic() < deadline:
        chunk = raw.recv(16384)
        if not chunk:
            break
        inc.write(chunk)
        # Drain every record now buffered: the head and the body arrive as
        # separate records, and one read returns at most one.
        while True:
            try:
                got = tls.read(16384)
            except ssl.SSLWantReadError:
                break
            if not got:
                break
            body += got
    raw.close()
    assert b"200" in body and b"precor-treadmill" in body, body


# ---------------------------------------------------------------------------
# M3 — slow sending before the handler runs.
# ---------------------------------------------------------------------------


def _hold_then_stop(s, dribbler, what):
    dribbler.start()
    try:
        time.sleep(1.0)  # the worker is now inside the dribbled phase
        tx0 = len(s.tx_bytes())
        dt, res = timed_stop(s)
        print(f"M3 {what}: Stop {dt:.2f}s -> {res}; dribbled {dribbler.sent} B")
        assert_stop_landed(s, dt, res, tx0, what)
    finally:
        dribbler.stop()
    s.stop_pacer()


def test_a_dribbled_client_hello_does_not_hold_the_worker(qemu):
    s = armed_and_moving(qemu)
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    # A TLS handshake record that declares a 512-byte ClientHello. The header
    # goes at once; the body follows one byte at a time.
    raw.sendall(bytes([0x16, 0x03, 0x01, 0x02, 0x00]))
    _hold_then_stop(s, Dribbler(raw, b"\x01" + os.urandom(511)), "dribbled ClientHello")


def test_a_silent_handshake_peer_holds_the_worker_no_longer_than_its_budget(qemu):
    """bd 5mue: the handshake now tolerates silence for its whole budget (a
    live client's late flight was refused at 1 s). The worker bound is still
    the handshake budget: a peer that connects and then sends NOTHING after
    its ClientHello's header must not hold Stop past the same bound a
    dribbler gets."""
    s = armed_and_moving(qemu)
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    raw.sendall(bytes([0x16, 0x03, 0x01, 0x02, 0x00]))  # then silence
    _hold_then_stop(s, Dribbler(raw, b""), "silent handshake peer")
    raw.close()


def test_dribbled_request_headers_do_not_hold_the_worker(qemu):
    s = armed_and_moving(qemu)
    tls = tls_session(s)
    tls.sendall(b"GET / HTTP/1.1\r\nHost: esp32tap\r\nX-Pad: ")
    # Each byte goes out as its own TLS record, so every recv returns quickly.
    _hold_then_stop(s, Dribbler(tls, b"a" * 900), "dribbled request headers")


def test_a_dribbled_ws_frame_does_not_hold_the_worker(qemu):
    s = armed_and_moving(qemu)
    ws = wsc.WsClient(s, background=False).__enter__()  # this thread owns the TLS
    n = 400
    mask = os.urandom(4)
    ws.tls.sendall(bytes([0x81, 0x80 | 126, n >> 8, n & 0xFF]) + mask)
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(b"x" * n))
    _hold_then_stop(s, Dribbler(ws.tls, payload), "dribbled WebSocket frame")


# ---------------------------------------------------------------------------
# M3, the total bound inside ONE esp-tls call (review blocker B1)
# ---------------------------------------------------------------------------

# A TLS 1.2 warning alert (user_canceled). mbedtls ignores warning alerts and
# loops for the next record INSIDE the same read call, so a peer that keeps
# the receive buffer non-empty never lets the call return to a budget check
# made only at entry or on EAGAIN.
WARNING_ALERT = bytes([0x15, 0x03, 0x03, 0x00, 0x02, 0x01, 0x5A])


def test_a_warning_alert_flood_in_the_handshake_does_not_hold_the_worker(qemu):
    """ClientHello, then plaintext warning alerts as fast as the socket takes
    them. Before the fix the handshake call never returned (2.8 MB consumed,
    Stop got no TLS handshake for 15 s); the 3 s phase budget must cut it."""
    s = armed_and_moving(qemu)
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    ctx = httpc.tls_context()
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    tls = ctx.wrap_bio(inc, out, server_hostname="esp32tap")
    try:
        tls.do_handshake()
    except ssl.SSLWantReadError:
        pass
    raw.sendall(out.read())  # ClientHello
    raw.settimeout(10)
    assert raw.recv(16384), "the device sent no server flight"
    halt = threading.Event()
    sent = [0]

    def flood():
        blob = WARNING_ALERT * 2000
        while not halt.is_set():
            try:
                raw.sendall(blob)
                sent[0] += len(blob)
            except OSError:
                return

    def drain():
        raw.settimeout(1)
        while not halt.is_set():
            try:
                if not raw.recv(65536):
                    return
            except socket.timeout:
                continue
            except OSError:
                return

    threading.Thread(target=drain, daemon=True).start()
    threading.Thread(target=flood, daemon=True).start()
    # Guest-observed: the flood is reaching the device before Stop is sent.
    deadline = time.monotonic() + 10
    while sent[0] < 100_000:
        assert time.monotonic() < deadline, f"flood never got going ({sent[0]} B)"
        time.sleep(0.05)
    tx0 = len(s.tx_bytes())
    dt, res = timed_stop(s)
    halt.set()
    raw.close()
    print(f"\nalert flood: Stop {dt:.2f}s -> {res}; flooded {sent[0]} B")
    assert_stop_landed(s, dt, res, tx0, "warning-alert flood in the handshake")
    s.stop_pacer()
