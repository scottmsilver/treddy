"""Treddy (Rev I, 4-layer single-sided F.Cu) board layout data: outline, rules, planes, placement, labels.

Pure data, no KiCad import, so tests and exporters can read it with any
python.  tools/gen_pcb.py turns it into the board.

All 81 populated parts sit on F.Cu for single-sided assembly on JLCPCB
4-layer Green + Lead-Free HASL (1.6 mm, 0.5 oz inner / 1 oz outer Cu).
J1 (CONSOLE), J2 (MOTOR) and J3 (USB-C) sit flush with zero overhang (0.0 mm)
so qty-5 single boards order directly without panelization.  B.Cu carries
zero populated components (only TP1..TP13 test pads) and the unbroken 1 oz
+8V_RAW pass-through rails between J1 and J2.
"""

from __future__ import annotations

import os
from pathlib import Path

NAME = "Treddy"
REVISION = "I"
COPPER_LAYERS = 4
BOARD_THICKNESS_MM = 1.6
POFV = False

# --- Board -------------------------------------------------------------------
BOARD_L_FINAL = 90.0
BOARD_W = float(os.environ.get("TREDDY_BOARD_L", BOARD_L_FINAL))
BOARD_H = 18.2
YC = BOARD_H / 2
EDGE_CLEARANCE = 0.3
HOLE_CLEARANCE = 0.20

# JLCPCB 4-layer capability (Green HASL, 1.6 mm, 0.5 oz inner / 1 oz outer):
# track/space 0.09/0.09 mm; open vias >= 0.30 mm drill / 0.45 mm diameter carry
# no surcharge; PTH to track 0.28 mm; copper to routed edge 0.2 mm; mask dam
# 0.10 mm floor (0.15 mm nominal).
JLC_MIN_TRACK = 0.10
JLC_MIN_CLEARANCE = 0.10
JLC_MIN_VIA_DRILL = 0.30
JLC_MIN_VIA_DIAMETER = 0.45
JLC_MIN_ANNULAR = 0.075
JLC_PTH_CLEARANCE = 0.28
# JLC silkscreen: line width >= 0.15 mm, character height 40 mil (1.0 mm),
# pad to silkscreen 0.15 mm.
JLC_MIN_SILK_LINE = 0.15
JLC_MIN_SILK_HEIGHT = 1.0
SILK_CLEARANCE = 0.15

# name: (track, clearance, via diameter, via drill)
NETCLASSES = {
    "Default": (0.15, 0.10, 0.50, 0.30),
    "Power": (0.30, 0.15, 0.60, 0.30),
    "Vin": (0.30, 0.15, 0.60, 0.30),
    "Plane": (0.25, 0.10, 0.60, 0.30),
}
POWER_NETS = ("+8V_F", "SW_NODE", "BST", "+5V_RLY", "RELAY_SW", "RELAY_RTN", "VBUS")
# 4-layer stackup (JLC04161H-7628, 1.6 mm, Green HASL, 1 oz outer / 0.5 oz inner):
#   F.Cu (1 oz sig/parts) / In1.Cu (0.5 oz GND) / In2.Cu (0.5 oz +3V3) / B.Cu (1 oz sig + +8V_RAW band)
PLANE_NETS = {"GND": "In1.Cu", "+3V3": "In2.Cu", "+8V_RAW": "B.Cu"}
ROUTE_LAYERS = ("F.Cu", "B.Cu")
PLANE_MARGIN = 0.3
BOARD_AREA = (PLANE_MARGIN, PLANE_MARGIN, BOARD_W - PLANE_MARGIN, BOARD_H - PLANE_MARGIN)

