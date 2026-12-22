"""Treddy (CouplerTap Rev G) board layout data: outline, rules, planes, placement, labels.

Pure data, no KiCad import, so tests and exporters can read it with any
python.  tools/gen_pcb.py turns it into the board.

The board is one RJ45 jack wide and the jacks are in line: J1 (CONSOLE) opens
off the X=0 short edge, J2 (MOTOR) off the X=BOARD_W edge, K1 sits between
them on top, U1 is under J1 and J3 (USB-C) is on the bottom with its mouth on
the Y=BOARD_H long edge.
"""

from __future__ import annotations

import os
from pathlib import Path

NAME = "Treddy"
REVISION = "G"

# --- Board -------------------------------------------------------------------
# X is the length (the dimension the length search shortens), Y the width.
# TREDDY_BOARD_L overrides the length for that search only; everything
# right of the seam is placed from the J2 end, so it moves with the edge.
BOARD_L_FINAL = 61.0
BOARD_W = float(os.environ.get("TREDDY_BOARD_L", BOARD_L_FINAL))
BOARD_H = 16.2
YC = BOARD_H / 2
EDGE_CLEARANCE = 0.3
HOLE_CLEARANCE = 0.20

# JLCPCB multilayer capability (https://jlcpcb.com/capabilities/pcb-capabilities,
# read 2026-11-28 for Rev F): track/space 0.09/0.09 mm; vias from 0.3 mm hole /
# 0.45 mm diameter carry no surcharge; via hole to track 0.2 mm; plated
# component hole to track 0.28 mm; copper to routed edge 0.2 mm; mask bridge
# 0.10 mm.  The board uses wider numbers than the limits wherever it has room.
JLC_MIN_TRACK = 0.10
JLC_MIN_CLEARANCE = 0.10
JLC_MIN_VIA_DRILL = 0.30
JLC_MIN_VIA_DIAMETER = 0.45
JLC_MIN_ANNULAR = 0.075
JLC_PTH_CLEARANCE = 0.28
# JLC silkscreen (same page, read 2026-11-29): line width >= 0.15 mm, character
# height 40 mil (1.0 mm), pad to silkscreen 0.15 mm.  The board's rules hold these.
JLC_MIN_SILK_LINE = 0.15
JLC_MIN_SILK_HEIGHT = 1.0
SILK_CLEARANCE = 0.15  # silk to pad / mask opening / hole

# name: (track, clearance, via diameter, via drill) -- Rev F's rules.
NETCLASSES = {
    "Default": (0.15, 0.10, 0.50, 0.30),
    "Power": (0.30, 0.15, 0.60, 0.30),
    # Rev F ran VIN at 0.40 mm into a SOT-23-6.  The TPS62933's SOT-583 pins
    # are 0.30 mm wide at 0.50 mm pitch: a 0.40 mm track cannot reach pin 3
    # and keep 0.15 mm from pins 2 and 4, so VIN is 0.30 mm here.
    "Vin": (0.30, 0.15, 0.60, 0.30),
    "Plane": (0.25, 0.10, 0.60, 0.30),
}
POWER_NETS = ("+8V_F", "SW_NODE", "BST", "+5V_RLY", "RELAY_SW", "RELAY_RTN", "VBUS")
# Nets carried by an inner-layer plane.  The router never sees them.
PLANE_NETS = {"GND": "In1.Cu", "+3V3": "In2.Cu", "+8V_RAW": "In2.Cu"}
PLANE_MARGIN = 0.3  # planes and pours stop this far inside the board edge
BOARD_AREA = (PLANE_MARGIN, PLANE_MARGIN, BOARD_W - PLANE_MARGIN, BOARD_H - PLANE_MARGIN)

