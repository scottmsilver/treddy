#!/usr/bin/env python3
"""Fail unless every mDNS RX enqueue in an ELF goes through components/mdns_filter (bd precor-9_3x-wxcs).

components/mdns_filter wraps _mdns_send_rx_action with -Wl,--wrap so foreign
mDNS response storms are dropped in _udp_recv before pinning zero-copy Wi-Fi RX
pbufs on mdns_action_queue. If the link option is ever lost, the build still
succeeds and every LAN mDNS packet silently queues again. This reads the final
ELF (reusing check_flash_pace's Xtensa disassembly/literal-pool scanner) and
allows _mdns_send_rx_action to be reached ONLY from __wrap__mdns_send_rx_action.

An image with no mDNS responder (production without the `net` tier) has no
references at all and passes.

Usage: check_mdns_filter.py ELF [--objdump xtensa-esp32s3-elf-objdump]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_flash_pace as fp  # noqa: E402

WRAP = "__wrap__mdns_send_rx_action"
REAL = "_mdns_send_rx_action"


def references(disassembly: str, words: dict[int, list[int]], suspect: list[str] | None = None) -> dict[str, set[str]]:
    """Who references _mdns_send_rx_action or __wrap__mdns_send_rx_action."""
    old_allowed, old_wrap = fp.ALLOWED, fp.WRAP
    try:
        fp.ALLOWED = {REAL: {WRAP}}
        fp.WRAP = WRAP
        return fp.references(disassembly, words, suspect)
    finally:
        fp.ALLOWED, fp.WRAP = old_allowed, old_wrap


def check(found: dict[str, set[str]], *, require_filter: bool = False) -> list[str]:
    problems: list[str] = []
    bad = sorted(found.get(REAL, set()) - {WRAP})
    if bad:
        problems.append(f"{REAL} is reached around the mDNS RX filter by: {', '.join(bad)}")
    if found.get(REAL, set()) - {WRAP} and WRAP not in found:
        problems.append(f"{WRAP} is not in the image: the -Wl,--wrap link option did not reach the final link")
    if require_filter:
        if found.get(REAL) != {WRAP}:
            problems.append(
                f"{REAL} must be called exclusively by {WRAP} (found callers: {sorted(found.get(REAL, set()))})"
            )
        if not found.get(WRAP):
            problems.append(
                f"{WRAP} has no callers in the image: -Wl,--wrap did not intercept mDNS RX or symbol was renamed/inlined"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("elf")
    parser.add_argument("--objdump", default="xtensa-esp32s3-elf-objdump")
    parser.add_argument(
        "--require-filter",
        action="store_true",
        help="fail unless the image links and calls __wrap__mdns_send_rx_action -> _mdns_send_rx_action",
    )
    args = parser.parse_args(argv)
    disassembly = subprocess.run([args.objdump, "-d", args.elf], check=True, capture_output=True, text=True).stdout
    suspect: list[str] = []
    found = references(disassembly, fp.image_words(args.elf), suspect)
    for line in suspect:
        print(f"review (jump into the middle of a guarded function, not counted): {line}")
    for target in (REAL, WRAP):
        for referrer in sorted(found.get(target, set())):
            print(f"{target} <- {referrer}")
    problems = check(found, require_filter=args.require_filter)
    for problem in problems:
        print(f"FATAL: {problem}", file=sys.stderr)
    if not problems:
        if found.get(WRAP) or found.get(REAL):
            print("mdns_filter: every mDNS RX enqueue is filtered")
        else:
            print("mdns_filter: this image has no mDNS responder; nothing to filter")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
