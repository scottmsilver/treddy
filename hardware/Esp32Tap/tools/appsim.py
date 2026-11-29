#!/usr/bin/env python3
"""Drive a treadmill server the way the Android app does, from the command line.

Faster than the emulator for device work: the same endpoints, the same /ws, and
the same connection shape as the app (2 keep-alive REST lanes plus one /ws,
kotlin AppModule.withinDeviceSocketBudget), against the ESP32 or the Pi.

Commands:
  boot             the app's start-up burst on 2 lanes beside a live /ws; timings and failures
  status|program|runs|profiles|hrm|workouts|history
                   one GET, printed
  quick [MPH]      quick-start a manual program (default 3.0 mph, 60 min)
  stop             stop the program
  speed MPH | incline PCT
  watch [SECS]     print /ws frames, one summary line each
  soak [N]         repeat `boot` N times (default 20) and count failures

Needs: uv run --no-project --with websocket-client python appsim.py HOST CMD ...
HOST is an address or name, with or without :port (default 8000). The device's
certificate is self-signed, so it is not verified, exactly as the app does.

BENCH ONLY unless the server is the one you mean to drive: `quick` and `speed`
move a real belt when the server is on a treadmill.
"""

from __future__ import annotations

import argparse
import http.client
import json
import queue
import ssl
import sys
import threading
import time
from contextlib import contextmanager

import websocket  # websocket-client

LANES = 2  # REST connections the app holds (AppModule.REST_LANES)
BOOT = ["/api/profiles", "/api/profile/active", "/api/status", "/api/program",
        "/api/programs/history", "/api/workouts", "/api/runs", "/api/hrm", "/api/user"]
TLS = ssl.create_default_context()
TLS.check_hostname = False
TLS.verify_mode = ssl.CERT_NONE


class Lane:
    """One keep-alive HTTPS connection, reconnected when the server closes it."""

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.conn: http.client.HTTPSConnection | None = None
        self.handshakes = 0

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, object, float]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        for attempt in (0, 1):
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=TLS)
                self.handshakes += 1
            t0 = time.monotonic()
            try:
                self.conn.request(method, path, body=data, headers=headers)
                r = self.conn.getresponse()
                raw = r.read()
                dt = time.monotonic() - t0
                try:
                    payload: object = json.loads(raw) if raw else None
                except ValueError:
                    payload = raw.decode(errors="replace")
                return r.status, payload, dt
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                # A keep-alive the server closed. Retry once on a new
                # connection, but only a GET: the server may have acted on a
                # POST before the socket dropped, and a second quick-start or
                # speed change is not harmless.
                self.conn.close()
                self.conn = None
                if attempt or method != "GET":
                    raise
        raise AssertionError("unreachable")


@contextmanager
def live_ws(host: str, port: int, frames: queue.Queue | None = None):
    """A /ws held open for the duration, like the app's TreadmillWebSocket."""
    opened = threading.Event()
    err: list[str] = []

    def on_message(_ws, msg: str) -> None:
        if frames is not None:
            frames.put(msg)

    ws = websocket.WebSocketApp(
        f"wss://{host}:{port}/ws",
        on_open=lambda _ws: opened.set(),
        on_message=on_message,
        on_error=lambda _ws, e: err.append(repr(e)),
    )
    t = threading.Thread(target=ws.run_forever, kwargs={"sslopt": {"cert_reqs": ssl.CERT_NONE}}, daemon=True)
    t.start()
    ok = opened.wait(15)
    try:
        yield ok, err
    finally:
        ws.close()


