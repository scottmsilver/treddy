"""A live app whose `/ws` push goes out slowly keeps its socket and its walk
(bd precor-9_3x-wxcs).

On board 1 the device closed the app's healthy `/ws` about once a minute. A
diagnostic image logged `ws: push to fd N failed or slow (526-698 ms); closing
it` and then `ws: app UNHEARD`: a push that WENT OUT but took longer than the
500 ms push budget (ACKs a second late on a modem-sleeping link) was treated as
a dead client, and three seconds later renewal stopped and the walk lapsed
("session: ended disconnect (safety cut: true)").

QEMU's slirp buffers megabytes, so no client here can make the device's own
send slow; `QT ws_slow <ms> <pushes>` (test image only) makes each of the next
pushes spend <ms> before its first write instead. The app keeps reading and
answering PINGs throughout. Its `/ws` must stay open, keep delivering frames,
and its manual run must not be held.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ws_slow_ack.py -q -s
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
from test_ws_liveness import HOLDS, Seen, armed, http, next_index, open_ws, start_run  # noqa: E402

#: Board 1's slow pushes took 526-698 ms; over the 500 ms push budget.
SLOW_MS = 700
SLOW_PUSHES = 8


def test_a_slow_acking_app_keeps_its_ws_and_its_walk(qemu):
    s = armed(qemu)
    seen = Seen(s)
    try:
        ws = open_ws(s)
        start_run(s, first=True)
        ws.pump(2.0)
        idx = next_index(s)
        s.cmd_ok(f"QT ws_slow {SLOW_MS} {SLOW_PUSHES}")
        t0 = time.monotonic()
        frames = 0
        late = 0
        while time.monotonic() - t0 < SLOW_PUSHES * 1.0 + 6:
            try:
                f = ws.frame(timeout=1.0)
            except TimeoutError:
                continue
            except (ConnectionError, OSError) as e:
                raise AssertionError(f"the device closed the slow-ACKing app's /ws: {e!r}") from e
            assert f is not None, "the device closed the slow-ACKing app's /ws"
            frames += 1
            if time.monotonic() - t0 > SLOW_PUSHES * 1.0:
                late += 1
        holds = [t for i, at, t in seen.since(idx) if t in HOLDS]
        print(f"\n{frames} frames during and after {SLOW_PUSHES} slow pushes; {late} after them; holds {holds}")
        assert not holds, f"the walk was held while its app was there: {holds}"
        assert late > 0, "no frame arrived after the slow pushes ended"
        st, body = http(s, "POST", "/api/program/stop")
        assert st == 200, (st, body)
    finally:
        seen.close()
        s.stop_pacer()
