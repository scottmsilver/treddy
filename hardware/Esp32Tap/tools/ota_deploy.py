#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Update an Esp32Tap over the network: back up, upload, restart, confirm.

The device side is net/ota.rs and net/backup.rs. This tool does what
deploy/deploy.sh does for the Pi, in the same order:

  1. refuse while the belt moves (GET /api/status, both `speed` and
     `emu_speed_mph`, as deploy.sh reads them) or a program runs;
  2. take a backup of every stored record (GET /api/backup) into a 0600 file,
     and stop if that fails (--skip-backup overrides, like SKIP_BACKUP=1);
  3. upload the image in chunks (POST /api/ota?op=begin|chunk|commit), resuming
     from where the device says it got to if a chunk fails;
  4. poll GET /api/ota until the device reports the new build id and says the
     image is confirmed, or report the rollback if it comes back on the old one.

The device refuses every step itself while the belt moves (and checks again
right before it restarts); the checks here only make the refusal early and
readable.

Commands:
  deploy IMAGE       steps 1-4 (IMAGE is the app .bin, e.g. build_hw/esp32tap.bin)
  status             GET /api/ota
  backup [-o FILE]   GET /api/backup into FILE (default: a timestamped file)
  restore FILE       replay a backup, oldest record first (POST /api/restore)

The device is named by --host or $ESP32TAP_HOST (no default: a wrong default
host is how an update reaches the wrong treadmill). The update token comes from
$ESP32TAP_OTA_TOKEN or --token-file (default ~/.config/esp32tap/ota_token,
which migrate_partitions.py writes, owner-only). The token is sent only in the
Authorization header and never printed.

TLS: the device's certificate is self-signed, so it cannot be verified against
a CA. It is PINNED on first use instead (--pins, default
~/.config/esp32tap/pins.json): a later connection to the same host with a
different certificate is refused before the token is sent. Re-provisioning the
NVS partition regenerates the certificate; delete that host's pin to accept it.

Usage: uv run hardware/Esp32Tap/tools/ota_deploy.py --host esp32tap.local deploy build_hw/esp32tap.bin
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import socket
import ssl
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PORT = 8000
CONFIG_DIR = Path.home() / ".config" / "esp32tap"
DEFAULT_TOKEN_FILE = CONFIG_DIR / "ota_token"
DEFAULT_PINS = CONFIG_DIR / "pins.json"
DEFAULT_BACKUP_DIR = Path.home() / "esp32tap-backups"

# Bytes per TLS write. The device sizes its receive buffer to each TLS record
# as it arrives (CONFIG_MBEDTLS_DYNAMIC_BUFFER), and its heap is tight once
# BLE is up, so the body goes out in small records rather than one 8 KB one.
SEND_PIECE = 1024
# How long the device gets to come back on the new image (boot + Wi-Fi + TLS).
REBOOT_TIMEOUT_S = 240.0
REQUEST_TIMEOUT_S = 20.0

# The QEMU test build's banner (esp32tap/src/main.rs). An image carrying it
# drives scripted safety IO and must never be sent to a treadmill.
TEST_IMAGE_MARK = b"esp32tap QEMU-TEST build"
DEVKIT_MARK = "ESP32TAP DEVKIT BRINGUP".encode()

APP_DESC_OFFSET = 0x20  # esp_app_desc_t follows the 24-byte image and 8-byte segment headers
APP_DESC_MAGIC = 0xABCD5432
ELF_SHA_OFFSET = APP_DESC_OFFSET + 144  # magic, secure_version, reserv1[2], version, project, time, date, idf_ver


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


# ---------------------------------------------------------------------------
# The device.
# ---------------------------------------------------------------------------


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


