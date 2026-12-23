#!/usr/bin/env python3
"""Verify esp32tap/src/pins.rs against the board design.

Every `pub const K_<NET>: u32 = <gpio>;` must name a net in
hardware/Esp32Tap/tools/design.py with exactly one U1 pad, carry that pad's
GPIO number and have the right direction in PIN_TYPES. TREAD_OK_MCU must be an
input: the firmware must never drive it (R32 isolation, NETLIST.md finding B2).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ESP32_RS = HERE.parent
ESP32TAP_DIR = ESP32_RS.parents[1]  # hardware/Esp32Tap
sys.path.insert(0, str(ESP32TAP_DIR / "tools"))

import design  # noqa: E402

PINS_RS = ESP32_RS / "esp32tap" / "src" / "pins.rs"

INPUT_NETS = {"TREAD_OK_MCU", "K1_NC_FB", "K1_NO_FB", "VBUS_PRESENT_N", "CONS_RX", "PIN3_RX"}
OUTPUT_NETS = {"RELAY_CMD", "RELAY_PULSE", "TX_ENABLE", "ESP_TX", "STATUS_LED"}


def u1_pad_for_net(net: str) -> str:
    pads = [pad for (ref, pad) in design.NETS[net] if ref == "U1"]
    if len(pads) != 1:
        raise SystemExit(f"check_pins: net {net} has {len(pads)} U1 pads (expected 1)")
    return pads[0]


def gpio_for_pad(pad: str) -> int:
    pad_names = design.COMPONENTS["U1"][7]
    name = pad_names[pad]
    m = re.search(r"IO(\d+)", name)
    if m is None:
        raise SystemExit(f"check_pins: U1 pad {pad} ({name}) is not a GPIO pad")
    return int(m.group(1))


def rust_pins() -> dict[str, int]:
    text = PINS_RS.read_text(encoding="utf-8")
    return {name: int(value) for name, value in re.findall(r"pub const K_(\w+): u32 = (\d+);", text)}


def problems(pins: dict[str, int]) -> list[str]:
    found: list[str] = []
    expected = INPUT_NETS | OUTPUT_NETS
    if set(pins) != expected:
        found.append(f"pins.rs and check_pins.py disagree on the nets: {sorted(set(pins) ^ expected)}")
    for net in sorted(set(pins) & expected):
        pad = u1_pad_for_net(net)
        gpio = gpio_for_pad(pad)
        if pins[net] != gpio:
            found.append(f"K_{net} = {pins[net]}, but design.py routes {net} to U1 pad {pad} = GPIO{gpio}")
        direction = "output" if net in OUTPUT_NETS else "input"
        if design.PIN_TYPES.get(("U1", pad)) != direction:
            found.append(f"{net}: U1 pad {pad} is {design.PIN_TYPES.get(('U1', pad))!r}, expected {direction!r}")
    return found


def main() -> int:
    pins = rust_pins()
    found = problems(pins)
    for line in found:
        print(f"check_pins: FAIL - {line}", file=sys.stderr)
    if not found:
        print(f"check_pins: OK ({len(pins)} nets verified against design.py)")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