def boot(host: str, port: int, timeout: float, quiet: bool = False) -> int:
    """The app's start-up burst. Returns the number of failures."""
    failures = 0
    with live_ws(host, port) as (ok, err):
        if not ok:
            print(f"/ws: did not open {err}")
            failures += 1
        else:
            print("/ws: open") if not quiet else None
        lanes = [Lane(host, port, timeout) for _ in range(LANES)]
        work: queue.Queue = queue.Queue()
        for p in BOOT:
            work.put(p)
        lock = threading.Lock()
        results: list[tuple[str, str]] = []

        def run(lane: Lane) -> None:
            nonlocal failures
            while True:
                try:
                    p = work.get_nowait()
                except queue.Empty:
                    return
                try:
                    status, _, dt = lane.request("GET", p)
                    line = f"{status} {dt*1000:6.0f} ms"
                    bad = status != 200
                except Exception as e:  # noqa: BLE001 - every failure is a finding here
                    line, bad = f"FAIL {type(e).__name__}: {e}", True
                with lock:
                    failures += bad
                    results.append((p, line))

        threads = [threading.Thread(target=run, args=(lane,)) for lane in lanes]
        t0 = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        total = time.monotonic() - t0
        if not quiet:
            for p, line in results:
                print(f"  {p:24} {line}")
        print(f"boot: {len(BOOT)} requests on {LANES} lanes in {total:.2f} s, "
              f"{sum(l.handshakes for l in lanes)} TLS handshakes, {failures} failures")
    return failures


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("host")
    ap.add_argument("cmd")
    ap.add_argument("arg", nargs="?")
    ap.add_argument("--timeout", type=float, default=15.0)
    a = ap.parse_args(argv)
    host, _, port_s = a.host.partition(":")
    port = int(port_s or 8000)
    lane = Lane(host, port, a.timeout)

    def show(method: str, path: str, body: dict | None = None) -> int:
        status, payload, dt = lane.request(method, path, body)
        print(f"{method} {path} -> {status} in {dt*1000:.0f} ms")
        print(json.dumps(payload, indent=1) if isinstance(payload, (dict, list)) else payload)
        return 0 if status == 200 else 1

    gets = {"status": "/api/status", "program": "/api/program", "runs": "/api/runs", "profiles": "/api/profiles",
            "hrm": "/api/hrm", "workouts": "/api/workouts", "history": "/api/programs/history"}
    if a.cmd in gets:
        return show("GET", gets[a.cmd])
    if a.cmd == "quick":
        try:
            mph = float(a.arg or 3.0)
        except ValueError:
            ap.error("quick takes a speed in mph, e.g. `quick 2.5`")
        return show("POST", "/api/program/quick-start", {"speed": mph, "incline": 0.0, "duration_minutes": 60})
    if a.cmd == "stop":
        return show("POST", "/api/program/stop")
    if a.cmd in ("speed", "incline"):
        try:
            value = float(a.arg)
        except (TypeError, ValueError):
            ap.error(f"{a.cmd} needs a number, e.g. `{a.cmd} 2.5`")
        return show("POST", f"/api/{a.cmd}", {"value": value})
    if a.cmd == "boot":
        return 1 if boot(host, port, a.timeout) else 0
    if a.cmd == "soak":
        n = int(a.arg or 20)
        bad = sum(boot(host, port, a.timeout, quiet=True) > 0 for _ in range(n))
        print(f"soak: {n} boots, {bad} with failures")
        return 1 if bad else 0
    if a.cmd == "watch":
        frames: queue.Queue = queue.Queue()
        end = time.monotonic() + float(a.arg or 10)
        with live_ws(host, port, frames) as (ok, err):
            if not ok:
                print(f"/ws: did not open {err}")
                return 1
            while time.monotonic() < end:
                try:
                    msg = frames.get(timeout=max(0.0, end - time.monotonic()))
                except queue.Empty:
                    break
                try:
                    d = json.loads(msg)
                    keys = {k: d[k] for k in ("mode", "speed", "emu_speed_mph", "relay", "running", "total_elapsed",
                                               "heart_rate") if k in d}
                    print(f"{time.strftime('%H:%M:%S')} {d.get('type', '?'):8} {keys}")
                except ValueError:
                    print(msg[:120])
        return 0
    ap.error(f"unknown command {a.cmd!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