def tls_context() -> ssl.SSLContext:
    """No CA check (the certificate is self-signed); see the pin in Device."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class _PinnedConnection(http.client.HTTPSConnection):
    """Every TCP connect is pin-checked, including the ones http.client makes
    by itself: after a response that closes the connection it reopens the
    socket silently on the next request, and that reconnect must not send the
    token to a certificate nobody checked."""

    def __init__(self, device: "Device", *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._device = device

    def connect(self) -> None:
        super().connect()
        self._device._check_pin(self)


class Device:
    """One keep-alive HTTPS connection to the device, re-opened when it drops."""

    def __init__(self, host: str, port: int, token: str, pins: Path | None):
        self.host, self.port, self._token, self.pins = host, port, token, pins
        self.conn: http.client.HTTPSConnection | None = None

    def _check_pin(self, conn: http.client.HTTPSConnection) -> None:
        if self.pins is None:
            return
        der = conn.sock.getpeercert(binary_form=True)
        fp = hashlib.sha256(der).hexdigest()
        key = f"{self.host}:{self.port}"
        try:
            pins = json.loads(self.pins.read_text())
        except FileNotFoundError:
            pins = {}
        known = pins.get(key)
        if known is None:
            pins[key] = fp
            self.pins.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.pins.with_suffix(".tmp")
            tmp.write_text(json.dumps(pins, indent=2) + "\n")
            os.chmod(tmp, 0o600)
            tmp.replace(self.pins)
            print(f"pinned {key} certificate sha256 {fp[:16]}...")
        elif known != fp:
            conn.close()
            raise DeployError(
                f"{key} presented a different certificate than the one pinned in {self.pins}; "
                "refusing to send the token. If the device was re-provisioned, delete its pin."
            )

    def _connect(self) -> http.client.HTTPSConnection:
        if self.conn is None:
            conn = _PinnedConnection(self, self.host, self.port, timeout=REQUEST_TIMEOUT_S, context=tls_context())
            conn.connect()
            self.conn = conn
        return self.conn

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def request(self, method: str, path: str, body: bytes | None = None, auth: bool = True) -> tuple[int, bytes]:
        for attempt in (0, 1):
            conn = self._connect()
            try:
                conn.putrequest(method, path, skip_accept_encoding=True)
                if auth:
                    conn.putheader("Authorization", f"Bearer {self._token}")
                conn.putheader("Content-Length", str(len(body or b"")))
                if body:
                    conn.putheader("Content-Type", "application/octet-stream")
                conn.endheaders()
                for i in range(0, len(body or b""), SEND_PIECE):
                    conn.send(body[i : i + SEND_PIECE])
                r = conn.getresponse()
                data = r.read()
                if r.getheader("Connection", "").lower() == "close":
                    self.close()
                return r.status, data
            except (http.client.HTTPException, OSError):
                self.close()
                # A keep-alive session the device closed (it reaps idle ones)
                # fails on first use; one fresh connection, then give up.
                if attempt == 1:
                    raise
        raise AssertionError("unreachable")

    def json(self, method: str, path: str, body: bytes | None = None, auth: bool = True) -> tuple[int, dict]:
        st, data = self.request(method, path, body, auth)
        try:
            return st, json.loads(data.decode() or "{}")
        except ValueError:
            return st, {"raw": data.decode(errors="replace")}


RELAY_HINT = (
    " (hold-at-0 keeps the relay closed; press a console button to release "
    "to proxy or reset the board, then retry)"
)


def _refusal_hint(reason: str) -> str:
    return RELAY_HINT if "relay" in reason.lower() else ""


def _format_restart_refusal(status: dict) -> str:
    reason = str(status["refusal"])
    slot = f" ({status['slot']})" if status.get("slot") else ""
    return f"the device did not restart{slot}: {reason}{_refusal_hint(reason)}"


def belt_state(dev: Device) -> str | None:
    """Why the device must not be updated now, or None. deploy.sh's rule."""
    st, s = dev.json("GET", "/api/status", auth=False)
    if st != 200:
        raise DeployError(f"/api/status answered {st}")
    for key in ("speed", "emu_speed_mph"):
        v = s.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return f"the belt is moving ({key}={v})"
    st, p = dev.json("GET", "/api/program", auth=False)
    if st == 200 and p.get("running"):
        return "a program is running"
    if s.get("relay") is True:
        return f"the relay is engaged{RELAY_HINT}"
    return None