# --- The 2 A pass-through ------------------------------------------------------
# One 0.7/0.4 mm via per +8 V and GND jack pin: at the inner (body) end of
# J1's pads, under the jack and under U1's body where the module has no
# lands, and at the outer end of J2's pads.  GND returns on the In1 plane;
# +8 V runs on an In2 island, a band down the middle of the board with a
# bump to reach each jack's off-band pin.  +3V3 owns the rest of In2.
PASS_VIA = (0.70, 0.40)
# The band is perforated by the signal vias that cross it (about 3 mm of its
# 6.4 mm is left at the worst X), so the inner layers are ordered in 1 oz
# copper, not JLC's default 0.5 oz: tools/pass_through.py has the numbers.
INNER_COPPER_UM = 35.0
INNER_COPPER_DEFAULT_UM = 15.2  # JLC04161H-7628 as Rev E and Rev F ordered it
J1_VIA_X = 11.20
J2_VIA_X = round(BOARD_W - 15.70, 3)
PASS_PINS = {"1": "GND", "2": "+8V_RAW", "7": "GND", "8": "+8V_RAW"}
ISLAND_X0, ISLAND_X1 = 10.60, round(BOARD_W - 15.10, 3)
ISLAND_Y0, ISLAND_Y1 = 4.90, 11.30
RAW_ISLAND_RECTS = [
    (ISLAND_X0, ISLAND_Y0, ISLAND_X1, ISLAND_Y1),
    (ISLAND_X0, 3.90, 11.80, ISLAND_Y1),  # J1 pin 8 (overlaps the band)
    (round(BOARD_W - 16.30, 3), ISLAND_Y0, ISLAND_X1, 12.30),  # J2 pin 8 (overlaps the band)
]
RAW_ISLAND = [
    (ISLAND_X0, 3.90), (11.80, 3.90), (11.80, ISLAND_Y0), (ISLAND_X1, ISLAND_Y0),
    (ISLAND_X1, 12.30), (round(BOARD_W - 16.30, 3), 12.30), (round(BOARD_W - 16.30, 3), ISLAND_Y1),
    (ISLAND_X0, ISLAND_Y1),
]  # fmt: skip
PLANE_AREAS = {"+8V_RAW": RAW_ISLAND_RECTS}
# Stitching on a 1 mm grid (vias at least STITCH_GAP apart): with most GND pads relying on the outer pours
# (GND_VIA_PADS below), every pour island needs its own way to the plane.
STITCH_PITCH, STITCH_MARGIN, STITCH_GAP = 1.0, 1.0, 1.0
STITCH_PITCH_IN_BAND = 2.0  # over the +8V_RAW band: every GND via there is a hole in it
GND_TIE_VIA = (JLC_MIN_VIA_DIAMETER, JLC_MIN_VIA_DRILL)  # 0.45/0.30: for a GND pad the pours do not reach
DRC_MARGIN = 0.02  # what the generator adds to a class clearance when it places copper itself
GROUND_TIE_CLEARANCE = 0.12
# A GND pad no via or pour reaches gets a track to the nearest GND via (gen_pcb.ground_jumpers).
JUMPER_WIDTH, JUMPER_CLEARANCE, JUMPER_GRID = 0.15, 0.11, 0.05  # second try for a GND pad's via after routing
ROUTER_MARGIN = 0.01  # clearance the router is asked for beyond DRC's
# Copper between any via and any SMD pad, own net included (the solder-mask
# dam; see Rev F).  DRC enforces the floor; tests cap the vias that use it.
VIA_PAD_GAP = 0.15
VIA_PAD_GAP_FLOOR = 0.10
MAX_FLOOR_VIAS = 5
# Tried and switched off: telling the router the dam directly, as a via
# keep-out around every SMD pad (0.045 mm and -0.005 mm beyond the pad, which
# with the router's own clearance come to 0.155 and 0.105 mm).  With either,
# Freerouting left 4 to 23 connections unrouted at 61 and 62 mm.
VIA_DAM_KEEPOUTS = False
VIA_DAM_KEEPOUT = float(os.environ.get("TREDDY_DAM_KEEPOUT", 0.045))  # the env override is for the search
REPAIR_VIA_GROW = float(os.environ.get("TREDDY_REPAIR_GROW", 2 * VIA_PAD_GAP))  # the env override is for the search
REPAIR_ROUNDS = int(os.environ.get("TREDDY_REPAIR_ROUNDS", 6))  # the env override is for the length/nudge search
# GND pads that get a full-size plane via (0.6/0.3): the module's thermal pad
# and the bulk and bypass caps.  Every other GND pad gets GND_TIE_VIA, JLC's
# smallest via without a surcharge, which leaves the router more room.
# (ref, pad) or (ref, None) for every GND pad of a part.
GND_VIA_PADS = {
    ("U1", "61"), ("C1", None), ("C2", None), ("C6", None), ("D3", None),
    ("C8", None), ("C9", None), ("C16", None), ("C15", None), ("U5", None), ("K1", None),
}  # fmt: skip
# GND pads in the crowded strip beside J3 and beside J1's pins, which the
# pours, the late vias and the jumpers could not reach on the first routed
# board: they get a GND_TIE_VIA (JLC's smallest) before routing instead.
# GND pads the first complete route at 61 mm left in pockets with no way out
# (tracks on both layers around them): they get a GND_TIE_VIA before routing.
GND_TIE_PADS = {("C13", "2"), ("C14", "2"), ("R5", "2"), ("C23", "2"), ("C21", "2"), ("R29", "2"),
                ("U7", "3"), ("U3", "2"), ("U4", "2"), ("D7", "2"), ("D5", "2")}
