#!/usr/bin/env python3
"""Fail unless every flash erase in an ELF goes through the pacer (bd precor-9_3x-dh2).

components/flash_pace wraps esp_partition_erase_range with -Wl,--wrap. If the
link option is lost, or something erases around the partition layer, the build
still succeeds and erases quietly stop being paced, which on the bench chatters
or opens the relay. This reads the final image instead of trusting the build
files, and allows each erase entry point exactly one set of users:

  esp_partition_erase_range   only from __wrap_esp_partition_erase_range
  esp_flash_erase_region      only from esp_partition_erase_range
  esp_flash_erase_chip        from nothing

A reference is any of: an instruction naming the function's entry (call0/4/8/12,
callx after l32r, j; a transfer into its middle is decoded data and is printed
for review instead), or the function's address stored as a 32-bit
word anywhere in the loaded image (a long-call literal, a function-pointer
table). A literal loaded by l32r is credited to the function that loads it; one
that nothing loads is reported as data, and fails like any other caller.

An image with no references at all (production without the `net` tier) has no
flash writer and passes: nothing to pace.

Usage: check_flash_pace.py ELF [--objdump xtensa-esp32s3-elf-objdump]
"""

from __future__ import annotations

import argparse
import re
import struct
import subprocess
import sys

WRAP = "__wrap_esp_partition_erase_range"
REAL = "esp_partition_erase_range"
ALLOWED = {
    REAL: {WRAP},
    "esp_flash_erase_region": {REAL},
    "esp_flash_erase_chip": set(),
}

FUNCTION = re.compile(r"^([0-9a-f]+) <(.+)>:$")
INSN = re.compile(r"^\s*([0-9a-f]+):\s")
# The operand of a call or jump; l32r lines are read through the literal map
# instead, because objdump also names the literal's VALUE there, and a constant
# that happens to fall inside a function is not a reference to it.
TRANSFER = re.compile(r"\b(call\w*|j|b\w+)\s+(?:\w+,\s*)*[0-9a-f]+ <([^>+]+)(\+0x[0-9a-f]+)?>")
L32R = re.compile(r"\bl32r\s+\w+,\s*([0-9a-f]+)\b")
# objdump's label for bytes that precede every symbol in their section.
UNOWNED = re.compile(r".+-0x[0-9a-f]+")
ENTRY = re.compile(r"^\s*([0-9a-f]+):\s.*\bentry\s")


def symbols(disassembly: str) -> dict[str, int]:
    return {m.group(2): int(m.group(1), 16) for line in disassembly.splitlines() if (m := FUNCTION.match(line))}


