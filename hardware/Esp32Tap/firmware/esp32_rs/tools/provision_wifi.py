#!/usr/bin/env python3
"""Write the Wi-Fi network the hardware image joins into the board's NVS.

The hardware image (tools/build.sh ONLY=hw) carries no credentials. It reads
namespace "net", string keys "ssid" and "pass", from the `nvs` partition
(partitions_esp32tap.csv: 0x9000, 0x6000). This builds that partition with
ESP-IDF's own NVS generator and flashes it over USB.

IT REPLACES THE WHOLE NVS PARTITION. Everything the firmware keeps there goes
with it: the TLS identity (clients that pinned the old certificate must re-pin),
the profile and the coach key. The firmware recreates the identity on the next
boot. Provision first, then use the device.

The password comes from $ESP32TAP_WIFI_PASS or a prompt. It is written only to
a private temporary directory that is deleted on exit, and never printed.

Usage:
  provision_wifi.py --ssid NAME --port /dev/ttyACM0
  provision_wifi.py --ssid NAME --out nvs.bin        # build only, flash elsewhere
"""

from __future__ import annotations

import argparse
import csv
import getpass
import os
import subprocess
import sys
import tempfile
from pathlib import Path

NVS_OFFSET = 0x9000
NVS_SIZE = 0x6000
# Field limits of wifi_sta_config_t (esp_wifi_types.h): ssid[32], password[64]
# (63 bytes of passphrase, or exactly 64 hex digits of key with no terminator).
SSID_MAX = 32
PASS_MAX = 63


def child_env() -> dict[str, str]:
    """This process's environment without the password: the children (the NVS
    generator, esptool) read the CSV and the image, never the variable."""
    return {k: v for k, v in os.environ.items() if k != "ESP32TAP_WIFI_PASS"}


def build(ssid: str, password: str, out: Path) -> None:
    """Generate the NVS partition image at `out`."""
    if not 0 < len(ssid.encode()) <= SSID_MAX:
        raise SystemExit(f"SSID must be 1 to {SSID_MAX} bytes")
    # A passphrase is 8 to 63 bytes; 64 hex digits is the derived key itself,
    # which is what Raspberry Pi Imager stores and ESP-IDF also accepts.
    raw_key = len(password) == 64 and all(c in "0123456789abcdefABCDEF" for c in password)
    if password and not (raw_key or 8 <= len(password.encode()) <= PASS_MAX):
        raise SystemExit(f"a WPA2 password is 8 to {PASS_MAX} bytes, or a 64-hex-digit key")
    with tempfile.TemporaryDirectory(prefix="nvs-") as tmp:
        table = Path(tmp) / "nvs.csv"
        os.chmod(tmp, 0o700)
        table.touch(mode=0o600)
        with table.open("w", newline="") as f:
            rows = csv.writer(f)
            rows.writerow(["key", "type", "encoding", "value"])
            rows.writerow(["net", "namespace", "", ""])
            rows.writerow(["ssid", "data", "string", ssid])
            if password:
                rows.writerow(["pass", "data", "string", password])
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
    args = parser.parse_args(argv)
    password = os.environ.get("ESP32TAP_WIFI_PASS")
    if password is None:
        password = getpass.getpass(f'Password for "{args.ssid}" (Enter for an open network): ')
    if args.out:
        build(args.ssid, password, args.out)
        print(f"wrote {args.out}: flash it at {hex(NVS_OFFSET)}")
        return 0
    with tempfile.TemporaryDirectory(prefix="nvs-") as tmp:
        image = Path(tmp) / "nvs.bin"
        build(args.ssid, password, image)
        subprocess.run(
            [sys.executable, "-m", "esptool", "--chip", "esp32s3", "-p", args.port, "write-flash",
             hex(NVS_OFFSET), str(image)],
            check=True, env=child_env(),
        )
    print(f'provisioned "{args.ssid}"; the device joins it on the next boot')
    return 0


if __name__ == "__main__":
    sys.exit(main())
