#!/usr/bin/env python3
"""check_unsafe_budget.py — make the `unsafe` containment REAL.

Why this exists
---------------
The firmware crate root carries ``#![deny(unsafe_code)]`` and grants
``#[allow(unsafe_code)]`` to three modules. A reviewer disproved the claim that
this makes the containment compiler-enforced, by counterexample: ``deny`` is a
LINT LEVEL, and any module may lift it for itself with an inner
``#[allow(unsafe_code)]``. A new module could therefore start using ``unsafe``
and nothing would fail. (``forbid`` cannot be lifted — an inner ``allow`` under
a ``forbid`` is a hard compile error — which is why ``safety_core`` and the
unsafe-free firmware modules now use ``forbid``. The crate root cannot: it has
to grant ``allow`` to the three modules that legitimately need FFI.)

This script closes the remaining hole. It is a REQUIRED gate in
``tools/build.sh``; a failure fails the build.

Enforced
--------
1. Every crate in ``PURE_FORBID_CRATES`` carries ``#![forbid(unsafe_code)]``
   and contains no ``unsafe`` token at all.
2. The firmware modules listed in ``FORBID_MODULES`` each carry their own
   module-level ``#![forbid(unsafe_code)]``.
3. The set of firmware files containing an ``unsafe`` BLOCK/``impl``/``fn`` is
   exactly ``UNSAFE_ALLOWLIST``.
4. Every ``allow(unsafe_code)`` attribute in the firmware sits at one of the
   sites in ``ALLOW_SITES``.
5. Every ``unsafe`` block is preceded (within 12 lines, in its own function)
   by a ``// SAFETY:`` comment.
6. Every unsafe-bearing file's line count equals its own row in
   ``PRODUCTION_UNSAFE`` / ``QEMU_UNSAFE``; ``PRODUCTION_UNSAFE_LINES`` and
   ``QEMU_UNSAFE_LINES`` are their sums. Changing a row is a deliberate act
   that has to update this file.

Exit status 0 = the budget holds.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIRMWARE_DIR = HERE.parent
FW_SRC = FIRMWARE_DIR / "treddy" / "src"
CORE_SRC = FIRMWARE_DIR / "safety_core" / "src"

# Crates that are `#![forbid(unsafe_code)]` and contain no `unsafe` token at
# all.
PURE_FORBID_CRATES = ("safety_core", "program_core", "ble_core")

# Firmware modules whose unsafe-freedom is COMPILER-enforced.
FORBID_MODULES = (
    "tasks/mod.rs",
    "context.rs",
    "pins.rs",
    "control.rs",
    "hr.rs",
    "ble/strap.rs",  # WP-G: the saved-strap NVS record; no FFI of its own
    # Must stay FFI-free: bus observation decodes
    # untrusted bytes.
    "bus.rs",
    "session_runtime.rs",  # RAM-only session metrics + LastCompletedRun latch; no FFI
)

# Production (flashed) unsafe-bearing files, each with its OWN line budget.
#
# PER-FILE ROWS, NOT ONE TOTAL: a file's row is the only thing a change to that
# file edits, a mismatch names the file, and the totals below are derived. A row
# moves only when its file's measurement does, and WHY belongs in a comment on
# that row.
PRODUCTION_UNSAFE = {
    "hal/clock.rs": 1,
    "hal/delay.rs": 1,
    "hal/gpio.rs": 3,
    "hal/pulse.rs": 7,
    "hal/uart.rs": 49,
    "hal/wdt.rs": 7,
    # 8 -> 9: one `esp_reset_reason()` read that seeds the /api/log ring (WP-D).
    # 9 -> 10: one `esp_app_get_description()` read, so the board can report which
    # image it runs.
    "log.rs": 10,
}
# Test-image-only (feature = "qemu-test"), never flashed to a treadmill.
QEMU_UNSAFE = {
    "qemu_test/mod.rs": 3,  # bd dwbn: qt_print via newlib printf (one line, was esp_rom_printf over four)
    "qemu_test/motor_tap.rs": 16,
    # One call: `esp_restart` behind the `QT reboot` verb. It exists so the
    # NVS-persistence claim can be PROVEN across a real SoC reset rather than
    # asserted from a return code. Test-image only — `feature = "qemu-test"`
    # is never enabled in the flashed build, so nothing can reboot a treadmill.
    # 11 -> 10: the BLE-only test image dropped `QT store_stat`'s heap read.
    "qemu_test/shim_task.rs": 10,
    # WP-I2: the heap probes (`QT heap_leave`/`heap_block`/`heap_watch`).
    # 29 -> 10: the BLE-only test image dropped `QT got_ip` / `QT lost_ip`
    # (IP_EVENT posts for the retired IP beacon). Test-image only.
    "qemu_test/ext/i2.rs": 10,
    # Task 7b, BLE OTA coverage: the otatok token write (NVS partition init,
    # open, deinit and the volatile wipe), the factory read behind `QT
    # ota_feed`, and the read-only IDF slot/state lookups of `QT ota_state`.
    # Test-image only.
    "qemu_test/ext/ota.rs": 41,
    # NVS init and blob access for the BLE tier (remembered HR strap, NimBLE
    # store). Gated behind `feature = "ble"` in hal/mod.rs (not in prod).
    # 29 -> 28: `erase` (`nvs_erase_key`) left with its only caller, the
    # retired `net` tier.
    "hal/nvs.rs": 28,
    # Slice 6 BLE tier, behind `feature = "ble"` (which the PRODUCTION image
    # does not enable). `ble/mod.rs` is the NimBLE port
    # lifecycle, `ble/ftms.rs` the GATT peripheral and `ble/central.rs` the
    # HRM client. All three are pure FFI: the bytes they move are produced and
    # consumed by `ble_core`, which is forbid+unsafe-free and host-tested.
    #
    # `hr.rs` — the shared state a peer's bytes actually land in — is
    # DELIBERATELY ABSENT: it contains no FFI at all and is
    # `#![forbid(unsafe_code)]`, which is why it is in FORBID_MODULES instead.
    "ble/mod.rs": 56,  # +12: 1s ble_npl_callout heartbeat on ble_hs (host_heartbeat_cb + arm_host_heartbeat)
    # 211 -> 189: the advertisement and scan response fields are built by safe
    # `adv_fields`/`scan_rsp_fields` (bindgen `Default`, no `zeroed`), shared
    # with the test-image `test_adv_payloads` encoder (+1 FFI call).
    # 189 -> 185: comment lines inside `access_cb`; no code changed.
    "ble/ftms.rs": 185,
    "ble/treddy.rs": 61,  # Treddy 6-char GATT service registration + thin access_cb mbuf copy
    # 44 -> 46 (Task 7b): `report_rollback`, the last-invalid-slot lookup and
    # its subtype read, so a rolled-back update is reported over BLE.
    "ble/ota_ble.rs": 46,  # 4 KB-window BLE OTA: otatok NVS read, esp_fill_random, esp_ota_* FFI, esp_restart
    "ble/central.rs": 233,  # WP-G: on_advert merges names across packets (+1)
}
UNSAFE_ALLOWLIST = set(PRODUCTION_UNSAFE) | set(QEMU_UNSAFE)

# Exactly where `allow(unsafe_code)` may appear: file -> the modules it grants.
ALLOW_SITES = {
    "main.rs": {"hal", "log", "qemu_test", "ble"},
}

# The documented budget.
#
# COUNTING RULE (this script IS the definition, so the number is reproducible):
# for each `unsafe { ... }` block, every physical source line from the line
# carrying the `unsafe` keyword through the line carrying its closing brace,
# INCLUSIVE, after comments and string literals have been blanked out; each
# `unsafe fn` / `unsafe impl` / `unsafe trait` declaration counts as 1.
PRODUCTION_UNSAFE_LINES = sum(PRODUCTION_UNSAFE.values())
QEMU_UNSAFE_LINES = sum(QEMU_UNSAFE.values())

_UNSAFE_TOKEN = re.compile(r"(?<![A-Za-z0-9_])unsafe(?![A-Za-z0-9_])")
_ALLOW_UNSAFE = re.compile(r"#!?\[allow\(([^)]*)\)\]")


def rel(p: Path, root: Path) -> str:
    return str(p.relative_to(root)).replace("\\", "/")


def rs_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.rs") if "target" not in p.parts)


def strip_comments_and_strings(text: str) -> str:
    """Blank out // comments, /* */ comments and string/char literals.

    Keeps line structure so line numbers stay meaningful.

    RAW STRINGS AND CHAR LITERALS ARE HANDLED, and that is not a refinement —
    it is the difference between this gate measuring something and measuring
    noise. The block counter below balances braces on the OUTPUT of this
    function, so a `{` or `}` this misses is counted as code:

      * `br#"{"ok":false}"#` — the earlier lexer took the inner `"` characters
        as string delimiters, so the literal's braces and the parity of every
        quote after it leaked into "code", hiding whole `unsafe` functions from
        the count.
      * `write_char('}')` — a brace char literal closed an enclosing block
        early, ending an `unsafe` block's attribution at the wrong line.

    Both defects moved the total when unrelated code changed, which makes a
    budget nobody can reproduce.
    """
    out = []
    i = 0
    n = len(text)

    def blank(ch: str) -> str:
        return "\n" if ch == "\n" else " "

    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append(blank(text[i]))
                i += 1
            out.append("  ")
            i += 2
            continue

        # Raw string: r"…", r#"…"#, br##"…"##. Detected at the token start so
        # the trailing `r` of an identifier (`for`, `str`) cannot open one.
        j = i
        if text[j] == "b" and j + 1 < n and text[j + 1] == "r":
            j += 1
        if text[j] == "r":
            k = j + 1
            hashes = 0
            while k < n and text[k] == "#":
                hashes += 1
                k += 1
            if k < n and text[k] == '"':
                close = '"' + "#" * hashes
                end = text.find(close, k + 1)
                end = n if end < 0 else end + len(close)
                out.extend(blank(ch) for ch in text[i:end])
                i = end
                continue

        if c == '"':
            out.append(" ")
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    out.append(" ")
                    i += 1
                    if i < n:
                        out.append(blank(text[i]))
                        i += 1
                    continue
                out.append(blank(text[i]))
                i += 1
            if i < n:
                out.append(" ")
                i += 1
            continue

        if c == "'":
            # A char literal, or a lifetime. `'\n'` and `'x'` are literals;
            # `'a>` and `'static` are lifetimes and must stay as code.
            if i + 1 < n and text[i + 1] == "\\":
                k = i + 2
                while k < n and text[k] != "'":
                    k += 1
                k = min(k + 1, n)
                out.extend(blank(ch) for ch in text[i:k])
                i = k
                continue
            if i + 2 < n and text[i + 2] == "'":
                out.append("   ")
                i += 3
                continue

        out.append(c)
        i += 1
    return "".join(out)


def unsafe_line_count(text: str) -> int:
    """Physical lines of code governed by an `unsafe` block or item."""
    code = strip_comments_and_strings(text)
    lines = code.split("\n")
    total = 0
    for idx, line in enumerate(lines):
        if not _UNSAFE_TOKEN.search(line):
            continue
        # `unsafe impl` / `unsafe fn` / `unsafe trait` declarations count as 1.
        if re.search(r"unsafe\s+(impl|fn|trait)\b", line):
            total += 1
            continue
        # An `unsafe { ... }` block: count until braces balance.
        depth = 0
        started = False
        j = idx
        body = 0
        while j < len(lines):
            for ch in lines[j]:
                if ch == "{":
                    depth += 1
                    started = True
                elif ch == "}":
                    depth -= 1
            if started and j > idx:
                body += 1
            if started and depth == 0:
                break
            j += 1
        # Count the whole block INCLUSIVE of the `unsafe {` line and the
        # closing brace — "how many source lines are inside an unsafe region"
        # is the number the README publishes.
        total += body + 1
    return total


def check() -> list[str]:
    failures: list[str] = []

    # --- 1. the PURE crates are forbid + unsafe-free ----------------------
    #
    # `safety_core` was the only one checked here, and `program_core` and
    # `ble_core` were in the same hole `test_store_persistence.py` was in:
    # both carry `#![forbid(unsafe_code)]` and NOTHING verified it was still
    # there. `forbid` cannot be lifted by an inner `allow`, so the line itself
    # is the whole guarantee — deleting it is a one-character act that no
    # other gate would notice.
    for crate in PURE_FORBID_CRATES:
        src = FIRMWARE_DIR / crate / "src"
        if not src.is_dir():
            failures.append(f"PURE_FORBID_CRATES names a missing crate: {crate}")
            continue
        lib = src / "lib.rs"
        if "#![forbid(unsafe_code)]" not in lib.read_text(encoding="utf-8"):
            failures.append(f"{crate}/src/lib.rs lost `#![forbid(unsafe_code)]`")
        for p in rs_files(src):
            code = strip_comments_and_strings(p.read_text(encoding="utf-8"))
            if _UNSAFE_TOKEN.search(code):
                failures.append(f"{crate}/{rel(p, src)} contains `unsafe`")

    # --- 2. module-level forbid in the unsafe-free firmware modules -------
    for m in FORBID_MODULES:
        p = FW_SRC / m
        if not p.exists():
            failures.append(f"FORBID_MODULES names a missing file: {m}")
            continue
        if "#![forbid(unsafe_code)]" not in p.read_text(encoding="utf-8"):
            failures.append(
                f"treddy/src/{m} lost its module-level `#![forbid(unsafe_code)]` "
                "— the containment for that subtree is no longer compiler-enforced"
            )

    # --- 3/4/5/6. firmware allowlists, SAFETY comments, budget ------------
    found_unsafe: set[str] = set()
    prod_lines = 0
    qemu_lines = 0
    for p in rs_files(FW_SRC):
        name = rel(p, FW_SRC)
        raw = p.read_text(encoding="utf-8")
        code = strip_comments_and_strings(raw)

        # allow(unsafe_code) sites
        for m in _ALLOW_UNSAFE.finditer(code):
            if "unsafe_code" not in m.group(1):
                continue
            if name not in ALLOW_SITES:
                failures.append(
                    f"treddy/src/{name} carries `allow(unsafe_code)`, which is "
                    "only permitted in " + ", ".join(sorted(ALLOW_SITES))
                )
        if name in ALLOW_SITES:
            granted = set(re.findall(r"#\[allow\(unsafe_code\)\][^\n]*\n\s*mod\s+(\w+)", raw))
            if granted != ALLOW_SITES[name]:
                failures.append(
                    f"treddy/src/{name}: `allow(unsafe_code)` is granted to "
                    f"{sorted(granted)}, expected {sorted(ALLOW_SITES[name])}"
                )

        if not _UNSAFE_TOKEN.search(code):
            continue
        found_unsafe.add(name)
        if name not in UNSAFE_ALLOWLIST:
            failures.append(
                f"treddy/src/{name} contains `unsafe` but is not in the "
                "allowlist — every unsafe site must be a deliberate, budgeted one"
            )
            continue

        # SAFETY comment on every unsafe block
        lines = raw.split("\n")
        code_lines = code.split("\n")
        for i, cl in enumerate(code_lines):
            if not _UNSAFE_TOKEN.search(cl):
                continue
            if re.search(r"unsafe\s+(impl|fn|trait)\b", cl):
                continue
            window = "\n".join(lines[max(0, i - 12) : i + 1])
            if "// SAFETY:" not in window and "//! SAFETY" not in window:
                failures.append(
                    f"treddy/src/{name}:{i + 1}: unsafe block with no "
                    "`// SAFETY:` comment within the preceding 12 lines"
                )

        n = unsafe_line_count(raw)
        budget = PRODUCTION_UNSAFE.get(name, QEMU_UNSAFE.get(name))
        if n != budget:
            failures.append(
                f"treddy/src/{name}: unsafe budget is {n} lines, its row says "
                f"{budget}. Update that file's row here deliberately, with review."
            )
        if name in PRODUCTION_UNSAFE:
            prod_lines += n
        else:
            qemu_lines += n

    missing = UNSAFE_ALLOWLIST - found_unsafe
    if missing:
        failures.append(
            f"allowlisted files no longer contain `unsafe`: {sorted(missing)} — "
            "shrink the allowlist so it keeps meaning something"
        )

    if prod_lines != PRODUCTION_UNSAFE_LINES:
        failures.append(
            f"production unsafe budget is {prod_lines} lines, documented as "
            f"{PRODUCTION_UNSAFE_LINES}. Update PRODUCTION_UNSAFE_LINES here and "
            "in README.md deliberately, with review."
        )
    if qemu_lines != QEMU_UNSAFE_LINES:
        failures.append(f"qemu-test unsafe budget is {qemu_lines} lines, documented as " f"{QEMU_UNSAFE_LINES}.")

    return failures


def main() -> int:
    failures = check()
    if failures:
        print("check_unsafe_budget: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(
        f"check_unsafe_budget: OK — {len(PURE_FORBID_CRATES)} pure crates "
        f"({', '.join(PURE_FORBID_CRATES)}) forbid+unsafe-free; "
        f"{len(FORBID_MODULES)} firmware modules compiler-forbid; unsafe confined to "
        f"{len(PRODUCTION_UNSAFE)} production files ({PRODUCTION_UNSAFE_LINES} lines) "
        f"+ {len(QEMU_UNSAFE)} test-image files ({QEMU_UNSAFE_LINES} lines); "
        "every unsafe block carries a SAFETY comment."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
