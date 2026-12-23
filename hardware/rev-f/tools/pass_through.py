#!/usr/bin/env python3
"""Temperature rise of the console-to-motor 2 A pass-through copper.

    python3 tools/pass_through.py      # print the table; exit 1 if a limit is exceeded

Each +8 V and GND contact pair (J1/J2 pins 1+7 GND, 2+8 +8V_RAW) carries
the treadmill's console current, PASS_CURRENT_A in total.  On each jack a
contact's path is: the pad, a pad-wide F.Cu stub, one PASS_VIA through
via, then the In1 GND plane or the In2 +8V_RAW island.  Two cases:

- shared: both contacts of a pair good, half the current each;
- one contact: one plug contact of the pair high-resistance, so the other
  carries all of it (Rev E lists this harness case, RJ45_SINGLE_OPEN_2A,
  as unsupported; it is checked here for the copper only).

Rise is the IPC-2221B conductor formula, I = k * dT^0.44 * A^0.725 (A in
mil^2, k = 0.048 external), applied to the via barrel and the stub.  That
formula is the conservative envelope IPC-2152 replaced: a 1.6 mm barrel
and a sub-millimetre stub, both tied into planes, run cooler than the
long isolated conductor it describes.  Barrel plating is Rev E's JLC
assumption (Esp32Tap tools/power_intent.py VIA_BARREL_ASSUMPTION).
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gen_footprints import coupler_design  # noqa: E402
import layout  # noqa: E402

DESIGN = coupler_design()
REV_E_POWER = DESIGN._load("esp32tap_rev_e_power_intent", DESIGN.REV_E_ROOT / "tools" / "power_intent.py")

PASS_CURRENT_A = 2.0
PLATING_UM = REV_E_POWER.VIA_BARREL_ASSUMPTION["plating_thickness_um"]
OUTER_COPPER_UM = 35.0  # 1 oz finished outer copper (JLC04161H-7628)
IPC2221_K_EXTERNAL = 0.048
MM2_TO_MIL2 = 1 / (0.0254**2)
# Limits: the shared case is the normal operating point; the one-contact
# case is a fault the copper must survive without damage.
SHARED_LIMIT_C = 10.0
ONE_CONTACT_LIMIT_C = 20.0
# The 1.27 mm-pitch contact pads are 0.64 mm wide; the stub is as wide.
STUB_WIDTH_MM = 0.64


def rise_c(current_a: float, area_mm2: float, k: float = IPC2221_K_EXTERNAL) -> float:
    """IPC-2221B: temperature rise of a conductor of this cross-section."""
    return (current_a / (k * (area_mm2 * MM2_TO_MIL2) ** 0.725)) ** (1 / 0.44)


def barrel_area_mm2(drill_mm: float, plating_um: float = PLATING_UM) -> float:
    """Copper annulus of a plated hole: finished drill, plating on the wall."""
    t = plating_um / 1000
    return math.pi * (drill_mm + t) * t


def stub_area_mm2(width_mm: float = STUB_WIDTH_MM, copper_um: float = OUTER_COPPER_UM) -> float:
    return width_mm * copper_um / 1000


def table() -> dict[str, dict[str, float]]:
    drill = layout.PASS_VIA[1]
    out = {}
    for case, current in (("shared", PASS_CURRENT_A / 2), ("one_contact", PASS_CURRENT_A)):
        out[case] = {
            "current_a": current,
            "via_rise_c": round(rise_c(current, barrel_area_mm2(drill)), 1),
            "stub_rise_c": round(rise_c(current, stub_area_mm2()), 1),
        }
    return out


def failures() -> list[str]:
    found = []
    for case, limit in (("shared", SHARED_LIMIT_C), ("one_contact", ONE_CONTACT_LIMIT_C)):
        for part in ("via_rise_c", "stub_rise_c"):
            value = table()[case][part]
            if value > limit:
                found.append(f"{case} {part} {value} C > {limit} C")
    return found


def main() -> int:
    drill = layout.PASS_VIA[1]
    print(f"pass via {layout.PASS_VIA[0]}/{drill} mm, {PLATING_UM:.0f} um plating: barrel {barrel_area_mm2(drill):.4f} mm^2; "
          f"stub {STUB_WIDTH_MM} mm x {OUTER_COPPER_UM:.0f} um: {stub_area_mm2():.4f} mm^2")
    for case, row in table().items():
        print(f"  {case:12} {row['current_a']:.1f} A: via +{row['via_rise_c']} C, stub +{row['stub_rise_c']} C")
    problems = failures()
    print("FAIL: " + "; ".join(problems) if problems else
          f"PASS: shared <= {SHARED_LIMIT_C:.0f} C, one contact <= {ONE_CONTACT_LIMIT_C:.0f} C")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
