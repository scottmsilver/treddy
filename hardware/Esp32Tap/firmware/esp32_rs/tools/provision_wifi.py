#!/usr/bin/env python3
"""Write the Wi-Fi network the hardware image joins into the board's NVS.

The hardware image (tools/build.sh ONLY=hw) carries no credentials. It reads
namespace "net", string keys "ssid" and "pass", from the `nvs` partition
(partitions_esp32tap.csv: 0x9000, 0x6000). This builds that partition with
ESP-IDF's own NVS generator and flashes it over USB.

ONLY THE `net` NAMESPACE CHANGES. With --port the partition is read off the
board first, every other namespace (the TLS identity, the profile, the coach
key and URL, anything a later firmware adds) is carried over value for value,
and the rebuilt image is written back. This used to replace the whole
partition, so changing a device's Wi-Fi also threw away its certificate (every
client that pinned it had to re-pin), its profile and its coach key.

The read-back image is parsed here because no ESP-IDF reader ships outside the
IDF tree (`nvs_tool.py` is not on PyPI). The format is the documented NVS page
layout, and tests/test_provision_wifi.py reads an image made by ESP-IDF's own
generator. A partition that does not parse is refused, never silently
replaced; `--fresh` is the explicit way to start from an empty partition.

The password comes from $ESP32TAP_WIFI_PASS or a prompt. It, the image read off
the board and the rebuilt image exist only in a private temporary directory
that is deleted on exit, and no value (the password, or anything read from the
board) is ever printed.

Usage:
  provision_wifi.py --ssid NAME --port /dev/ttyACM0
  provision_wifi.py --ssid NAME --port /dev/ttyACM0 --fresh    # wipe the rest
  provision_wifi.py --ssid NAME --out nvs.bin [--from old.bin]  # build only
"""

from __future__ import annotations

import argparse
import csv
import getpass
import os
import warnings
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

NVS_OFFSET = 0x9000
NVS_SIZE = 0x6000
# Field limits of wifi_sta_config_t (esp_wifi_types.h): ssid[32], password[64]
# (63 bytes of passphrase, or exactly 64 hex digits of key with no terminator).
SSID_MAX = 32
PASS_MAX = 63
# The namespace components/wifi_sta reads, and the only one this tool changes.
NET_NAMESPACE = "net"

# --- NVS page layout (ESP-IDF nvs_flash: nvs_page.hpp, nvs_types.hpp) --------
PAGE_SIZE = 4096
ENTRY_SIZE = 32
ENTRIES_PER_PAGE = 126
FIRST_ENTRY = 64
PAGE_UNINIT = 0xFFFFFFFF
# ACTIVE, FULL and FREEING pages hold live entries. FREEING is a page whose
# entries were being copied out when power was lost, so later pages win.
PAGE_LIVE = (0xFFFFFFFE, 0xFFFFFFFC, 0xFFFFFFF8)
ENTRY_WRITTEN = 0b10
PRIMITIVES = {0x01: ("u8", "<B"), 0x11: ("i8", "<b"), 0x02: ("u16", "<H"), 0x12: ("i16", "<h"),
              0x04: ("u32", "<I"), 0x14: ("i32", "<i"), 0x08: ("u64", "<Q"), 0x18: ("i64", "<q")}
TYPE_SZ, TYPE_BLOB, TYPE_BLOB_DATA, TYPE_BLOB_IDX = 0x21, 0x41, 0x42, 0x48

Namespaces = list[tuple[str, list[tuple[str, str, object]]]]


def _crc(data: bytes) -> int:
    return zlib.crc32(data, 0xFFFFFFFF) & 0xFFFFFFFF


def _refuse(why: str) -> SystemExit:
    # The reason only: never a value, and the password is never in scope.
    return SystemExit(f"the NVS partition does not parse ({why}); nothing was written. "
                      "--fresh replaces it, discarding the TLS identity, the profile and the coach key.")


