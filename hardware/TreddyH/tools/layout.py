"""Treddy (Rev H, 6-layer POFV) board layout data: outline, rules, planes, placement, labels.

Pure data, no KiCad import, so tests and exporters can read it with any
python.  tools/gen_pcb.py turns it into the board.

The board is one RJ45 jack wide and the jacks are in line: J1 (CONSOLE) opens
off the X=0 short edge, J2 (MOTOR) off the X=BOARD_W edge, K1 sits between
them on top, U1 is under J1 and J3 (USB-C) is on the bottom overhanging 1.40 mm
off the Y=BOARD_H long edge so all three connectors sit flush with the case walls.
"""

from __future__ import annotations

import os
from pathlib import Path

NAME = "Treddy"
REVISION = "H"
COPPER_LAYERS = 6
BOARD_THICKNESS_MM = 1.2
POFV = True

# --- Board -------------------------------------------------------------------
# X is the length (the dimension the length search shortens), Y the width.
# TREDDY_BOARD_L overrides the length for that search only; right-end parts use
# R(...) from the J2 edge and middle parts shift smoothly via S(...).
BOARD_L_FINAL = 52.0
BOARD_W = float(os.environ.get("TREDDY_BOARD_L", BOARD_L_FINAL))
BOARD_H = 16.2
YC = BOARD_H / 2
EDGE_CLEARANCE = 0.3
HOLE_CLEARANCE = 0.20

# JLCPCB 6-layer capability (https://jlcpcb.com/capabilities/pcb-capabilities):
# track/space 0.09/0.09 mm; POFV (epoxy-filled, copper-capped via-in-pad) is
# included free on 6+ layers for 0.15-0.55 mm vias with ENIG finish; min drill
# 0.15 mm (0.20 mm preferred), pad >= drill + 0.15 mm (0.075 mm annular ring);
# PTH to track 0.28 mm; copper to routed edge 0.2 mm.
JLC_MIN_TRACK = 0.10
JLC_MIN_CLEARANCE = 0.10
JLC_MIN_VIA_DRILL = 0.20
JLC_MIN_VIA_DIAMETER = 0.35
JLC_MIN_ANNULAR = 0.075
JLC_PTH_CLEARANCE = 0.28
# JLC silkscreen: line width >= 0.15 mm, character height 40 mil (1.0 mm),
# pad to silkscreen 0.15 mm.
JLC_MIN_SILK_LINE = 0.15
JLC_MIN_SILK_HEIGHT = 1.0
SILK_CLEARANCE = 0.15  # silk to pad / mask opening / hole

# name: (track, clearance, via diameter, via drill)
NETCLASSES = {
    "Default": (0.15, 0.10, 0.40, 0.20),
    "Power": (0.30, 0.15, 0.45, 0.25),
    # The TPS62933's SOT-583 pins are 0.30 mm wide at 0.50 mm pitch: a 0.40 mm
    # track cannot reach pin 3 and keep 0.15 mm from pins 2 and 4, so VIN is 0.30 mm.
    "Vin": (0.30, 0.15, 0.45, 0.25),
    "Plane": (0.25, 0.10, 0.40, 0.20),
}
POWER_NETS = ("+8V_F", "SW_NODE", "BST", "+5V_RLY", "RELAY_SW", "RELAY_RTN", "VBUS")
# 6-layer stackup (JLC061211-7628: 1.202 mm nominal, 1 oz / 30 um finished inner copper):
#   F.Cu / In1.Cu (PWR: +3V3, +8V_RAW band) / In2.Cu (Sig) / In3.Cu (Sig) / In4.Cu (solid GND) / B.Cu
PLANE_NETS = {"GND": "In4.Cu", "+3V3": "In1.Cu", "+8V_RAW": "In1.Cu"}
ROUTE_LAYERS = ("F.Cu", "In2.Cu", "In3.Cu", "B.Cu")
PLANE_MARGIN = 0.3  # planes and pours stop this far inside the board edge
BOARD_AREA = (PLANE_MARGIN, PLANE_MARGIN, BOARD_W - PLANE_MARGIN, BOARD_H - PLANE_MARGIN)

