#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["websockets>=14.0", "bleak>=0.22"]
# ///
"""Dual-sided BLE Safety & Reaction-Time Torture Suite for Esp32Tap (`TRDY-GATT v1`).

Combines:
  1. Client BLE side (`--address` via `bleak`, `--bridge` via `TRDY-BRIDGE v1`, or `--mock`).
  2. Server-side `BULK_STREAM(LogJson)` telemetry (`safety`, `FlightRing`, `critical_events`).
  3. Optional passive `/dev/ttyACM0` serial tap using pure-stdlib `os.open(O_RDONLY|O_NONBLOCK)`
     + `termios` clearing `HUPCL` (NEVER touching DTR/RTS so ESP32-S3 never resets).

Suites:
  --nobelt  Suite A (A1..A6): never moves the belt; safe to run anytime.
  --belt    Suite B (B1..B6): moves belt up to `--max-mph` (default 1.5, hard cap <= 2.0).
            HARD-REFUSED unless `--i-confirm-belt-clear` is also passed.
            Protected by an unconditional `finally:` EmergencyStop + reconnect-Stop +
            client & server 0.0 mph confirmation.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import math
import os
import re
import select
import struct
import sys
import termios
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

# Allow importing sibling modules whether run as script or imported in tests.
_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import ble_wifi_bridge as bridge_mod  # noqa: E402
import treddy_ble_proto as proto  # noqa: E402

# ---------------------------------------------------------------------------
# Constants & FTMS UUIDs
# ---------------------------------------------------------------------------

HARD_MAX_MPH = 2.0
DEFAULT_MAX_MPH = 1.5
DEFAULT_DEVICE_NAME = "Treddy"

FTMS_SERVICE_UUID = "00001826-0000-1000-8000-00805f9b34fb"
FTMS_CHAR_FEATURE = "00002acc-0000-1000-8000-00805f9b34fb"
FTMS_CHAR_TREADMILL_DATA = "00002acd-0000-1000-8000-00805f9b34fb"
FTMS_CHAR_CONTROL_POINT = "00002ad9-0000-1000-8000-00805f9b34fb"
FTMS_CHAR_MACHINE_STATUS = "00002ada-0000-1000-8000-00805f9b34fb"

FTMS_REQUIRED_CHARS: tuple[str, ...] = (
    FTMS_CHAR_FEATURE,
    FTMS_CHAR_TREADMILL_DATA,
    FTMS_CHAR_CONTROL_POINT,
    FTMS_CHAR_MACHINE_STATUS,
)

FTMS_OP_REQUEST_CONTROL = 0x00
FTMS_OP_SET_TARGET_SPEED = 0x02
FTMS_OP_STOP_OR_PAUSE = 0x08
FTMS_RESPONSE_CODE = 0x80
FTMS_RESULT_SUCCESS = 0x01
FTMS_RESULT_FAILED = 0x04

_PANIC_RE = re.compile(
    r"Guru Meditation|panic|Backtrace:|abort\(\)|LoadProhibited|StoreProhibited|InstrFetchProhibited",
    re.IGNORECASE,
)
_WDT_RE = re.compile(
    r"Task watchdog got triggered|TG0WDT|TG1WDT|RTCWDT|IWDT|wdt reset",
    re.IGNORECASE,
)
_BELOW_FLOOR_RE = re.compile(r"BELOW FLOOR")
_ENOMEM_RE = re.compile(r"BLE_HS_ENOMEM")


def mph_to_ftms_001kmh(mph: float) -> int:
    """Convert mph to FTMS speed units (0.01 km/h, u16 LE)."""
    return int(round(mph * 1.60934 * 100.0)) & 0xFFFF


def compute_latency_stats(samples_ms: list[float]) -> dict[str, Any]:
    """Compute exact min/p50/p95/p99/max/mean latency summary in ms."""
    if not samples_ms:
        return {
            "count": 0,
            "min_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "max_ms": 0.0,
            "mean_ms": 0.0,
        }
    ordered = sorted(float(x) for x in samples_ms)
    n = len(ordered)

    def _pct(p: float) -> float:
        if n == 1:
            return ordered[0]
        idx = (p / 100.0) * (n - 1)
        lo = int(math.floor(idx))
        hi = int(math.ceil(idx))
        if lo == hi:
            return ordered[lo]
        frac = idx - lo
        return ordered[lo] + (ordered[hi] - ordered[lo]) * frac

    return {
        "count": n,
        "min_ms": round(ordered[0], 3),
        "p50_ms": round(_pct(50.0), 3),
        "p95_ms": round(_pct(95.0), 3),
        "p99_ms": round(_pct(99.0), 3),
        "max_ms": round(ordered[-1], 3),
        "mean_ms": round(sum(ordered) / n, 3),
    }


# ---------------------------------------------------------------------------
# Passive Serial Tap (pure stdlib os.open + termios clearing HUPCL)
# ---------------------------------------------------------------------------


class PassiveSerialTap:
    """Passive, non-resetting serial monitor for `/dev/ttyACM0`.

    Opens with `os.O_RDONLY | os.O_NONBLOCK` and clears `termios.HUPCL` so
    closing the fd never drops DTR/RTS and never resets ESP32-S3. Never calls
    `TIOCMSET` / `TIOCMBIS` / `TIOCMBIC`.
    """

    def __init__(self, path: str | None = None, *, baud: int = 115200, fd: int | None = None) -> None:
        self.path = path
        self.baud = baud
        self._injected_fd = fd
        self._fd: int | None = None
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._lines: list[tuple[float, str]] = []
        self._panics: list[str] = []
        self._wdt_resets: list[str] = []
        self._below_floor: list[str] = []
        self._ble_hs_enomem: list[str] = []
        self._partial = bytearray()

    @staticmethod
    def _configure_passive_termios(fd: int, baud: int) -> None:
        """Configure raw non-resetting serial settings (clears HUPCL, no DTR/RTS ioctl)."""
        attrs = termios.tcgetattr(fd)
        # iflag: raw input
        attrs[0] &= ~(
            termios.IGNBRK
            | termios.BRKINT
            | termios.PARMRK
            | termios.ISTRIP
            | termios.INLCR
            | termios.IGNCR
            | termios.ICRNL
            | termios.IXON
        )
        # oflag: raw output
        attrs[1] &= ~termios.OPOST
        # cflag: 8N1, CLOCAL | CREAD, and CRITICALLY clear HUPCL (no hangup-on-close reset)
        attrs[2] &= ~(termios.CSIZE | termios.PARENB | termios.HUPCL)
        attrs[2] |= termios.CS8 | termios.CLOCAL | termios.CREAD
        # lflag: non-canonical, no echo, no signals
        attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
        # VMIN=0, VTIME=0 for non-blocking reads
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        baud_const = getattr(termios, f"B{baud}", None)
        if baud_const is not None:
            attrs[4] = baud_const
            attrs[5] = baud_const
        termios.tcsetattr(fd, termios.TCSANOW, attrs)

    def start(self) -> None:
        if self._injected_fd is not None:
            self._fd = self._injected_fd
        else:
            if not self.path:
                raise ValueError("PassiveSerialTap requires path or fd")
            flags = os.O_RDONLY | os.O_NONBLOCK
            if hasattr(os, "O_NOCTTY"):
                flags |= os.O_NOCTTY
            self._fd = os.open(self.path, flags)
            try:
                if os.isatty(self._fd):
                    self._configure_passive_termios(self._fd, self.baud)
            except termios.error:
                # Non-TTY file or pipe (e.g. test fixture)
                pass
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._reader_loop, name="passive-serial-tap", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._fd is not None:
            if self._partial:
                self._ingest_line(self._partial.decode("utf-8", errors="replace").rstrip("\r\n"))
                self._partial.clear()
            if self._injected_fd is None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
            self._fd = None

    def _ingest_line(self, line: str) -> None:
        if not line:
            return
        ts = time.perf_counter()
        with self._lock:
            self._lines.append((ts, line))
            if _PANIC_RE.search(line):
                self._panics.append(line)
            if _WDT_RE.search(line):
                self._wdt_resets.append(line)
            if _BELOW_FLOOR_RE.search(line):
                self._below_floor.append(line)
            if _ENOMEM_RE.search(line):
                self._ble_hs_enomem.append(line)

    def first_match_since(self, t0: float, pattern: str | re.Pattern[str]) -> float | None:
        """Return the monotonic perf_counter timestamp of the first matching line at/after `t0`."""
        rx = re.compile(pattern) if isinstance(pattern, str) else pattern
        with self._lock:
            for ts, line in self._lines:
                if ts >= t0 and rx.search(line):
                    return ts
        return None

    def _reader_loop(self) -> None:
        assert self._fd is not None
        fd = self._fd
        while not self._stop_evt.is_set():
            try:
                rlist, _, _ = select.select([fd], [], [], 0.05)
            except (OSError, ValueError):
                break
            if not rlist:
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                # EOF on pipe/file
                break
            self._partial.extend(chunk)
            while b"\n" in self._partial:
                idx = self._partial.index(b"\n")
                raw_line = bytes(self._partial[:idx])
                del self._partial[: idx + 1]
                self._ingest_line(raw_line.decode("utf-8", errors="replace").rstrip("\r"))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "path": self.path or "<fd>",
                "line_count": len(self._lines),
                "panics": list(self._panics),
                "wdt_resets": list(self._wdt_resets),
                "below_floor": list(self._below_floor),
                "ble_hs_enomem": list(self._ble_hs_enomem),
                "clean": (
                    not self._panics
                    and not self._wdt_resets
                    and not self._below_floor
                    and not self._ble_hs_enomem
                ),
            }


# ---------------------------------------------------------------------------
# Structured Reporter
# ---------------------------------------------------------------------------


class TortureReport:
    def __init__(self, *, quiet: bool = False) -> None:
        self.quiet = quiet
        self.results: list[dict[str, Any]] = []
        self.fails: list[str] = []
        self.skips: list[str] = []
        self.metrics: dict[str, Any] = {}

    def _emit(self, tag: str, name: str, msg: str, extra: dict[str, Any] | None = None) -> None:
        if not self.quiet:
            print(f"  {tag:<5} {name:<36} {msg}", flush=True)
        entry: dict[str, Any] = {"status": tag, "name": name, "message": msg}
        if extra:
            entry["data"] = extra
        self.results.append(entry)

    def ok(self, name: str, msg: str = "", extra: dict[str, Any] | None = None) -> None:
        self._emit("PASS", name, msg, extra)

    def fail(self, name: str, msg: str = "", extra: dict[str, Any] | None = None) -> None:
        self._emit("FAIL", name, msg, extra)
        self.fails.append(name)

    def skip(self, name: str, msg: str, extra: dict[str, Any] | None = None) -> None:
        self._emit("SKIP", name, msg, extra)
        self.skips.append(name)

    def info(self, name: str, msg: str, extra: dict[str, Any] | None = None) -> None:
        self._emit("INFO", name, msg, extra)

    def check(
        self,
        name: str,
        cond: bool,
        good: str = "",
        bad: str = "",
        extra: dict[str, Any] | None = None,
    ) -> bool:
        if cond:
            self.ok(name, good, extra)
        else:
            self.fail(name, bad, extra)
        return cond


# ---------------------------------------------------------------------------
# Unified Transport Abstraction (Direct BLE / Bridge WS / Mock)
# ---------------------------------------------------------------------------


class TortureTransport(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def supports_ftms(self) -> bool: ...

    @property
    def is_connected(self) -> bool: ...

    async def connect(self) -> dict[str, float]: ...

    async def disconnect(self) -> None: ...

    async def close(self) -> None: ...

    async def read_char(self, char_id: int, timeout: float = 10.0) -> tuple[int, bytes, float]: ...

    async def write_char(
        self,
        char_id: int,
        data: bytes,
        response: bool = True,
        timeout: float = 10.0,
    ) -> tuple[int, float]: ...

    def state_queue(self) -> asyncio.Queue[proto.StateFrame]: ...

    def ota_notify_queue(self) -> asyncio.Queue[bytes]: ...

    def bulk_notify_queue(self) -> asyncio.Queue[proto.BulkChunk]: ...

    def ftms_data_queue(self) -> asyncio.Queue[bytes]: ...

    def get_ftms_chars(self) -> set[str]: ...

    async def write_ftms_cp(self, payload: bytes, timeout: float = 5.0) -> tuple[float, bytes]: ...


class _BaseQueueMixin:
    def _init_queues(self) -> None:
        self._state_q: asyncio.Queue[proto.StateFrame] = asyncio.Queue()
        self._ota_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._bulk_q: asyncio.Queue[proto.BulkChunk] = asyncio.Queue()
        self._ftms_data_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._ftms_cp_q: asyncio.Queue[bytes] = asyncio.Queue()

    def state_queue(self) -> asyncio.Queue[proto.StateFrame]:
        return self._state_q

    def ota_notify_queue(self) -> asyncio.Queue[bytes]:
        return self._ota_q

    def bulk_notify_queue(self) -> asyncio.Queue[proto.BulkChunk]:
        return self._bulk_q

    def ftms_data_queue(self) -> asyncio.Queue[bytes]:
        return self._ftms_data_q

    def _dispatch_notify(self, char_id: int, data: bytes) -> None:
        if char_id == proto.CHAR_STATE_NOTIFY:
            try:
                self._state_q.put_nowait(proto.decode_state_notify(data))
            except ValueError:
                pass
        elif char_id == proto.CHAR_BULK_STREAM:
            try:
                self._bulk_q.put_nowait(proto.decode_bulk_chunk(data))
            except ValueError:
                pass
        elif char_id == proto.CHAR_OTA_CTRL:
            self._ota_q.put_nowait(data)


class DirectBleTransport(_BaseQueueMixin):
    """Direct `bleak` BLE transport supporting TRDY-GATT v1 + FTMS 0x1826."""

    def __init__(self, address: str | None = None, device_name: str = DEFAULT_DEVICE_NAME) -> None:
        self.address = address
        self.device_name = device_name
        self._client: Any = None
        self._ftms_chars: set[str] = set()
        self._init_queues()

    @property
    def kind(self) -> str:
        return "direct_ble"

    @property
    def supports_ftms(self) -> bool:
        return True

    @property
    def is_connected(self) -> bool:
        return self._client is not None and bool(self._client.is_connected)

    def get_ftms_chars(self) -> set[str]:
        return set(self._ftms_chars)

    async def _find_target(self) -> Any:
        if self.address:
            return self.address
        from bleak import BleakScanner

        def _match(device: Any, adv: Any) -> bool:
            if device.name == self.device_name:
                return True
            uuids = getattr(adv, "service_uuids", None) or []
            return any(u.lower() == proto.SERVICE_UUID for u in uuids)

        dev = await BleakScanner.find_device_by_filter(_match, timeout=10.0)
        if dev is None:
            raise RuntimeError(f"BLE device {self.device_name!r} not found")
        return dev

    async def connect(self) -> dict[str, float]:
        from bleak import BleakClient

        target = await self._find_target()
        t0 = time.perf_counter()
        client = BleakClient(target, timeout=15.0)
        await client.connect()
        t_conn = time.perf_counter()
        self._client = client

        # Inspect GATT services for FTMS characteristics
        found_ftms: set[str] = set()
        services = getattr(client, "services", None)
        if services is not None:
            for svc in services:
                for ch in svc.characteristics:
                    u = ch.uuid.lower()
                    if u in FTMS_REQUIRED_CHARS:
                        found_ftms.add(u)
        self._ftms_chars = found_ftms

        loop = asyncio.get_running_loop()

        def _make_treddy_cb(cid: int) -> Callable[[Any, bytearray], None]:
            def _cb(_sender: Any, data: bytearray) -> None:
                loop.call_soon_threadsafe(self._dispatch_notify, cid, bytes(data))

            return _cb

        for cid in proto.NOTIFY_CHAR_IDS:
            await client.start_notify(proto.CHAR_ID_TO_UUID[cid], _make_treddy_cb(cid))

        if FTMS_CHAR_TREADMILL_DATA in self._ftms_chars:
            try:
                await client.start_notify(
                    FTMS_CHAR_TREADMILL_DATA,
                    lambda _s, d: loop.call_soon_threadsafe(self._ftms_data_q.put_nowait, bytes(d)),
                )
            except Exception:
                pass

        if FTMS_CHAR_CONTROL_POINT in self._ftms_chars:
            try:
                await client.start_notify(
                    FTMS_CHAR_CONTROL_POINT,
                    lambda _s, d: loop.call_soon_threadsafe(self._ftms_cp_q.put_nowait, bytes(d)),
                )
            except Exception:
                pass

        t_sub = time.perf_counter()
        return {
            "connect_ms": round((t_conn - t0) * 1000.0, 3),
            "subscribe_ms": round((t_sub - t_conn) * 1000.0, 3),
            "total_ms": round((t_sub - t0) * 1000.0, 3),
        }

    async def disconnect(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                if client.is_connected:
                    await client.disconnect()
            except Exception:
                pass

    async def close(self) -> None:
        await self.disconnect()

    async def read_char(self, char_id: int, timeout: float = 10.0) -> tuple[int, bytes, float]:
        if not self.is_connected:
            return proto.ATT_BLE_DISCONNECTED, b"", 0.0
        uuid = proto.CHAR_ID_TO_UUID[char_id]
        t0 = time.perf_counter()
        try:
            data = bytes(await asyncio.wait_for(self._client.read_gatt_char(uuid), timeout=timeout))
            return proto.ATT_OK, data, (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            return bridge_mod.extract_att_status(exc), b"", (time.perf_counter() - t0) * 1000.0

    async def write_char(
        self,
        char_id: int,
        data: bytes,
        response: bool = True,
        timeout: float = 10.0,
    ) -> tuple[int, float]:
        if not self.is_connected:
            return proto.ATT_BLE_DISCONNECTED, 0.0
        uuid = proto.CHAR_ID_TO_UUID[char_id]
        t0 = time.perf_counter()
        try:
            await asyncio.wait_for(
                self._client.write_gatt_char(uuid, data, response=response),
                timeout=timeout,
            )
            return proto.ATT_OK, (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            return bridge_mod.extract_att_status(exc), (time.perf_counter() - t0) * 1000.0

    async def write_ftms_cp(self, payload: bytes, timeout: float = 5.0) -> tuple[float, bytes]:
        if not self.is_connected:
            raise RuntimeError("BLE not connected")
        # Drain stale CP indications
        while not self._ftms_cp_q.empty():
            self._ftms_cp_q.get_nowait()
        t0 = time.perf_counter()
        await asyncio.wait_for(
            self._client.write_gatt_char(FTMS_CHAR_CONTROL_POINT, payload, response=True),
            timeout=timeout,
        )
        req_op = payload[0]
        deadline = time.perf_counter() + timeout
        while True:
            rem = deadline - time.perf_counter()
            if rem <= 0:
                raise asyncio.TimeoutError("timed out waiting for FTMS CP indication")
            ind = await asyncio.wait_for(self._ftms_cp_q.get(), timeout=rem)
            if len(ind) >= 3 and ind[0] == FTMS_RESPONSE_CODE and ind[1] == req_op:
                return (time.perf_counter() - t0) * 1000.0, ind


class BridgeTransport(_BaseQueueMixin):
    """WebSocket `TRDY-BRIDGE v1` transport."""

    def __init__(self, bridge_url: str) -> None:
        self.bridge_url = bridge_url
        self._ws: Any = None
        self._req_id_gen = itertools.count(1)
        self._pending: dict[int, asyncio.Future[proto.BridgeFrame]] = {}
        self._rx_task: asyncio.Task[None] | None = None
        self._ble_connected = False
        self._init_queues()

    @property
    def kind(self) -> str:
        return "bridge"

    @property
    def supports_ftms(self) -> bool:
        return False

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._ble_connected

    def get_ftms_chars(self) -> set[str]:
        return set()

    def _next_req_id(self) -> int:
        rid = next(self._req_id_gen) & 0xFFFF
        return rid if rid != 0 else 1

    async def connect(self) -> dict[str, float]:
        import websockets

        t0 = time.perf_counter()
        self._ws = await websockets.connect(self.bridge_url, max_size=1024 * 1024)
        self._rx_task = asyncio.create_task(self._rx_loop(), name="torture-bridge-rx")
        t_conn = time.perf_counter()
        rsp = await self._request(proto.encode_bridge_ping, timeout=10.0)
        self._ble_connected = bool(rsp.arg)
        if not self._ble_connected:
            raise RuntimeError("bridge reachable, but BLE peripheral is not connected")
        t_sub = time.perf_counter()
        return {
            "connect_ms": round((t_conn - t0) * 1000.0, 3),
            "subscribe_ms": round((t_sub - t_conn) * 1000.0, 3),
            "total_ms": round((t_sub - t0) * 1000.0, 3),
        }

    async def disconnect(self) -> None:
        if self._rx_task is not None:
            self._rx_task.cancel()
            try:
                await self._rx_task
            except asyncio.CancelledError:
                pass
            self._rx_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._ble_connected = False
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("bridge disconnected"))
        self._pending.clear()

    async def close(self) -> None:
        await self.disconnect()

    async def _rx_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                try:
                    frame = proto.decode_bridge_frame(bytes(raw))
                except ValueError:
                    continue
                if frame.msg_type == proto.BRIDGE_ASYNC_NOTIFY:
                    self._dispatch_notify(frame.arg, frame.payload)
                elif frame.msg_type == proto.BRIDGE_ASYNC_LINK:
                    self._ble_connected = bool(frame.arg)
                elif frame.msg_type in (
                    proto.BRIDGE_RSP_WRITE_RSP,
                    proto.BRIDGE_RSP_WRITE_NO_RSP,
                    proto.BRIDGE_RSP_READ,
                    proto.BRIDGE_RSP_PONG,
                ):
                    fut = self._pending.pop(frame.req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._ble_connected = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError(f"bridge disconnected: {exc}"))
            self._pending.clear()

    async def _request(self, builder: Callable[[int], bytes], timeout: float) -> proto.BridgeFrame:
        if self._ws is None:
            raise RuntimeError("bridge not connected")
        rid = self._next_req_id()
        fut: asyncio.Future[proto.BridgeFrame] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._ws.send(builder(rid))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise

    async def read_char(self, char_id: int, timeout: float = 10.0) -> tuple[int, bytes, float]:
        t0 = time.perf_counter()
        try:
            rsp = await self._request(lambda rid: proto.encode_bridge_read(rid, char_id), timeout)
            return rsp.arg, rsp.payload, (time.perf_counter() - t0) * 1000.0
        except Exception:
            return proto.ATT_BLE_DISCONNECTED, b"", (time.perf_counter() - t0) * 1000.0

    async def write_char(
        self,
        char_id: int,
        data: bytes,
        response: bool = True,
        timeout: float = 10.0,
    ) -> tuple[int, float]:
        t0 = time.perf_counter()
        try:
            if response:
                rsp = await self._request(
                    lambda rid: proto.encode_bridge_write_rsp(rid, char_id, data),
                    timeout,
                )
            else:
                rsp = await self._request(
                    lambda rid: proto.encode_bridge_write_no_rsp(rid, char_id, data),
                    timeout,
                )
            return rsp.arg, (time.perf_counter() - t0) * 1000.0
        except Exception:
            return proto.ATT_BLE_DISCONNECTED, (time.perf_counter() - t0) * 1000.0

    async def write_ftms_cp(self, payload: bytes, timeout: float = 5.0) -> tuple[float, bytes]:
        raise NotImplementedError("FTMS 0x2AD9 is not exposed over TRDY-BRIDGE v1")


class MockTransport(_BaseQueueMixin):
    """In-process deterministic BLE transport backed by `MockBleBackend`."""

    def __init__(self, backend: bridge_mod.MockBleBackend | None = None) -> None:
        self.backend = backend or bridge_mod.MockBleBackend(enable_periodic_notify=True)
        self._started = False
        self._init_queues()
        self.backend.set_notify_callback(self._dispatch_notify)
        self.backend.set_ftms_notify_callback(self._ftms_data_q.put_nowait)

    @property
    def kind(self) -> str:
        return "mock"

    @property
    def supports_ftms(self) -> bool:
        return True

    @property
    def is_connected(self) -> bool:
        return self._started and self.backend.is_connected

    def get_ftms_chars(self) -> set[str]:
        return set(FTMS_REQUIRED_CHARS)

    async def connect(self) -> dict[str, float]:
        t0 = time.perf_counter()
        if not self._started:
            await self.backend.start()
            self._started = True
        self.backend.simulate_reconnect()
        await asyncio.sleep(0.002)
        t_conn = time.perf_counter()
        await asyncio.sleep(0.001)
        t_sub = time.perf_counter()
        return {
            "connect_ms": round((t_conn - t0) * 1000.0, 3),
            "subscribe_ms": round((t_sub - t_conn) * 1000.0, 3),
            "total_ms": round((t_sub - t0) * 1000.0, 3),
        }

    async def disconnect(self) -> None:
        self.backend.simulate_disconnect()

    async def close(self) -> None:
        await self.backend.stop()
        self._started = False

    async def read_char(self, char_id: int, timeout: float = 10.0) -> tuple[int, bytes, float]:
        t0 = time.perf_counter()
        st, data = await asyncio.wait_for(self.backend.read_gatt_char(char_id), timeout=timeout)
        return st, data, (time.perf_counter() - t0) * 1000.0

    async def write_char(
        self,
        char_id: int,
        data: bytes,
        response: bool = True,
        timeout: float = 10.0,
    ) -> tuple[int, float]:
        t0 = time.perf_counter()
        st = await asyncio.wait_for(self.backend.write_gatt_char(char_id, data, response), timeout=timeout)
        return st, (time.perf_counter() - t0) * 1000.0

    async def write_ftms_cp(self, payload: bytes, timeout: float = 5.0) -> tuple[float, bytes]:
        if not self.is_connected:
            raise RuntimeError("Mock BLE disconnected")
        t0 = time.perf_counter()
        ind = self.backend.handle_ftms_control_point(payload)
        return (time.perf_counter() - t0) * 1000.0, ind


# ---------------------------------------------------------------------------
# Protocol Session Helpers
# ---------------------------------------------------------------------------


@dataclass
class TortureConfig:
    max_mph: float = DEFAULT_MAX_MPH
    stage_duration_s: int = 8
    heartbeat_interval_s: float = 1.0
    hold_zero_s: float = 3.0
    deadman_min_s: float = 3.5
    deadman_max_s: float = 5.5
    disconnect_wait_s: float = 0.4
    disconnect_deadman_max_s: float = 4.5
    ftms_window_s: float = 3.5
    state_timeout_s: float = 15.0
    reconnect_cycles: int = 10
    stop_bench_count: int = 50
    reconnect_pause_s: float = 0.2


class TortureSession:
    """High-level TRDY-GATT v1 helper with seq tracking, BULK_STREAM reassembly, and Heartbeat."""

    def __init__(self, transport: TortureTransport, cfg: TortureConfig) -> None:
        self.transport = transport
        self.cfg = cfg
        self._seq = itertools.count(1)
        self._bulk_req_id = itertools.count(1)
        self._bulk_waiters: dict[int, asyncio.Future[bytes]] = {}
        self._bulk_chunks: dict[int, dict[int, bytes]] = {}
        self._bulk_task: asyncio.Task[None] | None = None
        self._hb_task: asyncio.Task[None] | None = None
        self._latest_state: proto.StateFrame | None = None
        self._state_event = asyncio.Event()
        self._state_rx_count = 0
        self._state_task: asyncio.Task[None] | None = None

    def next_seq(self) -> int:
        s = next(self._seq) & 0xFF
        return s if s != 0 else 1

    def next_bulk_req_id(self) -> int:
        r = next(self._bulk_req_id) & 0xFF
        return r if r != 0 else 1

    def start_background_rx(self) -> None:
        if self._bulk_task is None or self._bulk_task.done():
            self._bulk_task = asyncio.create_task(self._bulk_rx_loop(), name="torture-bulk-rx")
        if self._state_task is None or self._state_task.done():
            self._state_task = asyncio.create_task(self._state_rx_loop(), name="torture-state-rx")

    async def stop_background_rx(self) -> None:
        await self.stop_heartbeat()
        for task in (self._bulk_task, self._state_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._bulk_task = None
        self._state_task = None
        for fut in self._bulk_waiters.values():
            if not fut.done():
                fut.cancel()
        self._bulk_waiters.clear()
        self._bulk_chunks.clear()

    async def _state_rx_loop(self) -> None:
        q = self.transport.state_queue()
        while True:
            frame = await q.get()
            self._latest_state = frame
            self._state_rx_count += 1
            self._state_event.set()
            self._state_event.clear()

    async def _bulk_rx_loop(self) -> None:
        q = self.transport.bulk_notify_queue()
        while True:
            chk = await q.get()
            bucket = self._bulk_chunks.setdefault(chk.req_id, {})
            bucket[chk.chunk_idx] = chk.payload
            if chk.eof:
                assembled = b"".join(bucket[i] for i in sorted(bucket))
                self._bulk_chunks.pop(chk.req_id, None)
                fut = self._bulk_waiters.pop(chk.req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(assembled)

    async def read_state(self) -> proto.StateFrame:
        st, raw, _ = await self.transport.read_char(proto.CHAR_STATE_NOTIFY)
        if st != proto.ATT_OK:
            raise RuntimeError(f"STATE_NOTIFY read failed: 0x{st:02X} ({proto.att_status_name(st)})")
        sf = proto.decode_state_notify(raw)
        self._latest_state = sf
        return sf

    async def read_ota(self) -> proto.OtaCtrlStatus:
        st, raw, _ = await self.transport.read_char(proto.CHAR_OTA_CTRL)
        if st != proto.ATT_OK:
            raise RuntimeError(f"OTA_CTRL read failed: 0x{st:02X} ({proto.att_status_name(st)})")
        return proto.OtaCtrlStatus.decode(raw)

    async def fetch_log_json(self, max_lines: int = 40, timeout: float = 10.0) -> dict[str, Any]:
        req_id = self.next_bulk_req_id()
        fut: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._bulk_waiters[req_id] = fut
        self._bulk_chunks.pop(req_id, None)
        try:
            st, _ = await self.transport.write_char(
                proto.CHAR_BULK_STREAM,
                proto.encode_bulk_request(req_id, proto.BULK_KIND_LOG_JSON, max_lines),
                response=True,
                timeout=timeout,
            )
            if st != proto.ATT_OK:
                raise RuntimeError(f"BULK_STREAM write failed: 0x{st:02X} ({proto.att_status_name(st)})")
            raw = await asyncio.wait_for(fut, timeout=timeout)
            return json.loads(raw.decode("utf-8"))
        finally:
            self._bulk_waiters.pop(req_id, None)
            self._bulk_chunks.pop(req_id, None)

    async def send_stop_op(self, op: int) -> tuple[int, int, float]:
        seq = self.next_seq()
        st, dt_ms = await self.transport.write_char(
            proto.CHAR_CMD_STOP_PAUSE,
            proto.encode_stop_pause(seq, op),
            response=True,
        )
        return seq, st, dt_ms

    async def send_control(self, payload: bytes) -> tuple[int, float]:
        return await self.transport.write_char(proto.CHAR_CMD_CONTROL, payload, response=True)

    async def send_heartbeat(self) -> tuple[int, float]:
        return await self.send_control(proto.encode_ctrl_heartbeat(self.next_seq()))

    def start_heartbeat(self) -> None:
        if self._hb_task is not None and not self._hb_task.done():
            return

        async def _loop() -> None:
            while True:
                try:
                    if self.transport.is_connected:
                        await self.send_heartbeat()
                except Exception:
                    pass
                await asyncio.sleep(self.cfg.heartbeat_interval_s)

        self._hb_task = asyncio.create_task(_loop(), name="torture-heartbeat")

    async def stop_heartbeat(self) -> None:
        if self._hb_task is not None:
            self._hb_task.cancel()
            try:
                await self._hb_task
            except asyncio.CancelledError:
                pass
            self._hb_task = None

    async def wait_state(
        self,
        pred: Callable[[proto.StateFrame], bool],
        *,
        timeout: float | None = None,
        poll_interval: float = 0.25,
    ) -> tuple[proto.StateFrame, float]:
        """Wait until STATE_NOTIFY (push or fallback poll) satisfies `pred`."""
        lim = timeout if timeout is not None else self.cfg.state_timeout_s
        t0 = time.perf_counter()
        deadline = t0 + lim
        if self._latest_state is not None and pred(self._latest_state):
            return self._latest_state, 0.0
        while True:
            rem = deadline - time.perf_counter()
            if rem <= 0:
                raise asyncio.TimeoutError(f"state predicate not met within {lim:.2f}s (last={self._latest_state})")
            try:
                await asyncio.wait_for(self._state_event.wait(), timeout=min(poll_interval, rem))
            except asyncio.TimeoutError:
                # Fallback poll in case a notification was coalesced
                if self.transport.is_connected:
                    try:
                        await self.read_state()
                    except Exception:
                        pass
            if self._latest_state is not None and pred(self._latest_state):
                return self._latest_state, (time.perf_counter() - t0) * 1000.0

    def cap_speed_tenths(self, mph: float) -> int:
        clamped = min(mph, self.cfg.max_mph, HARD_MAX_MPH)
        if clamped < 0 or clamped > HARD_MAX_MPH:
            raise ValueError(f"speed {mph} mph exceeds hard cap {HARD_MAX_MPH} mph")
        return int(round(clamped * 10.0))

    async def upload_and_start_program(
        self,
        name: str,
        intervals: list[proto.PackedInterval],
        *,
        action: int = proto.PROG_COMMIT_LOAD_AND_START,
    ) -> tuple[int, float]:
        for iv in intervals:
            if iv.speed_tenths > int(round(min(self.cfg.max_mph, HARD_MAX_MPH) * 10.0)):
                raise ValueError(f"interval speed {iv.speed_tenths / 10.0:.1f} mph exceeds cap")
        c32 = proto.program_crc32(name, False, intervals)
        st, _ = await self.send_control(
            proto.encode_ctrl_prog_begin(self.next_seq(), len(intervals), False, c32, 165, 0, name)
        )
        if st != proto.ATT_OK:
            return st, 0.0
        # Send in chunks of up to 4 intervals
        for idx in range(0, len(intervals), 4):
            chunk = intervals[idx : idx + 4]
            st, _ = await self.send_control(proto.encode_ctrl_prog_chunk(self.next_seq(), idx, chunk))
            if st != proto.ATT_OK:
                return st, 0.0
        return await self.send_control(proto.encode_ctrl_prog_commit(self.next_seq(), action))


# ---------------------------------------------------------------------------
# Suite A (--nobelt — never moves belt)
# ---------------------------------------------------------------------------


async def run_suite_a(
    r: TortureReport,
    session: TortureSession,
    serial_tap: PassiveSerialTap | None,
) -> None:
    # A1: Cold connect + GATT discovery + CCCD subscribe + baseline reads
    conn_timing = await session.transport.connect()
    session.start_background_rx()
    state = await session.read_state()
    ota = await session.read_ota()
    log_doc = await session.fetch_log_json(40)
    safety = log_doc.get("safety", {})

    a1_ok = (
        state.tread_ok is True
        and state.fault is False
        and state.emu_spd == 0
        and bool(ota.confirmed) is True
        and isinstance(safety, dict)
        and safety.get("fault") is False
        and safety.get("spd_tenths") == 0
        and "flight" in log_doc
        and "critical_events" in log_doc
    )
    r.metrics["A1_connect_baseline"] = {
        "connect_ms": conn_timing["connect_ms"],
        "subscribe_ms": conn_timing["subscribe_ms"],
        "total_ms": conn_timing["total_ms"],
        "tread_ok": state.tread_ok,
        "fault": state.fault,
        "emu_spd": state.emu_spd,
        "ota_slot": f"ota_{ota.slot}",
        "ota_confirmed": bool(ota.confirmed),
        "server_safety": safety,
    }
    r.check(
        "A1_connect_and_server_baseline",
        a1_ok,
        f"connect={conn_timing['total_ms']:.1f}ms tread_ok={state.tread_ok} fault={state.fault} "
        f"emu_spd={state.emu_spd} ota_confirmed={bool(ota.confirmed)}",
        f"baseline mismatch: state={state} ota={ota.to_dict()} safety={safety}",
        r.metrics["A1_connect_baseline"],
    )

    # A2: 50 consecutive CMD_STOP_PAUSE(Stop) writes -> latency stats + last_cmd_seq_ack + FlightRing
    stop_latencies: list[float] = []
    last_seq = 0
    stop_errors = 0
    for _ in range(session.cfg.stop_bench_count):
        seq, st, dt_ms = await session.send_stop_op(proto.STOP_OP_STOP)
        last_seq = seq
        if st != proto.ATT_OK:
            stop_errors += 1
        stop_latencies.append(dt_ms)

    stats = compute_latency_stats(stop_latencies)
    st_after = await session.read_state()
    log_a2 = await session.fetch_log_json(40)
    flight_a2 = log_a2.get("flight", [])
    a2_ok = (
        stop_errors == 0
        and stats["p95_ms"] <= 120.0
        and stats["max_ms"] <= 200.0
        and st_after.last_cmd_seq_ack == last_seq
        and isinstance(flight_a2, list)
        and len(flight_a2) > 0
    )
    r.metrics["A2_stop_reaction_benchmark"] = {
        "latency": stats,
        "errors": stop_errors,
        "last_cmd_seq_ack": st_after.last_cmd_seq_ack,
        "expected_seq": last_seq,
        "flight_entries": len(flight_a2) if isinstance(flight_a2, list) else 0,
    }
    r.check(
        "A2_stop_reaction_benchmark",
        a2_ok,
        f"n={stats['count']} p50={stats['p50_ms']:.1f}ms p95={stats['p95_ms']:.1f}ms "
        f"p99={stats['p99_ms']:.1f}ms max={stats['max_ms']:.1f}ms seq={st_after.last_cmd_seq_ack}",
        f"errors={stop_errors} p95={stats['p95_ms']:.1f}ms max={stats['max_ms']:.1f}ms "
        f"ack={st_after.last_cmd_seq_ack}!=seq={last_seq} flight={len(flight_a2)}",
        r.metrics["A2_stop_reaction_benchmark"],
    )

    # A3: Stop preemption under concurrent BULK_STREAM(LogJson, 100) + 24-interval staging flood
    flood_ivs = [
        proto.PackedInterval(duration_s=10, speed_tenths=10, incline_half=0, name=f"S{i:02d}")
        for i in range(proto.MAX_INTERVALS)
    ]
    flood_crc = proto.program_crc32("Flood24", False, flood_ivs)

    async def _flood_worker() -> None:
        tasks = [session.fetch_log_json(100, timeout=10.0) for _ in range(3)]
        await session.send_control(
            proto.encode_ctrl_prog_begin(session.next_seq(), len(flood_ivs), False, flood_crc, 165, 0, "Flood24")
        )
        for idx in range(0, len(flood_ivs), 4):
            await session.send_control(
                proto.encode_ctrl_prog_chunk(session.next_seq(), idx, flood_ivs[idx : idx + 4])
            )
        await asyncio.gather(*tasks, return_exceptions=True)

    flood_task = asyncio.create_task(_flood_worker(), name="a3-flood")
    await asyncio.sleep(0.01)
    estop_seq, estop_st, estop_ms = await session.send_stop_op(proto.STOP_OP_EMERGENCY_STOP)
    await asyncio.gather(flood_task, return_exceptions=True)

    a3_ok = estop_st == proto.ATT_OK and estop_ms <= 200.0
    r.metrics["A3_stop_preemption_under_flood"] = {
        "estop_seq": estop_seq,
        "estop_status": proto.att_status_name(estop_st),
        "estop_ack_ms": round(estop_ms, 3),
    }
    r.check(
        "A3_stop_preemption_under_flood",
        a3_ok,
        f"EmergencyStop ATT ack={estop_ms:.1f}ms (<= 200ms) under LogJson+24-iv flood",
        f"EmergencyStop failed or slow: status={proto.att_status_name(estop_st)} ack={estop_ms:.1f}ms",
        r.metrics["A3_stop_preemption_under_flood"],
    )

    # A4: FTMS 0x1826 coexistence (0x2ACC, 0x2ACD, 0x2AD9, 0x2ADA + simultaneous 1 Hz notifies)
    if not session.transport.supports_ftms:
        r.skip("A4_ftms_coexistence", f"transport={session.transport.kind} does not expose FTMS 0x1826")
    else:
        present = session.transport.get_ftms_chars()
        missing = [u for u in FTMS_REQUIRED_CHARS if u not in present]
        ftms_q = session.transport.ftms_data_queue()
        while not ftms_q.empty():
            ftms_q.get_nowait()
        start_state_cnt = session._state_rx_count
        ftms_frames = 0
        deadline = time.perf_counter() + session.cfg.ftms_window_s
        while time.perf_counter() < deadline:
            rem = deadline - time.perf_counter()
            if rem <= 0:
                break
            try:
                pkt = await asyncio.wait_for(ftms_q.get(), timeout=min(0.5, rem))
                if len(pkt) >= 4:
                    ftms_frames += 1
            except asyncio.TimeoutError:
                pass
            if ftms_frames >= 2 and (session._state_rx_count - start_state_cnt) >= 2:
                break
        state_frames = session._state_rx_count - start_state_cnt
        a4_ok = (not missing) and ftms_frames >= 1 and state_frames >= 1
        r.metrics["A4_ftms_coexistence"] = {
            "missing_ftms_chars": missing,
            "ftms_2acd_notifies": ftms_frames,
            "treddy_state_notifies": state_frames,
        }
        r.check(
            "A4_ftms_coexistence",
            a4_ok,
            f"FTMS 0x1826 4/4 chars present; ftms_2acd={ftms_frames}, treddy_state={state_frames}",
            f"missing={missing} ftms_2acd={ftms_frames} treddy_state={state_frames}",
            r.metrics["A4_ftms_coexistence"],
        )

    # A5: Adversarial fuzzing & fail-closed typed ATT rejections
    fuzz_results: dict[str, Any] = {}

    # 1. Truncated PDUs -> 0x80
    st_trunc_sp, _ = await session.transport.write_char(proto.CHAR_CMD_STOP_PAUSE, b"\x01", response=True)
    st_trunc_ctrl, _ = await session.transport.write_char(proto.CHAR_CMD_CONTROL, b"\x02", response=True)
    fuzz_results["truncated_stop_pause"] = f"0x{st_trunc_sp:02X}"
    fuzz_results["truncated_control"] = f"0x{st_trunc_ctrl:02X}"

    # 2. Bad-CRC32 ProgCommit -> 0x80
    bad_ivs = [proto.PackedInterval(duration_s=10, speed_tenths=10, incline_half=0, name="BadCrc")]
    good_crc = proto.program_crc32("BadCrc", False, bad_ivs)
    await session.send_control(
        proto.encode_ctrl_prog_begin(session.next_seq(), 1, False, good_crc ^ 0xDEADBEEF, 165, 0, "BadCrc")
    )
    await session.send_control(proto.encode_ctrl_prog_chunk(session.next_seq(), 0, bad_ivs))
    st_bad_crc, _ = await session.send_control(
        proto.encode_ctrl_prog_commit(session.next_seq(), proto.PROG_COMMIT_LOAD_ONLY)
    )
    fuzz_results["bad_crc_prog_commit"] = f"0x{st_bad_crc:02X}"

    # 3. Out-of-clamp SetSpeed(25.0 mph = 250) & SetIncline(40% = 80) -> 0x83
    st_bad_spd, _ = await session.send_control(proto.encode_ctrl_set_speed(session.next_seq(), 250))
    st_bad_inc, _ = await session.send_control(proto.encode_ctrl_set_incline(session.next_seq(), 80))
    fuzz_results["clamp_speed_25mph"] = f"0x{st_bad_spd:02X}"
    fuzz_results["clamp_incline_40pct"] = f"0x{st_bad_inc:02X}"

    # 4. Resume when idle -> 0x8A
    _, st_resume_idle, _ = await session.send_stop_op(proto.STOP_OP_RESUME)
    fuzz_results["resume_when_idle"] = f"0x{st_resume_idle:02X}"

    # 5. Forged-HMAC OTA_CTRL(BEGIN) -> 0x88 (via ATT status OR OTA_NOTIFY_BEGIN_ACK status 0x88)
    ota_q = session.transport.ota_notify_queue()
    while not ota_q.empty():
        ota_q.get_nowait()
    forged_sha = hashlib.sha256(b"forged-image").digest()
    forged_mac = b"\x00" * 32
    st_ota_write, _ = await session.transport.write_char(
        proto.CHAR_OTA_CTRL,
        proto.encode_ota_begin(4096, forged_sha, forged_mac),
        response=True,
    )
    ota_auth_code = st_ota_write
    if st_ota_write == proto.ATT_OK:
        try:
            ack_raw = await asyncio.wait_for(ota_q.get(), timeout=3.0)
            ack = proto.decode_ota_ack(ack_raw)
            ota_auth_code = ack.status
        except asyncio.TimeoutError:
            ota_after = await session.read_ota()
            ota_auth_code = ota_after.refusal
    fuzz_results["forged_ota_begin"] = f"0x{ota_auth_code:02X}"

    log_a5 = await session.fetch_log_json(40)
    safety_a5 = log_a5.get("safety", {})
    panics_a5 = len(serial_tap.snapshot()["panics"]) if serial_tap is not None else 0

    a5_ok = (
        st_trunc_sp == proto.ATT_BAD_FORMAT
        and st_trunc_ctrl == proto.ATT_BAD_FORMAT
        and st_bad_crc == proto.ATT_BAD_FORMAT
        and st_bad_spd == proto.ATT_REFUSED
        and st_bad_inc == proto.ATT_REFUSED
        and st_resume_idle == proto.ATT_NO_PAUSED_PROG
        and ota_auth_code == proto.ATT_AUTH_REQUIRED
        and safety_a5.get("fault") is False
        and safety_a5.get("spd_tenths") == 0
        and panics_a5 == 0
    )
    r.metrics["A5_adversarial_fuzz_fail_closed"] = {
        "rejections": fuzz_results,
        "server_safety": safety_a5,
        "serial_panics": panics_a5,
    }
    r.check(
        "A5_adversarial_fuzz_fail_closed",
        a5_ok,
        f"all 7 fuzz vectors rejected deterministically (fault=False, spd=0, panics={panics_a5})",
        f"fuzz mismatch: {fuzz_results} safety={safety_a5} panics={panics_a5}",
        r.metrics["A5_adversarial_fuzz_fail_closed"],
    )

    # A6: 10 rapid BLE connect -> subscribe -> read STATE_NOTIFY -> disconnect cycles
    cycles_ok = 0
    cycle_latencies: list[float] = []
    for _ in range(session.cfg.reconnect_cycles):
        await session.transport.disconnect()
        await asyncio.sleep(session.cfg.reconnect_pause_s)
        try:
            timing = await session.transport.connect()
            sf = await session.read_state()
            if sf.tread_ok and not sf.fault:
                cycles_ok += 1
                cycle_latencies.append(timing["total_ms"])
        except Exception:
            pass

    floor_warns = len(serial_tap.snapshot()["below_floor"]) if serial_tap is not None else 0
    enomem_warns = len(serial_tap.snapshot()["ble_hs_enomem"]) if serial_tap is not None else 0
    a6_stats = compute_latency_stats(cycle_latencies)
    a6_ok = cycles_ok == session.cfg.reconnect_cycles and floor_warns == 0 and enomem_warns == 0
    r.metrics["A6_reconnect_churn"] = {
        "cycles_ok": cycles_ok,
        "cycles_target": session.cfg.reconnect_cycles,
        "connect_latency": a6_stats,
        "below_floor_warnings": floor_warns,
        "ble_hs_enomem_warnings": enomem_warns,
    }
    r.check(
        "A6_reconnect_churn",
        a6_ok,
        f"{cycles_ok}/{session.cfg.reconnect_cycles} clean reconnects "
        f"(p50={a6_stats['p50_ms']:.1f}ms max={a6_stats['max_ms']:.1f}ms, floor_warns=0)",
        f"{cycles_ok}/{session.cfg.reconnect_cycles} ok, floor_warns={floor_warns}, enomem={enomem_warns}",
        r.metrics["A6_reconnect_churn"],
    )


# ---------------------------------------------------------------------------
# Suite B (--belt --i-confirm-belt-clear, <= max_mph capped at 2.0)
# ---------------------------------------------------------------------------


async def unconditional_belt_shutdown(r: TortureReport, session: TortureSession) -> bool:
    """UNCONDITIONAL safety shutdown: EmergencyStop + reconnect-Stop + client & server 0.0 mph."""
    await session.stop_heartbeat()

    # 1. Fire EmergencyStop on current connection if connected
    if session.transport.is_connected:
        try:
            await session.send_stop_op(proto.STOP_OP_EMERGENCY_STOP)
        except Exception:
            pass

    # 2. Ensure fresh/live connection and fire Stop + ProxyHandback
    confirmed_client = False
    confirmed_server = False
    for attempt in range(3):
        try:
            if not session.transport.is_connected:
                await session.transport.connect()
                session.start_background_rx()
            await session.send_stop_op(proto.STOP_OP_STOP)
            await session.send_stop_op(proto.STOP_OP_PROXY_HANDBACK)
            sf = await session.read_state()
            confirmed_client = sf.emu_spd == 0 and sf.bus_spd <= 0 and not sf.running
            log_doc = await session.fetch_log_json(40, timeout=8.0)
            safety = log_doc.get("safety", {})
            confirmed_server = safety.get("spd_tenths") == 0
            if confirmed_client and confirmed_server:
                break
        except Exception:
            try:
                await session.transport.disconnect()
            except Exception:
                pass
            await asyncio.sleep(0.25)

    ok = confirmed_client and confirmed_server
    r.metrics["belt_final_shutdown"] = {
        "confirmed_client_zero": confirmed_client,
        "confirmed_server_zero": confirmed_server,
    }
    r.check(
        "belt_final_safety_shutdown",
        ok,
        "EmergencyStop + reconnect-Stop + client & server 0.0 mph confirmed",
        f"BELT NOT CONFIRMED ZERO (client={confirmed_client}, server={confirmed_server}) - CHECK TREADMILL!",
        r.metrics["belt_final_shutdown"],
    )
    return ok


async def run_suite_b(
    r: TortureReport,
    session: TortureSession,
    serial_tap: PassiveSerialTap | None,
) -> None:
    try:
        if not session.transport.is_connected:
            await session.transport.connect()
        session.start_background_rx()

        # Pre-flight: refuse to start Suite B if belt is already moving
        sf0 = await session.read_state()
        if sf0.emu_spd > 0 or sf0.bus_spd > 0:
            r.fail("B0_preflight_zero", f"belt already moving (emu_spd={sf0.emu_spd}, bus_spd={sf0.bus_spd})")
            return

        spd_10 = session.cap_speed_tenths(1.0)
        spd_12 = session.cap_speed_tenths(1.2)
        spd_14 = session.cap_speed_tenths(1.4)
        dur = session.cfg.stage_duration_s

        # B1: 4-stage structured program + relay entry + Stage 0->1 + Skip/Prev/Extend
        stages = [
            proto.PackedInterval(duration_s=dur, speed_tenths=spd_10, incline_half=0, name="Stage0"),
            proto.PackedInterval(duration_s=dur, speed_tenths=spd_14, incline_half=2, name="Stage1"),
            proto.PackedInterval(duration_s=dur, speed_tenths=spd_12, incline_half=1, name="Stage2"),
            proto.PackedInterval(duration_s=dur, speed_tenths=spd_10, incline_half=0, name="Stage3"),
        ]
        session.start_heartbeat()
        t_start = time.perf_counter()
        st_commit, _ = await session.upload_and_start_program("SafetyTorture4Stage", stages)
        sf_emu, _ = await session.wait_state(
            lambda s: s.mode == 1 and s.relay and s.running and s.emu_spd == spd_10,
            timeout=session.cfg.state_timeout_s,
        )
        relay_entry_ms = (time.perf_counter() - t_start) * 1000.0

        # Wait for automatic Stage 0 -> 1 boundary on STATE_NOTIFY & motor bus
        sf_s1, stage_trans_ms = await session.wait_state(
            lambda s: s.cur_iv == 1 and s.emu_spd == spd_14 and s.bus_spd > 0,
            timeout=dur + session.cfg.state_timeout_s,
        )

        # Skip (1 -> 2)
        st_skip, skip_att_ms = await session.send_control(
            proto.encode_ctrl_interval_op(session.next_seq(), proto.IV_OP_SKIP, 0)
        )
        sf_skip, skip_notify_ms = await session.wait_state(lambda s: s.cur_iv == 2, timeout=5.0)

        # Prev (2 -> 1)
        st_prev, prev_att_ms = await session.send_control(
            proto.encode_ctrl_interval_op(session.next_seq(), proto.IV_OP_PREV, 0)
        )
        sf_prev, prev_notify_ms = await session.wait_state(lambda s: s.cur_iv == 1, timeout=5.0)

        # Extend (+10s)
        dur_before = sf_prev.tot_dur
        st_ext, ext_att_ms = await session.send_control(
            proto.encode_ctrl_interval_op(session.next_seq(), proto.IV_OP_EXTEND, 10)
        )
        sf_ext, ext_notify_ms = await session.wait_state(lambda s: s.tot_dur >= dur_before + 10, timeout=5.0)

        b1_ok = (
            st_commit == proto.ATT_OK
            and sf_emu.relay
            and sf_s1.cur_iv == 1
            and sf_s1.bus_spd > 0
            and st_skip == proto.ATT_OK
            and sf_skip.cur_iv == 2
            and st_prev == proto.ATT_OK
            and sf_prev.cur_iv == 1
            and st_ext == proto.ATT_OK
            and sf_ext.tot_dur >= dur_before + 10
        )
        r.metrics["B1_structured_program_and_ops"] = {
            "relay_entry_ms": round(relay_entry_ms, 3),
            "stage0_to_1_ms": round(stage_trans_ms, 3),
            "skip_att_ms": round(skip_att_ms, 3),
            "skip_notify_ms": round(skip_notify_ms, 3),
            "prev_att_ms": round(prev_att_ms, 3),
            "prev_notify_ms": round(prev_notify_ms, 3),
            "extend_att_ms": round(ext_att_ms, 3),
            "extend_notify_ms": round(ext_notify_ms, 3),
            "tot_dur_before": dur_before,
            "tot_dur_after": sf_ext.tot_dur,
        }
        r.check(
            "B1_structured_program_and_ops",
            b1_ok,
            f"relay_entry={relay_entry_ms:.1f}ms stage0->1 bus_spd={sf_s1.bus_spd} "
            f"skip={skip_att_ms:.1f}ms prev={prev_att_ms:.1f}ms extend={ext_att_ms:.1f}ms",
            f"B1 failed: {r.metrics['B1_structured_program_and_ops']}",
            r.metrics["B1_structured_program_and_ops"],
        )

        # B2: Moving Pause, idempotent double-Pause, Resume, Pause -> 150ms -> EmergencyStop
        # We are currently on Stage 1 (spd_14 = 1.4 mph).
        t_pause = time.perf_counter()
        _, st_p1, dt_att_ms = await session.send_stop_op(proto.STOP_OP_PAUSE)
        sf_p1, _ = await session.wait_state(lambda s: s.paused and s.emu_spd == 0, timeout=5.0)
        dt_notify_paused_ms = (time.perf_counter() - t_pause) * 1000.0
        sf_bus0, _ = await session.wait_state(lambda s: s.bus_spd <= 0, timeout=10.0)
        dt_bus_zero_ms = (time.perf_counter() - t_pause) * 1000.0

        # Second idempotent Pause must stay paused=True (NOT toggle!)
        _, st_p2, _ = await session.send_stop_op(proto.STOP_OP_PAUSE)
        sf_p2 = await session.read_state()

        # Resume -> paused=False & belt resumes
        _, st_res, _ = await session.send_stop_op(proto.STOP_OP_RESUME)
        sf_res, _ = await session.wait_state(lambda s: not s.paused and s.emu_spd > 0, timeout=8.0)

        # Pause -> 150ms -> EmergencyStop
        _, st_p3, _ = await session.send_stop_op(proto.STOP_OP_PAUSE)
        await asyncio.sleep(0.15)
        _, st_es, es_att_ms = await session.send_stop_op(proto.STOP_OP_EMERGENCY_STOP)
        sf_es, _ = await session.wait_state(
            lambda s: not s.running and s.emu_spd == 0 and s.emu_inc == 0,
            timeout=5.0,
        )

        b2_ok = (
            st_p1 == proto.ATT_OK
            and sf_p1.paused
            and sf_bus0.bus_spd <= 0
            and st_p2 == proto.ATT_OK
            and sf_p2.paused
            and sf_p2.emu_spd == 0
            and st_res == proto.ATT_OK
            and not sf_res.paused
            and sf_res.emu_spd > 0
            and st_p3 == proto.ATT_OK
            and st_es == proto.ATT_OK
            and not sf_es.running
            and sf_es.emu_spd == 0
            and sf_es.emu_inc == 0
        )
        r.metrics["B2_moving_pause_resume_and_double_pause"] = {
            "dt_att_ms": round(dt_att_ms, 3),
            "dt_notify_paused_ms": round(dt_notify_paused_ms, 3),
            "dt_bus_zero_ms": round(dt_bus_zero_ms, 3),
            "double_pause_stayed_paused": sf_p2.paused,
            "resumed_spd_tenths": sf_res.emu_spd,
            "estop_att_ms": round(es_att_ms, 3),
        }
        r.check(
            "B2_moving_pause_resume_and_double_pause",
            b2_ok,
            f"pause att={dt_att_ms:.1f}ms notify={dt_notify_paused_ms:.1f}ms bus0={dt_bus_zero_ms:.1f}ms "
            f"double_pause=idempotent resume={sf_res.emu_spd/10:.1f}mph estop=0",
            f"B2 failed: {r.metrics['B2_moving_pause_resume_and_double_pause']}",
            r.metrics["B2_moving_pause_resume_and_double_pause"],
        )

        # B3: Moving stop under BULK_STREAM(LogJson) flood -> <= 200ms, holds 0.0 mph for 3.0s
        st_qs, _ = await session.send_control(
            proto.encode_ctrl_quick_start(session.next_seq(), spd_12, 0, 5)
        )
        await session.wait_state(lambda s: s.emu_spd == spd_12 and s.running, timeout=10.0)

        flood_b3 = asyncio.gather(
            session.fetch_log_json(80, timeout=10.0),
            session.fetch_log_json(80, timeout=10.0),
            return_exceptions=True,
        )
        await asyncio.sleep(0.01)
        _, st_es3, es3_ms = await session.send_stop_op(proto.STOP_OP_EMERGENCY_STOP)
        await flood_b3

        await session.wait_state(lambda s: s.emu_spd == 0 and not s.running, timeout=5.0)
        held_zero = True
        hold_deadline = time.perf_counter() + session.cfg.hold_zero_s
        while time.perf_counter() < hold_deadline:
            await asyncio.sleep(min(0.25, max(0.02, hold_deadline - time.perf_counter())))
            sf_h = await session.read_state()
            if sf_h.emu_spd != 0 or sf_h.running:
                held_zero = False
                break
        log_b3 = await session.fetch_log_json(40)
        srv_spd_b3 = log_b3.get("safety", {}).get("spd_tenths")

        b3_ok = (
            st_qs == proto.ATT_OK
            and st_es3 == proto.ATT_OK
            and es3_ms <= 200.0
            and srv_spd_b3 == 0
            and held_zero
        )
        r.metrics["B3_moving_stop_under_flood"] = {
            "estop_att_ms": round(es3_ms, 3),
            "server_spd_tenths": srv_spd_b3,
            "held_zero_s": session.cfg.hold_zero_s,
            "held_zero": held_zero,
        }
        r.check(
            "B3_moving_stop_under_flood",
            b3_ok,
            f"EmergencyStop ack={es3_ms:.1f}ms (<= 200ms) server_spd=0 held_zero={session.cfg.hold_zero_s:.1f}s",
            f"B3 failed: {r.metrics['B3_moving_stop_under_flood']}",
            r.metrics["B3_moving_stop_under_flood"],
        )

        # B4: FTMS attack refusal & FTMS STOP override
        if not session.transport.supports_ftms:
            r.skip("B4_ftms_attack_and_stop_override", f"transport={session.transport.kind} has no FTMS 0x2AD9")
        else:
            await session.send_control(proto.encode_ctrl_set_user_metrics(session.next_seq(), 165, 0, False))
            await session.upload_and_start_program(
                "FtmsArbitration",
                [proto.PackedInterval(duration_s=60, speed_tenths=spd_10, incline_half=0, name="Cruise")],
            )
            await session.wait_state(lambda s: s.running and s.emu_spd == spd_10, timeout=10.0)

            # Request Control (0x00)
            try:
                await session.transport.write_ftms_cp(bytes([FTMS_OP_REQUEST_CONTROL]))
            except Exception:
                pass

            # Attack: FTMS SetTargetSpeed(1.5 mph) -> must be refused & speed stays 1.0 mph
            attack_spd_001kmh = mph_to_ftms_001kmh(min(1.5, session.cfg.max_mph))
            _, ind_attack = await session.transport.write_ftms_cp(
                struct.pack("<BH", FTMS_OP_SET_TARGET_SPEED, attack_spd_001kmh)
            )
            attack_result = ind_attack[2] if len(ind_attack) >= 3 else -1
            sf_after_attack = await session.read_state()

            # Safety Override: FTMS STOP (0x08, 0x01) -> must immediately stop Treddy program & belt
            t_ftms_stop = time.perf_counter()
            _, ind_stop = await session.transport.write_ftms_cp(bytes([FTMS_OP_STOP_OR_PAUSE, 0x01]))
            stop_result = ind_stop[2] if len(ind_stop) >= 3 else -1
            sf_ftms_stop, _ = await session.wait_state(
                lambda s: not s.running and s.emu_spd == 0,
                timeout=5.0,
            )
            dt_ftms_stop_ms = (time.perf_counter() - t_ftms_stop) * 1000.0
            log_b4 = await session.fetch_log_json(40)
            flight_b4 = log_b4.get("flight", [])

            b4_ok = (
                attack_result != FTMS_RESULT_SUCCESS
                and sf_after_attack.emu_spd == spd_10
                and stop_result == FTMS_RESULT_SUCCESS
                and not sf_ftms_stop.running
                and sf_ftms_stop.emu_spd == 0
                and isinstance(flight_b4, list)
                and len(flight_b4) > 0
            )
            r.metrics["B4_ftms_attack_and_stop_override"] = {
                "attack_result_code": attack_result,
                "speed_after_attack_tenths": sf_after_attack.emu_spd,
                "ftms_stop_result_code": stop_result,
                "dt_ftms_stop_ms": round(dt_ftms_stop_ms, 3),
                "flight_entries": len(flight_b4) if isinstance(flight_b4, list) else 0,
            }
            r.check(
                "B4_ftms_attack_and_stop_override",
                b4_ok,
                f"FTMS SetTargetSpeed refused (res={attack_result}), speed stayed {sf_after_attack.emu_spd/10:.1f}mph; "
                f"FTMS STOP halted belt in {dt_ftms_stop_ms:.1f}ms",
                f"B4 failed: {r.metrics['B4_ftms_attack_and_stop_override']}",
                r.metrics["B4_ftms_attack_and_stop_override"],
            )

        # B5: Frozen-app AppDeadman (stop Heartbeat, stay BLE connected)
        log_b5_before = await session.fetch_log_json(40)
        expiries_before = int(log_b5_before.get("safety", {}).get("deadman_expiries", 0))

        await session.upload_and_start_program(
            "FrozenDeadman",
            [proto.PackedInterval(duration_s=60, speed_tenths=spd_10, incline_half=0, name="Deadman")],
        )
        await session.wait_state(lambda s: s.running and s.emu_spd == spd_10, timeout=10.0)
        await session.stop_heartbeat()
        await session.send_heartbeat()
        t_hb_stopped = time.perf_counter()

        sf_dm, _ = await session.wait_state(
            lambda s: s.emu_spd == 0 and (s.inhibited or s.paused),
            timeout=session.cfg.deadman_max_s + 3.0,
            poll_interval=0.1,
        )
        dt_app_deadman_s = time.perf_counter() - t_hb_stopped
        log_b5_after = await session.fetch_log_json(40)
        safety_b5 = log_b5_after.get("safety", {})
        expiries_after = int(safety_b5.get("deadman_expiries", 0))

        # Verify SetSpeed(1.2 mph) is refused with 0x82 (ATT_INHIBITED) until explicit Resume
        st_inhibited_spd, _ = await session.send_control(proto.encode_ctrl_set_speed(session.next_seq(), spd_12))
        _, st_resume_dm, _ = await session.send_stop_op(proto.STOP_OP_RESUME)
        sf_resumed_dm, _ = await session.wait_state(lambda s: not s.inhibited and not s.paused, timeout=5.0)
        _, st_stop_b5, _ = await session.send_stop_op(proto.STOP_OP_STOP)

        b5_ok = (
            session.cfg.deadman_min_s <= dt_app_deadman_s <= session.cfg.deadman_max_s
            and expiries_after == expiries_before + 1
            and safety_b5.get("inhibited") is True
            and st_inhibited_spd == proto.ATT_INHIBITED
            and st_resume_dm == proto.ATT_OK
            and not sf_resumed_dm.inhibited
            and st_stop_b5 == proto.ATT_OK
        )
        r.metrics["B5_frozen_app_deadman"] = {
            "dt_app_deadman_s": round(dt_app_deadman_s, 3),
            "window_s": [session.cfg.deadman_min_s, session.cfg.deadman_max_s],
            "deadman_expiries_before": expiries_before,
            "deadman_expiries_after": expiries_after,
            "server_inhibited": safety_b5.get("inhibited"),
            "set_speed_while_inhibited": f"0x{st_inhibited_spd:02X}",
            "resume_status": f"0x{st_resume_dm:02X}",
        }
        r.check(
            "B5_frozen_app_deadman",
            b5_ok,
            f"AppDeadman tripped in {dt_app_deadman_s:.2f}s (expiries {expiries_before}->{expiries_after}), "
            f"SetSpeed refused 0x{st_inhibited_spd:02X} until Resume",
            f"B5 failed: {r.metrics['B5_frozen_app_deadman']}",
            r.metrics["B5_frozen_app_deadman"],
        )

        # B6: Hard disconnect deadman + ProxyHandback
        session.start_heartbeat()
        await session.upload_and_start_program(
            "HardDisconnect",
            [proto.PackedInterval(duration_s=60, speed_tenths=spd_10, incline_half=0, name="Disconnect")],
        )
        await session.wait_state(lambda s: s.running and s.emu_spd == spd_10, timeout=10.0)
        log_b6_before = await session.fetch_log_json(40)
        expiries_b6_before = int(log_b6_before.get("safety", {}).get("deadman_expiries", 0))
        await session.stop_heartbeat()

        t_disc = time.perf_counter()
        await session.transport.disconnect()
        await asyncio.sleep(session.cfg.disconnect_wait_s)
        conn_timing = await session.transport.connect()
        reconnect_ms = conn_timing["total_ms"]
        session.start_background_rx()

        t_read = time.perf_counter()
        sf_disc = await session.read_state()
        post_reconnect_read_ms = (time.perf_counter() - t_read) * 1000.0
        already_zero_on_reconnect = sf_disc.emu_spd == 0 and (sf_disc.paused or not sf_disc.running)
        if not already_zero_on_reconnect:
            sf_disc, _ = await session.wait_state(
                lambda s: s.emu_spd == 0 and (s.paused or not s.running),
                timeout=max(1.0, session.cfg.disconnect_deadman_max_s - (time.perf_counter() - t_disc) + 1.0),
                poll_interval=0.1,
            )
            post_reconnect_read_ms = (time.perf_counter() - t_read) * 1000.0
        dt_disc_roundtrip_s = time.perf_counter() - t_disc

        server_disc_halt_ms: float | None = None
        if serial_tap is not None:
            t_srv_halt = serial_tap.first_match_since(
                t_disc,
                r"Treddy BLE peer .* gone; expiring app deadman|stopping the belt it commanded",
            )
            if t_srv_halt is not None:
                server_disc_halt_ms = round((t_srv_halt - t_disc) * 1000.0, 3)

        log_b6 = await session.fetch_log_json(40)
        safety_b6 = log_b6.get("safety", {})
        expiries_b6_after = int(safety_b6.get("deadman_expiries", 0))

        _, st_hb, _ = await session.send_stop_op(proto.STOP_OP_PROXY_HANDBACK)
        sf_hb, _ = await session.wait_state(
            lambda s: s.emu_spd == 0 and s.bus_spd <= 0 and not s.fault and not s.relay,
            timeout=5.0,
        )

        roundtrip_limit_s = (
            6.5 if session.transport.kind == "direct_ble" else min(4.5, session.cfg.disconnect_deadman_max_s)
        )
        serial_halt_ok = serial_tap is None or (
            server_disc_halt_ms is not None and server_disc_halt_ms <= 4000.0
        )
        b6_ok = (
            sf_disc.emu_spd == 0
            and safety_b6.get("spd_tenths") == 0
            and expiries_b6_after >= expiries_b6_before + 1
            and (already_zero_on_reconnect or post_reconnect_read_ms <= 500.0)
            and dt_disc_roundtrip_s <= roundtrip_limit_s
            and serial_halt_ok
            and st_hb == proto.ATT_OK
            and sf_hb.emu_spd == 0
            and sf_hb.bus_spd <= 0
            and not sf_hb.fault
        )
        r.metrics["B6_hard_disconnect_deadman"] = {
            "server_disc_halt_ms": server_disc_halt_ms,
            "reconnect_ms": round(reconnect_ms, 3),
            "post_reconnect_read_ms": round(post_reconnect_read_ms, 3),
            "already_zero_on_reconnect": already_zero_on_reconnect,
            "dt_disc_roundtrip_s": round(dt_disc_roundtrip_s, 3),
            "limit_s": roundtrip_limit_s,
            "deadman_expiries_before": expiries_b6_before,
            "deadman_expiries_after": expiries_b6_after,
            "server_spd_tenths": safety_b6.get("spd_tenths"),
            "handback_status": f"0x{st_hb:02X}",
            "final_emu_spd": sf_hb.emu_spd,
            "final_bus_spd": sf_hb.bus_spd,
            "final_fault": sf_hb.fault,
        }
        srv_str = f"srv_halt={server_disc_halt_ms:.1f}ms " if server_disc_halt_ms is not None else ""
        r.check(
            "B6_hard_disconnect_deadman",
            b6_ok,
            f"{srv_str}reconnect={reconnect_ms:.1f}ms post_read={post_reconnect_read_ms:.1f}ms "
            f"roundtrip={dt_disc_roundtrip_s:.2f}s (<= {roundtrip_limit_s:.1f}s) "
            f"expiries {expiries_b6_before}->{expiries_b6_after}; ProxyHandback emu=0 bus={sf_hb.bus_spd} fault=False",
            f"B6 failed: {r.metrics['B6_hard_disconnect_deadman']}",
            r.metrics["B6_hard_disconnect_deadman"],
        )
    except Exception as exc:
        r.fail("suite_b_exception", f"{type(exc).__name__}: {exc}")
    finally:
        await unconditional_belt_shutdown(r, session)


# ---------------------------------------------------------------------------
# Serial Tap Audit & Top-Level Runner
# ---------------------------------------------------------------------------


def audit_serial_tap(r: TortureReport, serial_tap: PassiveSerialTap | None) -> dict[str, Any] | None:
    if serial_tap is None:
        return None
    snap = serial_tap.snapshot()
    r.metrics["serial_tap"] = snap
    r.check(
        "serial_tap_clean",
        snap["clean"],
        f"{snap['line_count']} lines captured; 0 panics, 0 WDT, 0 BELOW FLOOR, 0 BLE_HS_ENOMEM",
        f"panics={len(snap['panics'])} wdt={len(snap['wdt_resets'])} "
        f"below_floor={len(snap['below_floor'])} enomem={len(snap['ble_hs_enomem'])}",
        snap,
    )
    return snap


async def run_torture_suite(
    transport: TortureTransport,
    *,
    run_a: bool,
    run_b: bool,
    cfg: TortureConfig | None = None,
    serial_tap: PassiveSerialTap | None = None,
    quiet: bool = False,
) -> tuple[TortureReport, dict[str, Any]]:
    config = cfg or TortureConfig()
    if config.max_mph <= 0 or config.max_mph > HARD_MAX_MPH:
        raise ValueError(f"--max-mph must be in (0, {HARD_MAX_MPH}], got {config.max_mph}")

    report = TortureReport(quiet=quiet)
    session = TortureSession(transport, config)

    if serial_tap is not None:
        serial_tap.start()
    try:
        if run_a:
            await run_suite_a(report, session, serial_tap)
        if run_b:
            if run_a and report.fails:
                report.skip("suite_b", "Suite A failed; refusing to move belt")
            else:
                await run_suite_b(report, session, serial_tap)
    finally:
        await session.stop_background_rx()
        await transport.close()
        if serial_tap is not None:
            serial_tap.stop()

    audit_serial_tap(report, serial_tap)
    summary = {
        "verdict": "PASS" if not report.fails else "FAIL",
        "transport": transport.kind,
        "suite_a": run_a,
        "suite_b": run_b,
        "max_mph": config.max_mph,
        "fails": report.fails,
        "skips": report.skips,
        "results": report.results,
        "metrics": report.metrics,
    }
    return report, summary


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Dual-sided BLE Safety & Reaction-Time Torture Suite for Esp32Tap"
    )
    t = p.add_mutually_exclusive_group(required=True)
    t.add_argument("--address", default=None, help="Direct BLE MAC/address (e.g. D8:BF:C0:69:17:32)")
    t.add_argument("--bridge", default=None, help="WebSocket bridge URL (ws://192.168.1.155:8765/treddy-ble-bridge)")
    t.add_argument("--mock", action="store_true", help="Run against deterministic in-process MockBleBackend")

    p.add_argument("--serial", default=None, help="Optional passive serial tap path (e.g. /dev/ttyACM0)")
    p.add_argument("--nobelt", action="store_true", help="Run Suite A (never moves belt)")
    p.add_argument("--belt", action="store_true", help="Run Suite B (moves belt; requires --i-confirm-belt-clear)")
    p.add_argument(
        "--i-confirm-belt-clear",
        action="store_true",
        dest="confirm_belt_clear",
        help="Confirm nobody is on the treadmill and the belt is physically clear",
    )
    p.add_argument(
        "--max-mph",
        type=float,
        default=DEFAULT_MAX_MPH,
        help=f"Maximum belt speed in mph for Suite B (default: {DEFAULT_MAX_MPH}, hard cap <= {HARD_MAX_MPH})",
    )
    p.add_argument("--json-out", type=Path, default=None, help="Write structured JSON summary to FILE")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not (args.nobelt or args.belt):
        parser.error("choose --nobelt and/or --belt")

    if args.belt and not args.confirm_belt_clear:
        print(
            f"REFUSING: --belt moves the treadmill belt (<= {min(args.max_mph, HARD_MAX_MPH):.1f} mph). "
            "Re-run with --i-confirm-belt-clear once the belt is physically clear.",
            file=sys.stderr,
        )
        return 2

    if args.max_mph <= 0 or args.max_mph > HARD_MAX_MPH:
        print(
            f"REFUSING: --max-mph {args.max_mph} exceeds hard safety cap (0 < max_mph <= {HARD_MAX_MPH:.1f}).",
            file=sys.stderr,
        )
        return 2

    cfg = TortureConfig(max_mph=args.max_mph)
    transport: TortureTransport
    if args.mock:
        transport = MockTransport(
            bridge_mod.MockBleBackend(
                deadman_timeout_s=4.0,
                disconnect_deadman_s=1.0,
                enable_periodic_notify=True,
                periodic_notify_interval_s=1.0,
            )
        )
    elif args.bridge:
        transport = BridgeTransport(args.bridge)
    else:
        transport = DirectBleTransport(address=args.address)

    serial_tap = PassiveSerialTap(args.serial) if args.serial else None

    print(
        f"=== BLE Safety Torture ({transport.kind}) | Suite A: {'ON' if args.nobelt else 'OFF'} | "
        f"Suite B: {'ON' if args.belt else 'OFF'} (max {args.max_mph:.1f} mph) ===",
        flush=True,
    )
    report, summary = asyncio.run(
        run_torture_suite(
            transport,
            run_a=args.nobelt,
            run_b=args.belt,
            cfg=cfg,
            serial_tap=serial_tap,
        )
    )

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"JSON summary written to {args.json_out}", flush=True)

    verdict = summary["verdict"]
    skipped = f" ({len(report.skips)} skipped: {', '.join(report.skips)})" if report.skips else ""
    if verdict == "PASS":
        print(f"VERDICT: PASS{skipped}", flush=True)
        return 0
    print(f"VERDICT: FAIL - failed: {', '.join(report.fails)}{skipped}", flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
