"""A live app whose `/ws` briefly cannot absorb keeps its socket and its walk
(bd precor-9_3x-wxcs).

On board 1 the device closed the app's healthy `/ws` about once a minute: a
push that could not progress for 1 s (`reqbudget::conn::SILENCE_US`) doomed the
session, because a modem-sleeping station and a power-saving tablet routinely
ACK a second late. Three seconds later renewal stopped and the walk lapsed
("session: ended disconnect (safety cut: true)").

Here the client pauses its reads, so its receive window closes and the
device's send buffer fills behind it, while it keeps sending (unsolicited PONG
frames, RFC 6455 §5.5.3) so it is still HEARD. The moment the device says its
push could not go out — the old firmware's `send failed: silent`, or the new
`cannot take a push` — the client waits `RESUME_AFTER_S` (past the old 1 s
doom, inside `conn::WS_STUCK_US` = 3 s) and reads again. The socket must then
deliver FRESH frames and the manual run must not be held.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ws_slow_ack.py -q -s
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from test_ws_liveness import HOLDS, Seen, armed, http, next_index, open_ws, start_run  # noqa: E402

#: After the device's first failed or skipped push: past the old 1 s doom,
#: inside the 3 s stuck window.
RESUME_AFTER_S = 1.5
CLIENT_RCVBUF = 2048
#: What the device logs when a push to a full socket did not go out: the old
#: firmware dooms the session (`http: fd N send failed: silent`), the new one
#: skips it (`ws: fd N cannot take a push`).
STALL = re.compile(r"send failed: silent|cannot take a push")


def test_a_slow_acking_app_keeps_its_ws_and_its_walk(qemu):
    s = armed(qemu)
    seen = Seen(s)
    try:
        ws = open_ws(s, rcvbuf=CLIENT_RCVBUF)
        start_run(s, first=True)
        ws.pump(2.0)
        idx = next_index(s)
        mark = len(s.lines())
        ws.stop_reading()
        t0 = time.monotonic()
        stall = None
        while stall is None:
            ws.send(wsc._OP_PONG, b"")  # still heard
            time.sleep(0.25)
            stall = next((ln for ln in s.lines()[mark:] if STALL.search(ln)), None)
            assert time.monotonic() - t0 < 90, "the device never found the paused client's socket full"
        print(f"\ndevice push stalled {time.monotonic() - t0:.1f} s after the pause: {stall.strip()}")
        end = time.monotonic() + RESUME_AFTER_S
        while time.monotonic() < end:
            ws.send(wsc._OP_PONG, b"")
            time.sleep(0.25)
        # Read again on this thread (`frame()` parses directly once there is no
        # reader queue, answering PINGs). Drain what was queued, then require
        # frames that the device pushed AFTER the client resumed.
        ws._q = None
        resumed = time.monotonic()
        fresh = 0
        end = resumed + 8
        while time.monotonic() < end:
            try:
                f = ws.frame(timeout=max(0.1, end - time.monotonic()))
            except TimeoutError:
                break
            except (ConnectionError, OSError) as e:
                raise AssertionError(f"the device closed the slow-ACKing app's /ws: {e!r}") from e
            assert f is not None, "the device closed the slow-ACKing app's /ws"
            if time.monotonic() - resumed > 3:
                fresh += 1
        holds = [t for i, at, t in seen.since(idx) if t in HOLDS]
        assert not holds, f"the walk was held while its app was there: {holds}"
        assert fresh > 0, "no frame arrived more than 3 s after the client resumed reading"
        st, body = http(s, "POST", "/api/program/stop")
        assert st == 200, (st, body)
    finally:
        seen.close()
        s.stop_pacer()
