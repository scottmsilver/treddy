#!/usr/bin/env python3
"""Hold a slow walk on the belt the way the app does and count app-lease
lapses (bd precor-9_3x-wxcs).

The app's manual run lives on a 4 s lease the board renews only while it hears
the app's /ws (`reqbudget::conn::WS_HEARD_US` = 7 s; `control::keep_app_leases`).
If the board's radio goes deaf for ~10-11 s (`APP_SILENCE_US`), a walking user's belt is held at 0
("session: ended disconnect (safety cut: true)"). This holds one /ws (and
reopens it if it goes quiet, as the app does), quick-starts a slow manual run,
polls /api/status and /api/program once a second like the app's REST lane, and
optionally fires an mDNS storm (storm_replay.storm) at chosen moments. Each
lapse is timed and, with --restart, the walk is started again.

BELT MOVES. Run it only with the belt clear. Speed is capped at 2.0 mph; any
fault, a mode other than emulate, or a motor report above 2.3 mph stops the
program and exits.

  uv run --no-project --with websocket-client python lease_soak.py HOST \
      [--mph 1.0] [--minutes 5] [--storm-at 60,180] [--restart 5]

Exit: 0 no lapse, 1 lapse(s), 2 aborted (unsafe or could not start).
"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from appsim import Lane, live_ws  # noqa: E402
from storm_replay import storm  # noqa: E402

MAX_MPH = 2.0
MOTOR_LIMIT_MPH = 2.3
# No frame for this long: reopen the /ws. Past the device's silence window
# (reqbudget::conn::APP_SILENCE_US, 10 s): a reopen inside it closes the old
# socket (which stops renewal at once) and needs a fresh handshake, so it
# turned a 6-10 s stall the device now rides out into a lapse. The Android app
# itself never reopens on silence (OkHttp readTimeout 30 s, no pingInterval).
WS_QUIET_S = 12.0


def ts() -> str:
    return time.strftime("%T")


class WsKeeper(threading.Thread):
    """One app-like /ws, reopened whenever it goes quiet."""

    def __init__(self, host: str, port: int) -> None:
        super().__init__(daemon=True)
        self.host, self.port = host, port
        self.stop = threading.Event()
        self.last = time.monotonic()
        self.reopens = 0
        self.opened = threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            frames: queue.Queue = queue.Queue()
            with live_ws(self.host, self.port, frames) as (ok, err):
                if ok:
                    self.opened.set()
                    self.last = time.monotonic()
                else:
                    print(f"{ts()} ws: open failed {err}", flush=True)
                while ok and not self.stop.is_set():
                    try:
                        frames.get(timeout=0.5)
                        self.last = time.monotonic()
                    except queue.Empty:
                        if time.monotonic() - self.last > WS_QUIET_S:
                            print(f"{ts()} ws: quiet {WS_QUIET_S:.0f} s, reopening", flush=True)
                            break
            if not self.stop.is_set():
                self.reopens += 1
                time.sleep(1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--mph", type=float, default=1.0)
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--storm-at", default="", help="seconds after the walk starts, comma separated")
    ap.add_argument("--rate", type=float, default=100.0)
    ap.add_argument("--secs", type=float, default=5.0)
    ap.add_argument("--restart", type=int, default=5, help="restart the walk after a lapse, at most this often")
    ap.add_argument("--no-belt", action="store_true",
                    help="control: hold the /ws and poll, never start the belt; counts /ws stalls only")
    a = ap.parse_args(argv)
    if not 0.5 <= a.mph <= MAX_MPH:
        ap.error(f"--mph must be within 0.5-{MAX_MPH}")
    lane = Lane(a.host, a.port, 15)

    def reset() -> None:
        # A timed-out request leaves http.client mid-exchange; the app's OkHttp
        # would drop that connection and open another.
        if lane.conn is not None:
            lane.conn.close()
        lane.conn = None

    def status() -> dict:
        _, d, _ = lane.request("GET", "/api/status")
        return d if isinstance(d, dict) else {}

    def running() -> bool:
        """Walking: the program runs and is not paused. A lost lease
        safety-pauses the program, which stays `running` (paused)."""
        _, d, _ = lane.request("GET", "/api/program")
        return isinstance(d, dict) and d.get("running") is True and d.get("paused") is not True

    def start() -> bool:
        # A keep-alive the board closed fails the POST before it is sent or
        # answered; one retry on a fresh connection is what the app's OkHttp
        # does, and a second quick-start only restarts the same slow walk.
        for attempt in (0, 1):
            try:
                st, d, _ = lane.request("POST", "/api/program/quick-start",
                                        {"speed": a.mph, "incline": 0.0, "duration_minutes": a.minutes + 5})
            except Exception as e:  # noqa: BLE001
                reset()
                print(f"{ts()} quick-start failed: {type(e).__name__}", flush=True)
                if attempt:
                    return False
                continue
            print(f"{ts()} quick-start {a.mph} mph -> {st} {d if st != 200 else ''}", flush=True)
            return st == 200
        return False

    def stop_belt(why: str) -> None:
        for _ in range(5):
            try:
                st, _, _ = lane.request("POST", "/api/program/stop")
                if st == 200:
                    break
            except Exception:  # noqa: BLE001 - keep trying to stop
                reset()
                time.sleep(1)
        print(f"{ts()} STOP: {why}", flush=True)

    if float(status().get("emu_speed_mph") or 0) > 0.05:
        print("belt already moving; refusing", file=sys.stderr)
        return 2
    ws = WsKeeper(a.host, a.port)
    ws.start()
    if not ws.opened.wait(15):
        ws.stop.set()
        print("/ws did not open", file=sys.stderr)
        return 2
    storms = sorted(float(x) for x in a.storm_at.split(",") if x.strip())
    lapses: list[str] = []
    t0 = time.monotonic()
    if not a.no_belt and not start():
        ws.stop.set()
        return 2
    walking_since = time.monotonic()
    rc = 0
    try:
        while time.monotonic() - t0 < a.minutes * 60:
            el = time.monotonic() - t0
            if storms and el >= storms[0]:
                storms.pop(0)
                threading.Thread(target=storm, args=(a.rate, a.secs, int(el)), daemon=True).start()
                print(f"{ts()} storm fired at +{el:.0f} s", flush=True)
            try:
                s = status()
                run = running()
            except Exception as e:  # noqa: BLE001 - a REST hiccup is not a lapse
                print(f"{ts()} poll failed: {type(e).__name__}", flush=True)
                reset()
                time.sleep(1)
                continue
            m = s.get("motor") or {}
            try:
                mot = int(m.get("hmph", ""), 16) / 100
            except ValueError:
                mot = None
            # "entering" is the controller taking the belt (relay settling);
            # anything else while the walk runs is not what was asked for.
            settled = time.monotonic() - walking_since > 5
            if s.get("fault"):
                stop_belt(f"unsafe: fault={s.get('fault')} mode={s.get('mode')}")
                return 2
            # The board handing the belt back to the console (proxy) while the
            # walk should run is the lease gone too: count it as a lapse.
            if settled and s.get("mode") not in (None, "emulate", "entering"):
                run = False
            if mot is not None and mot < 2.55 and mot > MOTOR_LIMIT_MPH:
                stop_belt(f"motor reports {mot} mph")
                return 2
            cmd = float(s.get("emu_speed_mph") or 0)
            if not a.no_belt and not run and time.monotonic() - walking_since > 5:
                quiet = time.monotonic() - ws.last
                lapses.append(f"{ts()} +{el:.0f}s lapse: program stopped/paused or mode {s.get('mode')}, cmd {cmd} mph, ws last frame {quiet:.1f} s ago")
                print(lapses[-1], flush=True)
                if len(lapses) > a.restart:
                    break
                time.sleep(3)
                if not start():
                    rc = 2
                    break
                walking_since = time.monotonic()
            time.sleep(1)
    finally:
        stop_belt("end of soak")
        ws.stop.set()
        time.sleep(2)
        try:
            print(f"{ts()} final: belt {status().get('emu_speed_mph')} mph, program running {running()}", flush=True)
        except Exception as e:  # noqa: BLE001
            reset()
            print(f"{ts()} final status unreadable: {type(e).__name__}", flush=True)
    print(f"lapses: {len(lapses)} in {a.minutes:.1f} min{' (no belt)' if a.no_belt else ''}; "
          f"ws went quiet {WS_QUIET_S:.0f} s and was reopened {ws.reopens} times")
    for line in lapses:
        print("  " + line)
    return rc or (1 if lapses else 0)


if __name__ == "__main__":
    sys.exit(main())