# --- The 2 A pass-through ------------------------------------------------------
# Zero-POFV open pass-through vias (0.70/0.40 mm) placed 0.23 mm outside J1/J2
# pad outer edges (safe >= 0.15 mm solder-mask dam), joined to pads by 0.70 mm
# F.Cu stubs.  GND returns on In1.Cu (0.5 oz solid plane); +8V_RAW runs on B.Cu
# (1 oz = 35 um external) with two pre-routed 1.0 mm parallel rails + zone pour.
PASS_VIA = (0.70, 0.40)
OUTER_COPPER_UM = 35.0
INNER_COPPER_UM = 15.2  # 0.5 oz JLC04161H-7628 default (saves inner-Cu surcharge)
INNER_COPPER_DEFAULT_UM = 15.2
J1_VIA_X = 11.05
J2_VIA_X = round(BOARD_W - 11.05, 3)
PASS_PINS = {"1": "GND", "2": "+8V_RAW", "7": "GND", "8": "+8V_RAW"}
ISLAND_X0, ISLAND_X1 = 11.75, round(BOARD_W - 11.75, 3)
ISLAND_Y0, ISLAND_Y1 = 0.30, 2.35
RAW_ISLAND_RECTS = [
    (ISLAND_X0, ISLAND_Y0, ISLAND_X1, ISLAND_Y1),
]
RAW_ISLAND = [
    (ISLAND_X0, ISLAND_Y0),
    (ISLAND_X1, ISLAND_Y0),
    (ISLAND_X1, ISLAND_Y1),
    (ISLAND_X0, ISLAND_Y1),
]
PLANE_AREAS = {"+8V_RAW": RAW_ISLAND_RECTS}
# Pre-routed 1 oz B.Cu +8V_RAW bus bar along North edge (Y=1.30, width 1.60 mm) clears
# J1/J2 NPTH pegs (Y=2.90..4.10) and leaves Y=2.40..17.90 on B.Cu 100% open for routing.
RAW_RAIL_YS = (1.30,)
RAW_RAIL_WIDTH = 1.60
RAW_FEED_INSET = 1.30  # 11.05 + 1.30 = 12.35 -> clears 0.70 mm PASS_VIA by 0.60 mm

STITCH_PITCH, STITCH_MARGIN, STITCH_GAP = 1.5, 1.0, 1.2
STITCH_PITCH_IN_BAND = 3.0
GND_TIE_VIA = (JLC_MIN_VIA_DIAMETER, JLC_MIN_VIA_DRILL)  # 0.45/0.30 mm
DRC_MARGIN = 0.02
GROUND_TIE_CLEARANCE = 0.12
JUMPER_WIDTH, JUMPER_CLEARANCE, JUMPER_GRID = 0.12, 0.10, 0.025
ROUTER_MARGIN = 0.01
VIA_PAD_GAP = 0.15
VIA_PAD_GAP_FLOOR = 0.10
MAX_FLOOR_VIAS = 5
VIA_DAM_KEEPOUTS = True
VIA_DAM_KEEPOUT = float(os.environ.get("TREDDY_DAM_KEEPOUT", 0.045))
REPAIR_VIA_GROW = float(os.environ.get("TREDDY_REPAIR_GROW", 2 * VIA_PAD_GAP))
REPAIR_ROUNDS = int(os.environ.get("TREDDY_REPAIR_ROUNDS", 6))
GND_VIA_PADS = {
    ("U1", "61"), ("C1", None), ("C2", None), ("C6", None), ("D3", None),
    ("C8", None), ("C9", None), ("C16", None), ("C15", None), ("U5", None), ("K1", None),
}  # fmt: skip
GND_TIE_PADS: set[tuple[str, str]] = {("C11", "2"), ("D7", "2"), ("Q3", "2"), ("R28", "2")}
USB_GROUND_FIRST = True
GROUND_ROUNDS = int(os.environ.get("TREDDY_GROUND_ROUNDS", 2))
GND_FIRST = False
POUR_CLEARANCE, POUR_MIN_WIDTH = 0.12, 0.12
KEEPOUT_GROW = 0.16
REUSE_REACH = float(os.environ.get("TREDDY_REUSE_REACH", 2.0))

# --- Placement ---------------------------------------------------------------
PLACE: dict[str, tuple[float, float, object, str]] = {}


class _Anchored(float):
    """An X measured from the J2 end: it moves with the edge, S() leaves it alone."""


def R(d: float) -> float:
    """X of a point d mm from the J2 (X = BOARD_W) edge."""
    return _Anchored(round(BOARD_W - d, 3))


# Floor plan drawn at 90.0 mm.  Everything at X <= 62 stays unstretched;
# right-zone parts use R(...) from the J2 end.
DRAWN_L = 90.0
STEP_X = {"F": 62.0, "B": 62.0}
UNSTRETCHED = (
    "J1", "K1", "J3", "U1",
    "LED1", "R11", "LED2", "R12", "SW1", "SW2",
    "Q1", "Q3", "R9", "D4", "D8", "R10", "R24", "R25", "R26", "R34", "C23", "C22", "R35",
    "U6", "U7", "D5", "D7", "C20", "C21", "R6", "R28", "R27", "R23", "R32", "R21", "R22",
    "U3", "Q2", "R15", "R16", "C13", "C14", "C11", "R4", "R5", "R29", "R30",
    "C8", "C9", "R7", "R8", "R31", "R13", "C10",
)


def S(x: float, side: str = "F") -> float:
    if isinstance(x, _Anchored) or x <= STEP_X[side]:
        return float(x)
    return round(x + 0.5 * (BOARD_W - DRAWN_L), 3)