USB_GROUND_FIRST = True
# After a complete route, GND pads still cut off (no via fits, no pour reaches,
# no track gets out) join the pads that get a via first, and the board is
# routed again: at most this many times.  The pads found are stored in the
# pinned route file, so a rebuild places them the same way.
GROUND_ROUNDS = int(os.environ.get("TREDDY_GROUND_ROUNDS", 5))  # the env override is for the search
# Length study only: TREDDY_GND_FIRST=1 gives every GND pad its via before routing (Rev F's way).
GND_FIRST = os.environ.get("TREDDY_GND_FIRST") == "1"
# The outer GND pours keep 0.12 mm from other copper and may neck to 0.12 mm
# (Rev F: 0.20 / 0.20; JLC's floor is 0.09): with most GND pads relying on the
# pours, a pour that can pass a 0.36 mm gap between two tracks reaches pads a
# 0.60 mm one cannot.
POUR_CLEARANCE, POUR_MIN_WIDTH = 0.12, 0.12
KEEPOUT_GROW = 0.16
REUSE_REACH = float(os.environ.get("TREDDY_REUSE_REACH", 1.6))  # the env override is for the length search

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


# The floor plan was drawn at 58.0 mm, where the routed board had no spot left
# for a via among the parts east of U1 on either face.  A longer board keeps
# the J1 end as drawn (U1, its caps, the parts against J1's pins) and moves
# everything beyond STEP_X toward J2 by the extra length, on both faces: the
# band that opens at X = 18 .. 18 + extra has no parts on either face, and
# that is where U1's signals change layer.
DRAWN_L = 58.0
STEP_X = {"F": 18.0, "B": 18.0}
UNSTRETCHED = ("U1", "J1", "C8", "C9")


def S(x: float, side: str = "F") -> float:
    if isinstance(x, _Anchored) or x <= STEP_X[side]:
        return float(x)
    return round(x + (BOARD_W - DRAWN_L), 3)


def _place(side: str, **parts: tuple[float, float, object]) -> None:
    for ref, (x, y, orientation) in parts.items():
        if ref in PLACE:
            raise ValueError(f"{ref} placed twice")
        PLACE[ref] = (round(float(x) if ref in UNSTRETCHED else S(x, side), 3), round(y, 3), orientation, side)


JACK_X = 9.55  # footprint origin to the board end: the body front is 0.13 mm inside the edge
K1_X = 27.50
J3_X = 24.00
J3_Y = round(BOARD_H - 3.675, 3)  # shell front flush with the Y = BOARD_H edge