def references(disassembly: str, words: dict[int, list[int]], suspect: list[str] | None = None) -> dict[str, set[str]]:
    """Who references each guarded function: {target: {referrer, ...}}.

    `words` maps a 32-bit value to the addresses where it is stored in the
    loaded image (see image_words). A jump or branch from another function
    into the MIDDLE of a guarded one is not counted but appended to `suspect`:
    windowed Xtensa code cannot enter a function past its `entry`, so on a real
    image that is data that objdump decoded as an instruction (board 1's
    bring-up image has one inside mbedTLS gcm_gen_table). The same holds for a
    mid-function CALL decoded from bytes no function symbol covers (the IRAM
    literal pool); a mid-function call from a named function still counts.
    """
    addresses = symbols(disassembly)
    targets = {name: addresses[name] for name in (*ALLOWED, WRAP) if name in addresses}
    found: dict[str, set[str]] = {name: set() for name in targets}
    literal_owner: dict[int, str] = {}  # literal address -> target stored there
    for name, address in targets.items():
        for where in words.get(address, []):
            literal_owner[where] = name
    loaded: set[int] = set()
    # Addresses (objdump's hex, as printed) that hold an `entry` instruction.
    entries = {e.group(1) for line in disassembly.splitlines() if (e := ENTRY.match(line))}
    current = "?"
    for line in disassembly.splitlines():
        if m := FUNCTION.match(line):
            current = m.group(2)
            continue
        if not INSN.match(line):
            continue
        if m := TRANSFER.search(line):
            op, named, offset = m.groups()
            if named in found and named != current:
                # A call into the middle from a NAMED function is counted (it
                # is code). From bytes no function symbol covers (objdump's
                # `<next_symbol-0x...>` label, e.g. the IRAM literal pool before
                # the first function), a mid-function call whose target is not
                # an `entry` instruction is data decoded as an instruction: the
                # erase functions are windowed and cannot be entered past
                # `entry`. Reviewed, like a mid-function jump. A target that is
                # an alternate `entry` still counts (codex review). Seen twice:
                # `call12 <esp_flash_erase_region+0x34>` (safety integration)
                # and a rodata pointer 0x3c126605 decoding as `call0 <+0x38>`
                # (the R7 TLS glue).
                # Only for a WINDOWED guarded function (its first instruction
                # is `entry`): a call0 into the middle of a call0-ABI function
                # could be real code (codex review).
                decoded = offset and UNOWNED.fullmatch(current) \
                    and f"{targets[named]:x}" in entries \
                    and m.group(0).split()[1] not in entries
                if (op.startswith("call") and not decoded) or not offset:
                    found[named].add(current)
                elif suspect is not None:
                    suspect.append(f"{current}: {line.strip()}")
        if m := L32R.search(line):
            where = int(m.group(1), 16)
            if where in literal_owner:
                loaded.add(where)
                if literal_owner[where] != current:
                    found[literal_owner[where]].add(current)
    for where, name in literal_owner.items():
        if where not in loaded:
            found[name].add(f"data at 0x{where:08x}")
    return found


def check(found: dict[str, set[str]]) -> list[str]:
    """The problems with this image; empty when every erase is paced."""
    problems = []
    for target, allowed in ALLOWED.items():
        bad = sorted(found.get(target, set()) - allowed)
        if bad:
            problems.append(f"{target} is reached around the pacer by: {', '.join(bad)}")
    if found.get(REAL, set()) - {WRAP} and WRAP not in found:
        problems.append(f"{WRAP} is not in the image: the -Wl,--wrap link option did not reach the final link")
    return problems


def image_words(path: str) -> dict[int, list[int]]:
    """Every aligned 32-bit word in the ELF's loaded sections: {value: [address, ...]}."""
    data = open(path, "rb").read()
    if data[:4] != b"\x7fELF" or data[4] != 1 or data[5] != 1:
        raise SystemExit(f"{path}: not a little-endian ELF32 file")
    shoff, = struct.unpack_from("<I", data, 0x20)
    shentsize, shnum = struct.unpack_from("<HH", data, 0x2E)
    words: dict[int, list[int]] = {}
    for i in range(shnum):
        _, kind, flags, addr, offset, size = struct.unpack_from("<IIIIII", data, shoff + i * shentsize)
        if kind != 1 or not flags & 0x2 or addr == 0:  # SHT_PROGBITS, SHF_ALLOC
            continue
        start = (4 - addr % 4) % 4
        for j in range(start, size - 3, 4):
            value, = struct.unpack_from("<I", data, offset + j)
            words.setdefault(value, []).append(addr + j)
    return words


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("elf")
    parser.add_argument("--objdump", default="xtensa-esp32s3-elf-objdump")
    args = parser.parse_args(argv)
    disassembly = subprocess.run([args.objdump, "-d", args.elf], check=True, capture_output=True, text=True).stdout
    suspect: list[str] = []
    found = references(disassembly, image_words(args.elf), suspect)
    for line in suspect:
        print(f"review (jump into the middle of a guarded function, not counted): {line}")
    for target in ALLOWED:
        for referrer in sorted(found.get(target, set())):
            print(f"{target} <- {referrer}")
    problems = check(found)
    for problem in problems:
        print(f"FATAL: {problem}", file=sys.stderr)
    if not problems:
        if found.get(WRAP) or found.get(REAL):
            print("flash_pace: every flash erase is paced")
        else:
            print("flash_pace: this image never erases flash; nothing to pace")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