def ota_status(dev: Device) -> dict:
    st, body = dev.json("GET", "/api/ota")
    if st != 200:
        raise DeployError(f"GET /api/ota answered {st}: {body.get('error', body)}")
    return body


def take_backup(dev: Device, out: Path) -> dict:
    st, data = dev.request("GET", "/api/backup")
    if st != 200:
        raise DeployError(f"backup refused ({st}): {data.decode(errors='replace')}")
    doc = json.loads(data)
    if doc.get("format") != "esp32tap-backup":
        raise DeployError("backup answer is not an esp32tap backup")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    os.chmod(tmp, 0o600)
    tmp.write_text(json.dumps(doc, indent=1) + "\n")
    tmp.replace(out)
    return doc


def restore(dev: Device, doc: dict) -> dict[str, int]:
    """Replay every record, oldest first within each set."""
    if doc.get("format") != "esp32tap-backup":
        raise DeployError("not an esp32tap backup")
    counts = {"added": 0, "present": 0}
    for set_name in ("history", "workouts", "runs"):
        for rec in reversed(doc.get(set_name, [])):
            st, body = dev.json("POST", f"/api/restore?set={set_name}", bytes.fromhex(rec))
            if st != 200:
                raise DeployError(f"restore of a {set_name} record refused ({st}): {body.get('error', body)}")
            # 200 with ok:false is a refusal the device explains (a full
            # saved-workout set), not an addition.
            result = "refused" if body.get("ok") is False else body.get("result", "added")
            if result == "refused":
                print(f"restore: a {set_name} record was refused: {body.get('error', body)}", file=sys.stderr)
            counts[result] = counts.get(result, 0) + 1
    return counts


def upload(dev: Device, image: Image, progress=None) -> dict:
    if progress is None:
        progress = lambda m: print(m, flush=True)
    size = len(image.data)
    st, body = dev.json("POST", f"/api/ota?op=begin&size={size}")
    if st != 200:
        raise DeployError(f"begin refused ({st}): {body.get('error', body)}")
    chunk = int(body.get("chunk_max", 4096))
    progress(f"uploading {size} bytes into {body.get('slot')} in {chunk}-byte chunks")
    offset = 0
    failures = 0
    last_report = 0
    while offset < size:
        piece = image.data[offset : offset + chunk]
        try:
            st, body = dev.json("POST", f"/api/ota?op=chunk&offset={offset}", piece)
        except (http.client.HTTPException, OSError) as e:
            st, body = 0, {"error": repr(e)}
        if st == 200:
            offset = int(body["received"])
            failures = 0
            if offset - last_report >= size // 10:
                progress(f"  {offset * 100 // size}%")
                last_report = offset
            continue
        # Resume from what the device actually wrote, a bounded number of
        # times in a row. A refusal for the belt drops the upload on the
        # device, which the status then shows.
        failures += 1
        s = ota_status(dev)
        if s.get("state") != "receiving" or failures > 5:
            raise DeployError(f"chunk at {offset} refused ({st}): {body.get('error', body)}")
        offset = int(s["received"])
    if last_report < size:
        progress("  100%")
    try:
        st, body = dev.json("POST", "/api/ota?op=commit")
    except (http.client.HTTPException, OSError) as e:
        # The commit answer can be lost if the device restarted immediately or
        # the link blipped after staging/refusing; inspect /api/ota once so a
        # recorded refusal surfaces immediately instead of crashing or hanging.
        dev.close()
        try:
            s = ota_status(dev)
        except (http.client.HTTPException, OSError):
            return {"ok": True, "restarting": True}
        if s.get("build") != image.build and s.get("refusal"):
            raise DeployError(_format_restart_refusal(s)) from None
        if s.get("build") == image.build or s.get("state") == "staged":
            return {"ok": True, "restarting": True}
        raise DeployError(f"commit failed: {e}") from None
    # 202: the device restarts after answering, and may still refuse to (the
    # poll in wait_for_build reports that outcome).
    if st not in (200, 202):
        err = body.get("error", body)
        raise DeployError(f"commit refused ({st}): {err}{_refusal_hint(str(err))}")
    return body


