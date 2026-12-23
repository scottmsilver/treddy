#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["websockets>=14.0", "bleak>=0.22"]
# ///
"""Deploy firmware to Esp32Tap over BLE (`TRDY-GATT v1`) or the Pi bridge (`TRDY-BRIDGE v1`).

The update token comes from $ESP32TAP_OTA_TOKEN or the token file (default
`~/.config/esp32tap/ota_token`, owner-only), and is NEVER printed.

Commands:
  status        Read the running build, OTA_CTRL (24 B) and STATE_NOTIFY (44 B)
  deploy IMAGE  Safety-check belt, authenticate with K_ota HMAC-SHA256, stream
                4 KB windows (240 B OTA_DATA packets + SYNC_WINDOW CRC32 + 0x82 ack),
                COMMIT, wait for reconnect + confirmed == 1, and check that
                the board is running exactly that image.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import os
import random
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

# Allow importing sibling modules whether run as script or imported in tests.
_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import treddy_ble_proto as proto  # noqa: E402

DEFAULT_TOKEN_FILE = Path.home() / ".config" / "esp32tap" / "ota_token"
RELAY_HINT = (
    " (hold-at-0 keeps the relay closed; press a console button to release "
    "to proxy or reset the board, then retry)"
)

# The QEMU test build's banner (esp32tap/src/main.rs). An image carrying it
# drives scripted safety IO and must never be sent to a treadmill.
TEST_IMAGE_MARK = b"esp32tap QEMU-TEST build"
DEVKIT_MARK = "ESP32TAP DEVKIT BRINGUP".encode()

APP_DESC_OFFSET = 0x20  # esp_app_desc_t follows the 24-byte image and 8-byte segment headers
APP_DESC_MAGIC = 0xABCD5432
ELF_SHA_OFFSET = APP_DESC_OFFSET + 144  # magic, secure_version, reserv1[2], version, project, time, date, idf_ver

DEFAULT_DEVICE_NAME = "Treddy"
DEFAULT_BRIDGE_URL = "ws://192.168.1.155:8765/treddy-ble-bridge"
SYNC_ACK_TIMEOUT_S = 15.0
REQUEST_TIMEOUT_S = 15.0
REBOOT_TIMEOUT_S = 120.0
MAX_WINDOW_RETRIES = 3


class DeployError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# The image.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Image:
    data: bytes
    build: str  # the ELF SHA-256 IDF embeds in esp_app_desc_t, as the device reports it
    test_image: bool
    devkit_image: bool


def checksum_offset(data: bytes) -> int:
    """Offset of the image's XOR checksum byte, after walking its segments."""
    if len(data) < 24 or data[0] != 0xE9:
        raise DeployError("not an ESP application image (bad magic)")
    count = data[1]
    pos = 24
    for _ in range(count):
        if pos + 8 > len(data):
            raise DeployError("truncated image (segment header)")
        _, length = struct.unpack_from("<II", data, pos)
        pos += 8 + length
        if pos > len(data):
            raise DeployError("truncated image (segment data)")
    return pos + (15 - pos % 16)


def image_checksum(data: bytes) -> int:
    count = data[1]
    pos = 24
    c = 0xEF
    for _ in range(count):
        _, length = struct.unpack_from("<II", data, pos)
        for b in data[pos + 8 : pos + 8 + length]:
            c ^= b
        pos += 8 + length
    return c


def parse_image(data: bytes) -> Image:
    at = checksum_offset(data)
    if at >= len(data):
        raise DeployError("truncated image (checksum)")
    if image_checksum(data) != data[at]:
        raise DeployError("image checksum does not match its contents")
    if data[23] == 1:
        if len(data) < at + 1 + 32 or hashlib.sha256(data[: at + 1]).digest() != data[at + 1 : at + 33]:
            raise DeployError("image SHA-256 does not match its contents")
    (magic,) = struct.unpack_from("<I", data, APP_DESC_OFFSET)
    if magic != APP_DESC_MAGIC:
        raise DeployError("no application descriptor; is this the app .bin (not a merged flash image)?")
    return Image(
        data=data,
        build=data[ELF_SHA_OFFSET : ELF_SHA_OFFSET + 32].hex(),
        test_image=TEST_IMAGE_MARK in data,
        devkit_image=DEVKIT_MARK in data,
    )


