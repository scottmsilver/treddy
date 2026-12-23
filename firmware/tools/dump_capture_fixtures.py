#!/usr/bin/env python3
"""Decode the logic-analyzer captures into safety_core/tests/fixtures/captures/.

The fixtures are raw byte streams exactly as they came off pin 6 (console) and
pin 3 (motor) of a real treadmill, so safety_core/tests/captures.rs parses real
traffic rather than synthetic frames.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIRMWARE_DIR = HERE.parent
HARNESS = HERE / "qemu_harness"
FIXTURES = FIRMWARE_DIR / "safety_core" / "tests" / "fixtures" / "captures"

sys.path.insert(0, str(HARNESS))
from capture_streams import capture_streams  # noqa: E402

CAPTURES = ["try2", "try3", "try5", "try6", "try7"]


def main() -> int:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    total = 0
    for name in CAPTURES:
        try:
            console, motor = capture_streams(name)
        except AssertionError as e:
            # Not every capture is a full clean 14-key session; skip with a
            # note rather than failing the dump.
            print(f"{name}: SKIPPED ({e})")
            continue
        except Exception as e:  # noqa: BLE001
            print(f"{name}: SKIPPED (decode failed: {e})")
            continue
        for label, stream in (("console", console), ("motor", motor)):
            data = b"".join(b for _, b in stream)
            out = FIXTURES / f"{name}.{label}.bin"
            out.write_bytes(data)
            total += len(data)
            print(f"{name}.{label}: {len(data)} bytes, {len(stream)} bursts -> {out.name}")
    print(f"total {total} bytes of real capture data in {FIXTURES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
