#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["websockets>=14.0", "bleak>=0.22"]
# ///
"""Raspberry Pi Wi-Fi-to-BLE Bridge for Esp32Tap (`TRDY-BRIDGE v1`).

Bridges binary `TRDY-BRIDGE v1` WebSocket frames on `ws://<bind>:<port>/treddy-ble-bridge`
(or `/`) to Esp32Tap's `TRDY-GATT v1` Bluetooth Low Energy service (`bleak`), or to an
in-process deterministic mock BLE peripheral (`--mock-ble`) for unit tests.

SAFETY INVARIANT:
  This bridge NEVER synthesizes `CMD_CONTROL(Heartbeat)` writes. It only forwards
  `Heartbeat` writes received from an active WebSocket client. When a WebSocket
  client disconnects, any pending queued operations from that client are immediately
  cleared so Board 1's 4.0 s `AppDeadman` trips deterministically.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import itertools
import json
import logging
import os
import re
import signal
import struct
import sys
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Protocol

import websockets
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

# Allow importing sibling `treddy_ble_proto` whether invoked as script or module.
_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import treddy_ble_proto as proto  # noqa: E402

LOG = logging.getLogger("ble_wifi_bridge")

ALLOWED_WS_PATHS = frozenset({"/", "/treddy-ble-bridge"})
DEFAULT_BIND = "0.0.0.0"
DEFAULT_PORT = 8765
DEFAULT_DEVICE_NAME = "Treddy"

_ATT_HEX_RE = re.compile(r"0x(8[0-9a-fA-F])\b")
_ATT_NAME_MAP: dict[str, int] = {
    "bad_format": proto.ATT_BAD_FORMAT,
    "not_owner": proto.ATT_NOT_OWNER,
    "inhibited": proto.ATT_INHIBITED,
    "refused": proto.ATT_REFUSED,
    "exiting": proto.ATT_EXITING,
    "gen_exhausted": proto.ATT_GEN_EXHAUSTED,
    "proxy_only": proto.ATT_PROXY_ONLY,
    "console_has_belt": proto.ATT_CONSOLE_HAS_BELT,
    "auth_required": proto.ATT_AUTH_REQUIRED,
    "busy": proto.ATT_BUSY,
    "no_paused_prog": proto.ATT_NO_PAUSED_PROG,
    "fault_latched": proto.ATT_FAULT_LATCHED,
}


class BleAttError(Exception):
    """Typed ATT application error carrying a 1-byte ATT status code."""

    def __init__(self, status: int, message: str = "") -> None:
        self.status = status & 0xFF
        super().__init__(message or proto.att_status_name(self.status))


def extract_att_status(exc: BaseException) -> int:
    """Map BleakError / DBus / ATT exceptions cleanly into a TRDY-BRIDGE status byte."""
    if isinstance(exc, BleAttError):
        return exc.status
    # Check numeric attribute if present (some bleak/dbus wrappers expose .code / .att_error)
    for attr in ("att_error", "att_status", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 0x80 <= val <= 0x8F:
            return val
    msg = str(exc)
    m = _ATT_HEX_RE.search(msg)
    if m:
        return int(m.group(1), 16)
    low = msg.lower()
    for name, code in _ATT_NAME_MAP.items():
        if name in low:
            return code
    if "not connected" in low or "disconnected" in low:
        return proto.ATT_BLE_DISCONNECTED
    return proto.ATT_BRIDGE_ERROR


def char_priority(char_id: int) -> int:
    """Priority tier for GATT serialization: P0 Stop/Pause, P1 Control, P2 Bulk/OTA/Read."""
    if char_id == proto.CHAR_CMD_STOP_PAUSE:
        return 0
    if char_id == proto.CHAR_CMD_CONTROL:
        return 1
    return 2


# ---------------------------------------------------------------------------
# BLE backend protocol
# ---------------------------------------------------------------------------


class BleBackend(Protocol):
    @property
    def is_connected(self) -> bool: ...

    def set_notify_callback(self, cb: Callable[[int, bytes], None]) -> None: ...

    def set_link_callback(self, cb: Callable[[bool], None]) -> None: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def write_gatt_char(self, char_id: int, data: bytes, response: bool) -> int: ...

    async def read_gatt_char(self, char_id: int) -> tuple[int, bytes]: ...


# ---------------------------------------------------------------------------
# Real Bleak BLE backend (auto-reconnect + notification forwarding)
# ---------------------------------------------------------------------------


class BleakBleBackend:
    """Connects to Esp32Tap over real BLE using `bleak` with auto-reconnect."""

    def __init__(
        self,
        address: str | None = None,
        device_name: str = DEFAULT_DEVICE_NAME,
        reconnect_base: float = 0.5,
        reconnect_max: float = 5.0,
    ) -> None:
        self._address = address
        self._device_name = device_name
        self._reconnect_base = reconnect_base
        self._reconnect_max = reconnect_max
        self._client: Any = None
        self._connected = False
        self._notify_cb: Callable[[int, bytes], None] | None = None
        self._link_cb: Callable[[bool], None] | None = None
        self._stop_evt = asyncio.Event()
        self._disconnected_evt = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected and self._client is not None and bool(self._client.is_connected)

    def set_notify_callback(self, cb: Callable[[int, bytes], None]) -> None:
        self._notify_cb = cb

    def set_link_callback(self, cb: Callable[[bool], None]) -> None:
        self._link_cb = cb

    def _emit_link(self, connected: bool) -> None:
        if self._connected != connected:
            self._connected = connected
            if self._link_cb is not None:
                self._link_cb(connected)

    async def start(self) -> None:
        self._stop_evt.clear()
        self._runner_task = asyncio.create_task(self._connection_loop(), name="bleak-conn-loop")

    async def stop(self) -> None:
        self._stop_evt.set()
        self._disconnected_evt.set()
        if self._runner_task is not None:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            self._runner_task = None
        await self._disconnect_client()

    async def _disconnect_client(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            # Call disconnect() even when the board already dropped the link:
            # it is the only thing that closes bleak's per-client D-Bus
            # connection. Left open, BlueZ keeps that client's notify
            # subscription alive and a quick reconnect delivers every notify
            # twice (once to the stale client, once to the new one).
            try:
                await client.disconnect()
            except Exception:
                pass
        self._emit_link(False)

    async def _find_target(self) -> Any:
        from bleak import BleakScanner  # lazy import so --mock-ble needs no bleak

        if self._address:
            dev = await BleakScanner.find_device_by_address(self._address, timeout=5.0)
            return dev or self._address

        def _match(device: Any, adv: Any) -> bool:
            if device.name == self._device_name:
                return True
            uuids = getattr(adv, "service_uuids", None) or []
            return any(u.lower() == proto.SERVICE_UUID for u in uuids)

        return await BleakScanner.find_device_by_filter(_match, timeout=5.0)

    async def _connection_loop(self) -> None:
        from bleak import BleakClient  # lazy import

        backoff = self._reconnect_base
        while not self._stop_evt.is_set():
            try:
                target = await self._find_target()
                if target is None:
                    LOG.info("BLE scan: %s not found; retrying in %.1fs", self._device_name, backoff)
                    await self._sleep_or_stop(backoff)
                    backoff = min(self._reconnect_max, backoff * 2.0)
                    continue

                self._disconnected_evt.clear()

                def _on_disconnect(_client: Any) -> None:
                    LOG.warning("BLE peripheral disconnected")
                    self._emit_link(False)
                    self._disconnected_evt.set()

                client = BleakClient(target, disconnected_callback=_on_disconnect)
                await client.connect()
                self._client = client

                for char_id in proto.NOTIFY_CHAR_IDS:
                    uuid = proto.CHAR_ID_TO_UUID[char_id]

                    def _make_handler(cid: int) -> Callable[[Any, bytearray], None]:
                        def _handler(_sender: Any, data: bytearray) -> None:
                            if self._notify_cb is not None:
                                self._notify_cb(cid, bytes(data))

                        return _handler

                    try:
                        await client.start_notify(uuid, _make_handler(char_id))
                    except Exception as exc:
                        LOG.warning("start_notify char_id=%d failed: %s", char_id, exc)

                LOG.info("BLE connected to %s", target)
                backoff = self._reconnect_base
                self._emit_link(True)

                # Wait until disconnected or bridge stopped.
                while not self._stop_evt.is_set() and not self._disconnected_evt.is_set():
                    await self._sleep_or_stop(0.25)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("BLE connection error: %s; retrying in %.1fs", exc, backoff)
            finally:
                await self._disconnect_client()

            if not self._stop_evt.is_set():
                await self._sleep_or_stop(backoff)
                backoff = min(self._reconnect_max, backoff * 2.0)

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_evt.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def write_gatt_char(self, char_id: int, data: bytes, response: bool) -> int:
        if not self.is_connected or self._client is None:
            return proto.ATT_BLE_DISCONNECTED
        uuid = proto.CHAR_ID_TO_UUID.get(char_id)
        if uuid is None:
            return proto.ATT_BAD_FORMAT
        try:
            await self._client.write_gatt_char(uuid, data, response=response)
            return proto.ATT_OK
        except Exception as exc:
            status = extract_att_status(exc)
            if status == proto.ATT_BLE_DISCONNECTED:
                self._emit_link(False)
                self._disconnected_evt.set()
            return status

    async def read_gatt_char(self, char_id: int) -> tuple[int, bytes]:
        if not self.is_connected or self._client is None:
            return proto.ATT_BLE_DISCONNECTED, b""
        uuid = proto.CHAR_ID_TO_UUID.get(char_id)
        if uuid is None:
            return proto.ATT_BAD_FORMAT, b""
        try:
            data = bytes(await self._client.read_gatt_char(uuid))
            return proto.ATT_OK, data
        except Exception as exc:
            status = extract_att_status(exc)
            if status == proto.ATT_BLE_DISCONNECTED:
                self._emit_link(False)
                self._disconnected_evt.set()
            return status, b""


# ---------------------------------------------------------------------------
# Deterministic Mock BLE backend (--mock-ble & unit tests)
# ---------------------------------------------------------------------------


@dataclass
class MockBleBackend:
    """Deterministic in-process Esp32Tap BLE peripheral for tests and `--mock-ble`."""

    raw_ota_token: bytes = field(default_factory=lambda: bytes.fromhex("ab" * 32))
    state: proto.StateFrame = field(
        default_factory=lambda: proto.StateFrame(mode=0, flags=proto.FLAG_TREAD_OK, bus_spd=-1)
    )
    deadman_timeout_s: float = 4.0
    disconnect_deadman_s: float | None = None
    reboot_delay_s: float = 0.05
    char_delays: dict[int, float] = field(default_factory=dict)
    forced_errors: dict[int, int] = field(default_factory=dict)
    enable_periodic_notify: bool = False
    periodic_notify_interval_s: float = 1.0

    # Observable test state
    connected: bool = True
    write_log: list[tuple[float, int, bytes, bool]] = field(default_factory=list)
    heartbeat_count: int = 0
    last_heartbeat_at: float | None = None
    deadman_tripped: bool = False
    deadman_expiries: int = 0
    ftms_override_allowed: bool = False
    ota_slot: int = 0
    ota_confirmed: int = 1
    ota_state: int = proto.OTA_STATE_IDLE
    ota_refusal: int = 0
    ota_received: int = 0
    ota_nonce: bytes = field(default_factory=lambda: os.urandom(16))
    ota_expected_size: int = 0
    ota_expected_sha256: bytes = b""
    ota_window_buf: bytearray = field(default_factory=bytearray)
    ota_full_image: bytearray = field(default_factory=bytearray)
    committed_image: bytes | None = None
    # LogJson's `build` (None: firmware from before it had one), and whether a
    # COMMIT boots the new image or rolls back to the old one.
    build: dict[str, str] | None = field(default_factory=lambda: {"commit": "mock", "elf": "00" * 32})
    boot_committed_image: bool = True

    # Server diagnostics / FlightRing / program state
    log_lines: list[str] = field(default_factory=lambda: ["boot: treddy-ble ready"])
    critical_events: list[str] = field(default_factory=list)
    recent_events: list[str] = field(default_factory=list)
    flight_events: list[str] = field(default_factory=list)
    _stage_name: str = field(default="", init=False, repr=False)
    _stage_manual: bool = field(default=False, init=False, repr=False)
    _stage_total: int = field(default=0, init=False, repr=False)
    _stage_crc32: int = field(default=0, init=False, repr=False)
    _stage_intervals: list[proto.PackedInterval | None] = field(default_factory=list, init=False, repr=False)
    _loaded_intervals: list[proto.PackedInterval] = field(default_factory=list, init=False, repr=False)
    _loaded_crc16: int = field(default=0, init=False, repr=False)
    _stage_started_at: float = field(default=0.0, init=False, repr=False)
    _prog_started_at: float = field(default=0.0, init=False, repr=False)
    _saved_spd: int = field(default=0, init=False, repr=False)
    _saved_inc: int = field(default=0, init=False, repr=False)
    _disconnected_at: float | None = field(default=None, init=False, repr=False)
    _last_periodic_at: float = field(default=0.0, init=False, repr=False)

    _notify_cb: Callable[[int, bytes], None] | None = field(default=None, init=False, repr=False)
    _ftms_notify_cb: Callable[[bytes], None] | None = field(default=None, init=False, repr=False)
    _link_cb: Callable[[bool], None] | None = field(default=None, init=False, repr=False)
    _deadman_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    MIN_SPEED_TENTHS = 5
    MAX_SPEED_TENTHS = 120
    MIN_INCLINE_HALF = 0
    MAX_INCLINE_HALF = 30

    @property
    def is_connected(self) -> bool:
        return self.connected

    def set_notify_callback(self, cb: Callable[[int, bytes], None]) -> None:
        self._notify_cb = cb

    def set_ftms_notify_callback(self, cb: Callable[[bytes], None]) -> None:
        self._ftms_notify_cb = cb

    def set_link_callback(self, cb: Callable[[bool], None]) -> None:
        self._link_cb = cb

    def _emit_notify(self, char_id: int, payload: bytes) -> None:
        if self._notify_cb is not None and self.connected:
            self._notify_cb(char_id, payload)

    def _emit_link(self, connected: bool) -> None:
        self.connected = connected
        if not connected:
            self._disconnected_at = time.monotonic()
        else:
            self._disconnected_at = None
        if self._link_cb is not None:
            self._link_cb(connected)

    def _record_event(self, text: str, *, critical: bool = False, flight: str | None = None) -> None:
        self.recent_events.append(f"{len(self.recent_events)}:{text}")
        if critical:
            self.critical_events.append(f"{len(self.critical_events)}:{text}")
        if flight is not None:
            self.flight_events.append(flight)
            if len(self.flight_events) > 256:
                self.flight_events = self.flight_events[-256:]

    def _update_state(self, **changes: Any) -> None:
        cur = self.state
        kwargs = {
            "mode": cur.mode,
            "flags": cur.flags,
            "state_seq": (cur.state_seq + 1) & 0xFFFF,
            "last_cmd_seq_ack": cur.last_cmd_seq_ack,
            "motor_err": cur.motor_err,
            "emu_spd": cur.emu_spd,
            "emu_inc": cur.emu_inc,
            "bus_spd": cur.bus_spd,
            "bus_inc": cur.bus_inc,
            "hr_bpm": cur.hr_bpm,
            "cur_iv": cur.cur_iv,
            "iv_elap": cur.iv_elap,
            "tot_elap": cur.tot_elap,
            "tot_dur": cur.tot_dur,
            "sess_elap": cur.sess_elap,
            "dist_mm": cur.dist_mm,
            "vert_tenths": cur.vert_tenths,
            "cals": cur.cals,
            "prog_crc16": cur.prog_crc16,
        }
        kwargs.update(changes)
        self.state = proto.StateFrame(**kwargs)
        self._emit_notify(proto.CHAR_STATE_NOTIFY, self.state.encode())

    def encode_ftms_treadmill_data(self) -> bytes:
        """Encode a valid 13-byte FTMS 0x2ACD Treadmill Data frame."""
        # Flags: 0x0000 (Instantaneous Speed present in 0.01 km/h) + pad to 13 B
        spd_mph = max(0, self.state.emu_spd) / 10.0
        spd_001kmh = int(round(spd_mph * 1.60934 * 100.0)) & 0xFFFF
        return struct.pack("<HH", 0x0000, spd_001kmh) + b"\x00" * 9

    def handle_ftms_control_point(self, data: bytes) -> bytes:
        """Handle an FTMS 0x2AD9 Control Point write and return the 3-byte indication."""
        if not data:
            return bytes([0x80, 0x00, 0x02])
        op = data[0]
        if op == 0x00:  # Request Control
            return bytes([0x80, 0x00, 0x01])
        if op == 0x02:  # Set Target Speed (u16 LE in 0.01 km/h)
            if len(data) < 3:
                return bytes([0x80, 0x02, 0x03])
            (spd_001kmh,) = struct.unpack_from("<H", data, 1)
            if spd_001kmh == 0:
                self._stop_all(clear_inc=False, flight="ftms:stop")
                return bytes([0x80, 0x02, 0x01])
            if (self.state.running or self.state.relay) and not self.ftms_override_allowed:
                self._record_event("ftms:refused_not_owner", flight="ftms:refused")
                return bytes([0x80, 0x02, 0x04])  # RESULT_FAILED
            spd_tenths = int(round((spd_001kmh / 100.0) / 1.60934 * 10.0))
            if not (self.MIN_SPEED_TENTHS <= spd_tenths <= self.MAX_SPEED_TENTHS):
                return bytes([0x80, 0x02, 0x03])
            self._update_state(
                mode=1,
                flags=self.state.flags | proto.FLAG_RELAY,
                emu_spd=spd_tenths,
                bus_spd=spd_tenths,
            )
            return bytes([0x80, 0x02, 0x01])
        if op == 0x08:  # Stop or Pause (param 1=stop, 2=pause)
            if len(data) < 2:
                return bytes([0x80, 0x08, 0x03])
            self._stop_all(clear_inc=False, flight="ftms:stop")
            return bytes([0x80, 0x08, 0x01])
        return bytes([0x80, op, 0x02])

    def _stop_all(self, *, clear_inc: bool, flight: str, seq: int | None = None) -> None:
        new_flags = self.state.flags & ~(proto.FLAG_RUNNING | proto.FLAG_PAUSED | proto.FLAG_INHIBITED)
        changes: dict[str, Any] = {
            "flags": new_flags,
            "emu_spd": 0,
            "bus_spd": 0,
        }
        if clear_inc:
            changes["emu_inc"] = 0
            changes["bus_inc"] = 0
        if seq is not None:
            changes["last_cmd_seq_ack"] = seq
        self._saved_spd = 0
        self._record_event(flight, flight=flight)
        self._update_state(**changes)

    def simulate_disconnect(self) -> None:
        self._emit_link(False)

    def simulate_reconnect(self) -> None:
        self._emit_link(True)

    async def start(self) -> None:
        self._emit_link(self.connected)
        self._last_periodic_at = time.monotonic()
        self._deadman_task = asyncio.create_task(self._deadman_loop(), name="mock-ble-deadman")

    async def stop(self) -> None:
        if self._deadman_task is not None:
            self._deadman_task.cancel()
            try:
                await self._deadman_task
            except asyncio.CancelledError:
                pass
            self._deadman_task = None

    async def _deadman_loop(self) -> None:
        while True:
            await asyncio.sleep(0.02)
            now = time.monotonic()
            active = self.state.emu_spd > 0 or (self.state.running and not self.state.paused)

            # Program stage advancement when running and unpaused
            if self.state.running and not self.state.paused and self._loaded_intervals:
                cur_idx = self.state.cur_iv
                if cur_idx < len(self._loaded_intervals):
                    iv = self._loaded_intervals[cur_idx]
                    iv_elap = max(0, int(now - self._stage_started_at))
                    tot_elap = max(0, int(now - self._prog_started_at))
                    if iv_elap >= iv.duration_s:
                        if cur_idx + 1 < len(self._loaded_intervals):
                            nxt = self._loaded_intervals[cur_idx + 1]
                            self._stage_started_at = now
                            self._record_event(f"iv_advance:{cur_idx + 1}", flight=f"iv:{cur_idx + 1}")
                            self._update_state(
                                cur_iv=cur_idx + 1,
                                iv_elap=0,
                                tot_elap=tot_elap,
                                emu_spd=nxt.speed_tenths,
                                bus_spd=nxt.speed_tenths,
                                emu_inc=nxt.incline_half,
                                bus_inc=nxt.incline_half,
                            )
                        else:
                            new_flags = (self.state.flags & ~proto.FLAG_RUNNING) | proto.FLAG_COMPLETED
                            self._update_state(
                                flags=new_flags,
                                emu_spd=0,
                                bus_spd=0,
                                tot_elap=tot_elap,
                            )

            # Deadman check (heartbeat expiry OR disconnect expiry)
            if active:
                trip = False
                if self._disconnected_at is not None:
                    disc_limit = (
                        self.disconnect_deadman_s
                        if self.disconnect_deadman_s is not None
                        else self.deadman_timeout_s
                    )
                    if (now - self._disconnected_at) >= disc_limit:
                        trip = True
                if not trip and self.last_heartbeat_at is not None:
                    if (now - self.last_heartbeat_at) >= self.deadman_timeout_s:
                        trip = True
                if trip:
                    self.deadman_tripped = True
                    self.deadman_expiries += 1
                    self._saved_spd = max(self.state.emu_spd, self._saved_spd)
                    self._saved_inc = self.state.emu_inc
                    # Preserve FLAG_RUNNING if a program is active so explicit Resume works;
                    # clear FLAG_RUNNING for non-program manual SetSpeed.
                    new_flags = self.state.flags | proto.FLAG_PAUSED | proto.FLAG_INHIBITED
                    if not self._loaded_intervals:
                        new_flags &= ~proto.FLAG_RUNNING
                    self._record_event("deadman:app_expiry", critical=True, flight="deadman:expiry")
                    self._update_state(
                        flags=new_flags,
                        emu_spd=0,
                        bus_spd=0,
                    )

            # Optional 1 Hz periodic notifications (STATE_NOTIFY + FTMS 0x2ACD)
            if self.enable_periodic_notify and self.connected:
                if (now - self._last_periodic_at) >= self.periodic_notify_interval_s:
                    self._last_periodic_at = now
                    self._emit_notify(proto.CHAR_STATE_NOTIFY, self.state.encode())
                    if self._ftms_notify_cb is not None:
                        self._ftms_notify_cb(self.encode_ftms_treadmill_data())

    def _build_log_json(self, max_lines: int) -> bytes:
        mode_name = "FAULT" if self.state.fault else ("EMULATING" if self.state.mode == 1 else "PROXY")
        doc = {
            **({"build": self.build} if self.build is not None else {}),
            "lines": self.log_lines[-max(1, max_lines) :],
            "dropped": 0,
            "safety": {
                "mode": mode_name,
                "spd_tenths": self.state.emu_spd,
                "inc_half": self.state.emu_inc,
                "fault": self.state.fault,
                "inhibited": self.state.inhibited,
                "running": self.state.running,
                "paused": self.state.paused,
                "deadman_expiries": self.deadman_expiries,
                "critical_total": len(self.critical_events),
                "event_total": len(self.recent_events),
            },
            "critical_events": self.critical_events[-16:],
            "recent_events": self.recent_events[-16:],
            "flight_dropped": 0,
            "flight": self.flight_events[-128:],
        }
        return json.dumps(doc, separators=(",", ":")).encode("utf-8")

    async def read_gatt_char(self, char_id: int) -> tuple[int, bytes]:
        if not self.connected:
            return proto.ATT_BLE_DISCONNECTED, b""
        delay = self.char_delays.get(char_id, 0.0)
        if delay > 0:
            await asyncio.sleep(delay)
        if char_id in self.forced_errors:
            return self.forced_errors[char_id], b""
        if char_id == proto.CHAR_STATE_NOTIFY:
            return proto.ATT_OK, self.state.encode()
        if char_id == proto.CHAR_OTA_CTRL:
            status = proto.OtaCtrlStatus(
                state=self.ota_state,
                refusal=self.ota_refusal,
                slot=self.ota_slot,
                confirmed=self.ota_confirmed,
                received=self.ota_received,
                nonce=self.ota_nonce,
            )
            return proto.ATT_OK, status.encode()
        return proto.ATT_BAD_FORMAT, b""

    async def write_gatt_char(self, char_id: int, data: bytes, response: bool) -> int:
        if not self.connected:
            return proto.ATT_BLE_DISCONNECTED
        delay = self.char_delays.get(char_id, 0.0)
        if delay > 0:
            await asyncio.sleep(delay)
        self.write_log.append((time.monotonic(), char_id, data, response))
        if char_id in self.forced_errors:
            return self.forced_errors[char_id]

        if char_id == proto.CHAR_CMD_STOP_PAUSE:
            try:
                cmd = proto.decode_stop_pause(data)
            except ValueError:
                return proto.ATT_BAD_FORMAT
            if cmd.op == proto.STOP_OP_STOP:
                self._stop_all(clear_inc=False, flight="cmd:stop", seq=cmd.seq)
                return proto.ATT_OK
            if cmd.op == proto.STOP_OP_EMERGENCY_STOP:
                self._stop_all(clear_inc=True, flight="cmd:estop", seq=cmd.seq)
                return proto.ATT_OK
            if cmd.op == proto.STOP_OP_PAUSE:
                # Idempotent: stays paused=True even on repeated Pause writes.
                if not self.state.paused and self.state.emu_spd > 0:
                    self._saved_spd = self.state.emu_spd
                    self._saved_inc = self.state.emu_inc
                new_flags = self.state.flags | proto.FLAG_PAUSED
                self._record_event("cmd:pause", flight="cmd:pause")
                self._update_state(
                    flags=new_flags,
                    last_cmd_seq_ack=cmd.seq,
                    emu_spd=0,
                    bus_spd=0,
                )
                return proto.ATT_OK
            if cmd.op == proto.STOP_OP_RESUME:
                if not self.state.paused:
                    return proto.ATT_NO_PAUSED_PROG
                restore_spd = self._saved_spd
                restore_inc = self._saved_inc
                if restore_spd <= 0 and self._loaded_intervals and self.state.cur_iv < len(self._loaded_intervals):
                    iv = self._loaded_intervals[self.state.cur_iv]
                    restore_spd = iv.speed_tenths
                    restore_inc = iv.incline_half
                new_flags = (
                    (self.state.flags & ~(proto.FLAG_PAUSED | proto.FLAG_INHIBITED))
                    | proto.FLAG_RUNNING
                    | proto.FLAG_RELAY
                )
                self.last_heartbeat_at = time.monotonic()
                self._stage_started_at = time.monotonic()
                self._record_event("cmd:resume", flight="cmd:resume")
                self._update_state(
                    mode=1,
                    flags=new_flags,
                    last_cmd_seq_ack=cmd.seq,
                    emu_spd=restore_spd,
                    bus_spd=restore_spd,
                    emu_inc=restore_inc,
                    bus_inc=restore_inc,
                )
                return proto.ATT_OK
            if cmd.op == proto.STOP_OP_PROXY_HANDBACK:
                self._loaded_intervals = []
                new_flags = self.state.flags & ~(
                    proto.FLAG_RELAY | proto.FLAG_RUNNING | proto.FLAG_PAUSED | proto.FLAG_INHIBITED
                )
                self._record_event("cmd:handback", flight="cmd:handback")
                self._update_state(
                    mode=0,
                    flags=new_flags,
                    last_cmd_seq_ack=cmd.seq,
                    emu_spd=0,
                    emu_inc=0,
                    bus_spd=0,
                    bus_inc=0,
                )
                return proto.ATT_OK
            if cmd.op == proto.STOP_OP_RESET_FAULT:
                new_flags = self.state.flags & ~proto.FLAG_FAULT
                self._update_state(flags=new_flags, last_cmd_seq_ack=cmd.seq)
                return proto.ATT_OK
            return proto.ATT_BAD_FORMAT

        if char_id == proto.CHAR_CMD_CONTROL:
            try:
                cmd = proto.decode_control_cmd(data)
            except (ValueError, struct.error):
                return proto.ATT_BAD_FORMAT
            op = cmd["op"]
            seq = cmd["seq"]
            if op == proto.CTRL_OP_HEARTBEAT:
                self.heartbeat_count += 1
                self.last_heartbeat_at = time.monotonic()
                self.state = proto.StateFrame(
                    mode=self.state.mode,
                    flags=self.state.flags,
                    state_seq=self.state.state_seq,
                    last_cmd_seq_ack=seq,
                    motor_err=self.state.motor_err,
                    emu_spd=self.state.emu_spd,
                    emu_inc=self.state.emu_inc,
                    bus_spd=self.state.bus_spd,
                    bus_inc=self.state.bus_inc,
                    hr_bpm=self.state.hr_bpm,
                    cur_iv=self.state.cur_iv,
                    iv_elap=self.state.iv_elap,
                    tot_elap=self.state.tot_elap,
                    tot_dur=self.state.tot_dur,
                    sess_elap=self.state.sess_elap,
                    dist_mm=self.state.dist_mm,
                    vert_tenths=self.state.vert_tenths,
                    cals=self.state.cals,
                    prog_crc16=self.state.prog_crc16,
                )
                return proto.ATT_OK
            if op == proto.CTRL_OP_SET_SPEED:
                if self.state.inhibited:
                    return proto.ATT_INHIBITED
                spd = cmd["speed_tenths"]
                if spd != 0 and not (self.MIN_SPEED_TENTHS <= spd <= self.MAX_SPEED_TENTHS):
                    return proto.ATT_REFUSED
                self.last_heartbeat_at = time.monotonic()
                self._saved_spd = spd
                self._update_state(
                    mode=1,
                    flags=self.state.flags | proto.FLAG_RELAY,
                    last_cmd_seq_ack=seq,
                    emu_spd=spd,
                    bus_spd=spd,
                )
                return proto.ATT_OK
            if op == proto.CTRL_OP_SET_INCLINE:
                if self.state.inhibited:
                    return proto.ATT_INHIBITED
                inc = cmd["incline_half"]
                if not (self.MIN_INCLINE_HALF <= inc <= self.MAX_INCLINE_HALF):
                    return proto.ATT_REFUSED
                self._saved_inc = inc
                self._update_state(
                    last_cmd_seq_ack=seq,
                    emu_inc=inc,
                    bus_inc=inc,
                )
                return proto.ATT_OK
            if op == proto.CTRL_OP_SET_USER_METRICS:
                self.ftms_override_allowed = bool(cmd["ftms_override_allowed"])
                self._update_state(last_cmd_seq_ack=seq)
                return proto.ATT_OK
            if op == proto.CTRL_OP_QUICK_START:
                spd = cmd["speed_tenths"]
                inc = cmd["incline_half"]
                dur_s = max(1, cmd["duration_min"] * 60)
                if not (self.MIN_SPEED_TENTHS <= spd <= self.MAX_SPEED_TENTHS) or not (
                    self.MIN_INCLINE_HALF <= inc <= self.MAX_INCLINE_HALF
                ):
                    return proto.ATT_REFUSED
                iv = proto.PackedInterval(duration_s=dur_s, speed_tenths=spd, incline_half=inc, name="QuickStart")
                self._loaded_intervals = [iv]
                self._loaded_crc16 = proto.program_crc16("QuickStart", True, [iv])
                now = time.monotonic()
                self.last_heartbeat_at = now
                self._stage_started_at = now
                self._prog_started_at = now
                self._saved_spd = spd
                self._saved_inc = inc
                new_flags = (
                    (self.state.flags & ~(proto.FLAG_PAUSED | proto.FLAG_INHIBITED | proto.FLAG_COMPLETED))
                    | proto.FLAG_RELAY
                    | proto.FLAG_RUNNING
                )
                self._record_event("cmd:quick_start", flight="prog:qstart")
                self._update_state(
                    mode=1,
                    flags=new_flags,
                    last_cmd_seq_ack=seq,
                    emu_spd=spd,
                    bus_spd=spd,
                    emu_inc=inc,
                    bus_inc=inc,
                    cur_iv=0,
                    iv_elap=0,
                    tot_elap=0,
                    tot_dur=dur_s,
                    prog_crc16=self._loaded_crc16,
                )
                return proto.ATT_OK
            if op == proto.CTRL_OP_PROG_BEGIN:
                n_iv = cmd["total_intervals"]
                if n_iv < 1 or n_iv > proto.MAX_INTERVALS:
                    return proto.ATT_BAD_FORMAT
                self._stage_name = cmd["prog_name"]
                self._stage_manual = cmd["manual"]
                self._stage_total = n_iv
                self._stage_crc32 = cmd["crc32"]
                self._stage_intervals = [None] * n_iv
                return proto.ATT_OK
            if op == proto.CTRL_OP_PROG_CHUNK:
                start_idx = cmd["start_idx"]
                ivs = cmd["intervals"]
                if start_idx + len(ivs) > self._stage_total:
                    return proto.ATT_BAD_FORMAT
                for offset, iv in enumerate(ivs):
                    self._stage_intervals[start_idx + offset] = iv
                return proto.ATT_OK
            if op == proto.CTRL_OP_PROG_COMMIT:
                if self._stage_total == 0 or any(iv is None for iv in self._stage_intervals):
                    return proto.ATT_BAD_FORMAT
                ivs = [iv for iv in self._stage_intervals if iv is not None]
                actual_crc = proto.program_crc32(self._stage_name, self._stage_manual, ivs)
                if actual_crc != self._stage_crc32:
                    return proto.ATT_BAD_FORMAT
                for iv in ivs:
                    if not (self.MIN_SPEED_TENTHS <= iv.speed_tenths <= self.MAX_SPEED_TENTHS) or not (
                        self.MIN_INCLINE_HALF <= iv.incline_half <= self.MAX_INCLINE_HALF
                    ):
                        return proto.ATT_REFUSED
                self._loaded_intervals = list(ivs)
                self._loaded_crc16 = proto.program_crc16(self._stage_name, self._stage_manual, ivs)
                action = cmd["action"]
                if action in (proto.PROG_COMMIT_LOAD_AND_START, proto.PROG_COMMIT_REPLACE_ACTIVE):
                    iv0 = ivs[0]
                    now = time.monotonic()
                    self.last_heartbeat_at = now
                    self._stage_started_at = now
                    self._prog_started_at = now
                    self._saved_spd = iv0.speed_tenths
                    self._saved_inc = iv0.incline_half
                    new_flags = (
                        (self.state.flags & ~(proto.FLAG_PAUSED | proto.FLAG_INHIBITED | proto.FLAG_COMPLETED))
                        | proto.FLAG_RELAY
                        | proto.FLAG_RUNNING
                    )
                    self._record_event("cmd:prog_start", flight="prog:start")
                    self._update_state(
                        mode=1,
                        flags=new_flags,
                        last_cmd_seq_ack=seq,
                        emu_spd=iv0.speed_tenths,
                        bus_spd=iv0.speed_tenths,
                        emu_inc=iv0.incline_half,
                        bus_inc=iv0.incline_half,
                        cur_iv=0,
                        iv_elap=0,
                        tot_elap=0,
                        tot_dur=sum(i.duration_s for i in ivs),
                        prog_crc16=self._loaded_crc16,
                    )
                return proto.ATT_OK
            if op == proto.CTRL_OP_INTERVAL_OP:
                sub = cmd["sub_op"]
                delta_s = cmd["delta_s"]
                if sub == proto.IV_OP_SKIP:
                    if not self.state.running or not self._loaded_intervals:
                        return proto.ATT_REFUSED
                    nxt_idx = self.state.cur_iv + 1
                    if nxt_idx >= len(self._loaded_intervals):
                        self._stop_all(clear_inc=False, flight="iv:done", seq=seq)
                        return proto.ATT_OK
                    iv = self._loaded_intervals[nxt_idx]
                    self._stage_started_at = time.monotonic()
                    self._saved_spd = iv.speed_tenths
                    self._saved_inc = iv.incline_half
                    self._record_event("iv:skip", flight="iv:skip")
                    self._update_state(
                        last_cmd_seq_ack=seq,
                        cur_iv=nxt_idx,
                        iv_elap=0,
                        emu_spd=iv.speed_tenths,
                        bus_spd=iv.speed_tenths,
                        emu_inc=iv.incline_half,
                        bus_inc=iv.incline_half,
                    )
                    return proto.ATT_OK
                if sub == proto.IV_OP_PREV:
                    if not self.state.running or not self._loaded_intervals:
                        return proto.ATT_REFUSED
                    prv_idx = max(0, self.state.cur_iv - 1)
                    iv = self._loaded_intervals[prv_idx]
                    self._stage_started_at = time.monotonic()
                    self._saved_spd = iv.speed_tenths
                    self._saved_inc = iv.incline_half
                    self._record_event("iv:prev", flight="iv:prev")
                    self._update_state(
                        last_cmd_seq_ack=seq,
                        cur_iv=prv_idx,
                        iv_elap=0,
                        emu_spd=iv.speed_tenths,
                        bus_spd=iv.speed_tenths,
                        emu_inc=iv.incline_half,
                        bus_inc=iv.incline_half,
                    )
                    return proto.ATT_OK
                if sub == proto.IV_OP_EXTEND:
                    if not self.state.running or not self._loaded_intervals:
                        return proto.ATT_REFUSED
                    idx = self.state.cur_iv
                    iv = self._loaded_intervals[idx]
                    new_dur = max(1, iv.duration_s + delta_s)
                    self._loaded_intervals[idx] = proto.PackedInterval(
                        duration_s=new_dur,
                        speed_tenths=iv.speed_tenths,
                        incline_half=iv.incline_half,
                        name=iv.name,
                    )
                    self._record_event("iv:extend", flight="iv:extend")
                    self._update_state(
                        last_cmd_seq_ack=seq,
                        tot_dur=sum(i.duration_s for i in self._loaded_intervals),
                    )
                    return proto.ATT_OK
                return proto.ATT_OK
            return proto.ATT_OK

        if char_id == proto.CHAR_BULK_STREAM:
            try:
                req = proto.decode_bulk_request(data)
            except ValueError:
                return proto.ATT_BAD_FORMAT
            if req.kind == proto.BULK_KIND_LOG_JSON:
                payload = self._build_log_json(req.arg or 40)
                chunk_size = 200
                total_chunks = max(1, (len(payload) + chunk_size - 1) // chunk_size)
                for idx in range(total_chunks):
                    piece = payload[idx * chunk_size : (idx + 1) * chunk_size]
                    eof = idx == total_chunks - 1
                    self._emit_notify(
                        proto.CHAR_BULK_STREAM,
                        proto.encode_bulk_chunk(req.req_id, idx, eof, piece),
                    )
            else:
                payload = json.dumps({"kind": req.kind, "arg": req.arg, "ok": True}).encode("utf-8")
                self._emit_notify(
                    proto.CHAR_BULK_STREAM,
                    proto.encode_bulk_chunk(req.req_id, 0, True, payload),
                )
            return proto.ATT_OK

        if char_id == proto.CHAR_OTA_CTRL:
            return self._handle_ota_ctrl(data)

        if char_id == proto.CHAR_OTA_DATA:
            return self._handle_ota_data(data)

        return proto.ATT_BAD_FORMAT

    def _handle_ota_ctrl(self, data: bytes) -> int:
        try:
            cmd = proto.decode_ota_ctrl_cmd(data)
        except ValueError:
            return proto.ATT_BAD_FORMAT
        op = cmd["op"]

        if op == proto.OTA_OP_BEGIN:
            if self.state.emu_spd > 0 or self.state.bus_spd > 0 or self.state.running or self.state.relay:
                self._emit_notify(
                    proto.CHAR_OTA_CTRL,
                    proto.encode_ota_ack(proto.OTA_NOTIFY_BEGIN_ACK, proto.ATT_REFUSED, self.ota_received),
                )
                return proto.ATT_OK
            k_ota = proto.derive_ota_key(self.raw_ota_token)
            expected = proto.ota_begin_hmac(k_ota, self.ota_nonce, cmd["total_size"], cmd["image_sha256"])
            # Rotate nonce on every BEGIN attempt so replays fail.
            self.ota_nonce = os.urandom(16)
            if not hmac.compare_digest(expected, cmd["hmac"]):
                self._emit_notify(
                    proto.CHAR_OTA_CTRL,
                    proto.encode_ota_ack(proto.OTA_NOTIFY_BEGIN_ACK, proto.ATT_AUTH_REQUIRED, 0),
                )
                return proto.ATT_OK
            self.ota_state = proto.OTA_STATE_RECEIVING
            self.ota_refusal = 0
            self.ota_received = 0
            self.ota_expected_size = cmd["total_size"]
            self.ota_expected_sha256 = cmd["image_sha256"]
            self.ota_window_buf = bytearray()
            self.ota_full_image = bytearray()
            self._emit_notify(
                proto.CHAR_OTA_CTRL,
                proto.encode_ota_ack(proto.OTA_NOTIFY_BEGIN_ACK, proto.ATT_OK, 0),
            )
            return proto.ATT_OK

        if op == proto.OTA_OP_SYNC_WINDOW:
            if self.ota_state != proto.OTA_STATE_RECEIVING:
                return proto.ATT_REFUSED
            win_offset = cmd["window_offset"]
            win_crc = cmd["window_crc32"]
            if win_offset != self.ota_received:
                self._emit_notify(
                    proto.CHAR_OTA_CTRL,
                    proto.encode_ota_sync_ack(proto.ATT_BAD_FORMAT, self.ota_received),
                )
                return proto.ATT_OK
            expected_len = min(proto.OTA_WINDOW_SIZE, self.ota_expected_size - win_offset)
            if len(self.ota_window_buf) != expected_len:
                self._emit_notify(
                    proto.CHAR_OTA_CTRL,
                    proto.encode_ota_sync_ack(proto.ATT_BAD_FORMAT, self.ota_received),
                )
                return proto.ATT_OK
            actual_crc = proto.crc32_ieee(bytes(self.ota_window_buf))
            if actual_crc != win_crc:
                self.ota_window_buf.clear()
                self._emit_notify(
                    proto.CHAR_OTA_CTRL,
                    proto.encode_ota_sync_ack(proto.ATT_BAD_FORMAT, self.ota_received),
                )
                return proto.ATT_OK
            self.ota_full_image.extend(self.ota_window_buf)
            self.ota_received += len(self.ota_window_buf)
            self.ota_window_buf.clear()
            self._emit_notify(
                proto.CHAR_OTA_CTRL,
                proto.encode_ota_sync_ack(proto.ATT_OK, self.ota_received),
            )
            return proto.ATT_OK

        if op == proto.OTA_OP_COMMIT:
            if self.ota_state != proto.OTA_STATE_RECEIVING or self.ota_received != self.ota_expected_size:
                self._emit_notify(
                    proto.CHAR_OTA_CTRL,
                    proto.encode_ota_ack(proto.OTA_NOTIFY_COMMIT_ACK, proto.ATT_REFUSED, self.ota_received),
                )
                return proto.ATT_OK
            if hashlib.sha256(bytes(self.ota_full_image)).digest() != self.ota_expected_sha256:
                self._emit_notify(
                    proto.CHAR_OTA_CTRL,
                    proto.encode_ota_ack(proto.OTA_NOTIFY_COMMIT_ACK, proto.ATT_BAD_FORMAT, self.ota_received),
                )
                return proto.ATT_OK
            self.committed_image = bytes(self.ota_full_image)
            self.ota_state = proto.OTA_STATE_RESTARTING
            self._emit_notify(
                proto.CHAR_OTA_CTRL,
                proto.encode_ota_ack(proto.OTA_NOTIFY_COMMIT_ACK, proto.ATT_OK, self.ota_received),
            )
            asyncio.create_task(self._simulate_reboot())
            return proto.ATT_OK

        if op == proto.OTA_OP_ABORT:
            self.ota_state = proto.OTA_STATE_IDLE
            self.ota_received = 0
            self.ota_window_buf.clear()
            self.ota_full_image.clear()
            return proto.ATT_OK

        return proto.ATT_BAD_FORMAT

    def _handle_ota_data(self, data: bytes) -> int:
        if self.ota_state != proto.OTA_STATE_RECEIVING:
            return proto.ATT_REFUSED
        try:
            chunk = proto.decode_ota_data_chunk(data)
        except ValueError:
            return proto.ATT_BAD_FORMAT
        end = chunk.win_rel_offset + len(chunk.data)
        if end > proto.OTA_WINDOW_SIZE:
            return proto.ATT_BAD_FORMAT
        if len(self.ota_window_buf) < end:
            self.ota_window_buf.extend(b"\x00" * (end - len(self.ota_window_buf)))
        self.ota_window_buf[chunk.win_rel_offset : end] = chunk.data
        return proto.ATT_OK

    async def _simulate_reboot(self) -> None:
        await asyncio.sleep(0.01)
        self._emit_link(False)
        await asyncio.sleep(self.reboot_delay_s)
        if self.boot_committed_image:
            self.ota_slot = 1 - self.ota_slot
            if self.build is not None and self.committed_image is not None:
                self.build = {"commit": "updated", "elf": self.committed_image[176:208].hex()}
        self.ota_confirmed = 1
        self.ota_state = proto.OTA_STATE_IDLE
        self.ota_received = 0
        self.ota_nonce = os.urandom(16)
        self._emit_link(True)


# ---------------------------------------------------------------------------
# TRDY-BRIDGE v1 WebSocket Server
# ---------------------------------------------------------------------------


@dataclass
class _QueuedOp:
    client_id: int
    ws: Any
    msg_type: int
    req_id: int
    char_id: int
    payload: bytes
    cancelled: bool = False
    enqueued_at: float = 0.0
    ops_ahead: int = 0


# The board stops the belt when the app's keep-alive goes quiet for a few seconds. These
# thresholds sit well inside that window, so the journal shows the trouble building.
KEEPALIVE_GAP_WARN_S = 2.0
KEEPALIVE_SLOW_WARN_S = 1.0
KEEPALIVE_SUMMARY_S = 60.0


def is_keepalive(char_id: int, payload: bytes) -> bool:
    return char_id == proto.CHAR_CMD_CONTROL and len(payload) >= 2 and payload[1] == proto.CTRL_OP_HEARTBEAT


@dataclass
class _ClientKeepAlive:
    window_start: float
    last_arrival: float | None = None
    count: int = 0
    max_gap_s: float = 0.0
    max_delay_s: float = 0.0
    refused: int = 0


class KeepAliveLog:
    """Writes each client's keep-alive timing to the log (the journal, under systemd).

    Splits a pause the board blames on a lost app into its two possible causes: nothing
    arrived from the client (a gap), or it arrived and then waited or crawled on its way to
    the board (a delay). A summary per client each minute records what normal looked like.
    """

    def __init__(
        self,
        log: logging.Logger | None = None,
        clock: Callable[[], float] = time.monotonic,
        gap_warn_s: float = KEEPALIVE_GAP_WARN_S,
        slow_warn_s: float = KEEPALIVE_SLOW_WARN_S,
        summary_s: float = KEEPALIVE_SUMMARY_S,
    ) -> None:
        self.log = log or LOG
        self.clock = clock
        self.gap_warn_s = gap_warn_s
        self.slow_warn_s = slow_warn_s
        self.summary_s = summary_s
        self._clients: dict[int, _ClientKeepAlive] = {}

    def arrived(self, client_id: int) -> None:
        now = self.clock()
        st = self._clients.setdefault(client_id, _ClientKeepAlive(window_start=now))
        if st.last_arrival is not None:
            gap = now - st.last_arrival
            st.max_gap_s = max(st.max_gap_s, gap)
            if gap >= self.gap_warn_s:
                self.log.warning("client #%d keep-alive gap %.1fs: nothing arrived from the client", client_id, gap)
        st.last_arrival = now
        st.count += 1
        if now - st.window_start >= self.summary_s:
            self.log.info(
                "client #%d keep-alive last %.0fs: %d arrived, max gap %.1fs, max delay to board %dms, %d refused",
                client_id,
                now - st.window_start,
                st.count,
                st.max_gap_s,
                round(st.max_delay_s * 1000),
                st.refused,
            )
            self._clients[client_id] = _ClientKeepAlive(window_start=now, last_arrival=now)

    def delivered(self, client_id: int, queued_s: float, write_s: float, status: int, queue_depth: int) -> None:
        st = self._clients.get(client_id)
        delay = queued_s + write_s
        if st is not None:
            st.max_delay_s = max(st.max_delay_s, delay)
        if status != proto.ATT_OK:
            if st is not None:
                st.refused += 1
            self.log.warning("client #%d keep-alive refused by the board: status 0x%02X", client_id, status)
        if delay >= self.slow_warn_s:
            self.log.warning(
                "client #%d keep-alive took %dms to reach the board (queued %dms with %d ops waiting, BLE write %dms)",
                client_id,
                round(delay * 1000),
                round(queued_s * 1000),
                queue_depth,
                round(write_s * 1000),
            )

    def forget(self, client_id: int) -> None:
        self._clients.pop(client_id, None)


class BleWifiBridge:
    """WebSocket-to-BLE bridge with P0 CMD_STOP_PAUSE priority & pass-through deadman."""

    def __init__(
        self,
        backend: BleBackend,
        bind: str = DEFAULT_BIND,
        port: int = DEFAULT_PORT,
    ) -> None:
        self.backend = backend
        self.bind = bind
        self.port = port
        self._clients: dict[int, Any] = {}
        self._client_id_gen = itertools.count(1)
        self._queue_seq = itertools.count(1)
        self._queue: asyncio.PriorityQueue[tuple[int, int, _QueuedOp]] = asyncio.PriorityQueue()
        self._pending_by_client: dict[int, list[_QueuedOp]] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._server: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.keepalive = KeepAliveLog()

        self.backend.set_notify_callback(self._on_ble_notify)
        self.backend.set_link_callback(self._on_ble_link)

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self.port
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        await self.backend.start()
        self._worker_task = asyncio.create_task(self._gatt_worker(), name="bridge-gatt-worker")
        self._server = await websockets.serve(
            self._handle_ws,
            self.bind,
            self.port,
            process_request=self._process_http_request,
        )
        LOG.info("TRDY-BRIDGE v1 listening on ws://%s:%d/treddy-ble-bridge", self.bind, self.bound_port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None
        await self.backend.stop()

    def _process_http_request(self, _connection: Any, request: Any) -> Response | None:
        path = request.path.split("?", 1)[0]
        if path == "/health":
            body = json.dumps(
                {
                    "ok": True,
                    "protocol": "TRDY-BRIDGE v1",
                    "ble_connected": self.backend.is_connected,
                    "clients": len(self._clients),
                }
            ).encode("utf-8")
            return Response(
                HTTPStatus.OK,
                "OK",
                Headers([("Content-Type", "application/json"), ("Content-Length", str(len(body)))]),
                body,
            )
        if path not in ALLOWED_WS_PATHS:
            body = b"Not Found\n"
            return Response(
                HTTPStatus.NOT_FOUND,
                "Not Found",
                Headers([("Content-Type", "text/plain"), ("Content-Length", str(len(body)))]),
                body,
            )
        return None

    def _on_ble_notify(self, char_id: int, payload: bytes) -> None:
        frame = proto.encode_bridge_notify(char_id, payload)
        self._schedule_broadcast(frame)

    def _on_ble_link(self, ble_connected: bool) -> None:
        LOG.info("BLE link to board %s", "up" if ble_connected else "down")
        frame = proto.encode_bridge_link_state(ble_connected)
        self._schedule_broadcast(frame)

    def _schedule_broadcast(self, frame: bytes) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._spawn_broadcast, frame)

    def _spawn_broadcast(self, frame: bytes) -> None:
        for ws in list(self._clients.values()):
            asyncio.create_task(self._safe_send(ws, frame))

    async def _safe_send(self, ws: Any, frame: bytes) -> None:
        try:
            await ws.send(frame)
        except Exception:
            pass

    def _cancel_client_pending(self, client_id: int) -> None:
        """Immediately cancel all queued GATT ops belonging to a disconnected client."""
        ops = self._pending_by_client.pop(client_id, [])
        for op in ops:
            op.cancelled = True

    async def _handle_ws(self, ws: Any) -> None:
        client_id = next(self._client_id_gen)
        self._clients[client_id] = ws
        self._pending_by_client[client_id] = []
        LOG.info("WS client #%d connected", client_id)
        try:
            # Push initial BLE link state immediately upon connect.
            await ws.send(proto.encode_bridge_link_state(self.backend.is_connected))
            async for raw in ws:
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                try:
                    frame = proto.decode_bridge_frame(bytes(raw))
                except ValueError:
                    continue

                if frame.msg_type == proto.BRIDGE_REQ_PING:
                    reply = proto.encode_bridge_reply(
                        proto.BRIDGE_RSP_PONG,
                        frame.req_id,
                        1 if self.backend.is_connected else 0,
                    )
                    await ws.send(reply)
                    continue

                if frame.msg_type in (
                    proto.BRIDGE_REQ_WRITE_RSP,
                    proto.BRIDGE_REQ_WRITE_NO_RSP,
                    proto.BRIDGE_REQ_READ,
                ):
                    if is_keepalive(frame.arg, frame.payload):
                        self.keepalive.arrived(client_id)
                    op = _QueuedOp(
                        client_id=client_id,
                        ws=ws,
                        msg_type=frame.msg_type,
                        req_id=frame.req_id,
                        char_id=frame.arg,
                        payload=frame.payload,
                        enqueued_at=time.monotonic(),
                        ops_ahead=self._queue.qsize(),
                    )
                    self._pending_by_client[client_id].append(op)
                    prio = char_priority(frame.arg)
                    await self._queue.put((prio, next(self._queue_seq), op))
        except ConnectionClosed:
            pass
        finally:
            self._clients.pop(client_id, None)
            self._cancel_client_pending(client_id)
            self.keepalive.forget(client_id)
            LOG.info("WS client #%d disconnected; cleared pending queue", client_id)

    async def _gatt_worker(self) -> None:
        while True:
            _prio, _seq, op = await self._queue.get()
            try:
                if op.cancelled or op.client_id not in self._clients:
                    continue
                pending = self._pending_by_client.get(op.client_id)
                if pending is not None:
                    try:
                        pending.remove(op)
                    except ValueError:
                        pass

                if op.msg_type == proto.BRIDGE_REQ_WRITE_RSP:
                    started = time.monotonic()
                    status = await self.backend.write_gatt_char(op.char_id, op.payload, response=True)
                    if is_keepalive(op.char_id, op.payload):
                        self.keepalive.delivered(
                            op.client_id,
                            queued_s=max(0.0, started - op.enqueued_at),
                            write_s=time.monotonic() - started,
                            status=status,
                            queue_depth=op.ops_ahead,
                        )
                    reply = proto.encode_bridge_reply(proto.BRIDGE_RSP_WRITE_RSP, op.req_id, status)
                elif op.msg_type == proto.BRIDGE_REQ_WRITE_NO_RSP:
                    status = await self.backend.write_gatt_char(op.char_id, op.payload, response=False)
                    reply = proto.encode_bridge_reply(proto.BRIDGE_RSP_WRITE_NO_RSP, op.req_id, status)
                elif op.msg_type == proto.BRIDGE_REQ_READ:
                    status, data = await self.backend.read_gatt_char(op.char_id)
                    reply = proto.encode_bridge_reply(proto.BRIDGE_RSP_READ, op.req_id, status, data)
                else:
                    continue

                if not op.cancelled and op.client_id in self._clients:
                    await self._safe_send(op.ws, reply)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.exception("GATT worker error: %s", exc)
            finally:
                self._queue.task_done()


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Esp32Tap Raspberry Pi Wi-Fi-to-BLE Bridge (TRDY-BRIDGE v1)")
    p.add_argument("--bind", default=DEFAULT_BIND, help=f"Bind address (default: {DEFAULT_BIND})")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Listen port (default: {DEFAULT_PORT})")
    p.add_argument("--address", default=None, help="BLE peripheral MAC/address (e.g. D8:BF:C0:69:17:32)")
    p.add_argument("--name", default=DEFAULT_DEVICE_NAME, help=f"BLE device name to scan for (default: {DEFAULT_DEVICE_NAME})")
    p.add_argument("--mock-ble", action="store_true", help="Use deterministic in-process mock BLE peripheral")
    p.add_argument("--reconnect-base", type=float, default=0.5, help="Initial BLE reconnect backoff (s)")
    p.add_argument("--reconnect-max", type=float, default=5.0, help="Max BLE reconnect backoff (s)")
    p.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")
    return p


async def _run_cli(args: argparse.Namespace) -> None:
    backend: BleBackend
    if args.mock_ble:
        backend = MockBleBackend()
    else:
        backend = BleakBleBackend(
            address=args.address,
            device_name=args.name,
            reconnect_base=args.reconnect_base,
            reconnect_max=args.reconnect_max,
        )
    bridge = BleWifiBridge(backend=backend, bind=args.bind, port=args.port)
    await bridge.start()
    stop_evt = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_evt.set)
        except NotImplementedError:
            pass
    try:
        await stop_evt.wait()
    finally:
        await bridge.stop()


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(_run_cli(args))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