# --- The 2 A pass-through ------------------------------------------------------
# One 0.7/0.4 mm POFV via per +8 V and GND jack pin: inside or at the inner
# end of J1's pads (under the jack and under U1's pad-free centre), and at
# J2's pads.  GND returns on the In4 plane; +8 V runs on an In1 island, a
# band down the middle of the board with a bump to reach each jack's off-band
# pin.  +3V3 owns the rest of In1.
PASS_VIA = (0.70, 0.40)
# JLC06121H-3313 default inner copper is 0.5 oz (15.2 um), which fails +10 C at 2 A;
# 1 oz inner copper (JLC061211-7628, 30 um finished / 35 um 1 oz model) passes (+5.3 C / +4.1 C; tools/pass_through.py).
INNER_COPPER_UM = 35.0
INNER_COPPER_DEFAULT_UM = 15.2
J1_VIA_X = 11.20
J2_VIA_X = round(BOARD_W - 10.35, 3)
PASS_PINS = {"1": "GND", "2": "+8V_RAW", "7": "GND", "8": "+8V_RAW"}
ISLAND_X0, ISLAND_X1 = 10.50, round(BOARD_W - 9.75, 3)
ISLAND_Y0, ISLAND_Y1 = 4.90, 11.30
RAW_ISLAND_RECTS = [
    (ISLAND_X0, ISLAND_Y0, ISLAND_X1, ISLAND_Y1),
    (ISLAND_X0, 3.90, 11.90, ISLAND_Y1),  # J1 pin 8 (overlaps the band)
    (round(BOARD_W - 12.50, 3), ISLAND_Y0, ISLAND_X1, 12.30),  # J2 pin 8 & F1-1 (overlaps the band)
]
RAW_ISLAND = [
    (ISLAND_X0, 3.90), (11.90, 3.90), (11.90, ISLAND_Y0), (ISLAND_X1, ISLAND_Y0),
    (ISLAND_X1, 12.30), (round(BOARD_W - 12.50, 3), 12.30), (round(BOARD_W - 12.50, 3), ISLAND_Y1),
    (ISLAND_X0, ISLAND_Y1),
]  # fmt: skip
PLANE_AREAS = {"+8V_RAW": RAW_ISLAND_RECTS}

STITCH_PITCH, STITCH_MARGIN, STITCH_GAP = 1.5, 1.0, 1.2
STITCH_PITCH_IN_BAND = 3.0  # over the +8V_RAW band: every GND via there punches a hole in it
GND_TIE_VIA = (0.40, 0.20)  # POFV via-in-pad (0.10 mm annular keeps >= 0.20 mm hole_clearance)
DRC_MARGIN = 0.02
GROUND_TIE_CLEARANCE = 0.12
JUMPER_WIDTH, JUMPER_CLEARANCE, JUMPER_GRID = 0.15, 0.11, 0.05
ROUTER_MARGIN = 0.01  # clearance the router is asked for beyond DRC's
# Retained for compatibility when POFV is False; unused when POFV is True.
VIA_PAD_GAP = 0.15
VIA_PAD_GAP_FLOOR = 0.10
MAX_FLOOR_VIAS = 5
VIA_DAM_KEEPOUTS = False
VIA_DAM_KEEPOUT = float(os.environ.get("TREDDY_DAM_KEEPOUT", 0.045))
REPAIR_VIA_GROW = float(os.environ.get("TREDDY_REPAIR_GROW", 0.0))
REPAIR_ROUNDS = int(os.environ.get("TREDDY_REPAIR_ROUNDS", 1))
GND_VIA_PADS = {
    ("U1", "61"), ("C1", None), ("C2", None), ("C6", None), ("D3", None),
    ("C8", None), ("C9", None), ("C16", None), ("C15", None), ("U5", None), ("K1", None),
}  # fmt: skip
GND_TIE_PADS: set[tuple[str, str]] = set()
USB_GROUND_FIRST = True
GROUND_ROUNDS = int(os.environ.get("TREDDY_GROUND_ROUNDS", 1))
GND_FIRST = True
POUR_CLEARANCE, POUR_MIN_WIDTH = 0.12, 0.12
KEEPOUT_GROW = 0.16
REUSE_REACH = float(os.environ.get("TREDDY_REUSE_REACH", 1.6))

# --- Placement ---------------------------------------------------------------
# ref: (x, y, orientation, side).  Coordinates are mm from the top-left board
# corner, seen from the top, also for bottom parts.  Orientation is KiCad
# degrees, or for two-pad parts the compass direction of pad 1 (N = -Y).
PLACE: dict[str, tuple[float, float, object, str]] = {}