def _place(side: str, **parts: tuple[float, float, object]) -> None:
    for ref, (x, y, orientation) in parts.items():
        if ref in PLACE:
            raise ValueError(f"{ref} placed twice")
        PLACE[ref] = (round(float(x) if ref in UNSTRETCHED else S(x, side), 3), round(y, 3), orientation, side)


# Recessed connectors (0.0 mm overhang): J1 mouth at X=0, J2 mouth at X=BOARD_W,
# J3 mouth at Y=BOARD_H (18.20 mm).  J1/J2 pin 1..8 pads cleared (X>=15.20 / X<=R(15.20)
# in Y=4.95..13.25); U1 opens ~1.86 mm West & ~1.70 mm East escape alleys.
JACK_X = 9.42
J3_OVERHANG = 0.0
J3_Y = round(BOARD_H + J3_OVERHANG - 3.675, 3)  # 14.525 -> shell front flush at Y = BOARD_H
J3_X = 37.00
K1_X = 38.00
U1_X = 53.60
U1_Y = 8.05

_place(
    "F",
    # --- Connectors, Relay & MCU (recessed, F.Cu) ---
    J1=(JACK_X, YC, 270),
    J2=(R(JACK_X), YC, 90),
    K1=(K1_X, 4.75, 90),
    J3=(J3_X, J3_Y, 0),
    U1=(U1_X, U1_Y, 0),

    # --- W-UI: Status LEDs & Reset/Boot switches beside J1 North ---
    LED1=(15.10, 1.50, "W"),
    R11=(15.10, 3.20, "W"),
    LED2=(18.60, 1.50, "W"),
    R12=(18.60, 3.20, "W"),
    SW1=(17.10, 6.95, "S"),
    SW2=(20.80, 6.95, "S"),

    # --- W-RLY: Relay driver & charge pump beside K1 West ---
    Q1=(24.825, 2.045, 0),
    Q3=(28.795, 2.275, 90),
    R9=(31.305, 1.275, "N"),
    D4=(24.495, 5.495, "W"),
    D8=(27.885, 5.645, 180),
    R10=(30.145, 5.475, "N"),
    R24=(31.425, 5.475, "N"),
    R25=(23.365, 8.015, "N"),
    R26=(24.645, 8.015, "N"),
    R34=(25.925, 8.015, "N"),
    C23=(27.195, 7.995, "N"),
    C22=(28.455, 7.995, "N"),
    R35=(29.725, 8.015, "N"),

    # --- W-BUS: Serial TX/RX buffers, TVS & logic beside J1 South ---
    U6=(17.575, 11.045, 0),
    R6=(20.595, 10.725, "N"),
    R28=(21.805, 10.725, "N"),
    D5=(14.495, 14.095, "W"),
    U7=(14.695, 16.165, 0),
    D7=(17.265, 14.095, "W"),
    C20=(19.245, 14.305, "N"),
    C21=(20.435, 14.305, "N"),
    R27=(21.635, 14.325, "N"),
    R23=(16.885, 16.45, "S"),
    R32=(18.095, 16.45, "N"),
    R21=(19.305, 16.45, "N"),
    R22=(20.515, 16.45, "N"),

    # --- W-USB: USB ESD, CC resistors & VBUS detect immediately West of J3 ---
    U3=(24.295, 11.20, 90),
    Q2=(28.025, 11.40, 0),
    R15=(23.665, 14.32, "N"),
    R16=(24.855, 14.32, "N"),
    C13=(26.035, 14.32, "N"),
    C14=(27.205, 14.32, "N"),
    C11=(28.375, 14.32, "N"),
    R30=(29.555, 14.32, "N"),
    R4=(24.125, 17.00, "W"),
    R5=(26.35, 17.00, "E"),
    R29=(28.60, 17.00, "W"),

    # --- U1-S: Strip South of U1 (Y=16.05..18.20) ---
    C8=(47.30, 17.10, "E"),
    C9=(49.90, 17.10, "W"),
    R7=(51.90, 17.10, "W"),
    R8=(53.90, 17.10, "E"),
    R31=(55.90, 17.10, "E"),
    R13=(57.90, 17.10, "W"),
    C10=(59.90, 17.10, "E"),

    # --- EAST: Input fuse/TVS, LDO, Buck & Supervisor (anchored to J2 via R(...)) ---
    D1=(R(23.15), 1.995, "W"),
    F1=(R(17.10), 1.375, "E"),
    C15=(R(18.30), 3.30, "W"),
    C4=(R(16.00), 3.30, "W"),
    R33=(R(14.00), 1.25, "N"),
    C5=(R(14.00), 3.45, "N"),
    U5=(R(24.605), 5.725, 180),
    L1=(R(20.535), 5.775, "W"),
    C2=(R(17.535), 5.725, "N"),
    C24=(R(15.825), 5.30, "N"),
    D3=(R(25.10), 8.945, "W"),
    U2=(R(21.10), 9.095, 0),
    R17=(R(16.95), 8.525, "W"),
    C1=(R(24.355), 11.815, "W"),
    D6=(R(20.535), 11.365, "W"),
    C16=(R(17.535), 11.395, "W"),
    U4=(R(24.605), 14.80, 0),
    C6=(R(19.985), 14.40, "W"),
    C17=(R(16.505), 13.805, "W"),
    C18=(R(14.415), 13.805, "W"),
    C19=(R(25.745), 17.15, "W"),
    R1=(R(23.635), 17.15, "W"),
    R2=(R(21.505), 17.15, "W"),
    R18=(R(19.375), 17.15, "W"),
    R19=(R(17.245), 17.15, "W"),
    R20=(R(15.115), 17.15, "W"),
)
_place(
    "B",
    # 13 unpopulated test pads on flat B.Cu, placed cleanly in Y=4.50..15.50
    # completely clear of the North-edge B.Cu +8V_RAW bus bar (Y=0.30..2.35) and NPTH holes.
    TP1=(59.00, 7.20, 0),
    TP2=(59.00, 5.20, 0),
    TP3=(49.50, 4.80, 0),
    TP4=(49.50, 11.20, 0),
    TP5=(68.50, 4.80, 0),
    TP6=(64.50, 5.50, 0),
    TP7=(65.50, 14.80, 0),
    TP8=(29.00, 4.80, 0),
    TP9=(33.00, 4.80, 0),
    TP10=(19.50, 11.00, 0),
    TP11=(23.50, 11.00, 0),
    TP12=(37.00, 4.80, 0),
    TP13=(41.00, 4.80, 0),
)
COMPASS = {"E": (1, 0), "W": (-1, 0), "N": (0, -1), "S": (0, 1)}

