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
            try:
                if client.is_connected:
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
    reboot_delay_s: float = 0.05
    char_delays: dict[int, float] = field(default_factory=dict)
    forced_errors: dict[int, int] = field(default_factory=dict)

    # Observable test state
    connected: bool = True
    write_log: list[tuple[float, int, bytes, bool]] = field(default_factory=list)
    heartbeat_count: int = 0
    last_heartbeat_at: float | None = None
    deadman_tripped: bool = False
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

    _notify_cb: Callable[[int, bytes], None] | None = field(default=None, init=False, repr=False)
    _link_cb: Callable[[bool], None] | None = field(default=None, init=False, repr=False)
    _deadman_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    @property
    def is_connected(self) -> bool:
        return self.connected

    def set_notify_callback(self, cb: Callable[[int, bytes], None]) -> None:
        self._notify_cb = cb

    def set_link_callback(self, cb: Callable[[bool], None]) -> None:
        self._link_cb = cb

    def _emit_notify(self, char_id: int, payload: bytes) -> None:
        if self._notify_cb is not None:
            self._notify_cb(char_id, payload)

    def _emit_link(self, connected: bool) -> None:
        self.connected = connected
        if self._link_cb is not None:
            self._link_cb(connected)

    async def start(self) -> None:
        self._emit_link(self.connected)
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
            active = self.state.emu_spd > 0 or self.state.running
            if active and self.last_heartbeat_at is not None:
                if (time.monotonic() - self.last_heartbeat_at) >= self.deadman_timeout_s:
                    self.deadman_tripped = True
                    new_flags = (self.state.flags & ~proto.FLAG_RUNNING) | proto.FLAG_PAUSED
                    self.state = proto.StateFrame(
                        mode=self.state.mode,
                        flags=new_flags,
                        state_seq=(self.state.state_seq + 1) & 0xFFFF,
                        last_cmd_seq_ack=self.state.last_cmd_seq_ack,
                        emu_spd=0,
                        emu_inc=self.state.emu_inc,
                        bus_spd=0,
                        bus_inc=self.state.bus_inc,
                    )
                    self._emit_notify(proto.CHAR_STATE_NOTIFY, self.state.encode())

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
            if cmd.op in (proto.STOP_OP_STOP, proto.STOP_OP_EMERGENCY_STOP, proto.STOP_OP_PAUSE):
                new_flags = self.state.flags & ~proto.FLAG_RUNNING
                if cmd.op == proto.STOP_OP_PAUSE:
                    new_flags |= proto.FLAG_PAUSED
                self.state = proto.StateFrame(
                    mode=self.state.mode,
                    flags=new_flags,
                    state_seq=(self.state.state_seq + 1) & 0xFFFF,
                    last_cmd_seq_ack=cmd.seq,
                    emu_spd=0,
                    emu_inc=0 if cmd.op == proto.STOP_OP_EMERGENCY_STOP else self.state.emu_inc,
                    bus_spd=self.state.bus_spd,
                    bus_inc=self.state.bus_inc,
                )
                self._emit_notify(proto.CHAR_STATE_NOTIFY, self.state.encode())
            return proto.ATT_OK

        if char_id == proto.CHAR_CMD_CONTROL:
            try:
                cmd = proto.decode_control_cmd(data)
            except ValueError:
                return proto.ATT_BAD_FORMAT
            op = cmd["op"]
            if op == proto.CTRL_OP_HEARTBEAT:
                self.heartbeat_count += 1
                self.last_heartbeat_at = time.monotonic()
            elif op == proto.CTRL_OP_SET_SPEED:
                self.last_heartbeat_at = time.monotonic()
                self.state = proto.StateFrame(
                    mode=1,
                    flags=self.state.flags | proto.FLAG_RELAY,
                    state_seq=(self.state.state_seq + 1) & 0xFFFF,
                    last_cmd_seq_ack=cmd["seq"],
                    emu_spd=cmd["speed_tenths"],
                    emu_inc=self.state.emu_inc,
                    bus_spd=cmd["speed_tenths"],
                    bus_inc=self.state.bus_inc,
                )
                self._emit_notify(proto.CHAR_STATE_NOTIFY, self.state.encode())
            return proto.ATT_OK

        if char_id == proto.CHAR_BULK_STREAM:
            try:
                req = proto.decode_bulk_request(data)
            except ValueError:
                return proto.ATT_BAD_FORMAT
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
        self.ota_slot = 1 - self.ota_slot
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
                    op = _QueuedOp(
                        client_id=client_id,
                        ws=ws,
                        msg_type=frame.msg_type,
                        req_id=frame.req_id,
                        char_id=frame.arg,
                        payload=frame.payload,
                    )
                    self._pending_by_client[client_id].append(op)
                    prio = char_priority(frame.arg)
                    await self._queue.put((prio, next(self._queue_seq), op))
        except ConnectionClosed:
            pass
        finally:
            self._clients.pop(client_id, None)
            self._cancel_client_pending(client_id)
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
                    status = await self.backend.write_gatt_char(op.char_id, op.payload, response=True)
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