class _Anchored(float):
    """An X measured from the J2 end: it moves with the edge, S() leaves it alone."""


def R(d: float) -> float:
    """X of a point d mm from the J2 (X = BOARD_W) edge."""
    return _Anchored(round(BOARD_W - d, 3))


# Floor plan drawn at 48.0 mm.  Left-zone parts stay fixed; right-zone parts
# use R(...) from the J2 end; middle-zone parts shift by half of (BOARD_W - 48.0).
DRAWN_L = 48.0
STEP_X = {"F": 16.5, "B": 17.9}
UNSTRETCHED = ("U1", "J1", "C8", "C9", "R7", "R8", "R32", "D5", "D7", "R23", "C20", "U7", "R35", "C22")


def S(x: float, side: str = "F") -> float:
    if isinstance(x, _Anchored) or x <= STEP_X[side]:
        return float(x)
    return round(x + 0.5 * (BOARD_W - DRAWN_L), 3)


def _place(side: str, **parts: tuple[float, float, object]) -> None:
    for ref, (x, y, orientation) in parts.items():
        if ref in PLACE:
            raise ValueError(f"{ref} placed twice")
        PLACE[ref] = (round(float(x) if ref in UNSTRETCHED else S(x, side), 3), round(y, 3), orientation, side)


# Flush RJ45 & USB-C mouths: wall (1.2 mm) + gap (0.2 mm) = 1.40 mm overhang past
# short edges (J1/J2 -> origin 8.02 mm from end) and Y = BOARD_H edge (J3 -> front pads 0.45 mm inside).
JACK_X = 8.02
K1_X = 22.65
J3_X = 25.65
J3_OVERHANG = 1.40
J3_Y = round(BOARD_H + J3_OVERHANG - 3.675, 3)  # shell front overhangs 1.40 mm flush with outer Y=BOARD_H wall

