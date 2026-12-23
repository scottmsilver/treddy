#!/usr/bin/env python3
"""Temperature rise of the console-to-motor 2 A pass-through copper (Rev I).

    python3 tools/pass_through.py [--board PATH]

Each +8 V and GND contact pair (J1/J2 pins 1+7 GND, 2+8 +8V_RAW) carries the
treadmill's console current, PASS_CURRENT_A in total.  The jacks are in line
on a 4-layer JLC04161H-7628 (1.6 mm, Green HASL, 1 oz outer / 0.5 oz inner) board,
so the path is: a jack pad, a pad-wide F.Cu stub (1 oz), one PASS_VIA
(0.70/0.40 mm) through via placed clear of the pad's mask dam, then:
  - +8V_RAW band on B.Cu (1 oz = 35 um external copper, k = 0.048),
  - GND plane on In1.Cu (0.5 oz = 15.2 um internal copper, k = 0.024),
and the same again at the other jack.  Checks:
  1. via and stub, shared (1 A each) and one-contact fault (2 A);
  2. B.Cu +8V_RAW band narrowest cross-section (1 oz external <= +10 C);
  3. In1.Cu GND return plane narrowest cross-section (0.5 oz internal <= +10 C).
"""

from __future__ import annotations

import argparse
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
OUTER_COPPER_UM = layout.OUTER_COPPER_UM  # 1 oz finished outer copper (F.Cu / B.Cu)
IPC2221_K_EXTERNAL = 0.048
IPC2221_K_INTERNAL = 0.024
INNER_COPPER_UM = layout.INNER_COPPER_UM  # JLC04161H-7628 0.5 oz default = 15.2 um
INNER_COPPER_1OZ_UM = 35.0
PLANE_VIA_CLEARANCE_MM = 0.2  # the zones' clearance around a foreign via (gen_pcb.add_zone)
BAND_LIMIT_C = 10.0
PCBNEW_PYTHON = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")
BOARD = DESIGN.ROOT / "kicad" / f"{layout.NAME}.kicad_pcb"
MM2_TO_MIL2 = 1 / (0.0254**2)
RHO_CU_OHM_MM = 1.724e-5  # annealed copper resistivity at 20 C (IACS)
# Limits: the shared case is the normal operating point; the one-contact
# case is a fault the copper must survive without damage.
SHARED_LIMIT_C = 10.0
ONE_CONTACT_LIMIT_C = 20.0
# The MJ56881 contact pads are 0.70 mm wide at 1.02 mm pitch; the stub is as wide.
STUB_WIDTH_MM = 0.70
RAW_LAYER = layout.PLANE_NETS["+8V_RAW"]
GND_LAYER = layout.PLANE_NETS["GND"]
RAW_IS_EXTERNAL = RAW_LAYER in ("F.Cu", "B.Cu")
RAW_K = IPC2221_K_EXTERNAL if RAW_IS_EXTERNAL else IPC2221_K_INTERNAL


def rise_c(current_a: float, area_mm2: float, k: float = IPC2221_K_EXTERNAL) -> float:
    """IPC-2221B: temperature rise of a conductor of this cross-section."""
    return (current_a / (k * (area_mm2 * MM2_TO_MIL2) ** 0.725)) ** (1 / 0.44)


def barrel_area_mm2(drill_mm: float, plating_um: float = PLATING_UM) -> float:
    """Copper annulus of a plated hole: finished drill, plating on the wall."""
    t = plating_um / 1000
    return math.pi * (drill_mm + t) * t


def stub_area_mm2(width_mm: float = STUB_WIDTH_MM, copper_um: float = OUTER_COPPER_UM) -> float:
    return width_mm * copper_um / 1000


def via_resistance_mohm(
    drill_mm: float = layout.PASS_VIA[1],
    length_mm: float = layout.BOARD_THICKNESS_MM,
    plating_um: float = PLATING_UM,
) -> float:
    """DC resistance of one plated via barrel at 20 C, in milliohms."""
    return RHO_CU_OHM_MM * length_mm / barrel_area_mm2(drill_mm, plating_um) * 1000


