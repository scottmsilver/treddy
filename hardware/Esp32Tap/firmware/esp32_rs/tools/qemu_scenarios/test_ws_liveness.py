"""How long the app's manual run outlives its `/ws` (bd precor-9_3x-8hri).

The app's manual lease is 4 s (`MANUAL_LEASE_US`) and `/ws` renews it once a
second while a client is connected (`control::keep_app_leases`, called from
the session recorder while `ws::any_client()`). So the belt must be held at
zero within the lease plus one renewal period of the app going away:
`BOUND_US`, measured in GUEST time from the instant the client left to the
first deadman hold in the controller's audit ring.

On board 1 it was 3.3-8.7 s after a clean close. Every way an app can leave is
measured over `TRIALS` trials, each at a different phase against the 1 s
renewal tick:

* `close`: the RFC 6455 close handshake, then the TCP close, exactly as
  websocket-client's `WebSocket.close()` does it (what `appsim.py live_ws`
  runs);
* `fin`: the TCP close with no close frame (an app process that is killed);
* `rst`: an abortive close (SO_LINGER 0);
* `silent`: the client stops reading and never closes: no FIN, no RST. The
  kernel under it still ACKs, so nothing at the TCP layer can tell; only the
  app protocol can (the device PINGs, `reqbudget::conn::WS_HEARD_US`);
* `mute`: the client keeps reading but never answers a PING (an app whose
  UI thread froze with its socket alive).

SILENCE GETS THE LONGER WINDOW (owner decision 2026-11-30, "longer window"):
a silent or mute app keeps its run for ~10 s (`reqbudget::conn::APP_SILENCE_US`,
was ~6-7 s), so a Wi-Fi stall on board 1 no longer holds a walking user's belt.
Its run must still be commanded `SILENT_HOLD_MIN_US` after it went quiet and be
held by `SILENT_BOUND_US`. A clean leave (close, FIN, RST) releases as fast as
before: `BOUND_US`.

Every renewal the controller records after the client left (`owner_heartbeat`)
is printed with its offset, which is the mechanism when a trial runs long.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ws_liveness.py -q -s
"""

from __future__ import annotations

import json
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10
WIRE_3 = b"[hmph:12C]"  # 3.00 mph
TRIALS = 10
#: The 4 s lease plus one 1 s renewal period.
BOUND_US = 5_000_000
#: A client that goes silent: the app's silence window (10 s from when it was
#: last heard, `APP_SILENCE_US`), plus 1 s for the renewal tick and 1 s for
#: the harness's polling.
SILENT_BOUND_US = 12_000_000
#: ...and its run is still commanded this long after it went quiet: the last
#: PONG lands up to ~1 s before the client stops, so 10 s from then is >= 9 s
#: from here; 8 s leaves a second of margin. The window before the owner's
#: decision held the belt at 5-7 s.
SILENT_HOLD_MIN_US = 8_000_000
SILENT = ("silent", "mute")
HOLDS = ("hold_zero:lease_expired", "hold_zero:owner_disconnect")


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def armed(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=240)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def next_index(s) -> int:
    ev = s.audit_events()
    return ev[-1][0] + 1 if ev else 0


class Seen:
    """Host arrival time of every audit event, sampled every 20 ms."""

    def __init__(self, s) -> None:
        self.s = s
        self.at: dict[int, tuple[float, str]] = {}
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            for i, t in self.s.audit_events():
                self.at.setdefault(i, (now, t))
            time.sleep(0.02)

    def since(self, idx: int) -> list[tuple[int, float, str]]:
        return sorted((i, at, t) for i, (at, t) in list(self.at.items()) if i >= idx)

    def close(self) -> None:
        self._stop.set()
        self._t.join(2)


def open_ws(s, rcvbuf: int | None = None):
    ws = wsc.WsClient(s, rcvbuf=rcvbuf).__enter__()
    assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
    return ws