_place(
    "F",
    J1=(JACK_X, YC, 270),
    J2=(R(JACK_X), YC, 90),
    K1=(K1_X, 5.65, 0),
    # bus ESD and tap resistors beside J1's pins
    D5=(17.45, 6.57, "W"),
    D7=(17.45, 9.63, "W"),
    # permission gates
    U6=(19.6, 1.7, 0),
    R23=(17.6, 4.2, "N"),
    R27=(20.6, 4.2, "N"),
    C20=(19.0, 4.2, "N"),
    # transmit buffer and liveness pump: the strip beside K1
    U7=(20.3, 12.5, 0),
    C21=(22.9, 11.85, "W"),
    R6=(22.9, 13.15, "W"),
    R28=(20.3, 14.3, "E"),
    R35=(19.2, 15.35, "W"),
    C22=(21.3, 15.35, "W"),
    D8=(24.1, 14.9, 180),
    C23=(25.4, 12.1, "E"),
    R34=(25.4, 13.15, "E"),
    Q3=(28.6, 13.4, 0),
    # relay driver, coil supply, LEDs and motor-side ESD
    Q1=(34.2, 1.85, 180),
    R9=(37.2, 2.5, "E"),
    R10=(36.3, 4.1, "N"),
    D4=(33.9, 4.4, "E"),
    C16=(34.6, 14.5, "E"),
    U5=(38.6, 13.6, 180),
    C15=(41.5, 13.0, "S"),
    R11=(R(18.7), 1.0, "W"),
    LED1=(R(16.4), 1.0, "E"),
    R12=(R(19.4), 4.5, "W"),
    LED2=(R(17.1), 4.5, "E"),
    D6=(R(17.85), 9.63, "E"),
    # pull-ups and pull-downs
    R26=(32.0, 12.3, "S"),
    R25=(33.4, 12.3, "S"),
    R24=(37.2, 0.95, "E"),
    TP6=(36.5, 10.2, 0),
    R21=(34.6, 12.6, "S"),
    R22=(35.8, 12.6, "N"),
    R32=(16.3, 1.2, "E"),
)
_place(
    "B",
    U1=(7.75, YC, 180),
    J3=(J3_X, J3_Y, 180),
    # module decoupling at U1's east pad column
    C9=(16.85, 3.85, "W"),
    C8=(17.45, 2.35, "W"),
    # the two bus-tap series resistors, beside the U1 pads they feed (on top,
    # beside J1's pins, their U1-side vias had nowhere to go)
    R7=(17.2, 12.9, "E"),
    R8=(17.2, 14.1, "E"),
    # buttons (under the floor holes), their RC and the boot pull-up
    SW1=(21.9, 2.0, "W"),
    SW2=(27.0, 2.0, "W"),
    R31=(20.4, 4.4, "E"),
    R13=(22.5, 4.4, "E"),
    C10=(24.6, 4.4, "W"),
    # USB: VBUS sense, series resistors, ESD array, CC pull-downs
    R29=(26.7, 4.4, "W"),
    C11=(28.8, 4.4, "W"),
    C13=(21.0, 5.7, "E"),
    C14=(21.0, 6.8, "E"),
    R15=(23.1, 5.7, "E"),
    R16=(23.1, 6.8, "E"),
    U3=(25.7, 6.25, 180),
    R4=(28.0, 6.3, "S"),
    R5=(29.2, 6.3, "S"),
    Q2=(31.5, 6.3, 0),
    R30=(32.2, 4.1, "E"),
    # test pads, between J3 and the power block
    TP1=(34.3, 1.5, 0),
    TP2=(34.3, 3.65, 0),
    TP12=(34.3, 5.8, 0),
    TP13=(34.3, 7.95, 0),
    TP11=(34.3, 10.1, 0),
    TP10=(34.3, 12.25, 0),
    TP7=(34.3, 14.4, 0),
    TP9=(40.3, 2.7, 0),
    TP4=(40.3, 6.4, 0),
    TP8=(40.3, 9.8, 0),
    TP3=(40.3, 13.2, 0),
    TP5=(R(11.4), 6.2, 0),
    # supervisor, under J2
    U4=(R(13.6), 2.3, 180),
    R20=(R(13.9), 5.0, "W"),
    R19=(R(13.9), 6.2, "E"),
    C19=(R(13.9), 7.4, "W"),
    R18=(R(8.5), 0.9, "W"),
    C18=(R(8.5), 2.1, "W"),
    R33=(R(8.5), 3.3, "E"),
    R17=(R(8.5), 4.5, "E"),
    C17=(R(6.4), 4.5, "W"),
    # power entry and buck, under J2
    F1=(R(13.05), 11.67, "W"),
    D1=(R(8.3), 11.67, "E"),
    D3=(R(3.6), 12.3, "W"),
    C1=(R(5.0), 14.75, "W"),
    C2=(R(9.1), 7.6, "S"),
    C4=(R(7.45), 7.5, "S"),
    U2=(R(5.5), 8.0, 0),
    L1=(R(2.2), 6.0, "W"),
    C5=(R(3.1), 8.6, "W"),
    C24=(R(3.1), 9.7, "W"),
    R2=(R(5.8), 9.9, "E"),
    R1=(R(1.3), 9.2, "N"),
    C6=(R(3.0), 2.6, "E"),
)
COMPASS = {"E": (1, 0), "W": (-1, 0), "N": (0, -1), "S": (0, 1)}

