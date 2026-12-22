"""CouplerTap board layout data: outline, rules, planes and placement.

Pure data, no KiCad import, so tests and exporters can read it with any
python.  tools/gen_pcb.py turns it into the board.
"""

from __future__ import annotations

NAME = "CouplerTap"

# --- Board -------------------------------------------------------------------
BOARD_W, BOARD_H = 38.4, 25.0
EDGE_CLEARANCE = 0.3
HOLE_CLEARANCE = 0.20

# JLCPCB multilayer capability (https://jlcpcb.com/capabilities/pcb-capabilities,
# read 2026-11-28): track/space 0.09/0.09 mm; vias from 0.3 mm hole / 0.45 mm
# diameter carry no surcharge; via hole to track 0.2 mm; plated component
# hole to track 0.28 mm; copper to routed edge 0.2 mm (0.4 mm to a V-cut, so
# this board must be panelized with routed tabs, not V-cuts); mask bridge
# 0.10 mm.  The board uses wider numbers than the limits wherever it has room.
JLC_MIN_TRACK = 0.10
JLC_MIN_CLEARANCE = 0.10
JLC_MIN_VIA_DRILL = 0.30
JLC_MIN_VIA_DIAMETER = 0.45
JLC_MIN_ANNULAR = 0.075
JLC_PTH_CLEARANCE = 0.28

# name: (track, clearance, via diameter, via drill)
NETCLASSES = {
    # 0.10 mm signal spacing (JLC's floor is 0.09): the 0.15 mm via-to-pad
    # mask dam (VIA_PAD_GAP) took the room the router had at 0.127.
    "Default": (0.15, 0.10, 0.50, 0.30),
    "Power": (0.30, 0.15, 0.60, 0.30),
    "Vin": (0.40, 0.15, 0.60, 0.30),
    # The router sees plane-net pads as netless copper and keeps the default
    # clearance from them, so this class cannot ask for more than that.
    "Plane": (0.25, 0.10, 0.60, 0.30),
}
POWER_NETS = ("+8V_F", "SW_NODE", "BST", "+5V_RLY", "RELAY_SW", "RELAY_RTN", "VBUS")
# Nets carried by an inner-layer plane.  The router never sees them.
PLANE_NETS = {"GND": "In1.Cu", "+3V3": "In2.Cu", "+8V_RAW": "In2.Cu"}
# In2: +3V3 covers the board and the higher-priority +8 V island between the
# jacks is cut out of it.  The island is an L so that U1's decoupling caps,
# which sit at its top-left corner, still reach the +3V3 plane.
PLANE_MARGIN = 0.3  # planes and pours stop this far inside the board edge
BOARD_AREA = (PLANE_MARGIN, PLANE_MARGIN, BOARD_W - PLANE_MARGIN, BOARD_H - PLANE_MARGIN)
RAW_ISLAND = [(15.20, 4.05), (21.90, 4.05), (21.90, 2.80), (23.30, 2.80), (23.30, 13.05), (15.20, 13.05)]
RAW_ISLAND_RECTS = [(15.20, 4.05, 23.30, 13.05), (21.90, 2.80, 23.30, 4.05)]
PLANE_AREAS = {"+8V_RAW": RAW_ISLAND_RECTS}
# The 2 A pass-through: one 0.7/0.4 mm via at the outer end of each +8 V and
# GND jack pad (the pads of the two jacks face each other 0.4 mm apart, so
# there is no room between them).  Each pin carries half the current.
PASS_VIA = (0.70, 0.40)
J1_VIA_X, J2_VIA_X = 15.85, 22.55
PASS_PINS = {"1": "GND", "2": "+8V_RAW", "7": "GND", "8": "+8V_RAW"}
STITCH_PITCH, STITCH_MARGIN = 2.0, 1.0
# Copper between any via and any SMD pad, own net included.  Vias are tented
# and the pad mask opening equals the pad (mask margin 0), so this gap IS the
# solder-mask dam between them; JLC's minimum mask bridge is 0.10 mm, and a
# dam narrower than that merges the openings and wicks solder off the pad.
VIA_PAD_GAP = 0.15
# Where no spot within 1 mm gives a via 0.15 mm, the generator accepts JLC's
# own minimum mask bridge instead, and DRC enforces that floor everywhere.
# Tests cap how many vias may use it (they are listed in the README).
VIA_PAD_GAP_FLOOR = 0.10
MAX_FLOOR_VIAS = 5
# Repair: Freerouting puts most vias against a pad.  The generator moves
# each one VIA_PAD_GAP clear (stretching or jogging its tracks).  A net whose
# via has no room, or that the router left unfinished, is routed again from
# scratch with its vias handed to the router REPAIR_VIA_GROW wider than
# built (it lets a via touch a pad of its own net, so half the growth is a
# dam it keeps itself).  Growing every net's vias at once, or re-routing a
# few nets on top of the rest, did not converge on this board.
REPAIR_VIA_GROW = 2 * VIA_PAD_GAP
REPAIR_ROUNDS = 6
KEEPOUT_GROW = 0.16  # mm the router stays away from pre-routed plane copper (>= the 0.15 power clearance)
REUSE_REACH = 1.6  # mm: a plane pad this close to a same-net via shares it

