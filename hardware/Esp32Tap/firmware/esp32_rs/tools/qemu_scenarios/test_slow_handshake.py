"""A live client whose second handshake flight is merely late is still served
(bd 5mue).

On board 1, about half of ship_check's fresh-connection probes got a TLS
close_notify before any response, and each one matched a device log line
"tls: handshake refused: client silent (rc -26880)": the handshake's wait for
the client's next flight judged a live, slow client silent. A client on a
congested Wi-Fi link (Stop included) is exactly that client.

The client here does a real TLS 1.2 handshake through a memory BIO, so it can
hold its SECOND flight (ClientKeyExchange, ChangeCipherSpec, Finished) for a
chosen time after the server's first flight has fully arrived, and then sends
an ordinary request on the finished session.

repro: env -C tools/qemu_scenarios python3 -m pytest test_slow_handshake.py -q -s
"""

from __future__ import annotations

import socket
import ssl
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402


def slow_client(port: int, hold_s: float, timeout: float = 20.0) -> tuple[bool, str]:
    """Handshake holding the client's second flight `hold_s`, then GET /api/status.
    Returns (answered, detail)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ctx.wrap_bio(inc, out, server_hostname="esp32tap")
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    flights = 0
    try:
        while True:
            try:
                tls.do_handshake()
                done = True
            except ssl.SSLWantReadError:
                done = False
            data = out.read()
            if data:
                flights += 1
                if flights == 2:
                    time.sleep(hold_s)  # the late second flight
                sock.sendall(data)
            if done:
                break
            chunk = sock.recv(16384)
            if not chunk:
                return False, f"server closed during the handshake (after client flight {flights})"
            inc.write(chunk)
        tls.write(b"GET /api/status HTTP/1.1\r\nHost: esp32tap\r\nConnection: close\r\n\r\n")
        sock.sendall(out.read())
        got = b""
        while b"\r\n\r\n" not in got:
            try:
                piece = tls.read(4096)
                if not piece:  # a clean close_notify reads as b"", forever
                    return False, "close_notify before any response"
                got += piece
                continue
            except ssl.SSLWantReadError:
                pass
            except ssl.SSLZeroReturnError:
                return False, "close_notify before any response"
            chunk = sock.recv(16384)
            if not chunk:
                return False, "EOF before any response"
            inc.write(chunk)
        return got.startswith(b"HTTP/1.1 200"), got[:40].decode(errors="replace")
    except ssl.SSLError as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        sock.close()


@pytest.mark.parametrize("hold_s", [0.4, 0.8, 1.5])
def test_a_late_second_flight_is_still_served(qemu, hold_s):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    mark = s.line_count()
    ok, detail = slow_client(s.http_port, hold_s)
    refused = [ln for ln in s.lines()[mark:] if "handshake refused" in ln]
    print(f"\n5mue hold {hold_s}s: answered={ok} {detail!r} device={refused}")
    assert ok, f"a client {hold_s}s late with its second flight got no answer: {detail}; device: {refused}"


def test_a_peer_that_sends_nothing_is_still_dropped_after_one_second(qemu):
    """The late-flight tolerance starts only once the server's flight is out
    (codex review): a peer that connects and sends nothing, the one that holds
    the single worker (and Stop) for nothing, is still dropped after
    `SILENCE_US`, not after the 3 s handshake budget."""
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    mark = s.line_count()
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    t0 = time.monotonic()
    try:
        raw.settimeout(10)
        try:
            got = raw.recv(1)
        except (ConnectionResetError, socket.timeout) as e:
            got = repr(e).encode()
        dt = time.monotonic() - t0
    finally:
        raw.close()
    refused = [ln for ln in s.lines()[mark:] if "handshake refused" in ln]
    print(f"\n5mue silent peer: dropped after {dt:.2f}s ({got!r}); device={refused}")
    assert any("client silent" in ln for ln in refused), refused
    assert dt < 2.0, f"a peer that sent nothing held the handshake {dt:.2f}s (want ~1 s)"