def read_nvs(image: bytes, dropped: list[str] | None = None) -> Namespaces:
    """Every live key in an NVS partition image: [(namespace, [(key, kind, value)])].

    `kind` is the NVS generator's CSV encoding: "u8".."i64", "string", or
    "hex2bin" for a blob (the value is then the raw bytes).

    WHAT IS KEPT IS WHAT NVS_FLASH KEEPS ON MOUNT, so the rebuilt partition
    reads on the device exactly as the old one would have. Erased entries are
    skipped; a written entry whose header or payload fails its CRC is dropped
    (nvs_flash erases it: it is also what a power cut leaves, since a header is
    marked written before its payload lands); a blob whose index names a
    missing chunk is dropped, and chunks no index claims are ignored (both are
    what nvs_flash reclaims). Dropping is NEVER silent: the name of every key
    lost that way is appended to `dropped` (names only, never values). A key
    that appears twice (power lost between writing the new entry and erasing
    the old) resolves to the later page and entry, which is the newer write.
    Structural damage (a page header) still refuses the image.
    """
    lost = dropped if dropped is not None else []
    if len(image) % PAGE_SIZE:
        raise _refuse("not a whole number of pages")
    pages = []
    for off in range(0, len(image), PAGE_SIZE):
        page = image[off:off + PAGE_SIZE]
        state, seq = struct.unpack_from("<II", page, 0)
        if state == PAGE_UNINIT:
            continue
        if state not in PAGE_LIVE:
            raise _refuse(f"page at {off:#x} is in state {state:#x}")
        if struct.unpack_from("<I", page, 28)[0] != _crc(page[4:28]):
            raise _refuse(f"page at {off:#x} has a bad header CRC")
        pages.append((seq, page))
    pages.sort(key=lambda p: p[0])

    names: dict[int, str] = {}
    items: dict[tuple[int, str], tuple[str, object]] = {}
    chunks: dict[tuple[int, str, int], bytes] = {}
    blobs: dict[tuple[int, str], tuple[int, int, int]] = {}

    def keep(k: tuple[int, str], kind: str, value: object) -> None:
        items.pop(k, None)  # re-inserted last: the newer write, in write order
        items[k] = (kind, value)

    for _seq, page in pages:
        i = 0
        while i < ENTRIES_PER_PAGE:
            if (page[32 + i // 4] >> ((i % 4) * 2)) & 0b11 != ENTRY_WRITTEN:
                i += 1
                continue
            e = page[FIRST_ENTRY + i * ENTRY_SIZE:FIRST_ENTRY + (i + 1) * ENTRY_SIZE]
            ns, typ, span, chunk = e[0], e[1], e[2], e[3]
            key = e[8:24].split(b"\0", 1)[0].decode("ascii", "replace")
            if struct.unpack_from("<I", e, 4)[0] != _crc(e[0:4] + e[8:32]) or not 1 <= span <= ENTRIES_PER_PAGE - i:
                lost.append(key)  # the span is untrusted: step one entry
                i += 1
                continue
            if typ in (TYPE_SZ, TYPE_BLOB, TYPE_BLOB_DATA):
                size, _reserved, data_crc = struct.unpack_from("<HHI", e, 24)
                start = FIRST_ENTRY + (i + 1) * ENTRY_SIZE
                payload = page[start:start + size]
                if size > (span - 1) * ENTRY_SIZE or _crc(payload) != data_crc:
                    lost.append(key)
                elif typ == TYPE_BLOB_DATA:
                    chunks[(ns, key, chunk)] = payload
                elif typ == TYPE_BLOB:
                    keep((ns, key), "hex2bin", payload)
                else:
                    try:
                        keep((ns, key), "string", payload.rstrip(b"\0").decode("utf-8"))
                    except UnicodeDecodeError:
                        raise _refuse(f"string key {key!r} is not UTF-8") from None
            elif typ == TYPE_BLOB_IDX:
                blobs[(ns, key)] = struct.unpack_from("<IBB", e, 24)
                keep((ns, key), "hex2bin", None)
            elif typ in PRIMITIVES and ns == 0:
                names[struct.unpack_from("<B", e, 24)[0]] = key
            elif typ in PRIMITIVES:
                kind, fmt = PRIMITIVES[typ]
                keep((ns, key), kind, struct.unpack_from(fmt, e, 24)[0])
            else:
                raise _refuse(f"key {key!r} has entry type {typ:#x}, which this tool cannot carry over")
            i += span

    for (ns, key), (size, count, first) in blobs.items():
        parts = [chunks.get((ns, key, first + n)) for n in range(count)]
        if None in parts or sum(map(len, parts)) != size:
            items.pop((ns, key), None)
            lost.append(key)
        else:
            items[(ns, key)] = ("hex2bin", b"".join(parts))
    for ns, key, _chunk in chunks:
        if (ns, key) not in blobs and (ns, key) not in items:
            lost.append(key)  # data with no index: nvs_flash reclaims it

    out: dict[str, list[tuple[str, str, object]]] = {}
    for (ns, key), (kind, value) in items.items():
        if ns not in names:
            raise _refuse(f"key {key!r} is in a namespace that has no name")
        out.setdefault(names[ns], []).append((key, kind, value))
    return list(out.items())


def table_rows(ssid: str, password: str, carried: Namespaces) -> list[list[str]]:
    """The generator's CSV: every namespace in `carried` but `net`, then `net`."""
    rows = [["key", "type", "encoding", "value"]]
    for ns, entries in carried:
        if ns == NET_NAMESPACE:
            continue
        rows.append([ns, "namespace", "", ""])
        rows += [[k, "data", kind, v.hex() if kind == "hex2bin" else str(v)] for k, kind, v in entries]
    rows.append([NET_NAMESPACE, "namespace", "", ""])
    rows.append(["ssid", "data", "string", ssid])
    if password:
        rows.append(["pass", "data", "string", password])
    return rows


def child_env() -> dict[str, str]:
    """This process's environment without the password: the children (the NVS
    generator, esptool) read the CSV and the image, never the variable."""
    return {k: v for k, v in os.environ.items() if k != "ESP32TAP_WIFI_PASS"}


def build(ssid: str, password: str, out: Path, existing: bytes | None = None) -> None:
    """Generate the NVS partition image at `out`.

    With `existing` (a partition image) every namespace but `net` is carried
    over from it; without, the image holds the Wi-Fi network alone."""
    if not 0 < len(ssid.encode()) <= SSID_MAX:
        raise SystemExit(f"SSID must be 1 to {SSID_MAX} bytes")
    # A passphrase is 8 to 63 bytes; 64 hex digits is the derived key itself,
    # which is what Raspberry Pi Imager stores and ESP-IDF also accepts.
    raw_key = len(password) == 64 and all(c in "0123456789abcdefABCDEF" for c in password)
    if password and not (raw_key or 8 <= len(password.encode()) <= PASS_MAX):
        raise SystemExit(f"a WPA2 password is 8 to {PASS_MAX} bytes, or a 64-hex-digit key")
    dropped: list[str] = []
    carried = read_nvs(existing, dropped) if existing is not None else []
    if dropped:
        # Names only: a key's value never leaves this process.
        names = ", ".join(sorted(set(dropped)))
        print(f"warning: the board's NVS held damaged or incomplete entries, dropped as the "
              f"firmware itself would on boot: {names}", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="nvs-") as tmp:
        table = Path(tmp) / "nvs.csv"
        os.chmod(tmp, 0o700)
        table.touch(mode=0o600)
        with table.open("w", newline="") as f:
            csv.writer(f).writerows(table_rows(ssid, password, carried))
        subprocess.run(
            [sys.executable, "-m", "esp_idf_nvs_partition_gen", "generate", str(table), str(out), hex(NVS_SIZE)],
            check=True, stdout=subprocess.DEVNULL, env=child_env(),
        )
    os.chmod(out, 0o600)  # the image holds the password in the clear


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--ssid", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--port", help="flash the board on this serial port")
    target.add_argument("--out", type=Path, help="write the partition image here instead")
    parser.add_argument("--from", dest="source", type=Path,
                        help="with --out: carry the other namespaces over from this partition image")
    parser.add_argument("--fresh", action="store_true",
                        help="with --port: do not read the board first; the image holds the network alone")
    args = parser.parse_args(argv)
    if args.source and not args.out:
        parser.error("--from goes with --out (with --port the board's own partition is read)")
    if args.fresh and not args.port:
        parser.error("--fresh goes with --port")
    password = os.environ.get("ESP32TAP_WIFI_PASS")
    if password is None:
        # getpass falls back to an ECHOING read (with a GetPassWarning) when it
        # cannot turn echo off; that would put the password on the screen.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                password = getpass.getpass(f'Password for "{args.ssid}" (Enter for an open network): ')
            except getpass.GetPassWarning:
                raise SystemExit("this terminal cannot hide what is typed; "
                                 "pass the password in $ESP32TAP_WIFI_PASS instead") from None
    if args.out:
        build(args.ssid, password, args.out, args.source.read_bytes() if args.source else None)
        print(f"wrote {args.out}: flash it at {hex(NVS_OFFSET)}")
        return 0
    with tempfile.TemporaryDirectory(prefix="nvs-") as tmp:
        os.chmod(tmp, 0o700)
        image = Path(tmp) / "nvs.bin"
        existing = None
        if not args.fresh:
            # Read the partition as the board has it now. It holds the TLS key
            # and the coach key, so it lives only in this private directory.
            old = Path(tmp) / "old.bin"
            subprocess.run(
                [sys.executable, "-m", "esptool", "--chip", "esp32s3", "-p", args.port, "read-flash",
                 hex(NVS_OFFSET), hex(NVS_SIZE), str(old)],
                check=True, stdout=subprocess.DEVNULL, env=child_env(),
            )
            existing = old.read_bytes()
        build(args.ssid, password, image, existing)
        subprocess.run(
            [sys.executable, "-m", "esptool", "--chip", "esp32s3", "-p", args.port, "write-flash",
             hex(NVS_OFFSET), str(image)],
            check=True, env=child_env(),
        )
    print(f'provisioned "{args.ssid}"; the device joins it on the next boot')
    return 0


if __name__ == "__main__":
    sys.exit(main())
