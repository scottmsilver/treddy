"""A live app whose `/ws` briefly cannot absorb keeps its socket and its walk
(bd precor-9_3x-wxcs).

On board 1 the device closed the app's healthy `/ws` about once a minute: one
push that could not progress for 1 s (`reqbudget::conn::SILENCE_US`) doomed the
session, because a modem-sleeping station and a power-saving tablet routinely
ACK a second late. Three seconds later renewal stopped and the walk lapsed
("session: ended disconnect (safety cut: true)").

Here the client pauses its reads, so its receive window closes and the
device's send buffer fills behind it, while it keeps sending (unsolicited PONG
frames, RFC 6455 §5.5.3) so it is still HEARD. It resumes reading
`RESUME_AFTER_STALL_S` after the device's buffer is estimated full: past the
old 1 s doom, inside `conn::WS_STUCK_US` (3 s). The socket must still deliver
frames and the manual run must not be held.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ws_slow_ack.py -q -s
"""

from __future__ import annotations

import fcntl
import struct
import sys
import termios
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from test_ws_liveness import HOLDS, Seen, armed, http, next_index, open_ws, start_run  # noqa: E402

#: lwIP's TCP send buffer on the device (`CONFIG_LWIP_TCP_SND_BUF_DEFAULT`).
DEVICE_SNDBUF = 5760
#: Past the old 1 s doom, inside the 3 s stuck window.
RESUME_AFTER_STALL_S = 2.0
CLIENT_RCVBUF = 4096


def queued(ws) -> int:
    """Bytes waiting in the client's kernel receive queue."""
    return struct.unpack("i", fcntl.ioctl(ws.tls.fileno(), termios.FIONREAD, b"\0\0\0\0"))[0]


def test_a_slow_acking_app_keeps_its_ws_and_its_walk(qemu):
    s = armed(qemu)
    seen = Seen(s)
    try:
        ws = open_ws(s, rcvbuf=CLIENT_RCVBUF)
        start_run(s, first=True)
        ws.pump(2.0)
        idx = next_index(s)
        ws.stop_reading()
        # The push rate, from the receive queue while it still has room.
        t0, q0 = time.monotonic(), queued(ws)
        last_q, last_t = q0, t0
        full_at = None
        flat = 0
        while full_at is None:
            ws.send(wsc._OP_PONG, b"")  # still heard
            time.sleep(0.5)
            q, t = queued(ws), time.monotonic()
            # Flat for longer than two 1 s push periods: the window is closed,
            # not merely between pushes (codex).
            flat = flat + 1 if q == last_q and q > q0 else 0
            if flat >= 5:
                full_at = t - 2.5
            if q != last_q:
                last_q, last_t = q, t
            assert t - t0 < 60, "the client's receive queue never filled"
        rate = max(1.0, (last_q - q0) / max(0.5, last_t - t0))
        stall_at = full_at + DEVICE_SNDBUF / rate
        print(f"\npush rate ~{rate:.0f} B/s; window closed at +{full_at - t0:.1f} s; "
              f"device buffer full at ~+{stall_at - t0:.1f} s")
        while time.monotonic() < stall_at + RESUME_AFTER_STALL_S:
            ws.send(wsc._OP_PONG, b"")
            time.sleep(0.5)
        # Read again, on this thread (`frame()` parses directly once there is
        # no reader queue, answering PINGs): what is queued, then fresh frames.
        ws._q = None
        frames = 0
        end = time.monotonic() + 6
        while time.monotonic() < end:
            try:
                f = ws.frame(timeout=max(0.1, end - time.monotonic()))
            except TimeoutError:
                break
            except (ConnectionError, OSError) as e:
                raise AssertionError(f"the device closed the slow-ACKing app's /ws: {e!r}") from e
            assert f is not None, "the device closed the slow-ACKing app's /ws"
            frames += 1
        holds = [t for i, at, t in seen.since(idx) if t in HOLDS]
        assert not holds, f"the walk was held while its app was there: {holds}"
        assert frames > 0
        st, body = http(s, "POST", "/api/program/stop")
        assert st == 200, (st, body)
    finally:
        seen.close()
        s.stop_pacer()
