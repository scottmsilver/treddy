#!/usr/bin/env python3
"""Temperature rise of the console-to-motor 2 A pass-through copper (Rev G).

    python3 tools/pass_through.py      # print the table; exit 1 if a limit is exceeded

Each +8 V and GND contact pair (J1/J2 pins 1+7 GND, 2+8 +8V_RAW) carries the
treadmill's console current, PASS_CURRENT_A in total.  The jacks are in line,
so the path is: a jack pad, a pad-wide F.Cu stub, one PASS_VIA through via,
then about 30 mm of plane (the In1 GND plane, or the +8V_RAW band on In2),
and the same again at the other jack.  Three things are checked:

- via and stub, shared: both contacts of a pair good, half the current each;
- via and stub, one contact: one plug contact of the pair high-resistance,
  so the other carries all of it (Rev E lists this harness case,
  RJ45_SINGLE_OPEN_2A, as unsupported; it is checked here for the copper
  only.  The MJ56881 is rated 1.5 A per contact, so 2 A through one contact
  is outside the jack's own rating too);
- the In2 +8V_RAW band, which always carries the full current: its
  narrowest cross-section is read from the routed board (the band's width
  less every hole that other nets' vias punch in it at that X, each with
  the plane clearance around it), in the 1 oz inner copper Rev G orders
  (layout.INNER_COPPER_UM; JLC's default 0.5 oz is printed for comparison).

Rise is the IPC-2221B conductor formula, I = k * dT^0.44 * A^0.725 (A in
mil^2, k = 0.048 external, 0.024 internal).  That formula is the
conservative envelope IPC-2152 replaced: a 1.6 mm barrel, a sub-millimetre
stub and a plane band between two solid planes all run cooler than the long
isolated conductor it describes.  Barrel plating is Rev E's JLC assumption
(Esp32Tap tools/power_intent.py VIA_BARREL_ASSUMPTION).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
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
IPC2221_K_INTERNAL = 0.024
INNER_COPPER_UM = layout.INNER_COPPER_UM  # 1 oz inner copper, a fab option (JLC default is 0.5 oz)
PLANE_VIA_CLEARANCE_MM = 0.2  # the zones' clearance around a foreign via (gen_pcb.add_zone)
BAND_LIMIT_C = 10.0
PCBNEW_PYTHON = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")
BOARD = DESIGN.ROOT / "kicad" / f"{layout.NAME}.kicad_pcb"
MM2_TO_MIL2 = 1 / (0.0254**2)
# Limits: the shared case is the normal operating point; the one-contact
# case is a fault the copper must survive without damage.
SHARED_LIMIT_C = 10.0
ONE_CONTACT_LIMIT_C = 20.0
# The MJ56881 contact pads are 0.70 mm wide at 1.02 mm pitch; the stub is as wide.
STUB_WIDTH_MM = 0.70


def rise_c(current_a: float, area_mm2: float, k: float = IPC2221_K_EXTERNAL) -> float:
    """IPC-2221B: temperature rise of a conductor of this cross-section."""
    return (current_a / (k * (area_mm2 * MM2_TO_MIL2) ** 0.725)) ** (1 / 0.44)


def barrel_area_mm2(drill_mm: float, plating_um: float = PLATING_UM) -> float:
    """Copper annulus of a plated hole: finished drill, plating on the wall."""
    t = plating_um / 1000
    return math.pi * (drill_mm + t) * t


def stub_area_mm2(width_mm: float = STUB_WIDTH_MM, copper_um: float = OUTER_COPPER_UM) -> float:
    return width_mm * copper_um / 1000


def band_width_mm(board: dict | None = None) -> dict[str, float]:
    """Narrowest copper width of the In2 +8V_RAW band between the jacks' vias."""
    if board is None:
        done = subprocess.run([PCBNEW_PYTHON, str(HERE / "inspect_pcb.py"), str(BOARD)], capture_output=True, text=True, check=True)
        board = json.loads(done.stdout)
    y0, y1 = layout.ISLAND_Y0, layout.ISLAND_Y1
    x0, x1 = layout.J1_VIA_X, layout.J2_VIA_X
    holes = [(v["x"], v["y"], v["diameter"] / 2 + PLANE_VIA_CLEARANCE_MM) for v in board["vias"] if v["net"] != "+8V_RAW"]
    holes += [((p["rect"][0] + p["rect"][2]) / 2, (p["rect"][1] + p["rect"][3]) / 2,
               (p["rect"][2] - p["rect"][0]) / 2 + PLANE_VIA_CLEARANCE_MM)
              for p in board["pads"] if not p["smd"]]
    worst, worst_x = y1 - y0, x0
    steps = int((x1 - x0) / 0.05)
    for i in range(steps + 1):
        x = x0 + i * 0.05
        spans = []
        for hx, hy, r in holes:
            if abs(hx - x) < r:
                half = math.sqrt(r * r - (hx - x) ** 2)
                spans.append((max(y0, hy - half), min(y1, hy + half)))
        blocked, end = 0.0, y0
        for a, b in sorted(s for s in spans if s[1] > s[0]):
            blocked += max(0.0, b - max(a, end))
            end = max(end, b)
        free = (y1 - y0) - blocked
        if free < worst:
            worst, worst_x = free, x
    return {"nominal_mm": round(y1 - y0, 3), "narrowest_mm": round(worst, 3), "at_x_mm": round(worst_x, 2),
            "length_mm": round(x1 - x0, 2)}


def band_rise_c(width_mm: float, current_a: float = PASS_CURRENT_A, copper_um: float = INNER_COPPER_UM) -> float:
    return rise_c(current_a, width_mm * copper_um / 1000, IPC2221_K_INTERNAL)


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
    band = band_width_mm()
    rise = band_rise_c(band["narrowest_mm"])
    if rise > BAND_LIMIT_C:
        found.append(f"+8V_RAW band {band['narrowest_mm']} mm at X={band['at_x_mm']}: +{rise:.1f} C > {BAND_LIMIT_C} C")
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
    band = band_width_mm()
    print(f"  +8V_RAW band on In2, {band['length_mm']} mm between the jacks' vias: {band['nominal_mm']} mm wide, "
          f"{band['narrowest_mm']} mm at its narrowest (X={band['at_x_mm']}), {INNER_COPPER_UM} um copper: "
          f"{PASS_CURRENT_A:.0f} A -> +{band_rise_c(band['narrowest_mm']):.1f} C (unperforated: +{band_rise_c(band['nominal_mm']):.1f} C; "
          f"in JLC's default {layout.INNER_COPPER_DEFAULT_UM} um inner copper the narrowest section would be "
          f"+{band_rise_c(band['narrowest_mm'], copper_um=layout.INNER_COPPER_DEFAULT_UM):.1f} C)")
    problems = failures()
    print("FAIL: " + "; ".join(problems) if problems else
          f"PASS: shared <= {SHARED_LIMIT_C:.0f} C, one contact <= {ONE_CONTACT_LIMIT_C:.0f} C, band <= {BAND_LIMIT_C:.0f} C")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
