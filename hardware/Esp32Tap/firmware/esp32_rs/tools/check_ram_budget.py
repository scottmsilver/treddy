#!/usr/bin/env python3
"""Fail when a hardware image reserves more internal RAM at link time than the
last one proven to bring BLE up on a real board.

WHY. The ESP32-S3-WROOM-1-N8 has no PSRAM. Every byte a `static` takes, and
every byte IRAM code takes (on the S3 IRAM and DRAM are one SRAM), comes out of
the heap that Wi-Fi, NimBLE and every TLS session share. The Pi-parity
integration (b210129) added ~15 KB of statics; on board 1 the free heap before
BLE fell from 95,888 to 79,704 B, NimBLE was left 20 KB, and the controller
refused the advertisement with 519 = BLE_HS_ERR_HCI_BASE (0x200) +
BLE_ERR_MEM_CAPACITY (0x07). FTMS never advertised. The only sign was one
warning line in a boot log nobody read. This turns that into a build failure.

WHAT IS MEASURED. `.dram0.heap_start` is the linker's marker for the first byte
of the boot heap in internal DRAM. Everything between the start of internal
DRAM (SOC_DRAM_LOW, 0x3FC88000 on the S3) and it is reserved before `app_main`
runs: `.dram0.dummy` (the IRAM text window), `.dram0.data`, `.noinit` and
`.dram0.bss`. The main DRAM heap region is the rest of it. It is a LINK-TIME
footprint, compared between images of the same SDK and sdkconfig: IDF also
registers other regions (RTC fast memory) and takes its own reservations, so
it is not the whole boot heap, but a byte added here is a byte that region
loses.

THE BUDGET was the figure of the last image measured working on board 1, main
95d25dc, 179,768 B (`ble: heap cost 53768 bytes (free 95888 -> 42120)`). The
heap2 work (parity-heap2: audit ring 256 -> 64 events, -18 KB) and the
FreeRTOS/ring-buffer IRAM move (-12 KB) brought the integrated hardware image
to 148,304 B, and board 1 at dc92cbc had 68 KB free idle and served two apps
plus a Stop on a new connection. The ceiling is now just above that, so the
~31 KB won cannot creep back unnoticed. Raising it is a deliberate act that
needs a board measurement to justify it (bd precor-9_3x-l0h); an image that
needs more must give the bytes back somewhere else first.

Usage: check_ram_budget.py ELF [--budget BYTES]
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

# SOC_DRAM_LOW for the ESP32-S3 (soc/esp32s3/include/soc/soc.h).
DRAM_LOW = 0x3FC88000
# SOC_DRAM_HIGH: the end of the region the boot heap is carved from.
DRAM_HIGH = 0x3FD00000

# Just above the integrated hardware image after heap2 and the IRAM move
# (148,304 B). See the module docstring.
STATIC_DRAM_BUDGET = 148_480

HEAP_START = ".dram0.heap_start"
REPORTED = (".dram0.dummy", ".dram0.data", ".noinit", ".dram0.bss")


EM_XTENSA = 94


def sections(blob: bytes) -> dict[str, tuple[int, int]]:
    """{name: (address, size)} for every section of a 32-bit little-endian
    Xtensa ELF. Anything malformed is a ValueError (or struct.error), never a
    pass."""
    if len(blob) < 52 or blob[:4] != b"\x7fELF" or blob[4] != 1 or blob[5] != 1:
        raise ValueError("not a 32-bit little-endian ELF")
    (machine,) = struct.unpack_from("<H", blob, 0x12)
    if machine != EM_XTENSA:
        raise ValueError(f"ELF machine {machine} is not Xtensa ({EM_XTENSA})")
    (shoff,) = struct.unpack_from("<I", blob, 0x20)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", blob, 0x2E)
    if shentsize < 40 or shnum == 0 or shstrndx >= shnum:
        raise ValueError("ELF has no usable section header table")
    headers = [struct.unpack_from("<IIIIIIIIII", blob, shoff + i * shentsize) for i in range(shnum)]
    str_off, str_size = headers[shstrndx][4], headers[shstrndx][5]
    table = blob[str_off : str_off + str_size]
    if len(table) != str_size:
        raise ValueError("section name table runs past the end of the file")
    out: dict[str, tuple[int, int]] = {}
    for h in headers:
        end = table.find(b"\0", h[0])
        if h[0] >= str_size or end < 0:
            raise ValueError("a section name runs off the section name table")
        out[table[h[0] : end].decode("ascii", "replace")] = (h[3], h[5])
    return out


def static_dram(secs: dict[str, tuple[int, int]]) -> int:
    if HEAP_START not in secs:
        raise ValueError(f"no {HEAP_START} section: not an ESP-IDF S3 app image")
    addr = secs[HEAP_START][0]
    if not DRAM_LOW <= addr < DRAM_HIGH:
        raise ValueError(f"{HEAP_START} at {addr:#x} is outside internal DRAM")
    return addr - DRAM_LOW


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("elf", type=Path)
    ap.add_argument("--budget", type=int, default=STATIC_DRAM_BUDGET)
    args = ap.parse_args(argv)
    try:
        secs = sections(args.elf.read_bytes())
        used = static_dram(secs)
    except (OSError, ValueError, struct.error) as exc:
        print(f"check_ram_budget: FATAL: {exc}", file=sys.stderr)
        return 2
    parts = ", ".join(f"{n} {secs[n][1]}" for n in REPORTED if n in secs)
    verdict = "OK" if used <= args.budget else "OVER BUDGET"
    print(
        f"check_ram_budget: {verdict}: static internal RAM {used} B "
        f"(budget {args.budget} B, {args.budget - used:+d} B; {parts})"
    )
    if used > args.budget:
        print(
            f"check_ram_budget: this image leaves the boot heap {used - args.budget} B "
            "smaller than the last image measured advertising BLE on board 1; give the "
            "bytes back (see tools/check_ram_budget.py) before raising the budget",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
