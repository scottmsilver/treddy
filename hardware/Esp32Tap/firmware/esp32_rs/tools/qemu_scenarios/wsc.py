"""A real RFC6455 client for the scenarios.

WHY A REAL ONE. `/ws` is where the Android app gets ITS ENTIRE live UI: every
program-endpoint response body is discarded by `TreadmillViewModel`, and
`_status`/`_session`/`_program` are only ever written from `handleMessage()`.
A test that asserted "the handshake completed" would therefore have passed for
a firmware that never sent a second frame — which is exactly the state the
device shipped in. So this speaks the framing, and the assertions are about
frames that ARRIVE.

Deliberately minimal and deliberately strict: server-to-client frames must be
UNMASKED (RFC6455 §5.1), and anything that is not a text or close frame is a
protocol error here rather than something to skip past.

IT READS ON A THREAD AND ANSWERS PINGS, like the app's OkHttp reader. The
device PINGs every `/ws` once a second and stops renewing the app's leases for
a client that leaves one unanswered (bd precor-9_3x-8hri), so a test that holds
the socket while it does other things must still answer, exactly as the app
does while its UI does other things. Text frames queue for `frame()`.
`stop_reading()` makes it a client that went silent; `background=False` is a
client that never reads at all. Every TLS call is made under one lock, so the
reader and a sender never use the SSL object at once.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import socket
import ssl
import threading
import time

import httpc

_OP_TEXT = 0x1
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


class WsClient:
    """One open WebSocket against the guest. Use as a context manager."""

    def __init__(
        self,
        sess,
        path: str = "/ws",
        timeout: float = 30,
        rcvbuf: int | None = None,
        background: bool = True,
        answer_pings: bool = True,
    ):
        self.sess = sess
        self.path = path
        self.timeout = timeout
        # SO_RCVBUF before connect: a client that stops reading then fills up
        # in kilobytes rather than megabytes.
        self.rcvbuf = rcvbuf
        self.background = background
        # False: a client that keeps reading every frame but never answers a
        # PING (an app whose UI thread froze with its socket alive).
        self.answer_pings = answer_pings
        self.tls: ssl.SSLSocket | None = None
        self._buf = b""
        self._io = threading.Lock()
        self._q: queue.Queue | None = None
        self._halt = threading.Event()
        self._reader: threading.Thread | None = None
        self._ping_lock = threading.Lock()
        self._ping_times: list[float] = []

    def ping_times(self) -> list[float]:
        """Monotonic host timestamps of every PING frame received so far."""
        with self._ping_lock:
            return list(self._ping_times)

    def __enter__(self) -> "WsClient":
        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if self.rcvbuf is not None:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf)
        raw.settimeout(self.timeout)
        raw.connect(("127.0.0.1", self.sess.http_port))
        self.tls = httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")
        key = base64.b64encode(os.urandom(16)).decode()
        self.tls.sendall(
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        # Read exactly the handshake response; anything after it is frame data
        # and must be kept.
        while b"\r\n\r\n" not in self._buf:
            self._buf += self._recv()
        head, self._buf = self._buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b"101" not in status:
            raise AssertionError(f"/ws did not upgrade: {head!r}")
        if self.background:
            self._q = queue.Queue()
            self._reader = threading.Thread(target=self._read_loop, daemon=True)
            self._reader.start()
        return self

    def _read_loop(self) -> None:
        assert self._q is not None
        while not self._halt.is_set():
            try:
                f = self._parse(0.1)
            except TimeoutError:
                continue
            except Exception as e:  # noqa: BLE001 - handed to the test as-is
                if not self._halt.is_set():
                    self._q.put(e)
                return
            self._q.put(f)
            if f is None:
                return

    def stop_reading(self) -> None:
        """From now on nothing reads this socket and no PING is answered: a
        client that went silent. Frames already queued stay readable."""
        self._halt.set()
        if self._reader is not None:
            self._reader.join(5)
            self._reader = None

    def __exit__(self, *exc):
        self.stop_reading()
        try:
            if self.tls is not None:
                self.tls.close()
        except OSError:
            pass
        return False

    def _recv(self) -> bytes:
        assert self.tls is not None
        b = self.tls.recv(4096)
        if not b:
            raise ConnectionError("server closed the WebSocket")
        return b

    def _need(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            assert self.tls is not None
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no frame in time")
            try:
                with self._io:
                    self.tls.settimeout(min(left, 1.0))
                    self._buf += self._recv()
            except (socket.timeout, ssl.SSLError):
                continue
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def frame(self, timeout: float = 5):
        """The next TEXT frame's payload as parsed JSON, or None on close."""
        if self._q is None:
            return self._parse(timeout)
        try:
            item = self._q.get(timeout=max(0.0, timeout))
        except queue.Empty:
            raise TimeoutError("no frame in time") from None
        if isinstance(item, BaseException):
            raise item
        return item

    def _parse(self, timeout: float):
        """Read the next TEXT frame off the socket, answering PINGs.

        A deadline that expires part-way through a frame gives back every byte
        of it, so the next call starts on the frame header again. Without that
        the header was lost and the payload was parsed as the next header (an
        "unexpected WebSocket opcode"), which short `collect()` windows hit."""
        taken: list[bytes] = []
        try:
            return self._frame(timeout, taken)
        except TimeoutError:
            self._buf = b"".join(taken) + self._buf
            raise

    def _frame(self, timeout: float, taken: list[bytes]):
        deadline = time.monotonic() + timeout

        def need(n: int) -> bytes:
            out = self._need(n, deadline)
            taken.append(out)
            return out

        while True:
            taken.clear()
            h = need(2)
            op = h[0] & 0x0F
            masked = bool(h[1] & 0x80)
            ln = h[1] & 0x7F
            if masked:
                raise AssertionError("server MUST NOT mask frames (RFC6455 5.1)")
            if ln == 126:
                ln = int.from_bytes(need(2), "big")
            elif ln == 127:
                ln = int.from_bytes(need(8), "big")
            payload = need(ln) if ln else b""
            if op == _OP_CLOSE:
                return None
            if op == _OP_PING:
                with self._ping_lock:
                    self._ping_times.append(time.monotonic())
                # Answered, as every client stack the apps use does (OkHttp,
                # URLSession, websocket-client): the device drops a /ws that
                # stops answering (net::ws liveness).
                if self.answer_pings:
                    self.send(_OP_PONG, payload)
                continue
            if op == _OP_PONG:
                continue
            if op != _OP_TEXT:
                raise AssertionError(f"unexpected WebSocket opcode {op}")
            return json.loads(payload.decode())

    def send(self, op: int, payload: bytes = b"") -> None:
        """One masked client frame (clients MUST mask, RFC6455 5.3)."""
        assert self.tls is not None
        if len(payload) < 126:
            head = bytes([0x80 | op, 0x80 | len(payload)])
        else:
            head = bytes([0x80 | op, 0x80 | 126]) + len(payload).to_bytes(2, "big")
        key = os.urandom(4)
        with self._io:
            self.tls.settimeout(self.timeout)
            self.tls.sendall(head + key + bytes(b ^ key[i % 4] for i, b in enumerate(payload)))

    def pump(self, seconds: float) -> None:
        """Discard frames for `seconds`, failing if the device closes the
        socket. What a test that only needs the socket open and healthy calls."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if self.frame(timeout=max(0.05, end - time.monotonic())) is None:
                    raise AssertionError("the device closed the WebSocket")
            except TimeoutError:
                return

    def collect(self, seconds: float) -> list[dict]:
        """Every text frame that arrives in the next `seconds`."""
        out: list[dict] = []
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                f = self.frame(timeout=max(0.2, end - time.monotonic()))
            except TimeoutError:
                break
            if f is None:
                break
            out.append(f)
        return out
