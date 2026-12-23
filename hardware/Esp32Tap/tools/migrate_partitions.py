#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["esptool>=4.7,<5", "esp-idf-nvs-partition-gen>=0.1"]
# ///
"""One-time USB migration of an Esp32Tap to the OTA partition table, and the
update-token provisioning that goes with it.

WHY A USB STEP AT ALL. Over-the-air updates (ble/ota_ble.rs) need three things a
board flashed before them does not have: the `otadata`, `ota_0`/`ota_1` and
`otatok` partitions (partitions_esp32tap.csv), a second-stage bootloader built
with CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE (the bootloader is never updated
over the air), and an update token in `otatok`. All three are written here,
once, over USB. Every later update goes through ble_ota_deploy.py.

WHAT IT NEVER TOUCHES. The new table keeps nvs (0x9000), phy_init (0xf000),
factory (0x10000) and storage (0x210000) exactly where they were, and this
tool refuses to run unless the board's current table says the same. It does
not write the `nvs` partition (Wi-Fi credentials, TLS identity, profile, coach
key) or `storage` (every stored record), and it checks both read back
byte-identical afterwards. Before writing anything it copies both to
--backup-dir, so even a failure it did not foresee loses nothing.

The order of writes keeps the board bootable after every step: the new app
into factory, then the otadata/otatok region (unused by the old table), then
the partition table, then the bootloader.

Commands:
  plan    --port P --bundle DIR          read the board, say what would change; writes nothing
  migrate --port P --bundle DIR          back up, then write bootloader, table, app, otatok
  token   --port P                       (re)provision only the token partition
  token-image --out FILE                 build the otatok image without a board

DIR is a hardware build bundle (tools/build.sh ONLY=hw -> build_hw/). A QEMU
test bundle is refused.

THE TOKEN: 32 random bytes from `secrets`, written as 64 hex digits to
--token-file (default ~/.config/esp32tap/ota_token, mode 0600) and into the
`otatok` partition as NVS namespace `esp32tap`, key `ota_token`. An existing
token file is reused unless --rotate. The token is never printed; the NVS CSV
holding it lives in a private temporary directory that is deleted on exit.

This tool has NOT been run against a real board. Read `plan` output first.

Usage:
  uv run hardware/Esp32Tap/tools/migrate_partitions.py plan --port /dev/ttyACM0 --bundle .../build_hw
  uv run hardware/Esp32Tap/tools/migrate_partitions.py migrate --port /dev/ttyACM0 --bundle .../build_hw
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import secrets
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "esp32tap"
DEFAULT_TOKEN_FILE = CONFIG_DIR / "ota_token"
DEFAULT_BACKUP_DIR = Path.home() / "esp32tap-backups"

TABLE_OFFSET = 0x8000
TABLE_SIZE = 0x1000
BOOTLOADER_OFFSET = 0x0
TOKEN_NAMESPACE = "esp32tap"
TOKEN_KEY = "ota_token"
TOKEN_BYTES = 32
TEST_IMAGE_MARK = b"esp32tap QEMU-TEST build"


@dataclass(frozen=True)
class Part:
    label: str
    type: int
    subtype: int
    offset: int
    size: int


# The table every board flashed before OTA carries (partitions_esp32tap.csv
# before WP-I1). A board with anything else is not one this tool knows how to
# migrate safely.
OLD_TABLE = (
    Part("nvs", 1, 0x02, 0x9000, 0x6000),
    Part("phy_init", 1, 0x01, 0xF000, 0x1000),
    Part("factory", 0, 0x00, 0x10000, 0x200000),
    Part("storage", 1, 0x83, 0x210000, 0x100000),
)
NEW_LABELS = ("otadata", "otatok", "ota_0", "ota_1")


class MigrateError(RuntimeError):
    pass


def parse_table(blob: bytes) -> list[Part]:
    """The entries of an ESP-IDF binary partition table (gen_esp32part format)."""
    parts: list[Part] = []
    for i in range(0, len(blob) - 31, 32):
        e = blob[i : i + 32]
        if e[:2] == b"\xeb\xeb" or e[:2] == b"\xff\xff":  # MD5 entry, or the end
            break
        if e[:2] != b"\xaa\x50":
            raise MigrateError(f"partition table entry {i // 32} has a bad magic")
        _, t, st, off, size = struct.unpack("<HBBII", e[:12])
        label = e[12:28].split(b"\0", 1)[0].decode("ascii", errors="replace")
        parts.append(Part(label, t, st, off, size))
    return parts


def check_bundle(bundle: Path) -> dict[str, Path | list[Part]]:
    files = {n: bundle / n for n in ("bootloader.bin", "partition-table.bin", "esp32tap.bin", "sdkconfig")}
    for name, p in files.items():
        if not p.is_file():
            raise MigrateError(f"{bundle} has no {name}; is it a tools/build.sh bundle?")
    if TEST_IMAGE_MARK in files["esp32tap.bin"].read_bytes():
        raise MigrateError("this is a QEMU test bundle; it must never be flashed to a treadmill")
    if "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y" not in files["sdkconfig"].read_text().splitlines():
        raise MigrateError("the bundle's bootloader was built without rollback; rebuild it")
    table = parse_table(files["partition-table.bin"].read_bytes())
    if tuple(table[: len(OLD_TABLE)]) != OLD_TABLE:
        raise MigrateError("the bundle's table does not keep nvs/phy_init/factory/storage in place; refusing")
    labels = {p.label for p in table}
    missing = [n for n in NEW_LABELS if n not in labels]
    if missing:
        raise MigrateError(f"the bundle's table has no {', '.join(missing)}")
    factory = table[2]
    if files["esp32tap.bin"].stat().st_size > factory.size:
        raise MigrateError("the app image does not fit the factory partition")
    return {**files, "table": table}


def part(table: list[Part], label: str) -> Part:
    return next(p for p in table if p.label == label)


# ---------------------------------------------------------------------------
# esptool and the NVS generator, as child processes.
# ---------------------------------------------------------------------------


def child_env() -> dict[str, str]:
    """No token-bearing variable reaches a child."""
    return {k: v for k, v in os.environ.items() if k != "ESP32TAP_OTA_TOKEN"}


def esptool(port: str, *args: str, reset: bool = False) -> None:
    cmd = [sys.executable, "-m", "esptool", "--chip", "esp32s3", "--port", port,
           "--after", "hard_reset" if reset else "no_reset", *args]
    subprocess.run(cmd, check=True, env=child_env())


def read_flash(port: str, offset: int, size: int, out: Path) -> bytes:
    esptool(port, "read_flash", hex(offset), hex(size), str(out))
    data = out.read_bytes()
    if len(data) != size:
        raise MigrateError(f"short read at {hex(offset)}: {len(data)} of {size} bytes")
    return data


def load_or_make_token(token_file: Path, rotate: bool) -> bytes:
    if token_file.exists() and not rotate:
        if token_file.stat().st_mode & 0o077:
            raise MigrateError(f"{token_file} is readable by others; chmod 600 it")
        text = token_file.read_text().strip()
        if len(text) != 2 * TOKEN_BYTES:
            raise MigrateError(f"{token_file} does not hold a 64-hex-digit token")
        return bytes.fromhex(text)
    token = secrets.token_bytes(TOKEN_BYTES)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(token_file.parent, 0o700)
    tmp = token_file.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token.hex() + "\n")
    tmp.replace(token_file)
    return token


def token_image(token: bytes, size: int, out: Path) -> None:
    """The `otatok` NVS partition holding only the token."""
    if len(token) != TOKEN_BYTES:
        raise MigrateError("a token is 32 bytes")
    with tempfile.TemporaryDirectory(prefix="otatok-") as tmp:
        os.chmod(tmp, 0o700)
        table = Path(tmp) / "otatok.csv"
        fd = os.open(table, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", newline="") as f:
            rows = csv.writer(f)
            rows.writerow(["key", "type", "encoding", "value"])
            rows.writerow([TOKEN_NAMESPACE, "namespace", "", ""])
            rows.writerow([TOKEN_KEY, "data", "hex2bin", token.hex()])
        subprocess.run(
            [sys.executable, "-m", "esp_idf_nvs_partition_gen", "generate", str(table), str(out), hex(size)],
            check=True, stdout=subprocess.DEVNULL, env=child_env(),
        )
    os.chmod(out, 0o600)  # it holds the token in the clear


# ---------------------------------------------------------------------------
# Commands.
# ---------------------------------------------------------------------------


def board_table(port: str, work: Path) -> list[Part]:
    return parse_table(read_flash(port, TABLE_OFFSET, TABLE_SIZE, work / "table-now.bin"))


def plan(port: str, bundle: Path, work: Path) -> str:
    b = check_bundle(bundle)
    now = board_table(port, work)
    if tuple(now) == tuple(b["table"]):
        return "already migrated: the board carries the OTA table. Run `token` to (re)provision the token."
    if tuple(now) != OLD_TABLE:
        raise MigrateError(f"the board's table is not the pre-OTA table this tool migrates: {now}")
    lines = ["the board carries the pre-OTA table; `migrate` would:"]
    lines.append(f"  back up nvs {hex(OLD_TABLE[0].offset)}+{hex(OLD_TABLE[0].size)} and storage "
                 f"{hex(OLD_TABLE[3].offset)}+{hex(OLD_TABLE[3].size)} to the backup directory")
    lines.append(f"  write the app to factory {hex(OLD_TABLE[2].offset)}")
    od, ot = part(b["table"], "otadata"), part(b["table"], "otatok")
    lines.append(f"  erase otadata {hex(od.offset)}+{hex(od.size)} and write the token to otatok {hex(ot.offset)}")
    lines.append(f"  write the partition table {hex(TABLE_OFFSET)} and the rollback bootloader {hex(BOOTLOADER_OFFSET)}")
    lines.append("  read nvs and storage back and require them byte-identical")
    return "\n".join(lines)


def migrate(port: str, bundle: Path, work: Path, backup_dir: Path, token_file: Path, rotate: bool) -> None:
    b = check_bundle(bundle)
    now = board_table(port, work)
    if tuple(now) == tuple(b["table"]):
        raise MigrateError("already migrated; use `token` to provision the token, ble_ota_deploy.py to update")
    if tuple(now) != OLD_TABLE:
        raise MigrateError(f"the board's table is not the pre-OTA table this tool migrates: {now}")

    nvs, storage = OLD_TABLE[0], OLD_TABLE[3]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    nvs_before = read_flash(port, nvs.offset, nvs.size, backup_dir / f"nvs-{stamp}.bin")
    storage_before = read_flash(port, storage.offset, storage.size, backup_dir / f"storage-{stamp}.bin")
    for f in backup_dir.glob(f"*-{stamp}.bin"):
        os.chmod(f, 0o600)  # nvs holds the TLS key and the Wi-Fi password
    print(f"backed up nvs and storage to {backup_dir} (*-{stamp}.bin)")

    od, ot = part(b["table"], "otadata"), part(b["table"], "otatok")
    tok = work / "otatok.bin"
    token_image(load_or_make_token(token_file, rotate), ot.size, tok)

    esptool(port, "write_flash", hex(OLD_TABLE[2].offset), str(b["esp32tap.bin"]))
    esptool(port, "erase_region", hex(od.offset), hex(od.size))
    esptool(port, "write_flash", hex(ot.offset), str(tok))
    esptool(port, "write_flash", hex(TABLE_OFFSET), str(b["partition-table.bin"]))
    esptool(port, "write_flash", hex(BOOTLOADER_OFFSET), str(b["bootloader.bin"]))

    if read_flash(port, nvs.offset, nvs.size, work / "nvs-after.bin") != nvs_before:
        raise MigrateError(f"nvs changed during the migration; restore it from {backup_dir}")
    if read_flash(port, storage.offset, storage.size, work / "storage-after.bin") != storage_before:
        raise MigrateError(f"storage changed during the migration; restore it from {backup_dir}")
    if tuple(board_table(port, work)) != tuple(b["table"]):
        raise MigrateError("the partition table did not read back as written")
    esptool(port, "read_mac", reset=True)
    print("migrated: nvs and storage unchanged "
          f"(sha256 {hashlib.sha256(storage_before).hexdigest()[:16]}...); the board is restarting")


def provision_token(port: str, work: Path, token_file: Path, rotate: bool) -> None:
    now = board_table(port, work)
    ot = next((p for p in now if p.label == "otatok"), None)
    if ot is None:
        raise MigrateError("the board has no otatok partition; run `migrate` first")
    tok = work / "otatok.bin"
    token_image(load_or_make_token(token_file, rotate), ot.size, tok)
    esptool(port, "write_flash", hex(ot.offset), str(tok), reset=True)
    print(f"token written to otatok {hex(ot.offset)}; kept in {token_file}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "migrate", "token"):
        s = sub.add_parser(name)
        s.add_argument("--port", required=True)
        if name != "token":
            s.add_argument("--bundle", type=Path, required=True)
        if name != "plan":
            s.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
            s.add_argument("--rotate", action="store_true", help="make a new token even if one exists")
        if name == "migrate":
            s.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    ti = sub.add_parser("token-image")
    ti.add_argument("--out", type=Path, required=True)
    ti.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    ti.add_argument("--size", type=lambda v: int(v, 0), default=0x3000)
    args = p.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="esp32tap-migrate-") as tmp:
            work = Path(tmp)
            os.chmod(work, 0o700)
            if args.cmd == "plan":
                print(plan(args.port, args.bundle, work))
            elif args.cmd == "migrate":
                migrate(args.port, args.bundle, work, args.backup_dir, args.token_file, args.rotate)
            elif args.cmd == "token":
                provision_token(args.port, work, args.token_file, args.rotate)
            else:
                token_image(load_or_make_token(args.token_file, False), args.size, args.out)
                print(f"wrote {args.out}")
    except (MigrateError, subprocess.CalledProcessError) as e:
        print(f"migrate_partitions: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