_place(
    "F",
    J1=(JACK_X, YC, 270),
    J2=(R(JACK_X), YC, 90),
    K1=(K1_X, 5.65, 0),
    # bus ESD and tap pull-up beside J1's pins (leave X=13.6..15.0 open at Y=4.2..11.5 for CONSOLE)
    R32=(12.8, 1.0, "E"),
    R23=(14.4, 1.3, "S"),
    C20=(15.5, 1.3, "N"),
    D5=(16.5, 6.45, "W"),
    D7=(16.5, 9.75, "W"),
    # south strip: transmit buffer, liveness pump, pull-ups/downs
    U7=(13.3, 13.65, 0),
    R35=(12.7, 15.4, "W"),
    C22=(14.7, 15.4, "W"),
    C21=(16.4, 11.8, "W"),
    R6=(16.4, 13.0, "W"),
    R28=(16.4, 14.2, "E"),
    C23=(18.6, 11.8, "E"),
    R34=(18.6, 13.0, "E"),
    D8=(19.7, 14.9, 180),
    Q3=(23.3, 13.9, 0),
    R26=(25.8, 12.85, "S"),
    R25=(26.95, 12.85, "S"),
    R21=(28.10, 12.85, "S"),
    R22=(29.80, 12.85, "N"),
    C16=(26.9, 14.8, "E"),
    # east of K1: gates, relay drive, LDO, LEDs, motor ESD
    U6=(29.05, 3.2, 90),
    Q1=(28.9, 6.8, 180),
    R9=(28.4, 8.5, "E"),
    R27=(29.9, 9.9, "N"),
    R24=(31.0, 9.9, "N"),
    D4=(31.45, 1.96, "N"),
    R10=(31.45, 4.6, "N"),
    U5=(R(13.8), 14.1, 0),
    C15=(R(16.6), 14.8, "S"),
    # LEDs: inline horizontally parallel to the north edge (Y = 2.10, 3.00 mm pitch), clear of J2 pins and Y=0 pocket
    R11=(R(16.5), 0.90, "W"),
    LED1=(R(16.5), 2.10, "E"),
    R12=(R(13.5), 0.90, "W"),
    LED2=(R(13.5), 2.10, "E"),
    D6=(31.45, 7.0, "N"),
    # test pads on F.Cu (0.8 x 0.8 mm pads, 1.19 x 1.19 mm courtyards, with label room)
    TP1=(16.8, 5.0, 0),
    TP12=(29.7, 15.1, 0),
)
_place(
    "B",
    U1=(7.75, YC, 180),
    J3=(J3_X, J3_Y, 180),
    # module decoupling & bus-tap series resistors at U1's east edge
    C8=(16.6, 2.5, "N"),
    C9=(16.8, 4.6, "W"),
    R7=(16.8, 11.3, "E"),
    R8=(16.8, 12.5, "E"),
    # buttons (under floor holes), their RC and boot pull-up
    SW1=(21.5, 2.0, "W"),
    SW2=(26.5, 2.0, "W"),
    R31=(19.95, 4.4, "E"),
    R13=(22.0, 4.4, "E"),
    C10=(24.1, 4.4, "W"),
    # USB: VBUS sense, series resistors, ESD array, CC pull-downs
    R29=(26.2, 4.4, "W"),
    C11=(28.2, 4.4, "W"),
    R30=(30.2, 4.4, "E"),
    C13=(19.95, 5.7, "E"),
    C14=(19.95, 6.8, "E"),
    R15=(22.0, 5.7, "E"),
    R16=(22.0, 6.8, "E"),
    U3=(24.6, 6.25, 180),
    R4=(26.9, 6.3, "S"),
    R5=(27.95, 6.3, "S"),
    Q2=(30.0, 6.5, 0),
    # test pads on B.Cu (0.8 x 0.8 mm pads, arranged in clean aligned columns)
    TP2=(R(19.6), 2.95, 0),
    TP3=(R(16.9), 15.20, 0),
    TP4=(R(16.9), 8.40, 0),
    TP5=(R(11.8), 15.20, 0),
    TP6=(R(16.9), 4.60, 0),
    TP7=(R(16.9), 13.40, 0),
    TP8=(17.35, 6.20, 0),
    TP9=(R(16.9), 10.00, 0),
    TP10=(R(16.9), 11.60, 0),
    TP11=(17.35, 13.90, 0),
    TP13=(17.35, 9.60, 0),
    # supervisor, under J2 (clear of J2's pegs at R(9.07), Y=2.50 / 13.70)
    U4=(R(12.5), 2.1, 180),
    R20=(R(12.2), 4.6, "E"),
    R19=(R(12.2), 5.9, "W"),
    C19=(R(12.2), 7.2, "E"),
    R18=(R(9.2), 0.9, "W"),
    R33=(R(7.0), 0.9, "E"),
    C18=(R(6.4), 2.2, "W"),
    C17=(R(6.4), 4.5, "W"),
    R17=(R(6.4), 5.6, "E"),
    # power entry and buck, under J2 (clear of J2's pegs at R(9.07), Y=2.50 / 13.70)
    F1=(R(10.2), 11.7, "W"),
    D1=(R(5.5), 11.7, "E"),
    D3=(R(1.8), 13.0, "N"),
    C1=(R(5.5), 14.6, "W"),
    C2=(R(9.3), 7.6, "S"),
    C4=(R(7.6), 7.9, "N"),
    U2=(R(5.5), 7.7, 0),
    L1=(R(2.2), 6.0, "W"),
    C5=(R(3.1), 8.5, "W"),
    C24=(R(3.1), 9.6, "W"),
    R2=(R(5.5), 9.7, "E"),
    R1=(R(1.3), 9.2, "N"),
    C6=(R(3.0), 2.7, "E"),
)
COMPASS = {"E": (1, 0), "W": (-1, 0), "N": (0, -1), "S": (0, 1)}

# Fiducials (0.5 mm copper, 1 mm mask opening): asymmetric per side.
FIDUCIAL = ("Fiducial", "Fiducial_0.5mm_Mask1mm")
FIDUCIAL_KEEPOUT = 0.85
FIDUCIALS = {
    "FID1": (12.5, 2.5, "F"),
    "FID2": (R(17.1), 11.4, "F"),
    "FID3": (20.5, 11.9, "F"),
    "FID4": (R(9.2), 4.7, "B"),
    "FID5": (R(10.6), 13.7, "B"),
    "FID6": (R(16.5), 6.5, "B"),
}
FIDUCIALS = {name: (round(float(x), 3) if isinstance(x, _Anchored) else S(x, side), y, side) for name, (x, y, side) in FIDUCIALS.items()}
NUDGE_FINAL = 0
NUDGE = int(os.environ.get("TREDDY_NUDGE", NUDGE_FINAL))
FIDUCIALS["FID1"] = (FIDUCIALS["FID1"][0], round(FIDUCIALS["FID1"][1] + 0.05 * NUDGE, 3), FIDUCIALS["FID1"][2])