# Asymmetric F.Cu fiducials only (single-sided assembly), clear of U1 escape corridors.
FIDUCIAL = ("Fiducial", "Fiducial_0.5mm_Mask1mm")
FIDUCIAL_KEEPOUT = 0.85
FIDUCIALS = {
    "FID1": (21.20, 3.20, "F"),
    "FID2": (44.70, 16.80, "F"),
    "FID3": (R(15.00), 15.80, "F"),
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
TP_LABEL_SIDE = {ref: "E" for ref in TP_LABEL}
LABELS = (
    [(TP_LABEL[ref], ref, SILK_SMALL, None, tuple(dict.fromkeys((TP_LABEL_SIDE.get(ref, "E"), "E", "W", "N", "S")))) for ref in TP_LABEL]
    + [("PWR", (20.30, 4.30), SILK_SMALL, "B", (0, 90)), ("STA", (17.10, 4.30), SILK_SMALL, "B", (0, 90))]
    + [("CONSOLE", (11.50, YC), SILK_SMALL, "B", (90, 0)), ("MOTOR", (R(11.50), YC), SILK_SMALL, "B", (90, 0))]
    + [(BOARD_NAME, (45.00, 8.20), SILK_NAME, "B", (0, 90)), ("Rev " + REVISION, (45.00, 10.20), SILK_SMALL, "B", (0, 90))]
    + [("RST", (16.85, 7.35), SILK_SMALL, "B", (0, 90)), ("BOOT", (20.85, 7.35), SILK_SMALL, "B", (0, 90))]
    + [("USB", (J3_X, 13.80), SILK_SMALL, "B", (0, 90))]
)
LABELS = [(text, (float(a[0]), a[1]) if isinstance(a, tuple) else a, size, side, rot) for text, a, size, side, rot in LABELS]
PIN1_DOTS_OPTIONAL = ("U3", "U6", "U7", "D8", "J1", "J2", "U1", "U2", "U4", "U5", "K1", "D1", "D3", "LED1", "LED2")
PIN1_DOTS = ("U1", "U2", "U3", "U4", "U5", "U6", "U7", "K1", "J1", "J2", "D1", "D3", "D8", "LED1", "LED2")

RULE_SEVERITIES = {
    "lib_footprint_mismatch": "ignore",
    "lib_footprint_issues": "ignore",
    "text_thickness": "ignore",
}
NPTH_UNDER_BODY: set[tuple[str, str]] = set()
NPTH_COPPER_GAP = 0.25


def net_class(net: str) -> str:
    if net in PLANE_NETS:
        return "Plane"
    if net == "VIN":
        return "Vin"
    if net in POWER_NETS:
        return "Power"
    return "Default"