def load_token(token_file: Path) -> str:
    env = os.environ.get("ESP32TAP_OTA_TOKEN")
    if env:
        token = env.strip()
    else:
        try:
            st = token_file.stat()
        except FileNotFoundError:
            raise DeployError(f"no update token: set $ESP32TAP_OTA_TOKEN or write {token_file}") from None
        if st.st_mode & 0o077:
            raise DeployError(f"{token_file} is readable by others; chmod 600 it")
        token = token_file.read_text().strip()
    if len(token) != 64 or any(c not in "0123456789abcdefABCDEF" for c in token):
        raise DeployError("the update token must be 64 hex digits")
    return token


class BleAttStatusError(DeployError):
    """Raised when a GATT operation returns a non-zero ATT status code."""

    def __init__(self, char_id: int, status: int, context: str = "") -> None:
        self.char_id = char_id
        self.status = status
        prefix = f"{context}: " if context else ""
        super().__init__(f"{prefix}ATT error 0x{status:02X} ({proto.att_status_name(status)}) on char_id={char_id}")


# ---------------------------------------------------------------------------
# Transport abstraction: Direct BLE (`bleak`) OR Bridge (`TRDY-BRIDGE v1`)
# ---------------------------------------------------------------------------


class BleOtaTransport(Protocol):
    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def read_char(self, char_id: int, timeout: float = REQUEST_TIMEOUT_S) -> bytes: ...

    async def write_char(
        self,
        char_id: int,
        data: bytes,
        response: bool = True,
        timeout: float = REQUEST_TIMEOUT_S,
    ) -> None: ...

    async def read_bulk(self, request: bytes, req_id: int, timeout: float = REQUEST_TIMEOUT_S) -> bytes: ...

    async def wait_ota_notify(self, timeout: float = SYNC_ACK_TIMEOUT_S) -> bytes: ...

    async def wait_for_reconnect(self, timeout: float = REBOOT_TIMEOUT_S) -> None: ...


