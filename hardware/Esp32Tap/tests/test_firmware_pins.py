"""The firmware's pin table must agree with the board.

``check_pins.py`` is the gate the firmware build runs; this runs the same check
with the board tests, so a board change that breaks the firmware fails here too.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "firmware" / "esp32_rs" / "tools")]

import check_pins  # noqa: E402
import design  # noqa: E402


def test_every_firmware_pin_matches_the_board() -> None:
    assert check_pins.problems(check_pins.rust_pins()) == []


def test_a_wrong_or_missing_pin_is_reported() -> None:
    pins = check_pins.rust_pins()
    assert check_pins.problems({**pins, "RELAY_CMD": 20})
    del pins["TREAD_OK_MCU"]
    assert check_pins.problems(pins)


def test_relay_pulse_is_gpio8_and_reaches_only_the_pump_resistor() -> None:
    assert check_pins.rust_pins()["RELAY_PULSE"] == 8
    assert sorted(design.NETS["RELAY_PULSE"]) == [("R35", "1"), ("U1", "12")]


def test_no_safety_output_is_a_strapping_pin() -> None:
    strapping = {0, 3, 45, 46}
    for net in check_pins.OUTPUT_NETS:
        assert check_pins.rust_pins()[net] not in strapping, f"{net} is on a strapping pin"