# Fiducials (0.5 mm copper, 1 mm mask opening): asymmetric per side so a
# rotated board cannot pass for an upright one.
FIDUCIAL = ("Fiducial", "Fiducial_0.5mm_Mask1mm")
FIDUCIAL_KEEPOUT = 0.85  # mm radius the router keeps clear around each one
FIDUCIALS = {
    "FID1": (33.00, 10.00, "F"),
    "FID2": (41.60, 15.00, "F"),
    "FID3": (31.90, 14.90, "F"),
    "FID4": (R(11.00), 8.90, "B"),
    "FID5": (R(8.60), 14.90, "B"),
    "FID6": (R(1.30), 14.40, "B"),
}
FIDUCIALS = {name: (S(x, side), y, side) for name, (x, y, side) in FIDUCIALS.items()}
# Freerouting gives the same route for the same input, and on this board one
# route in a few leaves a via the generator cannot move clear of a pad.  The
# router's input is varied by nudging one top fiducial NUDGE x 0.05 mm in Y; the
# value that gave a complete board is pinned here (TREDDY_NUDGE: search only).
NUDGE_FINAL = 0
NUDGE = int(os.environ.get("TREDDY_NUDGE", NUDGE_FINAL))
FIDUCIALS["FID1"] = (FIDUCIALS["FID1"][0], round(FIDUCIALS["FID1"][1] + 0.05 * NUDGE, 3), FIDUCIALS["FID1"][2])