# --- Placement ---------------------------------------------------------------
# ref: (x, y, orientation, side).  Coordinates are mm from the top-left board
# corner, seen from the top, also for bottom parts.  Orientation is KiCad
# degrees, or for two-pad parts the compass direction of pad 1 (N = -Y).
JACK_Y = 7.92
PLACE: dict[str, tuple[float, float, object, str]] = {}


def _place(side: str, **parts: tuple[float, float, object]) -> None:
    for ref, (x, y, orientation) in parts.items():
        if ref in PLACE:
            raise ValueError(f"{ref} placed twice")
        PLACE[ref] = (x, y, orientation, side)


# Top: jacks back to back, and the strip beside them.
_place(
    "F",
    J1=(11.83, JACK_Y, 270),
    J2=(26.57, JACK_Y, 90),
    J3=(5.665, 21.30, 0),
    K1=(19.20, 20.29, 270),
    # bus ESD in the two pockets between the jack bodies, next to the pins
    D6=(18.10, 14.20, "S"),
    D5=(20.30, 14.20, "S"),
    D7=(20.50, 1.75, "S"),
    # programming pads beside USB-C
    TP1=(12.47, 16.75, 0),
    TP2=(12.47, 18.85, 0),
    TP14=(12.47, 20.95, 0),
    TP15=(12.47, 23.05, 0),
    # probe pads and LEDs beside the relay
    TP6=(25.70, 16.80, 0),
    TP5=(27.80, 16.80, 0),
    TP7=(29.90, 16.80, 0),
    TP8=(32.00, 16.80, 0),
    TP10=(34.10, 16.80, 0),
    TP11=(36.20, 16.80, 0),
    TP9=(25.70, 18.90, 0),
    TP3=(27.80, 18.90, 0),
    TP4=(29.90, 18.90, 0),
    TP12=(32.00, 18.90, 0),
    TP13=(34.10, 18.90, 0),
    R11=(27.60, 22.40, "N"),
    LED1=(27.60, 24.00, "E"),
    R12=(31.60, 22.40, "N"),
    LED2=(31.60, 24.00, "E"),
)
# Bottom: module under J1; power, supervisor and relay drive under J2 and
# the strip; USB parts under the USB-C connector.
_place(
    "B",
    U1=(7.75, 7.90, 180),
    C9=(17.40, 4.10, "W"),
    C8=(17.90, 2.40, "W"),
    R7=(16.90, 13.90, "S"),
    R8=(18.20, 13.90, "S"),
    R32=(19.50, 13.90, "N"),
    # power entry and buck
    F1=(26.20, 1.60, "W"),
    D1=(30.80, 1.60, "E"),
    D3=(35.40, 1.60, "E"),
    C4=(31.70, 3.33, "E"),
    U2=(33.40, 5.60, 0),
    C2=(30.20, 5.60, "N"),
    L1=(27.38, 5.60, "E"),
    C6=(24.39, 5.12, "N"),
    C7=(25.90, 8.67, "W"),
    C1=(36.80, 5.65, "N"),
    C5=(33.40, 8.00, "E"),
    C3=(30.20, 9.15, "S"),
    R3=(36.90, 9.00, "W"),
    R14=(36.90, 10.10, "E"),
    R2=(34.60, 9.10, "W"),
    R1=(34.60, 10.15, "E"),
    C12=(34.60, 11.20, "E"),
    # supervisor
    U4=(27.10, 13.00, 180),
    R22=(27.10, 10.60, "W"),
    R17=(30.20, 13.90, "E"),
    R18=(30.00, 15.45, "N"),
    C18=(31.10, 15.45, "N"),
    R33=(30.20, 12.80, "W"),
    R19=(24.00, 13.50, "W"),
    R20=(24.00, 14.60, "E"),
    C19=(24.00, 15.70, "E"),
    C17=(24.00, 12.40, "E"),
    # gates and relay drive
    U7=(14.20, 17.70, 0),
    C21=(14.20, 19.50, "W"),
    R6=(16.90, 17.30, "N"),
    R28=(16.90, 19.50, "N"),
    U6=(20.15, 18.10, 180),
    C20=(19.95, 20.00, "E"),
    R21=(23.55, 17.25, "N"),
    R23=(16.80, 21.45, "E"),
    R27=(18.85, 21.45, "E"),
    R24=(20.90, 21.45, "E"),
    R26=(16.40, 23.00, "S"),
    R25=(18.80, 23.00, "S"),
    U5=(28.60, 19.60, 180),
    C15=(31.70, 18.40, "W"),
    C16=(25.60, 18.90, "N"),
    D4=(23.50, 20.30, "N"),
    Q1=(24.40, 23.30, 180),
    R9=(26.90, 22.40, "E"),
    R10=(26.90, 23.50, "W"),
    Q3=(30.10, 23.15, 180),
    D8=(33.90, 22.60, 0),
    C23=(32.90, 20.40, "S"),
    R34=(34.00, 20.40, "S"),
    C22=(36.60, 22.60, "E"),
    R35=(37.30, 20.70, "N"),
    # USB and boot
    U3=(6.90, 19.60, 90),
    R4=(4.20, 17.10, "N"),
    R5=(8.80, 20.80, "N"),
    R16=(6.40, 17.05, "S"),
    R15=(7.50, 17.05, "S"),
    C14=(5.30, 17.00, "N"),
    C13=(8.75, 17.00, "N"),
    C11=(3.40, 22.30, "E"),
    R29=(3.40, 23.50, "E"),
    Q2=(6.20, 23.20, 0),
    R30=(8.40, 23.00, "N"),
    R13=(11.50, 17.20, "N"),
    C10=(11.50, 19.30, "N"),
    R31=(11.50, 21.80, "N"),
)
COMPASS = {"E": (1, 0), "W": (-1, 0), "N": (0, -1), "S": (0, 1)}

