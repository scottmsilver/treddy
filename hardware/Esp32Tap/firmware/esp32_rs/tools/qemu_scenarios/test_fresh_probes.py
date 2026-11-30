"""Fresh-connection probes beside a connected app are all answered (bd 5mue).

On board 1 (dc92cbc-heap: 6198505 + the heap branch) `ship_check --nobelt`
opens one TLS connection per route probe while the app's sessions sit idle,
and 2 of 4 runs had a probe end in SSLZeroReturnError: the server sent
close_notify before any response. 893bb68 answered every probe every run. The
same log showed the reaper closing an app lane at its 30 s idle limit.

Probed exactly as ship_check does (tools/ship_check.py `check_routes`, via
appsim.Lane): a NEW keep-alive HTTPS connection per probe, GET for a GET route
and PATCH (registered nowhere, so IDF answers 405) for every other, no body.
One app is connected throughout: its /ws and its two REST lanes
(`REST_LANES`), the lanes idle long enough to reach the 30 s idle reap.

repro: env -C tools/qemu_scenarios python3 -m pytest test_fresh_probes.py -q -s
"""

from __future__ import annotations

import contextlib
import http.client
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
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from test_route_table import ROUTES  # noqa: E402
from test_socket_budget import REST_LANES, call, tls_session  # noqa: E402

#: Past reqbudget::conn::IDLE_REAP_US (30 s), so the app's idle lanes are
#: reaped while probes are in flight, as on the board.
ROUNDS = 2


def probe(s, method: str, path: str) -> tuple[int | None, str]:
    """One probe on its own new connection, as appsim.Lane makes it."""
    conn = http.client.HTTPSConnection("127.0.0.1", s.http_port, timeout=20, context=httpc.tls_context())
    try:
        conn.request(method, path)
        r = conn.getresponse()
        r.read()
        return r.status, ""
    except (ssl.SSLError, OSError, http.client.HTTPException) as e:
        return None, f"{type(e).__name__}: {e}"
    finally:
        conn.close()