def wait_for_build(dev: Device, build: str, old: str, timeout: float = REBOOT_TIMEOUT_S) -> dict:
    dev.close()
    deadline = time.monotonic() + timeout
    last: dict | str = "no answer yet"
    while time.monotonic() < deadline:
        time.sleep(2.0)
        try:
            s = ota_status(dev)
        except (DeployError, http.client.HTTPException, OSError, ValueError) as e:
            dev.close()
            last = repr(e)
            continue
        last = s
        if s.get("build") == build and s.get("confirmed"):
            return s
        # Check any restart refusal BEFORE rolled_back and regardless of state:
        # a prior rolled_back slot persists in otadata, and commit/restart_into
        # can record refusal under either 'staged' or 'receiving'.
        if s.get("build") != build and s.get("refusal"):
            raise DeployError(_format_restart_refusal(s))
        # After an actual reboot+rollback, RAM upload state resets to 'idle'.
        if s.get("build") == old and s.get("state") == "idle" and s.get("rolled_back"):
            raise DeployError(f"the new image was rolled back; the device runs the old build again: {s}")
    raise DeployError(f"the device did not come back on build {build[:16]} within {timeout:.0f} s (last: {last})")


def deploy(dev: Device, image: Image, backup_dir: Path | None, allow_test_image: bool) -> dict:
    if image.test_image and not allow_test_image:
        raise DeployError("this is a QEMU test image; it must never be sent to a treadmill")
    if image.devkit_image:
        raise DeployError("this is a DevKit bring-up image, not the treadmill firmware")
    why = belt_state(dev)
    if why:
        raise DeployError(f"refusing to update: {why}")
    before = ota_status(dev)
    if before.get("build") == image.build:
        print(f"the device already runs build {image.build[:16]}", flush=True)
        return before
    if backup_dir is not None:
        out = backup_dir / f"esp32tap-{before['build'][:12]}-{time.strftime('%Y%m%d-%H%M%S')}.json"
        doc = take_backup(dev, out)
        n = sum(len(doc.get(k, [])) for k in ("history", "workouts", "runs"))
        print(f"backed up {n} records to {out}", flush=True)
    why = belt_state(dev)
    if why:
        raise DeployError(f"refusing to update: {why}")
    upload(dev, image)
    print(f"committed; waiting for build {image.build[:16]}", flush=True)
    after = wait_for_build(dev, image.build, before["build"])
    print(f"running build {image.build[:16]} in {after.get('running')}, confirmed", flush=True)
    return after


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--host", default=os.environ.get("ESP32TAP_HOST"))
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    p.add_argument("--pins", type=Path, default=DEFAULT_PINS)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("deploy")
    d.add_argument("image", type=Path)
    d.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    d.add_argument("--skip-backup", action="store_true")
    d.add_argument("--allow-test-image", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("status")
    b = sub.add_parser("backup")
    b.add_argument("-o", "--out", type=Path)
    r = sub.add_parser("restore")
    r.add_argument("file", type=Path)
    args = p.parse_args(argv)
    if not args.host:
        p.error("name the device with --host or $ESP32TAP_HOST")
    try:
        dev = Device(args.host, args.port, load_token(args.token_file), args.pins)
        if args.cmd == "deploy":
            image = parse_image(args.image.read_bytes())
            deploy(dev, image, None if args.skip_backup else args.backup_dir, args.allow_test_image)
        elif args.cmd == "status":
            print(json.dumps(ota_status(dev), indent=2))
        elif args.cmd == "backup":
            out = args.out or DEFAULT_BACKUP_DIR / f"esp32tap-{time.strftime('%Y%m%d-%H%M%S')}.json"
            doc = take_backup(dev, out)
            print(f"{sum(len(doc.get(k, [])) for k in ('history', 'workouts', 'runs'))} records -> {out}")
        elif args.cmd == "restore":
            print(restore(dev, json.loads(args.file.read_text())))
    except (DeployError, http.client.HTTPException, socket.timeout, ConnectionError) as e:
        print(f"ota_deploy: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