async def collect_bulk(queue: asyncio.Queue[bytes], req_id: int, timeout: float) -> bytes:
    """Reassemble one BULK_STREAM reply, ignoring chunks of anyone else's."""
    out = bytearray()
    expected = 0
    deadline = time.monotonic() + timeout
    while True:
        try:
            raw = await asyncio.wait_for(queue.get(), timeout=max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            raise DeployError(f"timed out waiting for the board's log reply ({timeout:.1f}s)") from None
        try:
            chunk = proto.decode_bulk_chunk(raw)
        except ValueError:
            continue
        if chunk.req_id != req_id:
            continue
        if chunk.chunk_idx != expected:
            raise DeployError(f"the board's log reply skipped from chunk {expected} to {chunk.chunk_idx}")
        out += chunk.payload
        expected += 1
        if chunk.eof:
            return bytes(out)


class BridgeOtaTransport:
    """Speaks TRDY-BRIDGE v1 over WebSocket to `ble_wifi_bridge.py`."""

    def __init__(self, bridge_url: str) -> None:
        self.bridge_url = bridge_url
        self._ws: Any = None
        self._req_id_gen = itertools.count(1)
        self._pending: dict[int, asyncio.Future[proto.BridgeFrame]] = {}
        self._ota_notify_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._bulk_notify_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._link_events: asyncio.Queue[bool] = asyncio.Queue()
        self._ble_connected = False
        self._rx_task: asyncio.Task[None] | None = None

    async def connect(self) -> None:
        import websockets

        self._ws = await websockets.connect(self.bridge_url, max_size=1024 * 1024)
        self._rx_task = asyncio.create_task(self._rx_loop(), name="bridge-ota-rx")
        # Ping bridge to synchronize initial link state.
        frame = await self._request(proto.encode_bridge_ping, timeout=REQUEST_TIMEOUT_S)
        self._ble_connected = bool(frame.arg)
        if not self._ble_connected:
            raise DeployError("bridge is reachable, but BLE peripheral is not connected")

    async def close(self) -> None:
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
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(DeployError("bridge connection closed"))
        self._pending.clear()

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
                    if frame.arg == proto.CHAR_OTA_CTRL and len(frame.payload) != 24:
                        await self._ota_notify_q.put(frame.payload)
                    elif frame.arg == proto.CHAR_BULK_STREAM:
                        await self._bulk_notify_q.put(frame.payload)
                elif frame.msg_type == proto.BRIDGE_ASYNC_LINK:
                    self._ble_connected = bool(frame.arg)
                    await self._link_events.put(self._ble_connected)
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
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(DeployError(f"bridge disconnected: {exc}"))
            self._pending.clear()

    def _next_req_id(self) -> int:
        rid = next(self._req_id_gen) & 0xFFFF
        return rid if rid != 0 else 1

    async def _request(self, builder: Callable[[int], bytes], timeout: float) -> proto.BridgeFrame:
        if self._ws is None:
            raise DeployError("bridge transport not connected")
        req_id = self._next_req_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[proto.BridgeFrame] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._ws.send(builder(req_id))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise DeployError(f"bridge request {req_id} timed out after {timeout:.1f}s") from None

    async def read_char(self, char_id: int, timeout: float = REQUEST_TIMEOUT_S) -> bytes:
        rsp = await self._request(lambda rid: proto.encode_bridge_read(rid, char_id), timeout=timeout)
        if rsp.arg != proto.ATT_OK:
            raise BleAttStatusError(char_id, rsp.arg, "read")
        return rsp.payload

    async def write_char(
        self,
        char_id: int,
        data: bytes,
        response: bool = True,
        timeout: float = REQUEST_TIMEOUT_S,
    ) -> None:
        if response:
            rsp = await self._request(
                lambda rid: proto.encode_bridge_write_rsp(rid, char_id, data),
                timeout=timeout,
            )
        else:
            rsp = await self._request(
                lambda rid: proto.encode_bridge_write_no_rsp(rid, char_id, data),
                timeout=timeout,
            )
        if rsp.arg != proto.ATT_OK:
            raise BleAttStatusError(char_id, rsp.arg, "write")

    async def read_bulk(self, request: bytes, req_id: int, timeout: float = REQUEST_TIMEOUT_S) -> bytes:
        while not self._bulk_notify_q.empty():
            self._bulk_notify_q.get_nowait()
        await self.write_char(proto.CHAR_BULK_STREAM, request, response=True, timeout=timeout)
        return await collect_bulk(self._bulk_notify_q, req_id, timeout)

    async def wait_ota_notify(self, timeout: float = SYNC_ACK_TIMEOUT_S) -> bytes:
        try:
            return await asyncio.wait_for(self._ota_notify_q.get(), timeout=timeout)
        except asyncio.TimeoutError:
            raise DeployError(f"timed out waiting for OTA_CTRL notify ack ({timeout:.1f}s)") from None

    async def wait_for_reconnect(self, timeout: float = REBOOT_TIMEOUT_S) -> None:
        deadline = time.monotonic() + timeout
        saw_disconnect = not self._ble_connected
        while time.monotonic() < deadline:
            remaining = max(0.05, min(0.5, deadline - time.monotonic()))
            try:
                connected = await asyncio.wait_for(self._link_events.get(), timeout=remaining)
            except asyncio.TimeoutError:
                if saw_disconnect and self._ble_connected:
                    return
                continue
            if not connected:
                saw_disconnect = True
            elif saw_disconnect and connected:
                return
        raise DeployError(f"BLE peripheral did not reconnect via bridge within {timeout:.0f}s")


class DirectBleOtaTransport:
    """Speaks TRDY-GATT v1 directly to Esp32Tap using `bleak`."""

    def __init__(self, address: str | None = None, device_name: str = DEFAULT_DEVICE_NAME) -> None:
        self.address = address
        self.device_name = device_name
        self._client: Any = None
        self._ota_notify_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._bulk_notify_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._disconnected_evt = asyncio.Event()

    async def _find_target(self) -> Any:
        from bleak import BleakScanner

        if self.address:
            dev = await BleakScanner.find_device_by_address(self.address, timeout=10.0)
            return dev or self.address

        def _match(device: Any, adv: Any) -> bool:
            if device.name == self.device_name:
                return True
            uuids = getattr(adv, "service_uuids", None) or []
            return any(u.lower() == proto.SERVICE_UUID for u in uuids)

        dev = await BleakScanner.find_device_by_filter(_match, timeout=10.0)
        if dev is None:
            raise DeployError(f"BLE device {self.device_name!r} not found")
        return dev

    async def connect(self) -> None:
        from bleak import BleakClient

        target = await self._find_target()
        self._disconnected_evt.clear()

        def _on_disconnect(_client: Any) -> None:
            self._disconnected_evt.set()

        client = BleakClient(target, disconnected_callback=_on_disconnect)
        await client.connect()
        self._client = client

        loop = asyncio.get_running_loop()

        def _on_ota_notify(_sender: Any, data: bytearray) -> None:
            # BlueZ emits PropertiesChanged on Value when read_gatt_char(UUID_OTA_CTRL)
            # returns the 24-byte OtaCtrlStatus; only 6-byte OTA acks are notifications.
            if len(data) == 24:
                return
            loop.call_soon_threadsafe(self._ota_notify_q.put_nowait, bytes(data))

        await client.start_notify(proto.UUID_OTA_CTRL, _on_ota_notify)
        await client.start_notify(
            proto.UUID_BULK_STREAM,
            lambda _sender, data: loop.call_soon_threadsafe(self._bulk_notify_q.put_nowait, bytes(data)),
        )

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                if client.is_connected:
                    await client.disconnect()
            except Exception:
                pass

    async def read_char(self, char_id: int, timeout: float = REQUEST_TIMEOUT_S) -> bytes:
        if self._client is None or not self._client.is_connected:
            raise DeployError("BLE client not connected")
        uuid = proto.CHAR_ID_TO_UUID[char_id]
        return bytes(await asyncio.wait_for(self._client.read_gatt_char(uuid), timeout=timeout))

    async def write_char(
        self,
        char_id: int,
        data: bytes,
        response: bool = True,
        timeout: float = REQUEST_TIMEOUT_S,
    ) -> None:
        if self._client is None or not self._client.is_connected:
            raise DeployError("BLE client not connected")
        uuid = proto.CHAR_ID_TO_UUID[char_id]
        try:
            await asyncio.wait_for(self._client.write_gatt_char(uuid, data, response=response), timeout=timeout)
        except Exception as exc:
            from ble_wifi_bridge import extract_att_status

            code = extract_att_status(exc)
            if 0x80 <= code <= 0x8F:
                raise BleAttStatusError(char_id, code, "write") from None
            raise DeployError(f"BLE write char_id={char_id} failed: {exc}") from None

    async def read_bulk(self, request: bytes, req_id: int, timeout: float = REQUEST_TIMEOUT_S) -> bytes:
        while not self._bulk_notify_q.empty():
            self._bulk_notify_q.get_nowait()
        await self.write_char(proto.CHAR_BULK_STREAM, request, response=True, timeout=timeout)
        return await collect_bulk(self._bulk_notify_q, req_id, timeout)

    async def wait_ota_notify(self, timeout: float = SYNC_ACK_TIMEOUT_S) -> bytes:
        try:
            return await asyncio.wait_for(self._ota_notify_q.get(), timeout=timeout)
        except asyncio.TimeoutError:
            raise DeployError(f"timed out waiting for OTA_CTRL notify ack ({timeout:.1f}s)") from None

    async def wait_for_reconnect(self, timeout: float = REBOOT_TIMEOUT_S) -> None:
        deadline = time.monotonic() + timeout
        # Wait briefly for disconnect after COMMIT
        if self._client is not None and self._client.is_connected:
            try:
                await asyncio.wait_for(self._disconnected_evt.wait(), timeout=min(10.0, timeout))
            except asyncio.TimeoutError:
                pass
        await self.close()
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            try:
                await self.connect()
                return
            except Exception:
                await self.close()
        raise DeployError(f"BLE peripheral did not reconnect within {timeout:.0f}s")


# ---------------------------------------------------------------------------
# Safety checks & OTA operations
# ---------------------------------------------------------------------------


def check_safe_to_deploy(state: proto.StateFrame) -> str | None:
    """Return refusal reason if belt/program/relay is active, or None if safe."""
    if state.emu_spd > 0:
        return f"the belt is moving (emu_spd={state.emu_spd / 10.0:.1f} mph)"
    if state.bus_spd > 0:
        return f"the belt is moving (bus_spd={state.bus_spd / 10.0:.1f} mph)"
    if state.running:
        return "a program is running"
    if state.relay:
        return f"the relay is engaged{RELAY_HINT}"
    return None


async def read_build(transport: BleOtaTransport) -> dict[str, str] | None:
    """The running image: {"commit", "elf"}, or None from firmware too old to say."""
    req_id = random.randrange(1, 256)  # other bridge clients see the same notifies
    raw = await transport.read_bulk(proto.encode_bulk_request(req_id, proto.BULK_KIND_LOG_JSON, 1), req_id)
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise DeployError(f"the board's log reply is not JSON: {exc}") from None
    if not isinstance(doc, dict) or "lines" not in doc:
        raise DeployError("the reply was not the board's log (another client's read?)")
    build = doc.get("build")
    if not isinstance(build, dict):
        return None
    return {"commit": str(build.get("commit", "")), "elf": str(build.get("elf", ""))}


async def read_status(transport: BleOtaTransport) -> tuple[proto.OtaCtrlStatus, proto.StateFrame]:
    ota_raw = await transport.read_char(proto.CHAR_OTA_CTRL)
    state_raw = await transport.read_char(proto.CHAR_STATE_NOTIFY)
    return proto.OtaCtrlStatus.decode(ota_raw), proto.StateFrame.decode(state_raw)


def format_status_dict(
    ota: proto.OtaCtrlStatus, state: proto.StateFrame, build: dict[str, str] | None = None
) -> dict[str, Any]:
    return {
        "build": build or "not reported (firmware older than version reporting)",
        "ota": ota.to_dict(),
        "state": {
            "mode": state.mode,
            "flags": state.flags,
            "relay": state.relay,
            "fault": state.fault,
            "inhibited": state.inhibited,
            "tread_ok": state.tread_ok,
            "running": state.running,
            "paused": state.paused,
            "emu_spd_mph": state.emu_spd / 10.0,
            "bus_spd_mph": None if state.bus_spd < 0 else state.bus_spd / 10.0,
            "state_seq": state.state_seq,
        },
    }


def check_running_build(build: dict[str, str] | None, image: Image, progress: Callable[[str], None]) -> None:
    """Fail unless the board is running exactly the image that was sent."""
    if build is None:
        progress("the board does not report its build, so which image is running was not checked")
        return
    if build["elf"] != image.build:
        raise DeployError(
            f"the board is running build {build['elf'][:16]} (commit {build['commit']}), "
            f"not the image just sent ({image.build[:16]})"
        )
    progress(f"board is running commit {build['commit']} (build {image.build[:16]})")


async def ble_deploy(
    transport: BleOtaTransport,
    image: Image,
    token_hex: str,
    *,
    allow_test_image: bool = False,
    reboot_timeout: float = REBOOT_TIMEOUT_S,
    sync_timeout: float = SYNC_ACK_TIMEOUT_S,
    progress: Callable[[str], None] | None = None,
) -> proto.OtaCtrlStatus:
    """Run authenticated 4 KB-window BLE OTA deploy and wait for confirmed reboot."""
    if progress is None:
        progress = lambda m: print(m, flush=True)

    if image.test_image and not allow_test_image:
        raise DeployError("this is a QEMU test image; it must never be sent to a treadmill")
    if image.devkit_image:
        raise DeployError("this is a DevKit bring-up image, not the treadmill firmware")

    raw_token = bytes.fromhex(token_hex)
    k_ota = proto.derive_ota_key(raw_token)

    ota_before, state_before = await read_status(transport)
    why = check_safe_to_deploy(state_before)
    if why is not None:
        raise DeployError(f"refusing to update: {why}")

    total_size = len(image.data)
    image_sha256 = hashlib.sha256(image.data).digest()
    mac = proto.ota_begin_hmac(k_ota, ota_before.nonce, total_size, image_sha256)

    progress(f"BLE OTA BEGIN: {total_size} bytes (build {image.build[:16]}...)")
    await transport.write_char(
        proto.CHAR_OTA_CTRL,
        proto.encode_ota_begin(total_size, image_sha256, mac),
        response=True,
    )
    begin_ack_raw = await transport.wait_ota_notify(timeout=sync_timeout)
    begin_ack = proto.decode_ota_ack(begin_ack_raw)
    if begin_ack.op_ack != proto.OTA_NOTIFY_BEGIN_ACK:
        raise DeployError(f"unexpected OTA_CTRL notify op 0x{begin_ack.op_ack:02X} after BEGIN")
    if begin_ack.status != proto.ATT_OK:
        raise BleAttStatusError(proto.CHAR_OTA_CTRL, begin_ack.status, "OTA BEGIN")

    offset = 0
    last_report = 0
    while offset < total_size:
        window = image.data[offset : offset + proto.OTA_WINDOW_SIZE]
        win_crc = proto.crc32_ieee(window)
        expected_received = offset + len(window)

        for attempt in range(1, MAX_WINDOW_RETRIES + 1):
            for rel in range(0, len(window), proto.OTA_DATA_CHUNK_MAX):
                piece = window[rel : rel + proto.OTA_DATA_CHUNK_MAX]
                await transport.write_char(
                    proto.CHAR_OTA_DATA,
                    proto.encode_ota_data_chunk(rel, piece),
                    response=False,
                )

            await transport.write_char(
                proto.CHAR_OTA_CTRL,
                proto.encode_ota_sync_window(offset, win_crc),
                response=True,
            )

            ack_raw = await transport.wait_ota_notify(timeout=sync_timeout)
            ack = proto.decode_ota_sync_ack(ack_raw)
            if ack.op_ack != proto.OTA_NOTIFY_SYNC_ACK:
                raise DeployError(f"unexpected OTA_CTRL notify op 0x{ack.op_ack:02X}")
            if ack.status == proto.ATT_OK and ack.received == expected_received:
                offset = ack.received
                break
            if attempt >= MAX_WINDOW_RETRIES:
                try:
                    await transport.write_char(proto.CHAR_OTA_CTRL, proto.encode_ota_abort(), response=True)
                except Exception:
                    pass
                raise DeployError(
                    f"OTA window at offset {offset} rejected after {MAX_WINDOW_RETRIES} attempts "
                    f"(status=0x{ack.status:02X} {proto.att_status_name(ack.status)}, received={ack.received})"
                )

        if offset - last_report >= max(1, total_size // 10):
            progress(f"  {offset * 100 // total_size}% ({offset}/{total_size} B)")
            last_report = offset

    if last_report < total_size:
        progress(f"  100% ({total_size}/{total_size} B)")

    progress("BLE OTA COMMIT; waiting for reboot & confirmation...")
    disconnected_on_commit = False
    try:
        await transport.write_char(proto.CHAR_OTA_CTRL, proto.encode_ota_commit(), response=True)
    except BleAttStatusError as exc:
        if exc.status != proto.ATT_BLE_DISCONNECTED:
            raise
        disconnected_on_commit = True
    except DeployError as exc:
        if "disconnect" not in str(exc).lower():
            raise
        disconnected_on_commit = True

    if not disconnected_on_commit:
        try:
            commit_ack_raw = await transport.wait_ota_notify(timeout=min(2.0, sync_timeout))
            commit_ack = proto.decode_ota_ack(commit_ack_raw)
            if commit_ack.op_ack == proto.OTA_NOTIFY_COMMIT_ACK and commit_ack.status != proto.ATT_OK:
                raise BleAttStatusError(proto.CHAR_OTA_CTRL, commit_ack.status, "OTA COMMIT")
        except DeployError as exc:
            # Tolerate timeout/disconnect if the device rebooted before sending 0x83.
            if isinstance(exc, BleAttStatusError):
                raise

    await transport.wait_for_reconnect(timeout=reboot_timeout)

    deadline = time.monotonic() + reboot_timeout
    last_ota: proto.OtaCtrlStatus | None = None
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            last_ota, _ = await read_status(transport)
            up = last_ota.confirmed == 1 and last_ota.state == proto.OTA_STATE_IDLE
            # The board writes to the slot it is not running from, so coming back
            # on the same one means the bootloader rolled the update back.
            rolled_back = up and last_ota.slot == ota_before.slot
            build = await read_build(transport) if up and not rolled_back and last_ota.refusal == 0 else None
        except Exception as exc:  # the link is still coming back: read again until the deadline
            last_error = exc
            await asyncio.sleep(0.25)
            continue
        if last_ota.refusal != 0:
            raise DeployError(f"device refused OTA after commit (refusal={last_ota.refusal})")
        if rolled_back:
            raise DeployError(f"the update was rolled back: the board is still on slot ota_{last_ota.slot}")
        if up:
            check_running_build(build, image, progress)
            progress(f"confirmed on slot ota_{last_ota.slot}")
            return last_ota
        await asyncio.sleep(0.25)

    if last_ota is not None and last_ota.confirmed == 1 and last_ota.slot != ota_before.slot:
        raise DeployError(
            f"the board confirmed the update on slot ota_{last_ota.slot}, but which build it runs "
            f"could not be read ({last_error}); run `status` to check"
        )
    raise DeployError(
        f"device did not confirm OTA within {reboot_timeout:.0f}s (last={last_ota}, last error: {last_error})"
    )


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deploy Esp32Tap firmware over BLE or Pi Wi-Fi-to-BLE bridge")
    p.add_argument("--bridge", default=None, help=f"WebSocket bridge URL (e.g. {DEFAULT_BRIDGE_URL})")
    p.add_argument("--address", default=None, help="Direct BLE MAC/address (e.g. D8:BF:C0:69:17:32)")
    p.add_argument("--name", default=DEFAULT_DEVICE_NAME, help=f"Direct BLE scan name (default: {DEFAULT_DEVICE_NAME})")
    p.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE, help="Path to 64-hex OTA token file")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="Read the running build, OTA_CTRL and STATE_NOTIFY")
    d = sub.add_parser("deploy", help="Upload and confirm a firmware .bin image")
    d.add_argument("image", type=Path, help="Path to app .bin image")
    d.add_argument("--allow-test-image", action="store_true", help=argparse.SUPPRESS)
    d.add_argument("--reboot-timeout", type=float, default=REBOOT_TIMEOUT_S)
    return p


async def _run_cli(args: argparse.Namespace) -> int:
    transport: BleOtaTransport
    if args.bridge:
        transport = BridgeOtaTransport(args.bridge)
    else:
        transport = DirectBleOtaTransport(address=args.address, device_name=args.name)

    await transport.connect()
    try:
        if args.cmd == "status":
            ota, state = await read_status(transport)
            print(json.dumps(format_status_dict(ota, state, await read_build(transport)), indent=2))
            return 0
        if args.cmd == "deploy":
            token_hex = load_token(args.token_file)
            image = parse_image(args.image.read_bytes())
            await ble_deploy(
                transport,
                image,
                token_hex,
                allow_test_image=args.allow_test_image,
                reboot_timeout=args.reboot_timeout,
            )
            return 0
    finally:
        await transport.close()
    return 1


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        return asyncio.run(_run_cli(args))
    except (DeployError, OSError, ValueError) as exc:
        print(f"ble_ota_deploy: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