# --- Silkscreen ----------------------------------------------------------------
# The app's typeface (kotlin/app/src/main/res/font), not KiCad's stroke font:
# Quicksand Bold, embedded in the board file so every later kicad-cli run
# draws the same outlines.  At KiCad size 1.0 its capitals are 0.98 mm high
# and its stems 0.175 mm wide (measured on the plotted Gerber), so
# SILK_SMALL meets JLC's 1.0 mm character height and 0.15 mm line width.
FONT_DIR = Path(__file__).resolve().parents[3] / "kotlin" / "app" / "src" / "main" / "res" / "font"
SILK_FONT = "Quicksand"
SILK_FONT_FILE = "quicksand_bold.ttf"
SILK_SMALL = 1.05
SILK_NAME = 1.5
SILK_DOT = 0.5  # pin-1 / cathode dot diameter
SILK_DOT_SMALL = 0.35  # where 0.5 does not fit
BOARD_NAME = "Treddy"
# Test pads carry a short form of their net (the board has no room for the
# full names); README "Labels" has the table.
TP_LABEL = {
    "TP1": "TX0", "TP2": "RX0", "TP3": "3V3", "TP4": "GND", "TP5": "VIN", "TP6": "5V",
    "TP7": "TOK", "TP8": "RGT", "TP9": "RSW", "TP10": "TXG", "TP11": "TXD", "TP12": "NC", "TP13": "NO",
}  # fmt: skip
TP_NET = {
    "TP1": "U0TXD", "TP2": "U0RXD", "TP3": "+3V3", "TP4": "GND", "TP5": "VIN", "TP6": "+5V_RLY",
    "TP7": "TREAD_OK", "TP8": "RELAY_GATE", "TP9": "RELAY_SW", "TP10": "TX_GATE", "TP11": "TX_DRV",
    "TP12": "K1_NC_FB", "TP13": "K1_NO_FB",
}  # fmt: skip
# Which side of its pad a test pad's label sits on (default E; seen from the top).
TP_LABEL_SIDE = {"TP4": "N", "TP8": "N", "TP3": "N", "TP5": "N", "TP6": "W", "TP9": "N"}
# (text, anchor, size, side, rotations tried, or one fixed compass side of the pad).  The anchor is a ref (the label
# goes in the nearest free spot beside that part) or an (x, y) hint.
LABELS = (
    [(TP_LABEL[ref], ref, SILK_SMALL, None, (TP_LABEL_SIDE.get(ref, "E"),)) for ref in TP_LABEL]
    + [("STA", (R(17.5), 2.2), SILK_SMALL, "F", (0,)), ("PWR", (R(18.8), 5.8), SILK_SMALL, "F", (0,))]  # each under its own LED row
    + [("CONSOLE", (S(16.5), YC), SILK_SMALL, "F", (90, 0)), ("MOTOR", (R(15.80), YC), SILK_SMALL, "F", (90, 0))]
    + [(BOARD_NAME, (S(36.0), 7.7), SILK_NAME, "F", (0,)), ("Rev " + REVISION, BOARD_NAME, SILK_SMALL, "F", (0, 90))]
    + [("RST", (S(18.7, "B"), 4.9), SILK_SMALL, "B", (90, 0)), ("BOOT", (S(30.5, "B"), 2.4), SILK_SMALL, "B", (90, 0))]
    + [("USB", "J3", SILK_SMALL, "B", (0, 90))]
)
LABELS = [(text, (float(a[0]), a[1]) if isinstance(a, tuple) else a, size, side, rot) for text, a, size, side, rot in LABELS]
# A dot beside pad 1 (pin 1; the cathode of a diode or LED).
# Parts whose dot may be left out where nothing fits (their footprints are
# not symmetric, so they cannot be placed turned round): gen_pcb reports them.
PIN1_DOTS_OPTIONAL = ("U3", "U6", "U7", "D8", "J1", "J2")
PIN1_DOTS = ("U1", "U2", "U3", "U4", "U5", "U6", "U7", "K1", "J1", "J2", "D1", "D3", "D8", "LED1", "LED2")

RULE_SEVERITIES = {
    # Footprint silkscreen is replaced by the board's own labels (tools/
    # gen_pcb.py add_silkscreen), so every footprint differs from its library copy.
    "lib_footprint_mismatch": "ignore",
    "lib_footprint_issues": "ignore",
    # The MJ56881's plastic pegs (0.8 mm into the 1.6 mm board) sit over U1,
    # and J3's (0.63 mm) under K1: holes through the board inside a courtyard
    # on the far face.  KiCad cannot tell that case from a real collision,
    # so the check is off and tests/test_pcb.py lists the allowed pairs and
    # checks every one of those holes against the copper around it.
    "npth_inside_courtyard": "ignore",
    # KiCad's stroke-weight test for TrueType text is a heuristic that does not
    # track stroke width: with a 0.15 mm limit it flags Quicksand Bold's T and
    # H at 2.0 mm, where the stems are 0.35 mm, and passes R at 1.05 mm.
    # tests/test_pcb.py measures the plotted glyphs instead (stem width and
    # capital height against JLC's 0.15 mm / 1.0 mm).
    "text_thickness": "ignore",
}
NPTH_UNDER_BODY = {("J1", "U1"), ("J3", "K1")}  # (hole owner, part on the other face)
NPTH_COPPER_GAP = 0.25  # hole edge to any pad copper


def net_class(net: str) -> str:
    if net in PLANE_NETS:
        return "Plane"
    if net == "VIN":
        return "Vin"
    if net in POWER_NETS:
        return "Power"
    return "Default"