def band_resistance_mohm(
    width_mm: float,
    length_mm: float,
    copper_um: float = INNER_COPPER_UM,
) -> float:
    """DC resistance of a rectangular inner-plane strip at 20 C, in milliohms."""
    return RHO_CU_OHM_MM * length_mm / (width_mm * copper_um / 1000) * 1000


def band_min_width_mm(
    limit_c: float = BAND_LIMIT_C,
    current_a: float = PASS_CURRENT_A,
    copper_um: float = OUTER_COPPER_UM if RAW_IS_EXTERNAL else INNER_COPPER_UM,
    k: float = RAW_K,
) -> float:
    """Minimum unblocked conductor width needed to keep IPC-2221B rise <= limit_c."""
    area_mil2 = (current_a / (k * (limit_c**0.44))) ** (1 / 0.725)
    area_mm2 = area_mil2 / MM2_TO_MIL2
    return area_mm2 / (copper_um / 1000)


def _inspect_board(board_path: Path) -> dict:
    done = subprocess.run([PCBNEW_PYTHON, str(HERE / "inspect_pcb.py"), str(board_path)], capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def _narrowest_span(
    board: dict,
    net: str,
    layer: str,
    y0: float,
    y1: float,
    x0: float | None = None,
    x1: float | None = None,
) -> dict[str, float]:
    """Narrowest copper width across Y in [y0, y1] between [x0, x1] (defaults to J1..J2 pass vias)."""
    if x0 is None:
        x0 = layout.J1_VIA_X
    if x1 is None:
        if board.get("outline"):
            board_w = board["outline"][2] - board["outline"][0]
            x1 = round(board_w - (layout.BOARD_W - layout.J2_VIA_X), 3)
        else:
            x1 = layout.J2_VIA_X
    holes = [(v["x"], v["y"], v["diameter"] / 2 + PLANE_VIA_CLEARANCE_MM) for v in board["vias"] if v["net"] != net]
    # Interior same-net vias connect solidly to the zone, so only their drill removes copper.
    holes += [(v["x"], v["y"], v["drill"] / 2) for v in board["vias"]
              if v["net"] == net and x0 + 0.1 < v["x"] < x1 - 0.1]
    holes += [((p["rect"][0] + p["rect"][2]) / 2, (p["rect"][1] + p["rect"][3]) / 2,
               (p["rect"][2] - p["rect"][0]) / 2 + (PLANE_VIA_CLEARANCE_MM if p.get("npth", True)
                                                     else max(PLANE_VIA_CLEARANCE_MM, layout.JLC_PTH_CLEARANCE)))
              for p in board["pads"] if not p["smd"]]
    # Subtract foreign-net copper features on the target layer (e.g. routed tracks or B.Cu test pads).
    rects: list[tuple[float, float, float, float]] = []
    for p in board["pads"]:
        if p["smd"] and p["net"] != net and layer in p["layers"]:
            r = p["rect"]
            rects.append((r[0] - PLANE_VIA_CLEARANCE_MM, r[1] - PLANE_VIA_CLEARANCE_MM,
                          r[2] + PLANE_VIA_CLEARANCE_MM, r[3] + PLANE_VIA_CLEARANCE_MM))
    segs = [
        s for s in board.get("segments", [])
        if s[1] == layer and s[0] != net
    ]
    worst, worst_x = y1 - y0, x0
    steps = int((x1 - x0) / 0.05)
    for i in range(steps + 1):
        x = x0 + i * 0.05
        spans = []
        for hx, hy, r in holes:
            if abs(hx - x) < r:
                half = math.sqrt(r * r - (hx - x) ** 2)
                spans.append((max(y0, hy - half), min(y1, hy + half)))
        for rx0, ry0, rx1, ry1 in rects:
            if rx0 <= x <= rx1:
                spans.append((max(y0, ry0), min(y1, ry1)))
        for _snet, _slayer, sw, ax, ay, bx, by in segs:
            clr = sw / 2 + PLANE_VIA_CLEARANCE_MM
            if min(ax, bx) - clr <= x <= max(ax, bx) + clr:
                if abs(bx - ax) < 1e-6:
                    spans.append((max(y0, min(ay, by) - clr), min(y1, max(ay, by) + clr)))
                else:
                    t = max(0.0, min(1.0, (x - ax) / (bx - ax)))
                    sy = ay + t * (by - ay)
                    half_y = clr * math.hypot(bx - ax, by - ay) / max(abs(bx - ax), 1e-6)
                    spans.append((max(y0, sy - min(half_y, clr + 0.5)), min(y1, sy + min(half_y, clr + 0.5))))
        blocked, end = 0.0, y0
        for a, b in sorted(s for s in spans if s[1] > s[0]):
            blocked += max(0.0, b - max(a, end))
            end = max(end, b)
        free = (y1 - y0) - blocked
        if free < worst:
            worst, worst_x = free, x
    return {"nominal_mm": round(y1 - y0, 3), "narrowest_mm": round(worst, 3), "at_x_mm": round(worst_x, 2),
            "length_mm": round(x1 - x0, 2)}


def band_width_mm(board: dict | None = None, board_path: Path = BOARD) -> dict[str, float]:
    """Narrowest copper width of the +8V_RAW band between the feeder bars."""
    if board is None:
        board = _inspect_board(board_path)
    board_w = (board["outline"][2] - board["outline"][0]) if board.get("outline") else layout.BOARD_W
    x0 = round(layout.J1_VIA_X + layout.RAW_FEED_INSET, 3)
    x1 = round(board_w - (layout.BOARD_W - layout.J2_VIA_X) - layout.RAW_FEED_INSET, 3)
    return _narrowest_span(board, "+8V_RAW", RAW_LAYER, layout.ISLAND_Y0, layout.ISLAND_Y1, x0=x0, x1=x1)


def gnd_plane_width_mm(board: dict | None = None, board_path: Path = BOARD) -> dict[str, float]:
    """Narrowest copper width of the In1.Cu GND return plane between the jacks' vias."""
    if board is None:
        board = _inspect_board(board_path)
    board_h = (board["outline"][3] - board["outline"][1]) if board.get("outline") else layout.BOARD_H
    return _narrowest_span(board, "GND", GND_LAYER, layout.PLANE_MARGIN, board_h - layout.PLANE_MARGIN)


def band_rise_c(
    width_mm: float,
    current_a: float = PASS_CURRENT_A,
    copper_um: float = OUTER_COPPER_UM if RAW_IS_EXTERNAL else INNER_COPPER_UM,
    k: float = RAW_K,
) -> float:
    return rise_c(current_a, width_mm * copper_um / 1000, k)


def gnd_plane_rise_c(width_mm: float, current_a: float = PASS_CURRENT_A, copper_um: float = INNER_COPPER_UM) -> float:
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


def failures(board: dict | None = None, board_path: Path = BOARD, copper_um: float = INNER_COPPER_UM) -> list[str]:
    if board is None:
        board = _inspect_board(board_path)
    found = []
    band = band_width_mm(board=board, board_path=board_path)
    raw_um = OUTER_COPPER_UM if RAW_IS_EXTERNAL else copper_um
    rise = band_rise_c(band["narrowest_mm"], copper_um=raw_um)
    if rise > BAND_LIMIT_C:
        found.append(f"+8V_RAW band on {RAW_LAYER} {band['narrowest_mm']} mm at X={band['at_x_mm']} ({raw_um:g} um): "
                     f"+{rise:.1f} C > {BAND_LIMIT_C} C")
    gnd = gnd_plane_width_mm(board=board, board_path=board_path)
    gnd_rise = gnd_plane_rise_c(gnd["narrowest_mm"], copper_um=copper_um)
    if gnd_rise > BAND_LIMIT_C:
        found.append(f"GND plane on {GND_LAYER} {gnd['narrowest_mm']} mm at X={gnd['at_x_mm']} ({copper_um:g} um): "
                     f"+{gnd_rise:.1f} C > {BAND_LIMIT_C} C")
    for case, limit in (("shared", SHARED_LIMIT_C), ("one_contact", ONE_CONTACT_LIMIT_C)):
        for part in ("via_rise_c", "stub_rise_c"):
            value = table()[case][part]
            if value > limit:
                found.append(f"{case} {part} {value} C > {limit} C")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", type=Path, default=BOARD, help="KiCad PCB to inspect (default: kicad/Treddy.kicad_pcb)")
    parser.add_argument("--inner-um", type=float, default=INNER_COPPER_UM,
                        help=f"inner-layer copper thickness in um (default: {INNER_COPPER_UM:g})")
    args = parser.parse_args(argv)

    drill = layout.PASS_VIA[1]
    r_via_full = via_resistance_mohm(drill, layout.BOARD_THICKNESS_MM)
    print(f"pass via {layout.PASS_VIA[0]}/{drill} mm, {PLATING_UM:.0f} um plating, {layout.BOARD_THICKNESS_MM:g} mm board: "
          f"barrel {barrel_area_mm2(drill):.4f} mm^2 ({r_via_full:.2f} mOhm full barrel); "
          f"stub {STUB_WIDTH_MM} mm x {OUTER_COPPER_UM:.0f} um: {stub_area_mm2():.4f} mm^2")
    for case, row in table().items():
        print(f"  {case:12} {row['current_a']:.1f} A: via +{row['via_rise_c']} C, stub +{row['stub_rise_c']} C")
    board = _inspect_board(args.board)
    band = band_width_mm(board=board)
    narrow = band["narrowest_mm"]
    nom = band["nominal_mm"]
    length = band["length_mm"]
    raw_um = OUTER_COPPER_UM if RAW_IS_EXTERNAL else args.inner_um
    min_w = band_min_width_mm(copper_um=raw_um)
    print(f"  +8V_RAW band on {RAW_LAYER} ({args.board.name}), {length} mm between the jacks' vias: "
          f"{nom} mm wide, {narrow} mm at its narrowest (X={band['at_x_mm']}), {raw_um:g} um copper: "
          f"{PASS_CURRENT_A:.0f} A -> +{band_rise_c(narrow, copper_um=raw_um):.1f} C "
          f"(unperforated: +{band_rise_c(nom, copper_um=raw_um):.1f} C; "
          f"min width for +{BAND_LIMIT_C:.0f} C: {min_w:.3f} mm, margin {narrow - min_w:+.3f} mm; "
          f"nom R {band_resistance_mohm(nom, length, raw_um):.2f} mOhm)")
    gnd = gnd_plane_width_mm(board=board)
    gnd_min_w = band_min_width_mm(copper_um=args.inner_um, k=IPC2221_K_INTERNAL)
    print(f"  GND plane on {GND_LAYER} ({args.board.name}), {gnd['length_mm']} mm between the jacks' vias: "
          f"{gnd['nominal_mm']} mm wide, {gnd['narrowest_mm']} mm at its narrowest (X={gnd['at_x_mm']}), {args.inner_um:g} um inner copper: "
          f"{PASS_CURRENT_A:.0f} A -> +{gnd_plane_rise_c(gnd['narrowest_mm'], copper_um=args.inner_um):.1f} C "
          f"(min width for +{BAND_LIMIT_C:.0f} C: {gnd_min_w:.3f} mm, margin {gnd['narrowest_mm'] - gnd_min_w:+.3f} mm; "
          f"nom R {band_resistance_mohm(gnd['nominal_mm'], gnd['length_mm'], args.inner_um):.2f} mOhm)")
    problems = failures(board=board, copper_um=args.inner_um)
    print("FAIL: " + "; ".join(problems) if problems else
          f"PASS: shared <= {SHARED_LIMIT_C:.0f} C, one contact <= {ONE_CONTACT_LIMIT_C:.0f} C, band <= {BAND_LIMIT_C:.0f} C")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