# --- Silkscreen ----------------------------------------------------------------
FONT_DIR = Path(__file__).resolve().parents[3] / "kotlin" / "app" / "src" / "main" / "res" / "font"
SILK_FONT = "Quicksand"
SILK_FONT_FILE = "quicksand_bold.ttf"
SILK_SMALL = 1.05
SILK_NAME = 1.15
SILK_DOT = 0.5
SILK_DOT_SMALL = 0.35
BOARD_NAME = "Treddy"

TP_LABEL = {
    "TP1": "TX0", "TP2": "RX0", "TP3": "3V3", "TP4": "GND", "TP5": "VIN", "TP6": "5V",
    "TP7": "TOK", "TP8": "RGT", "TP9": "RSW", "TP10": "TXG", "TP11": "TXD", "TP12": "NC", "TP13": "NO",
}  # fmt: skip
TP_NET = {
    "TP1": "U0TXD", "TP2": "U0RXD", "TP3": "+3V3", "TP4": "GND", "TP5": "VIN", "TP6": "+5V_RLY",
    "TP7": "TREAD_OK", "TP8": "RELAY_GATE", "TP9": "RELAY_SW", "TP10": "TX_GATE", "TP11": "TX_DRV",
    "TP12": "K1_NC_FB", "TP13": "K1_NO_FB",
}  # fmt: skip
TP_LABEL_SIDE = {
    "TP1": "S", "TP2": "E", "TP3": "E", "TP4": "E", "TP5": "E", "TP6": "E",
    "TP7": "E", "TP8": "E", "TP9": "E", "TP10": "E", "TP11": "E", "TP12": "N", "TP13": "E",
}  # fmt: skip
LABELS = (
    [(TP_LABEL[ref], ref, SILK_SMALL, None, tuple(dict.fromkeys((TP_LABEL_SIDE.get(ref, "E"), "E", "W", "N", "S")))) for ref in TP_LABEL]
    + [("PWR", (R(14.0), 3.35), SILK_SMALL, "F", (0, 90)), ("STA", (R(16.5), 4.65), SILK_SMALL, "F", (0, 90))]
    + [("CONSOLE", (14.4, 8.10), SILK_SMALL, "F", (90, 0)), ("MOTOR", (R(14.4), 8.10), SILK_SMALL, "F", (90, 0))]
    + [(BOARD_NAME, (16.70, 3.45), SILK_NAME, "F", (0, 90)), ("Rev " + REVISION, (16.8, 8.10), SILK_SMALL, "F", (0, 90))]
    + [("RST", (19.2, 1.60), SILK_SMALL, "B", (0, 90)), ("BOOT", (33.1, 1.60), SILK_SMALL, "B", (0, 90))]
    + [("USB", "J3", SILK_SMALL, "B", (0, 90))]
)
LABELS = [(text, (float(a[0]), a[1]) if isinstance(a, tuple) else a, size, side, rot) for text, a, size, side, rot in LABELS]
PIN1_DOTS_OPTIONAL = ("U3", "U6", "U7", "D8", "J1", "J2")
PIN1_DOTS = ("U1", "U2", "U3", "U4", "U5", "U6", "U7", "K1", "J1", "J2", "D1", "D3", "D8", "LED1", "LED2")

RULE_SEVERITIES = {
    "lib_footprint_mismatch": "ignore",
    "lib_footprint_issues": "ignore",
    # J1's plastic pegs sit over U1 (J3's pegs shifted clear of K1's courtyard).
    "npth_inside_courtyard": "ignore",
    # KiCad's stroke-weight test for TrueType text does not track glyph stem width;
    # tests/test_pcb.py measures the plotted glyphs instead.
    "text_thickness": "ignore",
}
NPTH_UNDER_BODY = {("J1", "U1")}
NPTH_COPPER_GAP = 0.25


def net_class(net: str) -> str:
    if net in PLANE_NETS:
        return "Plane"
    if net == "VIN":
        return "Vin"
    if net in POWER_NETS:
        return "Power"
    return "Default"
