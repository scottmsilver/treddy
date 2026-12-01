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

import contextlib
import re
import ssl
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ESP32_RS = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from test_ws_liveness import HOLDS, Seen, armed, http, next_index, open_ws, start_run  # noqa: E402

#: Board 1's slow pushes took 526-698 ms; over the 500 ms push budget.
SLOW_MS = 700
SLOW_PUSHES = 8

_UNHEARD = re.search(
    r"pub const WS_UNHEARD_REAP_US: i64 = ([\d_]+);",
    (ESP32_RS / "reqbudget" / "src" / "conn.rs").read_text(),
)
WS_UNHEARD_REAP_S = int(_UNHEARD.group(1).replace("_", "")) / 1e6 if _UNHEARD else 15.0
_UNANSWERING_CLOSED = re.compile(r"http: closing unanswering /ws fd \d+ \((\d+) ms unheard")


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


def _max_ping_gap(times: list[float], t_start: float, t_end: float) -> float:
    """Largest gap between PINGs in [t_start, t_end] (including boundaries)."""
    in_win = [t for t in times if t_start <= t <= t_end]
    pts = [t_start, *in_win, t_end]
    return max(b - a for a, b in zip(pts, pts[1:]))


def _closed_by_device(ws: wsc.WsClient, deadline: float) -> float | None:
    """Return monotonic time when the device closes `ws`, or None if still open."""
    while time.monotonic() < deadline:
        try:
            if ws.frame(timeout=max(0.05, min(0.5, deadline - time.monotonic()))) is None:
                return time.monotonic()
        except TimeoutError:
            continue
        except (OSError, ConnectionError, ssl.SSLError):
            return time.monotonic()
    return None


def test_every_writable_ws_is_pinged_every_push_under_slow_acks(qemu):
    """Under `QT ws_slow`, the 500 ms data-push budget must not starve other
    writable `/ws` sockets of PINGs (bd precor-9_3x-cuc5).

    With 5 answering + 1 mute `/ws` and every slow data push exceeding the
    500 ms budget, breaking out of the push loop left each client unPINGed for
    ~6 s at a time (starving responsive clients and letting a mute client
    outlast the reap window). Sending a non-blocking PING-only record to every
    writable `/ws` on every push keeps inter-PING gaps bounded (~1 s) for
    every client and ensures the mute `/ws` is still reaped on time.
    """
    n_answering = 5
    max_gap_bound_s = 3.5
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=240)
    with contextlib.ExitStack() as stack:
        clients = []
        for _ in range(n_answering):
            c = stack.enter_context(wsc.WsClient(s, answer_pings=True))
            assert c.frame(timeout=20) == {"type": "connection", "connected": True}
            clients.append(c)
        # Let every answering client see at least one PING before starting slow pushes.
        ready_deadline = time.monotonic() + 15.0
        while time.monotonic() < ready_deadline:
            if all(len(c.ping_times()) >= 1 for c in clients):
                break
            time.sleep(0.1)
        assert all(len(c.ping_times()) >= 1 for c in clients), (
            f"clients did not receive initial PING: {[len(c.ping_times()) for c in clients]}"
        )

        # Arm slow pushes long enough to span the entire mute reap window.
        s.cmd_ok(f"QT ws_slow {SLOW_MS} 35")
        mark = s.line_count()
        mute = stack.enter_context(wsc.WsClient(s, answer_pings=False))
        assert mute.frame(timeout=20) == {"type": "connection", "connected": True}
        t_start = time.monotonic()

        # Wait for the mute /ws to be closed by the device while all 5 answering
        # clients stay open under continuous slow data pushes.
        reap_deadline = t_start + WS_UNHEARD_REAP_S + 8.0
        mute_closed_at = _closed_by_device(mute, reap_deadline)
        # Observe at least WS_UNHEARD_REAP_S seconds total so PING gaps are
        # measured over a full multi-client rotation window.
        min_end = t_start + WS_UNHEARD_REAP_S
        if time.monotonic() < min_end:
            time.sleep(min_end - time.monotonic())
        t_end = time.monotonic()

        # Clear any remaining ws_slow before checking post-slow status frames.
        s.cmd_ok("QT ws_slow 0 0")

        gaps = [_max_ping_gap(c.ping_times(), t_start, t_end) for c in clients]
        counts = [sum(1 for t in c.ping_times() if t_start <= t <= t_end) for c in clients]
        mute_pings = sum(1 for t in mute.ping_times() if t_start <= t <= (mute_closed_at or t_end))
        reasons = [int(m.group(1)) for ln in s.lines()[mark:] if (m := _UNANSWERING_CLOSED.search(ln))]
        print(
            f"\ncuc5: window={t_end - t_start:.1f}s answering_pings={counts} "
            f"max_gaps_s={[round(g, 2) for g in gaps]} "
            f"mute_pings={mute_pings} mute_closed_s="
            f"{None if mute_closed_at is None else round(mute_closed_at - t_start, 2)} "
            f"reap_reasons_ms={reasons}"
        )

        # 1. Every answering client got PINGed on nearly every push (no budget starvation).
        assert max(gaps) <= max_gap_bound_s, (
            f"slow pushes starved writable /ws clients of PINGs: "
            f"max_gaps_s={[round(g, 2) for g in gaps]} (bound {max_gap_bound_s}s), counts={counts}"
        )
        assert min(counts) >= 8, f"too few PINGs during {t_end - t_start:.1f}s window: {counts}"

        # 2. The mute /ws was PINGed continuously and reaped on time (neither
        #    prematurely nor outlasting the 15 s reap rule).
        assert mute_closed_at is not None, (
            f"mute /ws survived past {WS_UNHEARD_REAP_S + 8.0:.0f}s under slow pushes "
            f"(mute_pings={mute_pings})"
        )
        assert mute_closed_at - t_start <= WS_UNHEARD_REAP_S + 4.0, (
            f"mute /ws outlasted the reap window: closed after {mute_closed_at - t_start:.2f}s "
            f"(bound {WS_UNHEARD_REAP_S + 4.0:.1f}s, reasons={reasons})"
        )
        assert reasons and min(reasons) >= WS_UNHEARD_REAP_S * 1000, (
            f"mute /ws not reaped for silence: reasons={reasons}"
        )
        assert max(reasons) <= (WS_UNHEARD_REAP_S + 3.0) * 1000, (
            f"mute /ws reaped too late under slow pushes: reasons={reasons} "
            f"(upper bound {(WS_UNHEARD_REAP_S + 3.0) * 1000:.0f} ms)"
        )
        assert mute_pings >= 8, f"mute /ws was starved of PINGs before reap: mute_pings={mute_pings}"

        # 3. Every answering client is still open and delivering status frames.
        for i, c in enumerate(clients):
            c.collect(0.2)
            frames = c.collect(3.0)
            assert any(f.get("type") == "status" for f in frames), (
                f"answering client {i} stopped receiving status frames: {frames[:3]}"
            )