def test_every_fresh_probe_is_answered_beside_an_idle_app(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    with contextlib.ExitStack() as stack:
        ws = stack.enter_context(wsc.WsClient(s))
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        for _ in range(REST_LANES):
            t = tls_session(s)
            stack.callback(t.close)
            assert call(t, "GET", "/api/status")[0] == 200
        mark = s.line_count()
        t0 = time.monotonic()
        failed = []
        count = 0
        for _ in range(ROUNDS):
            for method, path in ROUTES:
                verb = method if method == "GET" else "PATCH"
                st, err = probe(s, verb, path)
                count += 1
                if st is None:
                    failed.append(f"{verb} {path}: {err}")
                ws.collect(0.05)  # keep the app's /ws drained, as the app does
        dt = time.monotonic() - t0
        log = [ln for ln in s.lines()[mark:] if "http:" in ln or "tls:" in ln]
        print(f"\n5mue: {count} probes in {dt:.0f} s, {len(failed)} unanswered; device: {log[-20:]}")
        assert not failed, f"{len(failed)}/{count} probes got no answer: {failed[:6]}; device: {log[-12:]}"


# ---------------------------------------------------------------------------
# A SLOW BUT LIVE CLIENT MID-HANDSHAKE (bd 5mue, the board's mechanism).
#
# Board 1 logged `tls: handshake refused: client silent` once for every probe
# that ended in SSLZeroReturnError. The device runs the TLS handshake on its
# one worker, and every wait in it was cut at reqbudget::conn::SILENCE_US
# (1 s). Once the ClientHello is in, a wait in the handshake is a ROUND TRIP
# the device itself takes part in: our flight out, the client's processing,
# its flight back. On the board's Wi-Fi a single lost segment makes that round
# trip longer than a second: lwIP retransmits the device's own segment only
# after its RTO (CONFIG_LWIP_TCP_RTO_TIME = 1500 ms, counted in 500 ms slow
# ticks), and a frame to a modem-sleeping station waits for the next DTIM
# beacon. The client was never silent; the network was slow.
#
# A late SECOND flight is test_slow_handshake.py. Here: a ClientHello that
# arrives in two segments with the second late (a ClientHello over one MSS,
# e.g. with a post-quantum key share, whose second segment is lost), and the
# bound that still holds for a peer that goes quiet once its ClientHello is in.
# A peer that sends nothing is still dropped at 1 s (test_slow_handshake.py).
#
# LATE_S stands for one retransmission: past the 1 s silence with room, well
# inside the 3 s handshake budget (QEMU's own ECDHE and ECDSA run inside the
# same budget).
# ---------------------------------------------------------------------------

LATE_S = 1.3


def _request_by_hand(s, *, hello_gap_s: float = 0.0, flight2_late_s: float = 0.0) -> tuple[bytes, float]:
    """One handshake driven by hand, then GET /api/status on it.

    `hello_gap_s` sends the ClientHello as two TCP segments that far apart;
    `flight2_late_s` holds the client's second flight that long.
    Returns the response bytes and how long the handshake took."""
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = httpc.tls_context().wrap_bio(inc, out, server_hostname="esp32tap")
    mark = s.line_count()
    flights = 0
    t0 = time.monotonic()
    give_up = t0 + 20  # one absolute bound on the whole handshake (codex)
    try:
        while True:
            if time.monotonic() > give_up:
                raise AssertionError("the hand-driven handshake did not finish in 20 s")
            raw.settimeout(max(0.1, give_up - time.monotonic()))
            try:
                tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                pending = out.read()
                if pending:
                    flights += 1
                    if flights == 1 and hello_gap_s:
                        raw.sendall(pending[:64])
                        time.sleep(hello_gap_s)
                        raw.sendall(pending[64:])
                    else:
                        if flights == 2:
                            time.sleep(flight2_late_s)
                        raw.sendall(pending)
                chunk = raw.recv(16384)
                if not chunk:
                    device = [ln for ln in s.lines()[mark:] if "tls:" in ln or "http:" in ln]
                    raise AssertionError(
                        f"the device closed a live client's handshake after {time.monotonic() - t0:.2f} s "
                        f"(flight {flights}): {device}"
                    )
                inc.write(chunk)
        took = time.monotonic() - t0
        pending = out.read()
        if pending:
            raw.sendall(pending)
        tls.write(b"GET /api/status HTTP/1.1\r\nHost: esp32tap\r\nConnection: close\r\n\r\n")
        raw.sendall(out.read())
        body = b""
        deadline = time.monotonic() + 15
        while b"emu_speed" not in body and time.monotonic() < deadline:
            chunk = raw.recv(16384)
            if not chunk:
                break
            inc.write(chunk)
            while True:
                try:
                    got = tls.read(16384)
                except (ssl.SSLWantReadError, ssl.SSLZeroReturnError):
                    break
                if not got:
                    break
                body += got
        return body, took
    finally:
        raw.close()


def test_a_client_hello_in_two_late_segments_is_answered(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    body, took = _request_by_hand(s, hello_gap_s=LATE_S)
    print(f"\n5mue split ClientHello: handshake {took:.2f} s")
    assert body.startswith(b"HTTP/1.1 200"), body[:120]


# OUR OWN WORK IS NOT THE PEER'S TIME (bd 5mue, board 1 on 02f77cd): the
# remaining failures were "handshake refused: over budget", the 3 s counted
# from accept, ECC included. On the board a fresh probe already takes ~1 s.
# `QT hs_work` stands in for that ECC (QEMU's is far quicker); the client is
# then 2.5 s late, inside the peer's 3 s.
WORK_MS = 700
WORK_LATE_S = 2.5


def test_our_own_handshake_work_is_not_charged_to_a_slow_client(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok(f"QT hs_work {WORK_MS}")
    mark = s.line_count()
    body, took = _request_by_hand(s, flight2_late_s=WORK_LATE_S)
    print(f"\n5mue {WORK_MS} ms of our work + client {WORK_LATE_S} s late: handshake {took:.2f} s")
    assert body.startswith(b"HTTP/1.1 200"), body[:120]
    # The work happened in THIS handshake and was credited, so the 200 is the
    # credit's doing and not slack in the budget (codex): the hook fires only
    # at the ServerKeyExchange step the firmware reads off mbedtls's state.
    s.wait_log(rf"tls: test work {WORK_MS} ms at the ServerKeyExchange", timeout=5, since_line=mark)
    line = s.wait_log(r"tls: slow handshake .* (\d+) ms of it credited", timeout=5, since_line=mark)
    credited = int(re.search(r"(\d+) ms of it credited", line).group(1))
    assert credited >= WORK_MS - 50, line


# --- What stays bounded (H6/M3): Stop is not held past its bound by a peer
# --- that goes quiet once the server's flight is out (codex on 921c034).


def test_a_peer_quiet_after_the_servers_flight_does_not_hold_stop(qemu):
    """A ClientHello, the server's flight read, then nothing: the handshake is bounded by its budget
    (reqbudget::conn::HANDSHAKE_BUDGET_US), and Stop lands within the bound
    test_socket_reaping holds every held worker to."""
    from test_socket_reaping import armed_and_moving, assert_stop_landed, timed_stop

    s = armed_and_moving(qemu)
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = httpc.tls_context().wrap_bio(inc, out, server_hostname="esp32tap")
    mark = s.line_count()
    try:
        with contextlib.suppress(ssl.SSLWantReadError):
            tls.do_handshake()
        raw.sendall(out.read())  # the ClientHello
        # Read the server's whole flight, so the worker is provably inside the
        # handshake's extended wait, and withhold the client's answer (codex).
        raw.settimeout(10)
        answer = b""
        while not answer:
            chunk = raw.recv(16384)
            assert chunk, "the device closed the handshake before its flight"
            inc.write(chunk)
            with contextlib.suppress(ssl.SSLWantReadError):
                tls.do_handshake()
            answer = out.read()  # ClientKeyExchange..Finished: never sent
        tx0 = len(s.tx_bytes())
        dt, res = timed_stop(s)
        print(f"\n5mue quiet after the server's flight: Stop {dt:.2f}s -> {res}")
        assert_stop_landed(s, dt, res, tx0, "a peer quiet after the server's flight")
        s.wait_log(r"tls: handshake refused: over budget", timeout=10, since_line=mark)
    finally:
        raw.close()
    s.stop_pacer()


def test_a_request_cut_off_by_silence_is_logged(qemu):
    """bd 5mue: a session that fails mid-I/O says so. On board 1 a probe got
    EOF before its status line with nothing in the log; the client alone
    cannot tell a silence cut from a socket or TLS failure."""
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    tls = tls_session(s)
    mark = s.line_count()
    try:
        tls.sendall(b"GET /api/status HTTP/1.1\r\nHost")  # then nothing
        line = s.wait_log(r"http: fd \d+ recv failed: silent", timeout=10, since_line=mark)
    finally:
        tls.close()
    print(f"\n5mue io failure line: {line}")