def leave(ws, how: str) -> None:
    if how == "close":
        # websocket-client: send CLOSE, wait up to 3 s for the reply, shut down.
        ws.send(0x8, struct.pack("!H", 1000))
        end = time.monotonic() + 3
        try:
            while time.monotonic() < end:
                ws.tls.settimeout(max(0.05, end - time.monotonic()))
                b = ws.tls.recv(4096)
                if not b:
                    break
                if b"\x88" in b:
                    break
        except (socket.timeout, ssl.SSLError, OSError):
            pass
        try:
            ws.tls.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        ws.tls.close()
    elif how == "fin":
        ws.tls.close()
    elif how == "rst":
        ws.tls.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        ws.tls.close()
    elif how in SILENT:
        pass  # silent: stopped reading; mute: reads on, never PONGs
    else:
        raise AssertionError(how)


def start_run(s, first: bool) -> None:
    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200 and body.get("ok") is True, (st, body)
    if first:
        s.wait_tx_contains(WIRE_3, timeout=60)
    deadline = time.monotonic() + 30
    while True:
        st, now = http(s, "GET", "/api/status")
        if st == 200 and now.get("speed") == 3.0 and now.get("mode") == "emulate":
            return
        assert time.monotonic() < deadline, now
        time.sleep(0.2)


@pytest.mark.parametrize("how", ["close", "fin", "rst", "silent", "mute"])
def test_the_manual_run_stops_within_the_lease_of_the_app_leaving(qemu, how, record_property):
    s = armed(qemu)
    seen = Seen(s)
    bound = SILENT_BOUND_US if how in SILENT else BOUND_US
    results: list[int] = []
    try:
        for trial in range(TRIALS):
            ws = open_ws(s, rcvbuf=4096 if how == "silent" else None)
            start_run(s, first=trial == 0)
            # A different phase against the 1 s renewal tick every trial.
            ws.pump(1.0 + trial / TRIALS)
            idx = next_index(s)
            t0 = s.state()["t_us"]
            h0 = time.monotonic()
            if how == "mute":
                ws.answer_pings = False
            else:
                ws.stop_reading()
            leave(ws, how)
            deadline = time.monotonic() + 60
            hold = None
            while hold is None:
                hold = next(((i, at, t) for i, at, t in seen.since(idx) if t in HOLDS), None)
                assert time.monotonic() < deadline, f"trial {trial}: no hold; {seen.since(idx)[-20:]}"
                time.sleep(0.02)
            dt = s.state()["t_us"] - t0
            beats = [round(at - h0, 2) for i, at, t in seen.since(idx) if t == "owner_heartbeat" and i < hold[0]]
            print(f"\n{how} trial {trial}: hold {hold[2]} {dt / 1e6:.2f} s after leaving; renewals after: {beats}")
            results.append(dt)
            if how in SILENT:
                ws.stop_reading()
                ws.tls.close()
            # The deadman safety-pauses the manual run; the one Stop ends it so
            # the next trial starts a fresh one.
            st, body = http(s, "POST", "/api/program/stop")
            assert st == 200, (st, body)
    finally:
        seen.close()
        s.stop_pacer()
    # In the junit report too, which keeps the numbers of a passing run.
    record_property("close_to_hold_s", " ".join(f"{r / 1e6:.2f}" for r in results))
    print(f"\n{how}: close-to-hold over {len(results)} trials: "
          f"min {min(results) / 1e6:.2f} max {max(results) / 1e6:.2f} s (bound {bound / 1e6:.1f} s)")
    assert max(results) <= bound, f"{how}: the run outlived the app by {max(results)} us: {results}"
    if how in SILENT:
        assert min(results) >= SILENT_HOLD_MIN_US, (
            f"{how}: a quiet app lost its run after {min(results)} us, inside the "
            f"{SILENT_HOLD_MIN_US / 1e6:.0f} s it must keep it: {results}")