# Fiducials (0.5 mm copper, 1 mm mask opening): asymmetric per side so a
# rotated board cannot pass for an upright one.
FIDUCIAL = ("Fiducial", "Fiducial_0.5mm_Mask1mm")
FIDUCIAL_KEEPOUT = 0.85  # mm radius the router keeps clear around each one
FIDUCIALS = {
    "FID1": (36.90, 23.70, "F"),
    "FID2": (18.00, 1.40, "F"),
    "FID3": (36.60, 20.90, "F"),
    "FID4": (37.30, 12.20, "B"),
    "FID5": (1.20, 24.00, "B"),
    "FID6": (20.40, 0.90, "B"),
}
SILK_TEXT = (
    # text, x, y, size, layer
    ("CONSOLE", 9.0, 7.9, 1.0, "F"),
    ("MOTOR", 29.4, 7.9, 1.0, "F"),
    ("CouplerTap F", 31.6, 21.0, 0.8, "F"),
)

RULE_SEVERITIES = {
    # Footprint silkscreen is stripped on purpose (no room on a board this
    # dense), so every footprint differs from its library copy.
    "lib_footprint_mismatch": "ignore",
    "lib_footprint_issues": "ignore",
}


def net_class(net: str) -> str:
    if net in PLANE_NETS:
        return "Plane"
    if net == "VIN":
        return "Vin"
    if net in POWER_NETS:
        return "Power"
    return "Default"
