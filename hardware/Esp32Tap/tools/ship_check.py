#!/usr/bin/env python3
"""Is this treadmill server ready to ship? One verdict, exit 0 only when READY.

The Esp32Tap counterpart of deploy/ship-check.sh. It speaks to the device the
way the Android app does (appsim.Lane for REST, appsim.live_ws for /ws).

  --nobelt   Never moves the belt. Checks: status shape, profiles, history and
             workouts, the /ws frame shapes the app parses
             (ServerMessages.kt), every documented route answering, TLS,
             the FTMS advertisement (0x1826) and passive BLE "TRDY" discovery
             beacon (0xFFFF Manufacturer Specific Data matching HOST:PORT;
             bleak, skipped with a note when there is no adapter).
  --belt     Moves the belt, at most MAX_MPH, and ONLY with --i-confirm-belt-clear
             (nobody on it, belt physically clear). Steps: quick start 1.0 mph,
             speed change, incline 1 %, pause and resume, stop holding at 0,
             then the deadman (close /ws, belt at 0 within 5 s), then the
             silent deadman (a /ws that stops answering: the belt still runs
             8 s after it opened and is at 0 by 12 s; owner decision 2026-11-30,
             reqbudget::conn::APP_SILENCE_US = 10 s). Any unexpected
             result aborts to Stop, and the verdict is NOT READY unless the belt is
             confirmed at 0 at the end.

Both modes may be given; --belt implies the --nobelt checks run first.

Usage:
  uv run --no-project --with websocket-client [--with bleak] \\
      python ship_check.py HOST[:PORT] --nobelt
  ... python ship_check.py HOST[:PORT] --belt --i-confirm-belt-clear

HOST is an address or name (default port 8000). Self-signed TLS is accepted,
exactly as the app does. Result lines are PASS / FAIL / SKIP / INFO. SKIP never
fails the verdict; it says what was not proven.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from appsim import TLS, Lane, live_ws  # noqa: E402
from ble_beacon import (  # noqa: E402
    BLE_BEACON_COMPANY_ID,
    BLE_DEVICE_NAME,
    decode_ble_beacon,
)

DEFAULT_PORT = 8000
MAX_MPH = 2.0  # belt steps never command more than this
DEADMAN_S = 5.0  # clean close: the 4 s app lease runs out; the belt must be at 0 by 5 s
# A SILENT app (open /ws, no PONG) keeps its run APP_SILENCE_US = 10 s from when
# it was last heard (reqbudget::conn), +1 s renewal tick, +1 s polling.
SILENT_DEADMAN_S = 12.0
SILENT_HOLD_MIN_S = 8.0  # ...and it must still be running this long after
SETTLE_S = 20.0  # how long a commanded change may take to show in /api/status
FRAME_WINDOW_S = 8.0
SERVICE_FTMS = 0x1826
BLE_SCAN_S = 8.0
BLE_SERVICE_UUID_TMPL = "0000{:04x}-0000-1000-8000-00805f9b34fb"

# Every route the firmware documents. Keep in step with ROUTES in
# firmware/esp32_rs/tools/qemu_scenarios/test_route_table.py.
ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/"), ("GET", "/api/status"), ("POST", "/api/speed"), ("POST", "/api/incline"),
    ("GET", "/api/program"), ("POST", "/api/program/load"), ("POST", "/api/program/start"),
    ("POST", "/api/program/stop"), ("POST", "/api/reset"), ("POST", "/api/program/pause"),
    ("POST", "/api/program/skip"), ("POST", "/api/program/prev"), ("POST", "/api/program/extend"),
    ("POST", "/api/program/adjust-duration"), ("POST", "/api/program/quick-start"),
    ("GET", "/api/programs/history"), ("GET", "/api/workouts"), ("GET", "/api/runs"),
    ("POST", "/api/workouts"), ("POST", "/api/programs/history/ship-check-probe/load"),
    ("POST", "/api/workouts/ship-check-probe/load"), ("PUT", "/api/workouts/ship-check-probe"),
    ("DELETE", "/api/workouts/ship-check-probe"), ("GET", "/api/profiles"), ("POST", "/api/profiles"),
    ("GET", "/api/profile/active"), ("POST", "/api/profile/select"), ("POST", "/api/profile/guest"),
    ("POST", "/api/profile/guest/convert"), ("GET", "/api/user"), ("PUT", "/api/user"),
    ("PUT", "/api/profiles/ship-check-probe"), ("POST", "/api/profiles/ship-check-probe/avatar"),
    ("DELETE", "/api/profiles/ship-check-probe"), ("GET", "/api/hrm"), ("POST", "/api/hrm/select"),
    ("POST", "/api/hrm/forget"), ("POST", "/api/hrm/scan"), ("POST", "/api/chat"),
    ("GET", "/api/chat"), ("GET", "/api/coach"), ("POST", "/api/coach/key"), ("POST", "/api/coach/url"),
)

# Fields the Kotlin models declare WITHOUT a default: an omission or a wrong
# type kills the frame in the app (ServerMessages.kt). Booleans are strict.
REQUIRED: dict[str, dict[str, object]] = {
    "status": {"proxy": bool, "emulate": bool, "emu_speed": int, "emu_speed_mph": (int, float),
               "emu_incline": (int, float), "treadmill_connected": bool},
    "program": {"running": bool, "paused": bool, "completed": bool, "current_interval": int,
                "interval_elapsed": (int, float), "total_elapsed": (int, float),
                "total_duration": (int, float)},
    "session": {"active": bool, "elapsed": (int, float), "distance": (int, float),
                "vert_feet": (int, float), "wall_started_at": str},
    "connection": {"connected": bool},
    "hr": {"bpm": int, "connected": bool},
    "scan_result": {"devices": list},
    "kv": {"source": str, "key": str, "value": str},
}


class Report:
    def __init__(self) -> None:
        self.fails: list[str] = []
        self.skips: list[str] = []

    def _line(self, tag: str, name: str, msg: str) -> None:
        print(f"  {tag:<5} {name:<26} {msg}", flush=True)

    def ok(self, name: str, msg: str = "") -> None:
        self._line("PASS", name, msg)

    def fail(self, name: str, msg: str = "") -> None:
        self._line("FAIL", name, msg)
        self.fails.append(name)

    def skip(self, name: str, msg: str) -> None:
        self._line("SKIP", name, msg)
        self.skips.append(name)

    def info(self, name: str, msg: str) -> None:
        self._line("INFO", name, msg)

    def check(self, name: str, cond: bool, good: str = "", bad: str = "") -> bool:
        (self.ok(name, good) if cond else self.fail(name, bad))
        return cond


def type_problems(kind: str, frame: dict) -> list[str]:
    """Missing or wrong-typed fields the app would choke on, for frame/object `kind`."""
    out = []
    for field, want in REQUIRED.get(kind, {}).items():
        if field not in frame:
            out.append(f"{kind}.{field} missing")
            continue
        v = frame[field]
        if want is bool:
            good = isinstance(v, bool)
        elif want is int:
            good = isinstance(v, int) and not isinstance(v, bool)
        elif want == (int, float):
            good = isinstance(v, (int, float)) and not isinstance(v, bool)
        else:
            good = isinstance(v, want)  # type: ignore[arg-type]
        if not good:
            out.append(f"{kind}.{field} is {type(v).__name__}, want {want}")
    return out


def get(lane: Lane, path: str) -> tuple[int, object]:
    status, payload, _ = lane.request("GET", path)
    return status, payload


# ----------------------------------------------------------------- nobelt checks

def check_status(r: Report, lane: Lane) -> None:
    st, body = get(lane, "/api/status")
    if not r.check("status_200", st == 200 and isinstance(body, dict), "GET /api/status", f"{st} {body!r:.80}"):
        return
    assert isinstance(body, dict)
    probs = type_problems("status", body)
    r.check("status_shape", not probs, "fields the app requires are present and typed", "; ".join(probs))
    if "emu_speed_mph" in body:
        r.info("belt_speed", f"emu_speed_mph={body['emu_speed_mph']} emulate={body.get('emulate')}")
    r.info("console", f"treadmill_connected={body.get('treadmill_connected')}")


def check_records(r: Report, lane: Lane) -> None:
    st, prof = get(lane, "/api/profiles")
    items = prof.get("profiles") if isinstance(prof, dict) else prof
    good = st == 200 and isinstance(items, list) and all(isinstance(p, dict) and "id" in p and "name" in p for p in items)
    r.check("profiles", good, f"{len(items) if isinstance(items, list) else '?'} profiles", f"{st} {prof!r:.120}")
    st, act = get(lane, "/api/profile/active")
    r.check("profile_active", st == 200 and isinstance(act, dict) and isinstance(act.get("guest_mode", False), bool),
            "active profile answers", f"{st} {act!r:.120}")
    for name, path in (("history", "/api/programs/history"), ("workouts", "/api/workouts"), ("runs", "/api/runs")):
        st, body = get(lane, path)
        rows = body if isinstance(body, list) else (body.get(name) if isinstance(body, dict) else None)
        good = st == 200 and isinstance(rows, list) and all(isinstance(x, dict) for x in rows)
        # id must be string-or-number for LenientStringSerializer; intervals a list when a program is present.
        if good:
            for x in rows:
                prog = x.get("program")
                if prog is not None and not (isinstance(prog, dict) and isinstance(prog.get("intervals"), list)):
                    good = False
        r.check(name, good, f"{len(rows) if isinstance(rows, list) else '?'} rows parse", f"{st} {body!r:.120}")
    st, prog = get(lane, "/api/program")
    probs = type_problems("program", prog) if isinstance(prog, dict) else ["not an object"]
    r.check("program", st == 200 and not probs, "GET /api/program parses", f"{st} {'; '.join(probs)}")
    st, hrm = get(lane, "/api/hrm")
    r.check("hrm_status", st == 200 and isinstance(hrm, dict), "GET /api/hrm", f"{st} {hrm!r:.80}")


def check_ws_frames(r: Report, host: str, port: int) -> None:
    frames: queue.Queue = queue.Queue()
    got: list[dict] = []
    with live_ws(host, port, frames) as (opened, err):
        if not r.check("ws_open", opened, "/ws upgrades", f"/ws did not open {err}"):
            return
        end = time.monotonic() + FRAME_WINDOW_S
        while time.monotonic() < end:
            try:
                msg = frames.get(timeout=max(0.0, end - time.monotonic()))
            except queue.Empty:
                break
            try:
                f = json.loads(msg)
            except ValueError:
                r.fail("ws_json", f"non-JSON frame {msg[:60]!r}")
                return
            if isinstance(f, dict):
                got.append(f)
    typed = [f for f in got if "type" in f]
    r.check("ws_typed", len(typed) == len(got) and bool(got), f"{len(got)} frames, all typed",
            f"{len(got) - len(typed)} frame(s) without `type` (the app drops them)")
    kinds = {f["type"] for f in typed}
    r.check("ws_hello", any(f["type"] == "connection" and f.get("connected") is True for f in typed),
            "connection hello received", "no {type:connection,connected:true} hello")
    r.check("ws_status", "status" in kinds, "status frames pushed", f"no status frame in {FRAME_WINDOW_S:.0f} s ({sorted(kinds)})")
    probs = [p for f in typed for p in type_problems(f["type"], f)]
    r.check("ws_shapes", not probs, f"{sorted(kinds)} parse as the app declares", "; ".join(sorted(set(probs))[:6]))


def check_routes(r: Report, lane: Lane) -> None:
    """Every route answers, without taking any action.

    GETs are real. For a mutating route the method is PATCH, which no route
    registers: IDF answers 405 for a URI that exists and 404 for one that does
    not, so presence is proven without a POST that could move the belt or
    change a profile on a real board.
    """
    missing = []
    for method, path in ROUTES:
        probe = method if method == "GET" else "PATCH"
        # IDF closes the socket after an error reply, so each probe gets its own
        # connection (a reused one would fail on the previous probe's close).
        fresh = Lane(lane.host, lane.port, lane.timeout)
        try:
            st, _payload, _ = fresh.request(probe, path)
        except Exception as e:  # noqa: BLE001 - a dropped socket is a finding
            missing.append(f"{method} {path}: {type(e).__name__}")
            continue
        # GET must answer 200 (GET /api/chat may also answer 501 when the AI
        # coach is offboarded to the companion app). PATCH is registered
        # nowhere, so a URI that exists answers IDF's 405 and one that does not
        # answers 404; anything else is unexpected and also a finding.
        expected = (200, 501) if (method, path) == ("GET", "/api/chat") else ((200,) if probe == "GET" else (405,))
        if st not in expected:
            missing.append(f"{method} {path}: {probe} -> {st}")
    r.check("routes", not missing, f"{len(ROUTES)} routes answer", "; ".join(missing[:8]))


def check_tls(r: Report, host: str, port: int) -> None:
    try:
        with socket.create_connection((host, port), timeout=10) as raw:
            with TLS.wrap_socket(raw, server_hostname=host) as tls:
                ver = tls.version()
                der = tls.getpeercert(binary_form=True)
    except Exception as e:  # noqa: BLE001
        r.fail("tls", f"handshake failed: {e!r}")
        return
    good = ver in ("TLSv1.2", "TLSv1.3") and bool(der)
    r.check("tls", good, f"{ver}, self-signed cert {len(der or b'')} bytes", f"weak or no cert: {ver}")
    # The app verifies nothing, but a plain-HTTP listener would be a regression.
    try:
        with socket.create_connection((host, port), timeout=5) as raw:
            raw.sendall(b"GET /api/status HTTP/1.0\r\n\r\n")
            raw.settimeout(5)
            first = raw.recv(64)
        r.check("tls_only", not first.startswith(b"HTTP/1") or b"400" in first[:20],
                "plain HTTP is not served", f"plain HTTP answered {first[:20]!r}")
    except (OSError, ssl.SSLError):
        r.ok("tls_only", "plain HTTP refused")


def check_ble(r: Report, host: str, port: int) -> None:
    try:
        from bleak import BleakScanner
    except ImportError:
        r.skip("ble_ftms", "bleak not installed (uv run --with bleak)")
        r.skip("ble_beacon", "bleak not installed (uv run --with bleak)")
        r.skip("ble_hrm", "bleak not installed")
        return

    async def scan():
        return await BleakScanner.discover(timeout=BLE_SCAN_S, return_adv=True)

    try:
        found = asyncio.run(scan())
    except Exception as e:  # noqa: BLE001 - no adapter, no BlueZ, no permission
        r.skip("ble_ftms", f"no usable Bluetooth adapter: {type(e).__name__}: {e}")
        r.skip("ble_beacon", f"no usable Bluetooth adapter: {type(e).__name__}: {e}")
        r.skip("ble_hrm", "no usable Bluetooth adapter")
        return
    ftms = BLE_SERVICE_UUID_TMPL.format(SERVICE_FTMS)
    hits = [
        (d.address, a.local_name or d.name, a)
        for d, a in found.values()
        if ftms in [u.lower() for u in a.service_uuids]
    ]
    treddy_hits = [h for h in hits if h[1] == BLE_DEVICE_NAME]
    r.check(
        "ble_ftms",
        bool(treddy_hits),
        f"FTMS (0x1826) advertised by {(treddy_hits[0][0], treddy_hits[0][1]) if treddy_hits else ''}",
        f"no {BLE_DEVICE_NAME!r} device advertises FTMS among {[(h[0], h[1]) for h in hits]} ({len(found)} seen)",
    )

    if host in ("127.0.0.1", "localhost", "::1"):
        r.skip("ble_beacon", "target is loopback (QEMU): BLE scan response is not on the air")
    else:
        try:
            target_ip = socket.gethostbyname(host)
        except OSError:
            target_ip = host
        decoded: list[tuple[str, str, tuple[bool, str, int]]] = []
        for d, a in found.values():
            raw = (a.manufacturer_data or {}).get(BLE_BEACON_COMPANY_ID)
            if raw is None:
                continue
            parsed = decode_ble_beacon(bytes(raw))
            if parsed is not None:
                decoded.append((d.address, a.local_name or d.name or "", parsed))
        match = next(
            (x for x in decoded if x[2] == (True, target_ip, port)),
            None,
        )
        r.check(
            "ble_beacon",
            match is not None,
            f"TRDY beacon advertises https://{target_ip}:{port} ({match[0]} {match[1]})" if match else "",
            f"no TRDY beacon matched https://{target_ip}:{port}; saw {[(a, n, p) for a, n, p in decoded]}",
        )
    # The HRM is a BLE *central* (it connects to a strap); it advertises nothing.
    r.info("ble_hrm", "HRM is a GATT client: checked via GET /api/hrm, not by advertisement")


def run_nobelt(r: Report, host: str, port: int, timeout: float) -> None:
    lane = Lane(host, port, timeout)
    try:
        check_status(r, lane)
        check_records(r, lane)
        check_ws_frames(r, host, port)
        check_routes(r, lane)
    except Exception as e:  # noqa: BLE001 - an unreachable device is a verdict, not a traceback
        r.fail("reachable", f"{type(e).__name__}: {e}")
        return
    check_tls(r, host, port)
    check_ble(r, host, port)


# ------------------------------------------------------------------ belt checks

class Abort(Exception):
    pass


def capped(mph: float) -> float:
    if not 0.0 <= mph <= MAX_MPH:
        raise Abort(f"refusing to command {mph} mph (cap {MAX_MPH})")
    return mph


def belt_status(lane: Lane) -> dict:
    st, body, _ = lane.request("GET", "/api/status")
    if st != 200 or not isinstance(body, dict):
        raise Abort(f"/api/status answered {st}")
    return body


def wait_for(lane: Lane, what: str, pred, timeout: float = SETTLE_S, every: float = 0.4) -> dict:
    end = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < end:
        last = belt_status(lane)
        if pred(last):
            return last
        time.sleep(every)
    raise Abort(f"{what}: not reached in {timeout:.0f} s (emu_speed_mph={last.get('emu_speed_mph')}, "
                f"emu_incline={last.get('emu_incline')})")


def post(lane: Lane, path: str, body: dict | None = None) -> object:
    st, payload, _ = lane.request("POST", path, body)
    if st != 200:
        raise Abort(f"POST {path} -> {st} {payload!r:.100}")
    return payload


def program(lane: Lane) -> dict:
    st, body, _ = lane.request("GET", "/api/program")
    if st != 200 or not isinstance(body, dict):
        raise Abort(f"/api/program answered {st}")
    return body


def spd(s: dict) -> float:
    return float(s.get("emu_speed_mph") or 0.0)


def quick_start(lane: Lane, mph: float) -> None:
    post(lane, "/api/program/quick-start", {"speed": capped(mph), "incline": 0.0, "duration_minutes": 5})


def must(r: Report, name: str, cond: bool, good: str, bad: str) -> None:
    """A failed belt check aborts to Stop: nothing further is commanded."""
    if not r.check(name, cond, good, bad):
        raise Abort(f"{name}: {bad}")


def try_post(r: Report, lane: Lane, name: str, path: str, body: dict) -> bool:
    st, payload, _ = lane.request("POST", path, body)
    if st == 200:
        return True
    r.fail(name, f"POST {path} -> {st} {payload!r:.100}")
    return False


def belt_steps(r: Report, host: str, port: int, timeout: float) -> None:
    lane = Lane(host, port, timeout)
    step = "start"
    try:
        s0 = belt_status(lane)
        if spd(s0) > 0.05:
            raise Abort(f"belt is already moving ({spd(s0)} mph): refusing to start")
        with live_ws(host, port) as (opened, err):
            if not opened:
                raise Abort(f"/ws did not open {err}: the app lease cannot be held")
            step = "1 quick start 1.0"
            quick_start(lane, 1.0)
            s = wait_for(lane, step, lambda s: abs(spd(s) - 1.0) < 0.15)
            must(r, "belt_quick_start", program(lane).get("running") is True, f"belt at {spd(s):.2f} mph, program running",
                    "program not running after quick start")

            step = "2 speed change 1.5"
            # A refusal (409) leaves the belt as it was, so it is a FAIL but not an
            # abort; only an accepted command that never takes effect aborts.
            if try_post(r, lane, "belt_speed_change", "/api/speed", {"value": capped(1.5)}):
                s = wait_for(lane, step, lambda s: abs(spd(s) - 1.5) < 0.15)
                r.ok("belt_speed_change", f"belt at {spd(s):.2f} mph during the program")

            step = "3 incline 1%"
            if try_post(r, lane, "belt_incline", "/api/incline", {"value": 1.0}):
                s = wait_for(lane, step, lambda s: abs(float(s.get("emu_incline") or 0.0) - 1.0) < 0.26)
                r.ok("belt_incline", f"incline {s.get('emu_incline')}%")

            step = "4 pause/resume"
            post(lane, "/api/program/pause")
            s = wait_for(lane, "pause holds belt at 0", lambda s: spd(s) < 0.05)
            must(r, "belt_pause", program(lane).get("paused") is True, "paused, belt at 0", "program not marked paused")
            post(lane, "/api/program/pause")
            s = wait_for(lane, "resume restores speed", lambda s: spd(s) > 0.5)
            must(r, "belt_resume", program(lane).get("paused") is False, f"resumed at {spd(s):.2f} mph", "still paused after resume")

            step = "5 stop"
            post(lane, "/api/program/stop")
            wait_for(lane, step, lambda s: spd(s) < 0.05, timeout=10)
            held = True
            for _ in range(6):
                time.sleep(0.5)
                held = held and spd(belt_status(lane)) < 0.05
            must(r, "belt_stop_holds", held and program(lane).get("running") is False,
                    "belt held at 0 for 3 s, program not running", "belt or program moved after Stop")

            step = "6 deadman"
            quick_start(lane, 1.0)
            wait_for(lane, "deadman run starts", lambda s: abs(spd(s) - 1.0) < 0.15)
        # /ws is closed now: only REST polls from here, and /ws alone renews an app lease.
        t0 = time.monotonic()
        lane2 = Lane(host, port, timeout)
        zero_at = None
        while time.monotonic() - t0 < DEADMAN_S + 3:
            if spd(belt_status(lane2)) < 0.05:
                zero_at = time.monotonic() - t0
                break
            time.sleep(0.25)
        if zero_at is None:
            raise Abort(f"deadman: belt still moving {DEADMAN_S + 3:.0f} s after /ws closed")
        r.check("belt_deadman", zero_at <= DEADMAN_S, f"belt at 0 {zero_at:.1f} s after /ws closed",
                f"belt took {zero_at:.1f} s to reach 0 (limit {DEADMAN_S:.0f} s)")
        time.sleep(2)
        r.check("belt_deadman_holds", spd(belt_status(lane2)) < 0.05, "belt still at 0 2 s later", "belt restarted by itself")

        step = "7 silent deadman"
        # A /ws that never reads, so it never answers a PING: an app whose
        # link stalled with its socket open. Heard once, at the upgrade.
        import websocket  # websocket-client, as appsim
        silent = websocket.create_connection(f"wss://{host}:{port}/ws", sslopt={"cert_reqs": ssl.CERT_NONE}, timeout=15)
        try:
            t0 = time.monotonic()
            quick_start(lane2, 1.0)
            wait_for(lane2, "silent run starts", lambda s: abs(spd(s) - 1.0) < 0.15)
            stopped_at = None
            while time.monotonic() - t0 < SILENT_DEADMAN_S + 3:
                if spd(belt_status(lane2)) < 0.05:
                    stopped_at = time.monotonic() - t0
                    break
                time.sleep(0.25)
            if stopped_at is None:
                raise Abort(f"silent deadman: belt still moving {SILENT_DEADMAN_S + 3:.0f} s after its /ws went silent")
            r.check("belt_silent_deadman", SILENT_HOLD_MIN_S <= stopped_at <= SILENT_DEADMAN_S,
                    f"belt at 0 {stopped_at:.1f} s after its /ws went silent",
                    f"belt reached 0 {stopped_at:.1f} s after its /ws went silent "
                    f"(window {SILENT_HOLD_MIN_S:.0f}-{SILENT_DEADMAN_S:.0f} s)")
        finally:
            try:
                silent.close(timeout=1)
            except Exception:  # noqa: BLE001
                pass
    except Abort as e:
        r.fail("belt_abort", f"step {step}: {e}")
    except Exception as e:  # noqa: BLE001
        r.fail("belt_abort", f"step {step}: {type(e).__name__}: {e}")
    finally:
        confirm_stopped(r, host, port, timeout)


def confirm_stopped(r: Report, host: str, port: int, timeout: float) -> None:
    """Always: send Stop on a fresh connection and require the belt at 0."""
    lane = Lane(host, port, timeout)
    stopped = False
    for _ in range(3):
        try:
            lane.request("POST", "/api/program/stop")
        except Exception:  # noqa: BLE001 - keep trying to stop
            lane.conn = None
        end = time.monotonic() + 8
        while time.monotonic() < end and not stopped:
            try:
                stopped = spd(belt_status(lane)) < 0.05
            except Exception:  # noqa: BLE001 - one dropped poll is not "stopped" nor a reason to quit
                lane.conn = None
            if not stopped:
                time.sleep(0.4)
        if stopped:
            break
    r.check("belt_final_stop", stopped, "belt confirmed at 0", "BELT NOT CONFIRMED STOPPED - go to the treadmill")


# ------------------------------------------------------------------------ main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("host", help="HOST[:PORT]")
    ap.add_argument("--nobelt", action="store_true", help="checks that never move the belt")
    ap.add_argument("--belt", action="store_true", help="also drive the belt (needs --i-confirm-belt-clear)")
    ap.add_argument("--i-confirm-belt-clear", action="store_true", dest="clear",
                    help="nobody is on the belt and it is physically clear")
    ap.add_argument("--timeout", type=float, default=15.0)
    a = ap.parse_args(argv)
    if not (a.nobelt or a.belt):
        ap.error("choose --nobelt or --belt")
    if a.belt and not a.clear:
        print("REFUSING: --belt moves the belt (<= %.1f mph). Re-run with --i-confirm-belt-clear once the belt is clear." % MAX_MPH,
              file=sys.stderr)
        return 2
    host, _, port_s = a.host.partition(":")
    port = int(port_s or DEFAULT_PORT)

    r = Report()
    print(f"=== ship-check {host}:{port} (belt-moving steps: {'ON' if a.belt else 'OFF'}) ===", flush=True)
    run_nobelt(r, host, port, a.timeout)
    if a.belt:
        if r.fails:
            r.skip("belt", "non-belt checks failed; not moving the belt")
        else:
            belt_steps(r, host, port, a.timeout)
    ready = not r.fails
    skipped = f" ({len(r.skips)} skipped: {', '.join(r.skips)})" if r.skips else ""
    if ready:
        print(f"VERDICT: READY{skipped}")
    else:
        print(f"VERDICT: NOT READY - failed: {', '.join(r.fails)}{skipped}")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
