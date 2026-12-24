#!/usr/bin/python3
"""Fast 5-stage routability, KiCad DRC, and thermal oracle for Treddy Pareto exploration.

Usage (must run under KiCad Python `/usr/bin/python3` which has `pcbnew`):
    /usr/bin/python3 hardware/pareto/oracle.py --variant rev_i_std --length 90 --width 18.2
    /usr/bin/python3 hardware/pareto/oracle.py --variant qfn_s3_ssr --length 76 --width 18.2 --out /tmp/o1
"""

from __future__ import annotations

import argparse
from collections import Counter, deque
from dataclasses import asdict, dataclass
import heapq
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import pcbnew
from pcbnew import FromMM as MM
from pcbnew import ToMM, VECTOR2I

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
AUTOROUTE_PY = REPO_ROOT / "hardware" / "TreddyI" / "tools" / "route" / "autoroute.py"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import packer  # noqa: E402
import variants  # noqa: E402

F, IN1, IN2, IN3, IN4, B = (
    pcbnew.F_Cu,
    pcbnew.In1_Cu,
    pcbnew.In2_Cu,
    pcbnew.In3_Cu,
    pcbnew.In4_Cu,
    pcbnew.B_Cu,
)
SIG_OUTER = (F, B)

# JLCPCB capability constants (matching hardware/TreddyI/tools/layout.py & TreddyH)
EDGE_CLEARANCE = 0.30
HOLE_CLEARANCE = 0.20
JLC_MIN_TRACK = 0.09
JLC_MIN_CLEARANCE = 0.09
JLC_PTH_CLEARANCE = 0.28
JLC_MIN_ANNULAR = 0.075
POUR_CLEARANCE = 0.12
POUR_MIN_WIDTH = 0.12
ROUTER_MARGIN = 0.01
KEEPOUT_GROW = 0.03
FIDUCIAL_KEEPOUT = 1.25
PASS_VIA = (0.70, 0.40)
PASS_PINS = {"1": "GND", "2": "+8V_RAW", "7": "GND", "8": "+8V_RAW"}

# IPC-2221B thermal constants (matching hardware/TreddyI/tools/pass_through.py)
PASS_CURRENT_A = 2.0
PLATING_UM = 20.0
OUTER_COPPER_UM = 35.0
INNER_COPPER_UM = 15.2
IPC2221_K_EXTERNAL = 0.048
IPC2221_K_INTERNAL = 0.024
MM2_TO_MIL2 = 1.0 / (0.0254 ** 2)
RAW_RAIL_WIDTH = 1.60
RAW_RAIL_Y = 1.30
RAW_ISLAND_Y0, RAW_ISLAND_Y1 = 0.30, 2.35
RAW_FEED_INSET = 1.30
THERMAL_LIMIT_SHARED_C = 10.0
THERMAL_LIMIT_FAULT_C = 20.0

RULE_SEVERITIES = {
    "lib_footprint_mismatch": "ignore",
    "lib_footprint_issues": "ignore",
    "text_thickness": "ignore",
    "text_height": "ignore",
    "silk_over_copper": "ignore",
    "silk_overlap": "ignore",
}


@dataclass
class OracleResult:
    status: str  # PASS | FAIL_PLACE | FAIL_FANOUT | FAIL_ROUTE | FAIL_DRC | FAIL_THERMAL
    variant: str
    board_l: float
    board_w: float
    area_mm2: float
    layers: int
    sides: str
    unrouted_nets: list[str]
    drc_violations: int
    drc_unconnected: int
    drc_summary: dict[str, int]
    thermal_raw_c: float
    thermal_gnd_c: float
    thermal_via_1a_c: float
    thermal_via_2a_c: float
    utilization: float
    stage_times_s: dict[str, float]
    total_time_s: float
    fail_reason: str = ""
    board_path: str = ""


def _rise_c(current_a: float, area_mm2: float, k: float) -> float:
    if area_mm2 <= 0:
        return 999.0
    return round((current_a / (k * (area_mm2 * MM2_TO_MIL2) ** 0.725)) ** (1.0 / 0.44), 2)


def _rect_point_dist(rect: tuple[float, float, float, float], x: float, y: float) -> float:
    x0, y0, x1, y1 = rect
    return math.hypot(max(x0 - x, 0.0, x - x1), max(y0 - y, 0.0, y - y1))


def _seg_point_dist(a: tuple[float, float], b: tuple[float, float], p: tuple[float, float]) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _seg_rect_dist(a: tuple[float, float], b: tuple[float, float], rect: tuple[float, float, float, float]) -> float:
    steps = max(2, int(math.dist(a, b) / 0.05) + 1)
    best = float("inf")
    for i in range(steps + 1):
        t = i / steps
        d = _rect_point_dist(rect, a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
        if d < best:
            best = d
            if best == 0.0:
                return 0.0
    return best


def _in_rect(rect: tuple[float, float, float, float], x: float, y: float, margin: float = 0.0) -> bool:
    return rect[0] + margin <= x <= rect[2] - margin and rect[1] + margin <= y <= rect[3] - margin


def _net_class(net: str) -> str:
    if net in ("GND", "+3V3"):
        return "Plane"
    if net == "VIN":
        return "Vin"
    if net in ("+8V_RAW", "+8V_F", "SW_NODE", "BST", "+5V_RLY", "RELAY_SW", "RELAY_RTN", "VBUS"):
        return "Power"
    return "Default"


JLC_4L_STACKUP_BLOCK = """\t\t(stackup
\t\t\t(layer "F.SilkS"
\t\t\t\t(type "Top Silk Screen")
\t\t\t\t(color "White")
\t\t\t)
\t\t\t(layer "F.Paste"
\t\t\t\t(type "Top Solder Paste")
\t\t\t)
\t\t\t(layer "F.Mask"
\t\t\t\t(type "Top Solder Mask")
\t\t\t\t(color "Green")
\t\t\t\t(thickness 0.01)
\t\t\t)
\t\t\t(layer "F.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "dielectric 1"
\t\t\t\t(type "prepreg")
\t\t\t\t(thickness 0.2104)
\t\t\t\t(material "7628")
\t\t\t\t(epsilon_r 4.4)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "In1.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.0152)
\t\t\t)
\t\t\t(layer "dielectric 2"
\t\t\t\t(type "core")
\t\t\t\t(thickness 1.065)
\t\t\t\t(material "FR4-Core")
\t\t\t\t(epsilon_r 4.5)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "In2.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.0152)
\t\t\t)
\t\t\t(layer "dielectric 3"
\t\t\t\t(type "prepreg")
\t\t\t\t(thickness 0.2104)
\t\t\t\t(material "7628")
\t\t\t\t(epsilon_r 4.4)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "B.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "B.Mask"
\t\t\t\t(type "Bottom Solder Mask")
\t\t\t\t(color "Green")
\t\t\t\t(thickness 0.01)
\t\t\t)
\t\t\t(layer "B.SilkS"
\t\t\t\t(type "Bottom Silk Screen")
\t\t\t\t(color "White")
\t\t\t)
\t\t\t(copper_finish "HASL lead free")
\t\t\t(dielectric_constraints no)
\t\t)
\t\t(tenting
\t\t\t(front yes)
\t\t\t(back yes)
\t\t)
"""


JLC_6L_STACKUP_BLOCK = """\t\t(stackup
\t\t\t(layer "F.SilkS"
\t\t\t\t(type "Top Silk Screen")
\t\t\t\t(color "White")
\t\t\t)
\t\t\t(layer "F.Paste"
\t\t\t\t(type "Top Solder Paste")
\t\t\t)
\t\t\t(layer "F.Mask"
\t\t\t\t(type "Top Solder Mask")
\t\t\t\t(color "Green")
\t\t\t\t(thickness 0.01)
\t\t\t)
\t\t\t(layer "F.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "dielectric 1"
\t\t\t\t(type "prepreg")
\t\t\t\t(thickness 0.0994)
\t\t\t\t(material "3313")
\t\t\t\t(epsilon_r 4.1)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "In1.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.0152)
\t\t\t)
\t\t\t(layer "dielectric 2"
\t\t\t\t(type "core")
\t\t\t\t(thickness 0.30)
\t\t\t\t(material "FR4-Core")
\t\t\t\t(epsilon_r 4.5)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "In2.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.0152)
\t\t\t)
\t\t\t(layer "dielectric 3"
\t\t\t\t(type "prepreg")
\t\t\t\t(thickness 0.2104)
\t\t\t\t(material "7628")
\t\t\t\t(epsilon_r 4.4)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "In3.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.0152)
\t\t\t)
\t\t\t(layer "dielectric 4"
\t\t\t\t(type "core")
\t\t\t\t(thickness 0.30)
\t\t\t\t(material "FR4-Core")
\t\t\t\t(epsilon_r 4.5)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "In4.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.0152)
\t\t\t)
\t\t\t(layer "dielectric 5"
\t\t\t\t(type "prepreg")
\t\t\t\t(thickness 0.0994)
\t\t\t\t(material "3313")
\t\t\t\t(epsilon_r 4.1)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "B.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "B.Mask"
\t\t\t\t(type "Bottom Solder Mask")
\t\t\t\t(color "Green")
\t\t\t\t(thickness 0.01)
\t\t\t)
\t\t\t(layer "B.SilkS"
\t\t\t\t(type "Bottom Silk Screen")
\t\t\t\t(color "White")
\t\t\t)
\t\t\t(copper_finish "ENIG")
\t\t\t(dielectric_constraints no)
\t\t)
\t\t(tenting
\t\t\t(front yes)
\t\t\t(back yes)
\t\t)
"""


def _inject_jlc_4l_stackup(board_path: Path) -> None:
    """Inject explicit JLCPCB JLC04161H-7628 4-layer stackup + via tenting into ``.kicad_pcb``."""
    txt = board_path.read_text(encoding="utf-8")
    if "(stackup" in txt or "(setup\n" not in txt:
        return
    txt = txt.replace("\t(setup\n", f"\t(setup\n{JLC_4L_STACKUP_BLOCK}", 1)
    board_path.write_text(txt, encoding="utf-8")


def _inject_jlc_6l_stackup(board_path: Path) -> None:
    """Inject explicit JLCPCB JLC06121H-3313 6-layer 1.2mm ENIG POFV stackup into ``.kicad_pcb``."""
    txt = board_path.read_text(encoding="utf-8")
    if "(stackup" in txt or "(setup\n" not in txt:
        return
    txt = txt.replace("\t(setup\n", f"\t(setup\n{JLC_6L_STACKUP_BLOCK}", 1)
    board_path.write_text(txt, encoding="utf-8")


class OracleBoard:
    def __init__(
        self,
        design: variants.DesignData,
        place_res: packer.PlacementResult,
        work_dir: Path,
        extra_ties: set[tuple[str, str]] | None = None,
        rf_keepout_rects: list[tuple[float, float, float, float]] | None = None,
        rf_fcu_notrack_rects: list[tuple[float, float, float, float]] | None = None,
        rf_match_fcu_ko: list[tuple[float, float, float, float]] | None = None,
        ep_via_array: bool = False,
        multi_pass_vias: bool = False,
        define_jlc_stackup: bool = False,
        critical_preroutes: bool = False,
        safety_netclass: bool = False,
        rf_antenna_side: str = "F",
        bcu_rf_xtal_preroutes: bool = False,
        fcu_rf_xtal_preroutes: bool = False,
    ):
        self.extra_ties: set[tuple[str, str]] = set(extra_ties or ())
        self.rf_keepout_rects: list[tuple[float, float, float, float]] = list(rf_keepout_rects or ())
        self.rf_fcu_notrack_rects: list[tuple[float, float, float, float]] = list(rf_fcu_notrack_rects or ())
        self.rf_match_fcu_ko: list[tuple[float, float, float, float]] = list(rf_match_fcu_ko or ())
        self.ep_via_array = ep_via_array
        self.multi_pass_vias = multi_pass_vias
        self.define_jlc_stackup = define_jlc_stackup
        self.critical_preroutes = critical_preroutes
        self.safety_netclass = safety_netclass
        self.rf_antenna_side = rf_antenna_side
        self.bcu_rf_xtal_preroutes = bcu_rf_xtal_preroutes
        self.fcu_rf_xtal_preroutes = fcu_rf_xtal_preroutes
        self.locked_preroute_nets: set[str] = set()
        self.preroute_ko_rects: list[tuple[tuple[float, float, float, float], tuple[int, ...]]] = []
        self.design = design
        self.spec = design.spec
        self.place = place_res.place
        self.fiducials = place_res.fiducials
        self.L = place_res.board_l
        self.W = place_res.board_w
        self.work = work_dir
        self.pofv = self.spec.pofv
        self.layers = self.spec.copper_layers
        self.tie_via = (0.35, 0.20) if self.pofv else (0.50, 0.30)
        self.min_via_dia = 0.35 if self.pofv else 0.50
        self.min_via_drill = 0.20 if self.pofv else 0.30
        self.via_pad_gap = 0.0 if self.pofv else 0.145
        self.via_pad_gap_floor = 0.0 if self.pofv else 0.10

        self.netclasses = {
            "Default": (0.12 if self.pofv else 0.11, 0.10, 0.40 if self.pofv else 0.50, 0.20 if self.pofv else 0.30),
            "Power": (0.22, 0.13, 0.45 if self.pofv else 0.55, 0.25 if self.pofv else 0.30),
            "Vin": (0.22, 0.13, 0.45 if self.pofv else 0.55, 0.25 if self.pofv else 0.30),
            "Plane": (0.20, 0.10, 0.45 if self.pofv else 0.55, 0.25 if self.pofv else 0.30),
        }
        if self.safety_netclass:
            self.netclasses["Safety"] = (0.20, 0.20, 0.45 if self.pofv else 0.55, 0.25 if self.pofv else 0.30)
        self.route_layers = ("F.Cu", "In2.Cu", "In3.Cu", "B.Cu") if self.layers == 6 else ("F.Cu", "B.Cu")
        self.raw_layer_name = "In4.Cu" if self.layers == 6 else "B.Cu"
        self.gnd_layer = IN1
        self.v33_layer = IN4 if self.layers == 6 else IN2

        pcbnew.KIID.SeedGenerator(0x50415245)
        self.board = pcbnew.NewBoard("")
        self.board.SetCopperLayerCount(self.layers)
        if self.layers == 4:
            self.board.SetLayerType(IN1, pcbnew.LT_POWER)
            self.board.SetLayerType(IN2, pcbnew.LT_POWER)
        else:
            self.board.SetLayerType(IN1, pcbnew.LT_POWER)
            self.board.SetLayerType(IN4, pcbnew.LT_POWER)

        ds = self.board.GetDesignSettings()
        ds.SetBoardThickness(MM(self.spec.thickness_mm))
        ds.m_CopperEdgeClearance = MM(EDGE_CLEARANCE)
        ds.m_HoleClearance = MM(HOLE_CLEARANCE)
        ds.m_HoleToHoleMin = MM(0.25)
        ds.m_MinThroughDrill = MM(self.min_via_drill)
        ds.m_TrackMinWidth = MM(JLC_MIN_TRACK)
        ds.m_MinClearance = MM(JLC_MIN_CLEARANCE)
        ds.m_ViasMinSize = MM(self.min_via_dia)
        ds.m_ViasMinDrill = MM(self.min_via_drill)
        ds.m_ViasMinAnnularWidth = MM(JLC_MIN_ANNULAR)
        ds.m_MicroViasMinSize = MM(0.30)
        ds.m_MicroViasMinDrill = MM(0.10)

        self.nets: dict[str, pcbnew.NETINFO_ITEM] = {}
        self.pad_net: dict[tuple[str, str], str] = {}
        for net_name, pin_list in design.nets.items():
            ni = self._net(net_name)
            for ref, pin in pin_list:
                self.pad_net[(ref, pin)] = net_name
        self.nc_set = set(design.nc)

        self.tracks: list[tuple[str, int, float, tuple[float, float], tuple[float, float]]] = []
        self.temp_raw_tracks: list[tuple[str, int, float, tuple[float, float], tuple[float, float]]] = []
        self.vias: list[tuple[str, float, float, float, float]] = []
        self.routed_tracks: list[tuple[str, int, float, tuple[float, float], tuple[float, float]]] = []
        self.routed_vias: list[tuple[str, float, float, float, float]] = []
        self.plane_connected: set[tuple[str, str]] = set()
        self.stitches: list[tuple[float, float]] = []
        self.footprints: dict[str, pcbnew.FOOTPRINT] = {}
        self.pads: list[dict] = []
        self.fp_keepouts: list[tuple[tuple[float, float, float, float], set[int], bool, bool]] = []

        j1_x = self.place["J1"][0]
        j2_x = self.place["J2"][0]
        self.j1_via_x = round(j1_x + 1.63, 3)
        self.j2_via_x = round(j2_x - 1.63, 3)
        self.raw_island_rect = (round(self.j1_via_x + 0.70, 3), RAW_ISLAND_Y0, round(self.j2_via_x - 0.70, 3), RAW_ISLAND_Y1)
        if self.layers == 6:
            # 6L runs parallel +8V_RAW North bands on In2.Cu + In3.Cu (0.30..5.80); In4.Cu is full solid +3V3 plane
            self.raw_island_rect = (round(self.j1_via_x + 0.70, 3), 0.30, round(self.j2_via_x - 0.70, 3), 5.80)

    def _net(self, name: str) -> pcbnew.NETINFO_ITEM:
        if name not in self.nets:
            item = pcbnew.NETINFO_ITEM(self.board, name)
            self.board.Add(item)
            self.nets[name] = item
        return self.nets[name]

    def _strip_silk(self, fp: pcbnew.FOOTPRINT) -> None:
        for field in fp.GetFields():
            field.SetVisible(False)
            field.SetLayer(pcbnew.F_Fab)
        for item in list(fp.GraphicalItems()):
            if item.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS):
                item.SetLayer(pcbnew.F_Fab)

    def build_base(self) -> None:
        comps = self.design.components
        for ref, comp in comps.items():
            if ref not in self.place:
                continue
            val, lib, fp_name, lcsc, jlc_class, cost, desc, _pins = comp
            fp_dir = variants.footprint_dir(lib, fp_name)
            fp = pcbnew.FootprintLoad(str(fp_dir), fp_name)
            if fp_name == "USB_C_Receptacle_HRO_TYPE-C-31-M-12":
                # Reconcile KiCad HRO footprint against manufacturer drawing (H4):
                # 0.60x1.40 mm front shield slots and -3.735 mm Y / 1.21 mm length SMD signal pads
                # (board span 19.385-20.595 mm; clears J3 NPTH holes at Y=21.125 by > 0.200 mm).
                for pad in fp.Pads():
                    py_mm = ToMM(pad.GetPosition().y)
                    if pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH and abs(py_mm - 1.05) < 0.05:
                        pad.SetDrillSize(VECTOR2I(MM(0.60), MM(1.40)))
                        pad.SetSize(VECTOR2I(MM(0.95), MM(1.75)))
                    elif pad.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and abs(py_mm + 4.045) < 0.05:
                        pos = pad.GetPosition()
                        pad.SetPosition(VECTOR2I(pos.x, MM(-3.735)))
                        pad.SetSize(VECTOR2I(pad.GetSize().x, MM(1.21)))
            elif lcsc == "C97005" and fp_name == "L_0805_2012Metric":
                # Sunlord WPN201610H (2.0 x 1.6 mm) datasheet land pattern (Codex H3 / Claude #15a):
                # 0.70 mm inner gap, 0.70 mm land length (±0.70 mm centers), 1.70 mm land width.
                for pad in fp.Pads():
                    px_mm = ToMM(pad.GetPosition().x)
                    if pad.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and abs(px_mm) > 0.1:
                        sgn = -1.0 if px_mm < 0 else 1.0
                        pad.SetPosition(VECTOR2I(MM(sgn * 0.70), 0))
                        pad.SetSize(VECTOR2I(MM(0.70), MM(1.70)))
            elif fp_name == "QFN-56-1EP_7x7mm_P0.4mm_EP4x4mm" and not self.pofv:
                # Reshape 3x3 F.Paste apertures on EP4x4 to 0.92x0.92 mm at {-1.38, 0, +1.38} (47.6% area)
                # so the 2x2 0.30 mm thermal vias at (±0.69, ±0.69) have 0.000 mm^2 paste overlap (Codex H2 / Claude #5)!
                for pad in fp.Pads():
                    if pad.GetNumber() == "" and pcbnew.F_Paste in pad.GetLayerSet().Seq():
                        px_m, py_m = ToMM(pad.GetPosition().x), ToMM(pad.GetPosition().y)
                        nx = 0.0 if abs(px_m) < 0.2 else (-1.38 if px_m < 0 else 1.38)
                        ny = 0.0 if abs(py_m) < 0.2 else (-1.38 if py_m < 0 else 1.38)
                        pad.SetPosition(VECTOR2I(MM(nx), MM(ny)))
                        pad.SetSize(VECTOR2I(MM(0.92), MM(0.92)))
            fp.SetReference(ref)
            fp.SetValue(val)
            fp.SetDNP(ref in self.design.dnp)
            fp.SetExcludedFromBOM(ref in self.design.dnp or jlc_class == "none")
            fp.SetExcludedFromPosFiles(ref in self.design.dnp or jlc_class == "none")
            fp.SetField("LCSC", lcsc)
            fp.SetField("JLC Class", jlc_class)
            self._strip_silk(fp)
            x, y, rot, side = self.place[ref]
            fp.SetPosition(VECTOR2I(MM(x), MM(y)))
            self.board.Add(fp)
            if side == "B":
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            fp.SetOrientationDegrees(float(rot))
            self.footprints[ref] = fp
            for pad in fp.Pads():
                n = self.pad_net.get((ref, str(pad.GetNumber())))
                if n:
                    pad.SetNet(self.nets[n])

        fid_lib, fid_name = variants.base_layout.FIDUCIAL
        fid_dir = variants.footprint_dir(fid_lib, fid_name)
        for ref, (x, y, side) in self.fiducials.items():
            fp = pcbnew.FootprintLoad(str(fid_dir), fid_name)
            fp.SetReference(ref)
            fp.SetValue("Fiducial")
            fp.SetBoardOnly(True)
            fp.SetExcludedFromBOM(True)
            fp.SetExcludedFromPosFiles(True)
            self._strip_silk(fp)
            fp.SetPosition(VECTOR2I(MM(x), MM(y)))
            self.board.Add(fp)
            if side == "B":
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            self.footprints[ref] = fp

        self._collect_pads()
        # Outline
        pts = [(0.0, 0.0), (self.L, 0.0), (self.L, self.W), (0.0, self.W)]
        for a, b in zip(pts, pts[1:] + pts[:1]):
            seg = pcbnew.PCB_SHAPE(self.board)
            seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
            seg.SetLayer(pcbnew.Edge_Cuts)
            seg.SetWidth(MM(0.1))
            seg.SetStart(VECTOR2I(MM(a[0]), MM(a[1])))
            seg.SetEnd(VECTOR2I(MM(b[0]), MM(b[1])))
            self.board.Add(seg)

    def _collect_pads(self) -> None:
        self.pads = []
        self.fp_keepouts = []
        for ref, fp in self.footprints.items():
            is_fid = ref.startswith("FID")
            for z in fp.Zones():
                if z.GetIsRuleArea():
                    zbox = z.GetBoundingBox()
                    self.fp_keepouts.append((
                        (ToMM(zbox.GetLeft()), ToMM(zbox.GetTop()), ToMM(zbox.GetRight()), ToMM(zbox.GetBottom())),
                        set(z.GetLayerSet().CuStack()),
                        z.GetDoNotAllowTracks(),
                        z.GetDoNotAllowVias(),
                    ))
            for p in fp.Pads():
                lset = set(p.GetLayerSet().CuStack())
                drill = ToMM(p.GetDrillSize().x)
                if not lset and drill == 0.0 and not is_fid:
                    continue
                box = p.GetBoundingBox()
                cx, cy = ToMM(p.GetPosition().x), ToMM(p.GetPosition().y)
                self.pads.append({
                    "ref": ref,
                    "number": str(p.GetNumber()),
                    "net": p.GetNetname(),
                    "rect": (ToMM(box.GetLeft()), ToMM(box.GetTop()), ToMM(box.GetRight()), ToMM(box.GetBottom())),
                    "center": (cx, cy),
                    "layers": lset,
                    "smd": p.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and bool(lset & {F, B}),
                    "npth": p.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH,
                    "fiducial": is_fid,
                    "drill": drill,
                })
        inner_rf_lays = {IN1, IN2, B} if self.layers == 4 else {IN1, IN2, IN3, IN4, B}
        for krect in self.rf_keepout_rects:
            self.fp_keepouts.append((krect, inner_rf_lays, True, True))
            self.fp_keepouts.append((krect, {F}, False, True))
        for frect in self.rf_fcu_notrack_rects:
            self.fp_keepouts.append((frect, {F}, True, True))

    def pad(self, ref: str, num: str) -> dict:
        return next(p for p in self.pads if p["ref"] == ref and p["number"] == num)

    def _emit_track(self, net: str, layer: int, width: float, a: tuple[float, float], b: tuple[float, float]) -> None:
        if math.dist(a, b) < 1e-4:
            return
        t = pcbnew.PCB_TRACK(self.board)
        t.SetNet(self.nets[net])
        t.SetLayer(layer)
        t.SetWidth(MM(width))
        t.SetStart(VECTOR2I(MM(a[0]), MM(a[1])))
        t.SetEnd(VECTOR2I(MM(b[0]), MM(b[1])))
        self.board.Add(t)

    def _emit_via(self, net: str, x: float, y: float, dia: float, drill: float) -> None:
        v = pcbnew.PCB_VIA(self.board)
        v.SetNet(self.nets[net])
        v.SetViaType(pcbnew.VIATYPE_THROUGH)
        v.SetLayerPair(F, B)
        v.SetPosition(VECTOR2I(MM(x), MM(y)))
        v.SetWidth(MM(dia))
        v.SetDrill(MM(drill))
        self.board.Add(v)

    def _nc(self, net: str) -> str:
        if self.safety_netclass and net == "PIN5_SAFETY":
            return "Safety"
        return _net_class(net)

    def _need(self, clearance: float | None, net: str, other: str) -> float:
        if clearance is not None:
            return clearance
        return max(self.netclasses[self._nc(net)][1], self.netclasses[self._nc(other)][1])

    def via_ok(
        self,
        net: str,
        x: float,
        y: float,
        dia: float,
        drill: float,
        clearance: float = 0.14,
        dam: float | None = None,
        allow_in_pad: bool | None = None,
        check_raw_band: bool = True,
    ) -> bool:
        if dam is None:
            dam = self.via_pad_gap
        if allow_in_pad is None:
            allow_in_pad = self.pofv
        r = dia / 2.0
        if not _in_rect((0.0, 0.0, self.L, self.W), x, y, EDGE_CLEARANCE + r):
            return False
        # Avoid blocking the North +8V_RAW strip with foreign GND/+3V3 vias
        if check_raw_band and net != "+8V_RAW":
            if _in_rect(self.raw_island_rect, x, y, -(r + 0.35)):
                return False
        reach_pad = r + max(0.35, dam, HOLE_CLEARANCE + 0.05, clearance) + 0.05
        for p in self.pads:
            pr = p["rect"]
            if x + reach_pad < pr[0] or x - reach_pad > pr[2] or y + reach_pad < pr[1] or y - reach_pad > pr[3]:
                continue
            gap = _rect_point_dist(pr, x, y) - r
            hgap = _rect_point_dist(pr, x, y) - drill / 2.0
            if p["fiducial"]:
                need = 0.45
            elif not p["smd"]:
                min_gap = (EDGE_CLEARANCE + 0.05) if p["npth"] else (HOLE_CLEARANCE + 0.08)
                if gap < min_gap:
                    return False
                continue
            elif p["net"] == net:
                if allow_in_pad:
                    continue
                need = dam
            else:
                need = clearance if allow_in_pad else max(clearance, dam)
                if hgap < HOLE_CLEARANCE + 0.02:
                    return False
            if gap < need:
                return False
        for onet, vx, vy, vd, vdrill in self.vias + self.routed_vias:
            dist = math.hypot(vx - x, vy - y)
            if dist - (drill + vdrill) / 2.0 < 0.26:
                return False
            if onet == net:
                continue
            need = max(self._need(clearance, net, onet), HOLE_CLEARANCE - (min(dia, vd) - max(drill, vdrill)) / 2.0 + 0.02)
            if dist - r - vd / 2.0 < need:
                return False
        for onet, _lay, w, a, b in self.tracks + self.routed_tracks:
            if onet == net:
                continue
            dseg = _seg_point_dist(a, b, (x, y)) - w / 2.0
            if dseg - r < self._need(clearance, net, onet) or dseg - drill / 2.0 < HOLE_CLEARANCE + 0.02:
                return False
        for krect, _klays, _nt, nv in self.fp_keepouts:
            if nv and _rect_point_dist(krect, x, y) < r + 0.05:
                return False
        return True

    def track_ok(self, net: str, layer: int, width: float, a: tuple[float, float], b: tuple[float, float], clearance: float = 0.14) -> bool:
        edge = EDGE_CLEARANCE + width / 2.0
        if not (_in_rect((0.0, 0.0, self.L, self.W), a[0], a[1], edge) and _in_rect((0.0, 0.0, self.L, self.W), b[0], b[1], edge)):
            return False
        for krect, klays, nt, _nv in self.fp_keepouts:
            if nt and layer in klays and _seg_rect_dist(a, b, krect) < width / 2.0 + 0.05:
                return False
        for p in self.pads:
            if p["net"] == net and not p["fiducial"]:
                continue
            if p["smd"] and layer not in p["layers"] and not p["fiducial"]:
                continue
            p_clr = max(clearance, 0.135) if _net_class(p["net"]) in ("Power", "Vin") else clearance
            if p["npth"]:
                need = EDGE_CLEARANCE + width / 2.0 + 0.04
            else:
                need = p_clr + width / 2.0 + (0.25 if p["fiducial"] else (0.10 if not p["smd"] else 0.0))
            if _seg_rect_dist(a, b, p["rect"]) < need:
                return False
        for onet, olay, w, ca, cb in self.tracks + self.routed_tracks:
            if onet == net or olay != layer:
                continue
            steps = max(2, int(math.dist(a, b) / 0.1) + 1)
            t_clr = max(clearance, 0.135) if _net_class(onet) in ("Power", "Vin") else clearance
            need = t_clr + (width + w) / 2.0
            for i in range(steps + 1):
                t = i / steps
                pt = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
                if _seg_point_dist(ca, cb, pt) < need:
                    return False
        for onet, vx, vy, vd, _vd in self.vias + self.routed_vias:
            if onet == net:
                continue
            v_clr = max(clearance, 0.135) if _net_class(onet) in ("Power", "Vin") else clearance
            if _seg_point_dist(a, b, (vx, vy)) < width / 2.0 + vd / 2.0 + v_clr:
                return False
        return True

    def add_pass_through(self) -> None:
        raw_ys: dict[str, list[float]] = {"J1": [], "J2": []}
        pass_via_spec = (0.55, 0.30) if self.multi_pass_vias else PASS_VIA
        pass_vias_per_pin = 3 if self.multi_pass_vias else 1
        for ref, via_x, step_x in (("J1", self.j1_via_x, -0.70), ("J2", self.j2_via_x, 0.70)):
            for num, net in PASS_PINS.items():
                p = self.pad(ref, num)
                px, py = p["center"]
                x0, y0, x1, y1 = p["rect"]
                w_stub = round(min(x1 - x0, y1 - y0, 0.65 if self.multi_pass_vias else 0.70), 3)
                last_vx = via_x
                for k in range(pass_vias_per_pin):
                    vx = round(via_x + k * step_x, 3)
                    self.vias.append((net, vx, py, pass_via_spec[0], pass_via_spec[1]))
                    last_vx = vx
                self.tracks.append((net, F, w_stub, (px, py), (last_vx, py)))
                if self.multi_pass_vias and net == "GND":
                    self.tracks.append((net, B, 0.70, (via_x, py), (last_vx, py)))
                self.plane_connected.add((ref, num))
                if net == "+8V_RAW":
                    raw_ys[ref].append(py)
        self._raw_ys = raw_ys
        # Pre-route J1/J2 feeders into self.raw_island_rect and put only a thin temporary
        # routing bridge into self.temp_raw_tracks so solid zone fills carry the 2 A bus without
        # creating an immutable copper wall against North-edge GND/+3V3 tie vias.
        if self.layers == 4:
            x_left = round(self.j1_via_x + RAW_FEED_INSET, 3)
            x_right = round(self.j2_via_x - RAW_FEED_INSET, 3)
            b_w = 0.90 if self.multi_pass_vias else 0.70
            spine_w = 1.30 if self.multi_pass_vias else 0.70
            y_top = 0.95 if self.multi_pass_vias else 0.70
            self.temp_raw_tracks.append(("+8V_RAW", B, 0.30, (x_left, y_top), (x_right, y_top)))
            for vx, fx, step_x, ys in (
                (self.j1_via_x, x_left, -0.70, raw_ys["J1"]),
                (self.j2_via_x, x_right, 0.70, raw_ys["J2"]),
            ):
                outer_vx = round(vx + (pass_vias_per_pin - 1) * step_x, 3)
                for py in ys:
                    self.tracks.append(("+8V_RAW", B, b_w, (outer_vx, py), (fx, py)))
                all_y = sorted([*ys, y_top, 1.30])
                self.tracks.append(("+8V_RAW", B, spine_w, (fx, all_y[0]), (fx, all_y[-1])))
        else:
            x_left = round(self.j1_via_x + RAW_FEED_INSET, 3)
            x_right = round(self.j2_via_x - RAW_FEED_INSET, 3)
            for sp_layer in (IN2, IN3):
                self.temp_raw_tracks.append(("+8V_RAW", sp_layer, 0.30, (x_left, 0.70), (x_right, 0.70)))
                for vx, fx, ys in ((self.j1_via_x, x_left, raw_ys["J1"]), (self.j2_via_x, x_right, raw_ys["J2"])):
                    for py in ys:
                        self.tracks.append(("+8V_RAW", sp_layer, 0.70, (vx, py), (fx, py)))
                    all_y = sorted([*ys, 0.70, 1.05])
                    self.tracks.append(("+8V_RAW", sp_layer, 0.70, (fx, all_y[0]), (fx, all_y[-1])))

    def add_usb_ground(self) -> None:
        shells = [p for p in self.pads if p["ref"] == "J3" and p["number"] in ("SH", "S1")]
        if not shells:
            return
        sh_num = shells[0]["number"]
        ends = [p for p in self.pads if p["ref"] == "J3" and p["net"] == "GND" and p["number"] != sh_num]
        usb_layer = next(iter(ends[0]["layers"] & {F, B})) if ends else next(iter(shells[0]["layers"] & {F, B}))
        if len(shells[0]["layers"]) > 2:
            # PTH shell pads already pierce every inner/outer GND plane layer
            self.plane_connected.add(("J3", sh_num))
        else:
            for side_fn in (min, max):
                x = side_fn(p["center"][0] for p in shells)
                pair = sorted((p for p in shells if abs(p["center"][0] - x) < 0.2), key=lambda p: p["center"][1])
                if not pair:
                    continue
                mid = round((pair[0]["rect"][3] + pair[-1]["rect"][1]) / 2.0, 3)
                for dy in (0.0, 0.3, -0.3):
                    for dx in (0.0, -0.6, 0.6, -0.9, 0.9):
                        vx, vy = round(x + dx, 3), round(mid + dy, 3)
                        if self.via_ok("GND", vx, vy, self.tie_via[0], self.tie_via[1], clearance=0.12) and all(
                            self.track_ok("GND", usb_layer, 0.22, sp["center"], (vx, vy), clearance=0.14) for sp in pair
                        ):
                            self.vias.append(("GND", vx, vy, self.tie_via[0], self.tie_via[1]))
                            for sp in pair:
                                self.tracks.append(("GND", usb_layer, 0.22, sp["center"], (vx, vy)))
                            self.plane_connected.add(("J3", sh_num))
                            break
                    if ("J3", sh_num) in self.plane_connected:
                        break
        for end in [p for p in self.pads if p["ref"] == "J3" and p["net"] == "GND" and p["number"] != sh_num]:
            front = min(shells, key=lambda s: math.dist(s["center"], end["center"]))
            mid_pt = (end["center"][0], front["center"][1])
            if (
                math.dist(front["center"], end["center"]) < 3.5
                and self.track_ok("GND", usb_layer, 0.20, end["center"], mid_pt, clearance=0.14)
                and self.track_ok("GND", usb_layer, 0.20, mid_pt, front["center"], clearance=0.14)
            ):
                self.tracks.append(("GND", usb_layer, 0.20, end["center"], mid_pt))
                self.tracks.append(("GND", usb_layer, 0.20, mid_pt, front["center"]))
                self.plane_connected.add((end["ref"], end["number"]))

    def _fan_offsets(self) -> list[tuple[float, float]]:
        pts = []
        for r in (0.0, 0.45, 0.65, 0.85, 1.1, 1.4, 1.8, 2.2, 2.8, 3.4):
            if r == 0.0:
                pts.append((0.0, 0.0))
                continue
            for deg in range(0, 360, 30):
                pts.append((round(r * math.cos(math.radians(deg)), 3), round(r * math.sin(math.radians(deg)), 3)))
        return pts

    @staticmethod
    def _simplify_path(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if len(pts) <= 2:
            return pts
        out = [pts[0]]
        for pt in pts[1:-1]:
            ax, ay = out[-1]
            bx, by = pt
            # Defer dropping pt until we compare vs next point? Check out[-1], pt, next below
            out.append(pt)
        simplified = [out[0]]
        for i in range(1, len(out) - 1):
            ax, ay = simplified[-1]
            bx, by = out[i]
            cx, cy = out[i + 1]
            if abs((bx - ax) * (cy - by) - (by - ay) * (cx - bx)) > 1e-6:
                simplified.append((bx, by))
        simplified.append(out[-1])
        return simplified

    def _bfs_plane_tie(
        self,
        p: dict,
        net: str,
        layer: int,
        track_w: float,
        clearance: float = 0.105,
        radius: float = 4.2,
        check_raw_band: bool = True,
        emit_live: bool = False,
        dam: float | None = None,
    ) -> bool:
        cx, cy = p["center"]
        grid = 0.05
        edge_pad = EDGE_CLEARANCE + track_w / 2.0 + 0.06
        ex0 = int(math.ceil(edge_pad / grid))
        ey0 = int(math.ceil(edge_pad / grid))
        ex1 = int((self.L - edge_pad) / grid)
        ey1 = int((self.W - edge_pad) / grid)
        gx0 = max(ex0, int((cx - radius) / grid))
        gx1 = min(ex1, int((cx + radius) / grid) + 1)
        gy0 = max(ey0, int((cy - radius) / grid))
        gy1 = min(ey1, int((cy + radius) / grid) + 1)
        bw, bh = gx1 - gx0 + 1, gy1 - gy0 + 1
        if bw <= 0 or bh <= 0:
            return False
        blocked = bytearray(bw * bh)

        def mark_box(x0: float, y0: float, x1: float, y1: float, grow: float) -> None:
            ix0, ix1 = max(gx0, int((x0 - grow) / grid)), min(gx1, int((x1 + grow) / grid) + 1)
            iy0, iy1 = max(gy0, int((y0 - grow) / grid)), min(gy1, int((y1 + grow) / grid) + 1)
            for ix in range(ix0, ix1 + 1):
                px = ix * grid
                off = (ix - gx0) * bh
                for iy in range(iy0, iy1 + 1):
                    if _rect_point_dist((x0, y0, x1, y1), px, iy * grid) < grow:
                        blocked[off + (iy - gy0)] = 1

        def mark_seg(ca: tuple[float, float], cb: tuple[float, float], grow: float) -> None:
            ix0, ix1 = max(gx0, int((min(ca[0], cb[0]) - grow) / grid)), min(gx1, int((max(ca[0], cb[0]) + grow) / grid) + 1)
            iy0, iy1 = max(gy0, int((min(ca[1], cb[1]) - grow) / grid)), min(gy1, int((max(ca[1], cb[1]) + grow) / grid) + 1)
            for ix in range(ix0, ix1 + 1):
                px = ix * grid
                off = (ix - gx0) * bh
                for iy in range(iy0, iy1 + 1):
                    if _seg_point_dist(ca, cb, (px, iy * grid)) < grow:
                        blocked[off + (iy - gy0)] = 1

        for krect, klays, nt, _nv in self.fp_keepouts:
            if nt and layer in klays:
                mark_box(*krect, track_w / 2.0 + 0.05)

        for op in self.pads:
            if op["net"] == net and not op["fiducial"]:
                continue
            op_clr = max(clearance, 0.135) if _net_class(op["net"]) in ("Power", "Vin") else clearance
            if op["fiducial"]:
                grow = track_w / 2.0 + op_clr + 0.35
                mark_box(*op["rect"], grow)
            elif not op["smd"]:
                mark_box(*op["rect"], track_w / 2.0 + op_clr + 0.08)
                if op["drill"] > 0:
                    mark_box(op["center"][0], op["center"][1], op["center"][0], op["center"][1], track_w / 2.0 + op["drill"] / 2.0 + HOLE_CLEARANCE + 0.025)
            elif layer in op["layers"]:
                mark_box(*op["rect"], track_w / 2.0 + op_clr)

        for onet, olay, ow, ca, cb in self.tracks + self.routed_tracks:
            if onet != net and olay == layer:
                t_clr = max(clearance, 0.135) if _net_class(onet) in ("Power", "Vin") else clearance
                mark_seg(ca, cb, track_w / 2.0 + ow / 2.0 + t_clr)

        for onet, vx, vy, vd, dr in self.vias + self.routed_vias:
            if onet != net:
                v_clr = max(clearance, 0.135) if _net_class(onet) in ("Power", "Vin") else clearance
                mark_box(vx, vy, vx, vy, track_w / 2.0 + max(vd / 2.0 + v_clr, dr / 2.0 + HOLE_CLEARANCE + 0.025))

        sx = max(gx0, min(gx1, round(cx / grid)))
        sy = max(gy0, min(gy1, round(cy / grid)))
        blocked[(sx - gx0) * bh + (sy - gy0)] = 0
        px0, py0, px1, py1 = p["rect"]
        for ix in range(max(gx0, int(px0 / grid)), min(gx1, int(px1 / grid) + 1)):
            for iy in range(max(gy0, int(py0 / grid)), min(gy1, int(py1 / grid) + 1)):
                if px0 <= ix * grid <= px1 and py0 <= iy * grid <= py1:
                    blocked[(ix - gx0) * bh + (iy - gy0)] = 0

        dia, dr = self.tie_via
        same_vias = [
            (vx, vy)
            for on, vx, vy, _d, _h in self.vias + self.routed_vias
            if on == net and math.dist((cx, cy), (vx, vy)) <= radius + 0.5
        ]
        # Graph-flood plane-connected same-net tracks on `layer` reachable from any same-net via or THT pad
        seeds: list[tuple[float, float]] = [
            (vx, vy) for on, vx, vy, _d, _h in self.vias + self.routed_vias if on == net
        ] + [
            op["center"] for op in self.pads if op["net"] == net and not op["smd"] and not op["fiducial"]
        ]
        layer_tracks = [(ca, cb) for on, ol, _ow, ca, cb in self.tracks + self.routed_tracks if on == net and ol == layer]
        conn_flags = [False] * len(layer_tracks)
        for idx_t, (ca, cb) in enumerate(layer_tracks):
            if any(_seg_point_dist(ca, cb, sp) <= 0.18 for sp in seeds):
                conn_flags[idx_t] = True
        changed_conn = True
        while changed_conn:
            changed_conn = False
            for idx_t, (ca, cb) in enumerate(layer_tracks):
                if conn_flags[idx_t]:
                    continue
                for j_t, (da, db) in enumerate(layer_tracks):
                    if conn_flags[j_t] and (
                        _seg_point_dist(da, db, ca) <= 0.08 or _seg_point_dist(da, db, cb) <= 0.08
                    ):
                        conn_flags[idx_t] = True
                        changed_conn = True
                        break

        goal_grid = bytearray(bw * bh)
        goal_snap: dict[tuple[int, int], tuple[float, float]] = {}
        snap_tol = 0.12

        def mark_goal_pt(gx_i: int, gy_i: int, spt: tuple[float, float]) -> None:
            if gx0 <= gx_i <= gx1 and gy0 <= gy_i <= gy1:
                px_m, py_m = gx_i * grid, gy_i * grid
                if px0 <= px_m <= px1 and py0 <= py_m <= py1:
                    return
                idx_c = (gx_i - gx0) * bh + (gy_i - gy0)
                if not blocked[idx_c]:
                    goal_grid[idx_c] = 1
                    goal_snap[(gx_i, gy_i)] = spt

        for svx, svy in same_vias:
            for gx_i in range(max(gx0, int((svx - snap_tol) / grid)), min(gx1, int((svx + snap_tol) / grid) + 1)):
                for gy_i in range(max(gy0, int((svy - snap_tol) / grid)), min(gy1, int((svy + snap_tol) / grid) + 1)):
                    if math.dist((svx, svy), (gx_i * grid, gy_i * grid)) <= snap_tol:
                        mark_goal_pt(gx_i, gy_i, (svx, svy))

        for idx_t, (ca, cb) in enumerate(layer_tracks):
            if not conn_flags[idx_t]:
                continue
            if min(_rect_point_dist((cx - radius - 0.5, cy - radius - 0.5, cx + radius + 0.5, cy + radius + 0.5), ca[0], ca[1]),
                   _rect_point_dist((cx - radius - 0.5, cy - radius - 0.5, cx + radius + 0.5, cy + radius + 0.5), cb[0], cb[1])) > 1.0 and \
               _seg_point_dist(ca, cb, (cx, cy)) > radius + 0.5:
                continue
            dx_s, dy_s = cb[0] - ca[0], cb[1] - ca[1]
            slen2 = dx_s * dx_s + dy_s * dy_s
            for gx_i in range(max(gx0, int((min(ca[0], cb[0]) - snap_tol) / grid)), min(gx1, int((max(ca[0], cb[0]) + snap_tol) / grid) + 1)):
                for gy_i in range(max(gy0, int((min(ca[1], cb[1]) - snap_tol) / grid)), min(gy1, int((max(ca[1], cb[1]) + snap_tol) / grid) + 1)):
                    px_m, py_m = gx_i * grid, gy_i * grid
                    t_proj = 0.0 if slen2 == 0.0 else max(0.0, min(1.0, ((px_m - ca[0]) * dx_s + (py_m - ca[1]) * dy_s) / slen2))
                    proj = (round(ca[0] + t_proj * dx_s, 3), round(ca[1] + t_proj * dy_s, 3))
                    if math.dist((px_m, py_m), proj) <= snap_tol:
                        mark_goal_pt(gx_i, gy_i, proj)

        q = deque([(sx, sy)])
        parent: dict[tuple[int, int], tuple[int, int] | None] = {(sx, sy): None}
        goal: tuple[int, int] | None = None
        snap_pt: tuple[float, float] | None = None
        dropped_via: tuple[float, float] | None = None
        steps = 0
        while q and steps < 45000:
            steps += 1
            ix, iy = q.popleft()
            gx, gy = round(ix * grid, 3), round(iy * grid, 3)
            if (self.pofv or (ix, iy) != (sx, sy)) and math.dist((cx, cy), (gx, gy)) <= radius:
                if goal_grid[(ix - gx0) * bh + (iy - gy0)]:
                    goal = (ix, iy)
                    snap_pt = goal_snap[(ix, iy)]
                    break
                if (self.pofv or (ix % 2 == 0 and iy % 2 == 0)) and self.via_ok(net, gx, gy, dia, dr, clearance=clearance, dam=dam, check_raw_band=check_raw_band):
                    goal = (ix, iy)
                    dropped_via = (gx, gy)
                    break
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
                nix, niy = ix + dx, iy + dy
                if gx0 <= nix <= gx1 and gy0 <= niy <= gy1:
                    nxt = (nix, niy)
                    if nxt not in parent and not blocked[(nix - gx0) * bh + (niy - gy0)]:
                        if math.dist((cx, cy), (nix * grid, niy * grid)) <= radius:
                            parent[nxt] = (ix, iy)
                            q.append(nxt)

        if goal is None:
            return False

        if dropped_via is not None:
            self.vias.append((net, dropped_via[0], dropped_via[1], dia, dr))
            if emit_live:
                self._emit_via(net, dropped_via[0], dropped_via[1], dia, dr)

        pts: list[tuple[float, float]] = []
        cur: tuple[int, int] | None = goal
        while cur is not None:
            pts.append((round(cur[0] * grid, 3), round(cur[1] * grid, 3)))
            cur = parent[cur]
        pts.reverse()
        pts[0] = (cx, cy)
        if snap_pt is not None:
            pts.append(snap_pt)
        pts = self._simplify_path(pts)
        for a, b in zip(pts, pts[1:]):
            self.tracks.append((net, layer, track_w, a, b))
            if emit_live:
                self._emit_track(net, layer, track_w, a, b)
        self.plane_connected.add((p["ref"], p["number"]))
        return True

    def _fan_pad(self, p: dict, offsets: list[tuple[float, float]], clearance: float = 0.14, reach: float = 1.6, check_raw_band: bool = True, dam: float | None = None) -> bool:
        net = p["net"]
        (layer,) = p["layers"] & {F, B}
        cx, cy = p["center"]
        x0, y0, x1, y1 = p["rect"]
        area = (x1 - x0) * (y1 - y0)
        pad_w = min(x1 - x0, y1 - y0)
        stub_w = 0.11 if pad_w < 0.30 else 0.18
        dia, drill = self.tie_via
        # Large thermal/exposed pads: optional 3x3 array (e.g. U1.57 QFN-56 EP) else single interior via
        if area >= 4.0:
            if self.ep_via_array and p["ref"] == "U1":
                emitted = 0
                if not self.pofv and min(x1 - x0, y1 - y0) <= 4.15:
                    coords = (-0.69, 0.69)
                else:
                    ep_step = min(1.40, round(min(x1 - x0, y1 - y0) * 0.5 - 0.70, 2))
                    coords = (-ep_step, 0.0, ep_step)
                for dx in coords:
                    for dy in coords:
                        vx, vy = round(cx + dx, 3), round(cy + dy, 3)
                        if self.via_ok(net, vx, vy, dia, drill, clearance=clearance, dam=0.0, allow_in_pad=True, check_raw_band=check_raw_band):
                            self.vias.append((net, vx, vy, dia, drill))
                            emitted += 1
                if emitted > 0:
                    self.plane_connected.add((p["ref"], p["number"]))
                    return True
            cands: list[tuple[float, float]] = []
            gy = y0 + 0.45
            while gy <= y1 - 0.45:
                gx = x0 + 0.45
                while gx <= x1 - 0.45:
                    cands.append((round(gx, 3), round(gy, 3)))
                    gx += 0.50
                gy += 0.50
            cands.sort(key=lambda pt: math.dist(pt, (cx, cy)))
            for vx, vy in [(round(cx, 3), round(cy, 3)), *cands]:
                if self.via_ok(net, vx, vy, dia, drill, clearance=clearance, dam=dam, check_raw_band=check_raw_band):
                    self.vias.append((net, vx, vy, dia, drill))
                    self.plane_connected.add((p["ref"], p["number"]))
                    return True
        # On 6L (POFV), drop an in-pad via FIRST before trying stub-trace offsets
        if self.pofv and self.via_ok(net, round(cx, 3), round(cy, 3), dia, drill, clearance=clearance, dam=dam, allow_in_pad=True, check_raw_band=check_raw_band):
            self.vias.append((net, round(cx, 3), round(cy, 3), dia, drill))
            self.plane_connected.add((p["ref"], p["number"]))
            return True
        # Try reusing an existing nearby same-net via first
        reuse_reach = 0.6 if self.pofv else reach
        for onet, vx, vy, _vd, _vh in self.vias:
            if onet == net and math.dist((cx, cy), (vx, vy)) <= reuse_reach:
                if self.track_ok(net, layer, stub_w, (cx, cy), (vx, vy), clearance=clearance):
                    self.tracks.append((net, layer, stub_w, (cx, cy), (vx, vy)))
                    self.plane_connected.add((p["ref"], p["number"]))
                    return True
        fine_pad = pad_w < 0.35
        for dx, dy in offsets:
            if (not self.pofv) and fine_pad and dx == 0.0 and dy == 0.0:
                continue
            vx, vy = round(cx + dx, 3), round(cy + dy, 3)
            if self.via_ok(net, vx, vy, dia, drill, clearance=clearance, dam=dam, check_raw_band=check_raw_band):
                if dx == 0.0 and dy == 0.0:
                    self.vias.append((net, vx, vy, dia, drill))
                    self.plane_connected.add((p["ref"], p["number"]))
                    return True
                if self.track_ok(net, layer, stub_w, (cx, cy), (vx, vy), clearance=clearance):
                    self.vias.append((net, vx, vy, dia, drill))
                    self.tracks.append((net, layer, stub_w, (cx, cy), (vx, vy)))
                    self.plane_connected.add((p["ref"], p["number"]))
                    return True
        return False

    def fan_out_planes(self) -> None:
        offsets = self._fan_offsets()
        # Pre-route +3V3 pads, large QFN/WROOM GND thermal EPs, and accessible 4L GND pads before autorouting.
        # Priority order: +3V3 first, then thermal EPs (area >= 4.0), then extra_ties, then remaining GND sorted spatially.
        ordered = sorted(
            self.pads,
            key=lambda q: (
                0 if q["net"] == "+3V3" else (1 if (q["rect"][2] - q["rect"][0]) * (q["rect"][3] - q["rect"][1]) >= 4.0 else (2 if (q["ref"], q["number"]) in self.extra_ties else 3)),
                round(q["center"][0] / 2.5) if q["net"] == "GND" else 0,
                round(q["center"][1] / 2.5) if q["net"] == "GND" else 0,
                q["ref"],
                q["number"],
            ),
        )
        for p in ordered:
            if not p["smd"] or p["fiducial"] or (p["ref"], p["number"]) in self.plane_connected:
                continue
            r = p["rect"]
            area = (r[2] - r[0]) * (r[3] - r[1])
            pad_w = min(r[2] - r[0], r[3] - r[1])
            (layer,) = p["layers"] & {F, B}
            if self.layers == 4 and area < 4.0 and (p["ref"], p["number"]) not in self.extra_ties:
                continue
            if (p["ref"], p["number"]) in self.extra_ties and p["net"] in ("GND", "+3V3"):
                if self.pofv or pad_w >= 0.30:
                    if not (
                        self._fan_pad(p, offsets, clearance=0.14, reach=1.2, check_raw_band=True)
                        or self._fan_pad(p, offsets, clearance=0.11, reach=1.2, check_raw_band=True)
                        or self._fan_pad(p, offsets, clearance=0.11, reach=1.2, check_raw_band=False)
                    ):
                        pass
                continue
            if p["net"] == "+3V3":
                if pad_w < 0.30:
                    if self.pofv:
                        if not self._fan_pad(p, offsets, clearance=0.105, reach=0.6, check_raw_band=True):
                            self._fan_pad(p, offsets, clearance=0.105, reach=0.6, check_raw_band=False)
                else:
                    if not self._fan_pad(p, offsets, clearance=0.13, reach=2.0, check_raw_band=True):
                        self._fan_pad(p, offsets, clearance=0.11, reach=2.5, check_raw_band=False)
            elif p["net"] == "GND":
                if area >= 4.0:
                    if not (
                        self._fan_pad(p, offsets, clearance=0.11, reach=2.2, check_raw_band=True)
                        or self._fan_pad(p, offsets, clearance=0.11, reach=2.2, check_raw_band=False)
                        or self._bfs_plane_tie(p, "GND", layer, 0.16, clearance=0.11, radius=4.5, check_raw_band=True)
                    ):
                        self._bfs_plane_tie(p, "GND", layer, 0.16, clearance=0.11, radius=4.5, check_raw_band=False)
                elif p["ref"] == "X1":
                    if not self._fan_pad(p, offsets, clearance=0.11, reach=1.5, check_raw_band=True):
                        self._fan_pad(p, offsets, clearance=0.11, reach=1.5, check_raw_band=False)
                elif self.pofv and p["ref"] != "U1":
                    cx, cy = round(p["center"][0], 3), round(p["center"][1], 3)
                    dia, drill = self.tie_via
                    if (
                        self.via_ok("GND", cx, cy, dia, drill, clearance=0.14, allow_in_pad=True, check_raw_band=True)
                        or self.via_ok("GND", cx, cy, dia, drill, clearance=0.14, allow_in_pad=True, check_raw_band=False)
                    ):
                        self.vias.append(("GND", cx, cy, dia, drill))
                        self.plane_connected.add((p["ref"], p["number"]))

    def _drop_local_via(self, net: str, p: dict, layer: int, stub_w: float, offsets: list[tuple[float, float]]) -> bool:
        """Drop a nearby via on ``net`` and tie pad ``p`` to it on ``layer`` if legal."""
        dia, drill = self.tie_via
        cx, cy = p["center"]
        # Reuse close existing via first
        for onet, vx, vy, _vd, _vh in self.vias:
            if onet == net and math.dist((cx, cy), (vx, vy)) <= 1.2:
                if self.track_ok(net, layer, stub_w, (cx, cy), (vx, vy), clearance=0.11):
                    self.tracks.append((net, layer, stub_w, (cx, cy), (vx, vy)))
                    self.plane_connected.add((p["ref"], p["number"]))
                    return True
        for dx, dy in offsets:
            vx, vy = round(cx + dx, 3), round(cy + dy, 3)
            if self.via_ok(net, vx, vy, dia, drill, clearance=0.11, check_raw_band=(net != "+8V_RAW")):
                if self.track_ok(net, layer, stub_w, (cx, cy), (vx, vy), clearance=0.11):
                    self.vias.append((net, vx, vy, dia, drill))
                    self.tracks.append((net, layer, stub_w, (cx, cy), (vx, vy)))
                    self.plane_connected.add((p["ref"], p["number"]))
                    return True
        return False

    def add_critical_preroutes(self) -> None:
        """Pre-route SE-corner RF (50-ohm F.Cu + via fence), 40 MHz XTAL (U0RXD-clear), Buck hot loop, and U1 decoupling."""
        self.locked_preroute_nets = set()
        self.preroute_ko_rects = []

        # 1. 50-ohm F.Cu RF chain: U1.1 -> neck -> C_RF1.1 -> L2.1 ; L2.2 -> C_RF2.1 -> J4.1
        u1_1 = self.pad("U1", "1")["center"]
        crf1_1 = self.pad("C_RF1", "1")["center"]
        l2_1 = self.pad("L2", "1")["center"]
        l2_2 = self.pad("L2", "2")["center"]
        crf2_1 = self.pad("C_RF2", "1")["center"]
        j4_1 = self.pad("J4", "1")["center"]
        rf_neck = (round(u1_1[0] + 0.50, 3), u1_1[1])
        self.tracks.append(("RF_ANT", F, 0.22, u1_1, rf_neck))
        self.tracks.append(("RF_ANT", F, 0.36, rf_neck, crf1_1))
        self.tracks.append(("RF_ANT", F, 0.36, crf1_1, l2_1))
        self.tracks.append(("RF_UFL", F, 0.36, l2_2, crf2_1))
        self.tracks.append(("RF_UFL", F, 0.36, crf2_1, j4_1))
        self.locked_preroute_nets.update({"RF_ANT", "RF_UFL"})

        # 2. 40 MHz XTAL_P / XTAL_N cleanly on F.Cu (0 vias, clearing U1.49/50 U0TXD/U0RXD)
        u1_54 = self.pad("U1", "54")["center"]
        x1_1 = self.pad("X1", "1")["center"]
        c30_1 = self.pad("C30", "1")["center"]
        xtalp_wp = (u1_54[0], round(u1_54[1] + 1.05, 3))
        self.tracks.append(("XTAL_P", F, 0.14, u1_54, xtalp_wp))
        self.tracks.append(("XTAL_P", F, 0.14, xtalp_wp, x1_1))
        self.tracks.append(("XTAL_P", F, 0.14, x1_1, c30_1))

        u1_53 = self.pad("U1", "53")["center"]
        x1_2 = self.pad("X1", "2")["center"]
        x1_3 = self.pad("X1", "3")["center"]
        c31_1 = self.pad("C31", "1")["center"]
        # Go straight south 1.45 mm before turning West so U1.49/50 (U0TXD/U0RXD) escape freely
        xn_w1 = (u1_53[0], round(u1_53[1] + 1.45, 3))
        xn_w2 = (round(x1_2[0] - 0.72, 3), round(x1_2[1] - 0.50, 3))
        xn_w3 = (round(x1_2[0] - 0.72, 3), round(x1_3[1] - 0.35, 3))
        self.tracks.append(("XTAL_N", F, 0.14, u1_53, xn_w1))
        self.tracks.append(("XTAL_N", F, 0.14, xn_w1, xn_w2))
        self.tracks.append(("XTAL_N", F, 0.14, xn_w2, xn_w3))
        self.tracks.append(("XTAL_N", F, 0.14, xn_w3, x1_3))
        self.tracks.append(("XTAL_N", F, 0.14, x1_3, c31_1))
        self.locked_preroute_nets.update({"XTAL_P", "XTAL_N"})

        # 3. Buck hot loop & tight F.Cu GND return: SW_NODE, BST, +3V3, VIN, local GND vias, FB
        u2_5 = self.pad("U2", "5")["center"]
        l1_1 = self.pad("L1", "1")["center"]
        c5_2 = self.pad("C5", "2")["center"]
        self.tracks.append(("SW_NODE", F, 0.40, u2_5, l1_1))
        self.tracks.append(("SW_NODE", F, 0.20, u2_5, c5_2))
        self.locked_preroute_nets.add("SW_NODE")

        u2_6 = self.pad("U2", "6")["center"]
        c5_1 = self.pad("C5", "1")["center"]
        self.tracks.append(("BST", F, 0.20, u2_6, c5_1))
        self.locked_preroute_nets.add("BST")

        l1_2 = self.pad("L1", "2")["center"]
        c6_1 = self.pad("C6", "1")["center"]
        self.tracks.append(("+3V3", F, 0.50, l1_2, c6_1))

        u2_3 = self.pad("U2", "3")["center"]
        c17_1 = self.pad("C17", "1")["center"]
        c2_1 = self.pad("C2", "1")["center"]
        c1_1 = self.pad("C1", "1")["center"]
        self.tracks.append(("VIN", F, 0.30, c1_1, c2_1))
        self.tracks.append(("VIN", F, 0.30, c2_1, c17_1))
        self.tracks.append(("VIN", F, 0.25, c17_1, u2_3))

        dia, drill = self.tie_via
        u2_4 = self.pad("U2", "4")["center"]
        u2_1 = self.pad("U2", "1")["center"]
        c17_2 = self.pad("C17", "2")["center"]
        c2_2 = self.pad("C2", "2")["center"]
        c1_2 = self.pad("C1", "2")["center"]
        if self.track_ok("GND", F, 0.40, u2_4, c17_2, clearance=0.11):
            self.tracks.append(("GND", F, 0.40, u2_4, c17_2))
        if self.track_ok("GND", F, 0.40, c17_2, c2_2, clearance=0.11):
            self.tracks.append(("GND", F, 0.40, c17_2, c2_2))
        g_u2_west = None
        for dx, dy in ((-0.85, 0.0), (-0.70, 0.65), (-0.75, -0.55), (-0.75, 0.0), (-0.95, 0.45), (0.0, -0.80)):
            cand = (round(u2_4[0] + dx, 3), round(u2_4[1] + dy, 3))
            if self.via_ok("GND", *cand, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.35, u2_4, cand, clearance=0.11):
                self.vias.append(("GND", *cand, dia, drill))
                self.tracks.append(("GND", F, 0.35, u2_4, cand))
                self.plane_connected.add(("U2", "4"))
                g_u2_west = cand
                break
        g_c17_west = (round(c17_2[0] - 0.70, 3), round(c17_2[1], 3))
        if self.via_ok("GND", *g_c17_west, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.40, c17_2, g_c17_west, clearance=0.11):
            self.vias.append(("GND", *g_c17_west, dia, drill))
            self.tracks.append(("GND", F, 0.40, c17_2, g_c17_west))
            if g_u2_west is not None and self.track_ok("GND", F, 0.35, g_u2_west, g_c17_west, clearance=0.11):
                self.tracks.append(("GND", F, 0.35, g_u2_west, g_c17_west))
            self.plane_connected.add(("C17", "2"))
        for vx, vy in ((round(u2_1[0] + 0.75, 3), round(u2_1[1], 3)), (round(u2_1[0], 3), round(u2_1[1] - 0.85, 3))):
            if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.35, u2_1, (vx, vy), clearance=0.11):
                self.vias.append(("GND", vx, vy, dia, drill))
                self.tracks.append(("GND", F, 0.35, u2_1, (vx, vy)))
                self.plane_connected.add(("U2", "1"))
                break
        for vx, vy in ((round(c2_2[0] - 1.00, 3), round(c2_2[1], 3)), (round(c2_2[0], 3), round(c2_2[1] - 1.00, 3))):
            if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.40, c2_2, (vx, vy), clearance=0.11):
                self.vias.append(("GND", vx, vy, dia, drill))
                self.tracks.append(("GND", F, 0.40, c2_2, (vx, vy)))
                self.plane_connected.add(("C2", "2"))
                break
        for vx, vy in ((round(c1_2[0], 3), round(c1_2[1] - 1.15, 3)), (round(c1_2[0] - 1.35, 3), round(c1_2[1], 3))):
            if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.40, c1_2, (vx, vy), clearance=0.11):
                self.vias.append(("GND", vx, vy, dia, drill))
                self.tracks.append(("GND", F, 0.40, c1_2, (vx, vy)))
                self.plane_connected.add(("C1", "2"))
                break
        if any(p["ref"] == "R2" for p in self.pads):
            u2_8 = self.pad("U2", "8")["center"]
            r2_1 = self.pad("R2", "1")["center"]
            r2_2 = self.pad("R2", "2")["center"]
            r1_2 = self.pad("R1", "2")["center"]
            self.tracks.append(("FB", F, 0.14, u2_8, r2_1))
            self.tracks.append(("FB", F, 0.14, r2_1, r1_2))
            self.locked_preroute_nets.add("FB")
            for vx, vy in ((round(r2_2[0] + 0.77, 3), round(r2_2[1], 3)), (round(r2_2[0], 3), round(r2_2[1] - 0.85, 3))):
                if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.30, r2_2, (vx, vy), clearance=0.11):
                    self.vias.append(("GND", vx, vy, dia, drill))
                    self.tracks.append(("GND", F, 0.30, r2_2, (vx, vy)))
                    self.plane_connected.add(("R2", "2"))
                    break

        # 4. VDD_SPI isolation (0 vias) & U1 decoupling F.Cu ties (no pre-dropped local vias)
        u1_29 = self.pad("U1", "29")["center"]
        vspi1 = self.pad("C_VDDSPI1", "1")["center"]
        vspi2 = self.pad("C_VDDSPI2", "1")["center"]
        self.tracks.append(("VDD_SPI", F, 0.20, u1_29, vspi1))
        self.tracks.append(("VDD_SPI", F, 0.20, vspi1, vspi2))
        self.locked_preroute_nets.add("VDD_SPI")

        u1_4 = self.pad("U1", "4")["center"]
        u1_4_stub = (round(u1_4[0] + 0.55, 3), u1_4[1])
        c10_1 = self.pad("C10", "1")["center"]
        self.tracks.append(("EN", F, 0.14, u1_4, u1_4_stub))
        self.tracks.append(("EN", F, 0.14, u1_4_stub, c10_1))

        u1_2 = self.pad("U1", "2")["center"]
        u1_3 = self.pad("U1", "3")["center"]
        cvrf_1 = self.pad("C_VDD_RF", "1")["center"]
        self.tracks.append(("+3V3", F, 0.22, u1_2, (round(u1_2[0] + 0.50, 3), u1_2[1])))
        self.tracks.append(("+3V3", F, 0.22, (round(u1_2[0] + 0.50, 3), u1_2[1]), cvrf_1))
        self.tracks.append(("+3V3", F, 0.22, u1_3, (round(u1_3[0] + 0.50, 3), u1_3[1])))
        self.tracks.append(("+3V3", F, 0.22, (round(u1_3[0] + 0.50, 3), u1_3[1]), cvrf_1))

        for u_pin, cref, w, dy in (
            ("20", "C_VDD_RTC", 0.22, -0.65),
            ("46", "C_VDD_CPU", 0.22, 0.65),
            ("55", "C_VDDA", 0.22, 0.65),
            ("56", "C_VDDA", 0.22, 0.65),
        ):
            up = self.pad("U1", u_pin)["center"]
            stub = (up[0], round(up[1] + dy, 3))
            self.tracks.append(("+3V3", F, w, up, stub))
            self.tracks.append(("+3V3", F, w, stub, self.pad(cref, "1")["center"]))

        # 5. Shunt RF cap local GND vias, RF GND via fence, and U3 ESD local GND via
        crf1_2 = self.pad("C_RF1", "2")["center"]
        g_crf1 = (round(crf1_2[0] + 0.87, 3), round(crf1_2[1], 3))
        if self.via_ok("GND", *g_crf1, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.35, crf1_2, g_crf1, clearance=0.11):
            self.vias.append(("GND", *g_crf1, dia, drill))
            self.tracks.append(("GND", F, 0.35, crf1_2, g_crf1))
            self.plane_connected.add(("C_RF1", "2"))

        crf2_2 = self.pad("C_RF2", "2")["center"]
        g_crf2 = (round(crf2_2[0] - 0.87, 3), round(crf2_2[1], 3))
        if self.via_ok("GND", *g_crf2, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.35, crf2_2, g_crf2, clearance=0.11):
            self.vias.append(("GND", *g_crf2, dia, drill))
            self.tracks.append(("GND", F, 0.35, crf2_2, g_crf2))
            self.plane_connected.add(("C_RF2", "2"))

        dx_rf = round(self.L - 56.0, 3)
        for fx, fy in ((39.35, 19.30), (41.75, 19.30), (43.10, 23.10), (43.60, 25.00)):
            fx_s = round(fx + dx_rf, 3)
            if self.via_ok("GND", fx_s, fy, dia, drill, clearance=0.14):
                self.vias.append(("GND", fx_s, fy, dia, drill))

        if any(p["ref"] == "U3" for p in self.pads):
            u3_2 = self.pad("U3", "2")["center"]
            for dx, dy in ((0.0, -1.14), (0.0, 0.90), (0.90, 0.0), (-0.90, 0.0)):
                vx, vy = round(u3_2[0] + dx, 3), round(u3_2[1] + dy, 3)
                if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.25, u3_2, (vx, vy), clearance=0.11):
                    self.vias.append(("GND", vx, vy, dia, drill))
                    self.tracks.append(("GND", F, 0.25, u3_2, (vx, vy)))
                    self.plane_connected.add(("U3", "2"))
                    break

        # 6. C6.2 local GND via (close buck output cap return loop)
        c6_2 = self.pad("C6", "2")["center"]
        for dx, dy in ((0.0, -1.40), (0.20, -1.40), (-0.30, -1.40), (0.0, 1.40), (0.95, -1.05)):
            vx, vy = round(c6_2[0] + dx, 3), round(c6_2[1] + dy, 3)
            if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.40, c6_2, (vx, vy), clearance=0.11):
                self.vias.append(("GND", vx, vy, dia, drill))
                self.tracks.append(("GND", F, 0.40, c6_2, (vx, vy)))
                self.plane_connected.add(("C6", "2"))
                break

        # 6b. D3.2 local GND via just south of B.Cu +8V_RAW island (close TVS return loop)
        if any(p["ref"] == "D3" for p in self.pads):
            d3_2 = self.pad("D3", "2")["center"]
            for dx, dy in ((0.0, 1.15), (0.0, 1.35), (1.15, 0.0), (0.0, -0.85), (-1.15, 0.0)):
                vx, vy = round(d3_2[0] + dx, 3), round(d3_2[1] + dy, 3)
                if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.35, d3_2, (vx, vy), clearance=0.11):
                    self.vias.append(("GND", vx, vy, dia, drill))
                    self.tracks.append(("GND", F, 0.35, d3_2, (vx, vy)))
                    self.plane_connected.add(("D3", "2"))
                    break

        # 6c. C20.2 local GND via (close U6 bypass return loop)
        if any(p["ref"] == "C20" for p in self.pads) and ("C20", "2") not in self.plane_connected:
            c20_2 = self.pad("C20", "2")["center"]
            for dx, dy in ((0.85, 0.0), (-0.85, 0.0), (0.0, 0.85), (0.0, -0.85), (0.75, 0.75), (-0.75, -0.75)):
                vx, vy = round(c20_2[0] + dx, 3), round(c20_2[1] + dy, 3)
                if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.25, c20_2, (vx, vy), clearance=0.11):
                    self.vias.append(("GND", vx, vy, dia, drill))
                    self.tracks.append(("GND", F, 0.25, c20_2, (vx, vy)))
                    self.plane_connected.add(("C20", "2"))
                    break

        # 7. Strict series USB ESD routing: J3 -> U3 -> R16/R15 (no stub, away from J3 shell)
        if any(p["ref"] == "U3" for p in self.pads) and any(p["ref"] == "J3" for p in self.pads):
            a6 = self.pad("J3", "A6")["center"]
            b6 = self.pad("J3", "B6")["center"]
            u3_1 = self.pad("U3", "1")["center"]
            r16_2 = self.pad("R16", "2")["center"]
            dp_a = (a6[0], 18.55)
            dp_b = (b6[0], 18.55)
            dp_c = (u3_1[0], 18.25)
            self.tracks.append(("USB_DP", F, 0.15, a6, dp_a))
            self.tracks.append(("USB_DP", F, 0.15, dp_a, dp_b))
            self.tracks.append(("USB_DP", F, 0.15, dp_b, b6))
            self.tracks.append(("USB_DP", F, 0.15, dp_b, dp_c))
            self.tracks.append(("USB_DP", F, 0.15, dp_c, u3_1))
            self.tracks.append(("USB_DP", F, 0.15, u3_1, r16_2))
            self.locked_preroute_nets.add("USB_DP")

            b7 = self.pad("J3", "B7")["center"]
            a7 = self.pad("J3", "A7")["center"]
            u3_3 = self.pad("U3", "3")["center"]
            r15_2 = self.pad("R15", "2")["center"]
            v_b7 = (b7[0], 18.25)
            v_a7 = (a7[0], 21.05)
            v_u3 = (round(u3_3[0] + 0.30, 3), 18.35)
            b_wp1 = (b7[0], 21.05)
            b_wp2 = (22.35, 21.05)
            assert self.via_ok("USB_DN", *v_b7, dia, drill, clearance=0.11), v_b7
            assert self.via_ok("USB_DN", *v_a7, dia, drill, clearance=0.11), v_a7
            assert self.via_ok("USB_DN", *v_u3, dia, drill, clearance=0.11), v_u3
            self.vias.append(("USB_DN", v_b7[0], v_b7[1], dia, drill))
            self.vias.append(("USB_DN", v_a7[0], v_a7[1], dia, drill))
            self.vias.append(("USB_DN", v_u3[0], v_u3[1], dia, drill))
            self.tracks.append(("USB_DN", F, 0.15, b7, v_b7))
            self.tracks.append(("USB_DN", F, 0.15, a7, v_a7))
            self.tracks.append(("USB_DN", B, 0.15, v_b7, b_wp1))
            self.tracks.append(("USB_DN", B, 0.15, b_wp1, v_a7))
            self.tracks.append(("USB_DN", B, 0.15, v_a7, b_wp2))
            self.tracks.append(("USB_DN", B, 0.15, b_wp2, v_u3))
            self.tracks.append(("USB_DN", F, 0.15, v_u3, u3_3))
            self.tracks.append(("USB_DN", F, 0.15, u3_3, r15_2))
            self.locked_preroute_nets.add("USB_DN")

            # Keep J3 VBUS A4/B9 and A9/B4 unblocked with pre-escaped B.Cu vias + bridge clear of y=18.35
            a4 = self.pad("J3", "A4")["center"]
            a9 = self.pad("J3", "A9")["center"]
            vbus_via = self.netclasses["Vin"][2:]  # (0.55, 0.30)
            v_l = (18.10, 18.40)
            v_r = (22.85, 18.42)
            l_ok = self.via_ok("VBUS", *v_l, *vbus_via, clearance=0.13) and self.track_ok("VBUS", F, 0.25, a4, v_l, clearance=0.13)
            r_ok = self.via_ok("VBUS", *v_r, *vbus_via, clearance=0.13) and self.track_ok("VBUS", F, 0.25, a9, v_r, clearance=0.13)
            if l_ok:
                self.vias.append(("VBUS", *v_l, *vbus_via))
                self.tracks.append(("VBUS", F, 0.25, a4, v_l))
            if r_ok:
                self.vias.append(("VBUS", *v_r, *vbus_via))
                self.tracks.append(("VBUS", F, 0.25, a9, v_r))
            if l_ok and r_ok:
                vb1 = (18.45, 22.10)
                vb2 = (22.35, 22.10)
                if (
                    self.track_ok("VBUS", B, 0.25, v_l, vb1, clearance=0.13)
                    and self.track_ok("VBUS", B, 0.25, vb1, vb2, clearance=0.13)
                    and self.track_ok("VBUS", B, 0.25, vb2, v_r, clearance=0.13)
                ):
                    self.tracks.append(("VBUS", B, 0.25, v_l, vb1))
                    self.tracks.append(("VBUS", B, 0.25, vb1, vb2))
                    self.tracks.append(("VBUS", B, 0.25, vb2, v_r))

    def _keepout(self, poly: list[tuple[float, float]], layers: tuple[int, ...], tracks: bool = True, zone_fills: bool = False) -> pcbnew.ZONE:
        z = pcbnew.ZONE(self.board)
        z.SetIsRuleArea(True)
        z.SetDoNotAllowVias(True)
        z.SetDoNotAllowTracks(tracks)
        z.SetDoNotAllowPads(False)
        z.SetDoNotAllowZoneFills(zone_fills)
        z.SetDoNotAllowFootprints(False)
        ls = pcbnew.LSET()
        for lay in layers:
            ls.AddLayer(lay)
        z.SetLayerSet(ls)
        outline = z.Outline()
        outline.NewOutline()
        for px, py in poly:
            outline.Append(MM(px), MM(py))
        self.board.Add(z)
        return z

    def add_fcu_rf_xtal_preroutes(self) -> None:
        """Pre-route locked 0-via F.Cu RF 50-ohm Pi-match, 40 MHz XTAL, VDD_SPI, and local GND vias (4L SA-friendly)."""
        self.locked_preroute_nets = set()
        self.preroute_ko_rects = []
        dia, drill = self.tie_via

        def _f_chain(net: str, w: float, pts: list[tuple[float, float]]) -> None:
            for a, b in zip(pts, pts[1:]):
                if math.dist(a, b) > 1e-4:
                    self.tracks.append((net, F, w, a, b))

        # 1. VDD_SPI (U1.29 -> West -> North -> C_VDDSPI1.1 -> C_VDDSPI2.1, 0 vias)
        if all(any(p["ref"] == r for p in self.pads) for r in ("U1", "C_VDDSPI1", "C_VDDSPI2")):
            u1_29 = self.pad("U1", "29")["center"]
            vs1 = self.pad("C_VDDSPI1", "1")["center"]
            vs2 = self.pad("C_VDDSPI2", "1")["center"]
            wx = round(u1_29[0] - 0.65, 3)
            _f_chain("VDD_SPI", 0.20, [u1_29, (wx, u1_29[1]), (wx, vs1[1]), vs1, vs2])
            self.locked_preroute_nets.add("VDD_SPI")

        # 2. 40 MHz XTAL_P / XTAL_N (0 vias on F.Cu, clearing U1.49/50 and X1.2/4 GND pads)
        if all(any(p["ref"] == r for p in self.pads) for r in ("U1", "X1", "C30", "C31")):
            u1_54 = self.pad("U1", "54")["center"]
            u1_53 = self.pad("U1", "53")["center"]
            x1_1 = self.pad("X1", "1")["center"]
            x1_3 = self.pad("X1", "3")["center"]
            c30_1 = self.pad("C30", "1")["center"]
            c31_1 = self.pad("C31", "1")["center"]
            p54_y = round(u1_54[1] + 1.45, 3)
            _f_chain("XTAL_P", 0.14, [u1_54, (u1_54[0], p54_y), (x1_1[0], p54_y), x1_1, (c30_1[0], x1_1[1]), c30_1])

            p53_y = round(u1_53[1] + 0.90, 3)
            p53_w = round(0.5 * (x1_3[0] - 0.70 + c31_1[0] + 0.35), 3)
            _f_chain("XTAL_N", 0.14, [u1_53, (u1_53[0], p53_y), (p53_w, p53_y), (p53_w, x1_3[1]), x1_3, (c31_1[0], x1_3[1]), c31_1])
            self.locked_preroute_nets.update({"XTAL_P", "XTAL_N"})

        # 3. 50-ohm F.Cu RF chain -> SE corner J4 (0 vias): C_RF1.1/C_RF2.1 South pads (rot=90)
        if all(any(p["ref"] == r for p in self.pads) for r in ("U1", "C_RF1", "L2", "C_RF2", "J4")):
            u1_1 = self.pad("U1", "1")["center"]
            crf1_1 = self.pad("C_RF1", "1")["center"]
            l2_1 = self.pad("L2", "1")["center"]
            l2_2 = self.pad("L2", "2")["center"]
            crf2_1 = self.pad("C_RF2", "1")["center"]
            j4_1 = self.pad("J4", "1")["center"]
            rf_x = round(u1_1[0] + 0.80, 3)
            self.tracks.append(("RF_ANT", F, 0.22, u1_1, (rf_x, u1_1[1])))
            _f_chain("RF_ANT", 0.36, [(rf_x, u1_1[1]), (rf_x, crf1_1[1]), crf1_1, (l2_1[0], crf1_1[1]), l2_1])
            if abs(l2_1[1] - l2_2[1]) > abs(l2_1[0] - l2_2[0]):
                # Folded vertical L2 -> South pad of C_RF2 (rot=90) -> North entry into J4.1 (outside J4 radiator gap)
                _f_chain("RF_UFL", 0.36, [l2_2, (crf2_1[0], l2_2[1]), crf2_1, (j4_1[0], crf2_1[1]), j4_1])
            else:
                _f_chain("RF_UFL", 0.36, [l2_2, (crf2_1[0], l2_2[1]), crf2_1, (crf2_1[0], j4_1[1]), j4_1])
            self.locked_preroute_nets.update({"RF_ANT", "RF_UFL"})

            # Shunt RF cap local GND vias (away from signal pad!)
            for cref in ("C_RF1", "C_RF2"):
                p1 = self.pad(cref, "1")["center"]
                p2 = self.pad(cref, "2")["center"]
                dy_away = 0.95 if p2[1] >= p1[1] else -0.95
                for dx, dy in ((0.0, dy_away), (-0.90, 0.0), (0.90, 0.0), (0.0, -dy_away)):
                    vx, vy = round(p2[0] + dx, 3), round(p2[1] + dy, 3)
                    if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, 0.35, p2, (vx, vy), clearance=0.11):
                        self.vias.append(("GND", vx, vy, dia, drill))
                        self.tracks.append(("GND", F, 0.35, p2, (vx, vy)))
                        self.plane_connected.add((cref, "2"))
                        break

        # 4. RF GND fence around SE/South-edge keepout + local GND vias on buck/XTAL/TVS/gate caps (via_ok guarded for SA)
        for rx0, ry0, rx1, ry1 in self.rf_keepout_rects:
            fence_pts = [
                (round(rx0 - 0.55, 3), round(ry0 + 0.50, 3)),
                (round(rx0 - 0.55, 3), round(ry1 - 0.70, 3)),
                (round(rx0 + 0.80, 3), round(ry0 - 0.55, 3)),
                (round(rx0 + 2.80, 3), round(ry0 - 0.55, 3)),
            ]
            if rx1 < self.L - 11.0:
                fence_pts.extend([
                    (round(rx1 + 0.55, 3), round(ry0 + 0.50, 3)),
                    (round(rx1 + 0.55, 3), round(ry1 - 0.70, 3)),
                ])
            for fx, fy in fence_pts:
                if self.via_ok("GND", fx, fy, dia, drill, clearance=0.14):
                    self.vias.append(("GND", fx, fy, dia, drill))

        for ref, pnum, w_t, offsets in (
            ("C6", "2", 0.35, ((0.0, -1.40), (0.0, 1.40), (1.40, 0.0), (-1.40, 0.0), (0.95, -1.05))),
            ("C15", "2", 0.30, ((0.0, -0.95), (0.0, 0.95), (0.90, 0.0), (-0.90, 0.0))),
            ("C17", "2", 0.30, ((0.0, -0.95), (0.0, 0.95), (-0.90, 0.0), (0.90, 0.0))),
            ("X1", "2", 0.25, ((-0.85, -0.55), (0.0, -0.90), (-0.95, 0.0), (0.0, 0.95))),
            ("C30", "2", 0.25, ((0.0, 0.92), (0.85, 0.0), (-0.85, 0.0), (0.0, -0.92))),
            ("C31", "2", 0.25, ((0.0, -0.92), (-0.85, 0.0), (0.85, 0.0), (0.0, 0.92))),
            ("D3", "2", 0.35, ((0.0, 1.15), (0.0, -1.15), (1.15, 0.0), (-1.15, 0.0))),
            ("C20", "2", 0.25, ((0.85, 0.0), (-0.85, 0.0), (0.0, 0.85), (0.0, -0.85))),
        ):
            if any(p["ref"] == ref for p in self.pads) and (ref, pnum) not in self.plane_connected:
                p2 = self.pad(ref, pnum)["center"]
                for dx, dy in offsets:
                    vx, vy = round(p2[0] + dx, 3), round(p2[1] + dy, 3)
                    if self.via_ok("GND", vx, vy, dia, drill, clearance=0.12) and self.track_ok("GND", F, w_t, p2, (vx, vy), clearance=0.11):
                        self.vias.append(("GND", vx, vy, dia, drill))
                        self.tracks.append(("GND", F, w_t, p2, (vx, vy)))
                        self.plane_connected.add((ref, pnum))
                        break

    def add_bcu_rf_xtal_preroutes(self) -> None:
        """Pre-route locked 0-via B.Cu RF 50-ohm Pi-match, 40 MHz XTAL, and VDD_SPI bypass for 6L POFV."""
        self.locked_preroute_nets = set()
        self.preroute_ko_rects = []

        def _try_seg(net: str, lay: int, w: float, a: tuple[float, float], b: tuple[float, float]) -> None:
            if math.dist(a, b) > 1e-4:
                self.tracks.append((net, lay, w, a, b))

        def _route_b_chain(net: str, w: float, pts: list[tuple[float, float]]) -> None:
            for a, b in zip(pts, pts[1:]):
                _try_seg(net, B, w, a, b)

        # 1. VDD_SPI (U1.29 -> East -> North -> C_VDDSPI1.1 -> C_VDDSPI2.1) — 0 vias
        if all(any(p["ref"] == r for p in self.pads) for r in ("U1", "C_VDDSPI1", "C_VDDSPI2")):
            u1_29 = self.pad("U1", "29")["center"]
            vs1 = self.pad("C_VDDSPI1", "1")["center"]
            vs2 = self.pad("C_VDDSPI2", "1")["center"]
            vx_out = round(u1_29[0] + 0.65, 3)
            _route_b_chain("VDD_SPI", 0.20, [u1_29, (vx_out, u1_29[1]), (vx_out, vs1[1]), vs1, vs2])
            self.locked_preroute_nets.add("VDD_SPI")

        # 2. 40 MHz XTAL_P / XTAL_N (U1.54 -> X1.1 -> C30.1 ; U1.53 -> X1.3 -> C31.1) — 0 vias on B.Cu
        if all(any(p["ref"] == r for p in self.pads) for r in ("U1", "X1", "C30", "C31")):
            u1_54 = self.pad("U1", "54")["center"]
            u1_53 = self.pad("U1", "53")["center"]
            x1_1 = self.pad("X1", "1")["center"]
            x1_3 = self.pad("X1", "3")["center"]
            c30_1 = self.pad("C30", "1")["center"]
            c31_1 = self.pad("C31", "1")["center"]
            p54_y = round(u1_54[1] + 1.40, 3)
            _route_b_chain("XTAL_P", 0.14, [u1_54, (u1_54[0], p54_y), (x1_1[0], p54_y), x1_1, (c30_1[0], x1_1[1]), c30_1])

            p53_y = round(u1_53[1] + 0.70, 3)
            p53_e = round(x1_3[0] + 0.75, 3)
            _route_b_chain("XTAL_N", 0.14, [u1_53, (u1_53[0], p53_y), (p53_e, p53_y), (p53_e, x1_3[1]), x1_3, (c31_1[0], x1_3[1]), c31_1])
            self.locked_preroute_nets.update({"XTAL_P", "XTAL_N"})

        # 3. 50-ohm B.Cu RF chain (0.18 mm on 0.10 mm 3313 prepreg):
        #    U1.1 -> east of J2.7/8 pass vias -> C_RF1.1 (East pad, rot=180) -> west of J2 South peg -> L2.1 (RF_ANT)
        #    L2.2 -> C_RF2.1 (South pad) -> J4.1 (East pad, rot=180) (RF_UFL) — 0 vias
        if all(any(p["ref"] == r for p in self.pads) for r in ("U1", "C_RF1", "L2", "C_RF2", "J4")):
            u1_1 = self.pad("U1", "1")["center"]
            crf1_1 = self.pad("C_RF1", "1")["center"]
            l2_1 = self.pad("L2", "1")["center"]
            l2_2 = self.pad("L2", "2")["center"]
            crf2_1 = self.pad("C_RF2", "1")["center"]
            j4_1 = self.pad("J4", "1")["center"]
            ex_clr = round(u1_1[0] - 0.80, 3)  # clears J2.7/8 pass vias (u1_1 - 1.55) by 0.75 mm center-to-center
            y_mid = round(crf1_1[1] - 0.40, 3)  # clears J2.8 pass via (11.67) and J2 peg drill (13.10)
            _route_b_chain(
                "RF_ANT", 0.18,
                [u1_1, (ex_clr, u1_1[1]), (ex_clr, y_mid), (crf1_1[0], y_mid), crf1_1, (crf1_1[0], l2_1[1]), l2_1],
            )
            _route_b_chain(
                "RF_UFL", 0.18,
                [l2_2, (crf2_1[0], l2_2[1]), crf2_1, (crf2_1[0], j4_1[1]), j4_1],
            )
            self.locked_preroute_nets.update({"RF_ANT", "RF_UFL"})

    def _emit_rf_keepouts(self, *, permanent: bool) -> list[pcbnew.ZONE]:
        """Add temporary (autoroute) or permanent (all-layer pour + via + antenna-track) RF keepouts."""
        added: list[pcbnew.ZONE] = []
        if self.rf_antenna_side == "B":
            other_perm = (F, IN1, IN2, IN3, IN4) if self.layers == 6 else (F, IN1, IN2)
            other_route = (F, IN2, IN3) if self.layers == 6 else (F,)
            ant_lay = B
        else:
            other_perm = (IN1, IN2, B) if self.layers == 4 else (IN1, IN2, IN3, IN4, B)
            other_route = (B,) if self.layers == 4 else (IN2, IN3, B)
            ant_lay = F
        for rx0, ry0, rx1, ry1 in self.rf_keepout_rects:
            poly = [(rx0, ry0), (rx1, ry0), (rx1, ry1), (rx0, ry1)]
            added.append(self._keepout(poly, other_perm if permanent else other_route, tracks=True, zone_fills=permanent))
            added.append(self._keepout(poly, (ant_lay,), tracks=False, zone_fills=permanent))
        for fx0, fy0, fx1, fy1 in self.rf_fcu_notrack_rects:
            fpoly = [(fx0, fy0), (fx1, fy0), (fx1, fy1), (fx0, fy1)]
            added.append(self._keepout(fpoly, (ant_lay,), tracks=True, zone_fills=permanent))
        if not permanent:
            for mx0, my0, mx1, my1 in self.rf_match_fcu_ko:
                mpoly = [(mx0, my0), (mx1, my0), (mx1, my1), (mx0, my1)]
                added.append(self._keepout(mpoly, (ant_lay,), tracks=True, zone_fills=False))
        return added

    def write_project(self, path: Path, margin: float = ROUTER_MARGIN) -> None:
        classes = []
        for idx, (name, (tr, clr, vd, dr)) in enumerate(self.netclasses.items()):
            extra = 0.015 if (margin > 0 and name in ("Power", "Vin")) else 0.0
            classes.append({
                "name": name,
                "priority": 2147483647 if name == "Default" else idx,
                "track_width": tr,
                "clearance": round(clr + margin + extra, 4),
                "via_diameter": vd,
                "via_drill": dr,
                "microvia_diameter": 0.3,
                "microvia_drill": 0.1,
                "diff_pair_width": 0.2,
                "diff_pair_gap": 0.25,
                "diff_pair_via_gap": 0.25,
                "bus_width": 12,
                "wire_width": 6,
                "line_style": 0,
                "pcb_color": "rgba(0, 0, 0, 0.000)",
                "schematic_color": "rgba(0, 0, 0, 0.000)",
                "tuning_profile": "",
            })
        proj = {
            "board": {
                "design_settings": {
                    "defaults": {"zones": {"min_clearance": POUR_CLEARANCE}},
                    "rule_severities": RULE_SEVERITIES,
                    "rules": {
                        "min_clearance": JLC_MIN_CLEARANCE,
                        "min_copper_edge_clearance": EDGE_CLEARANCE,
                        "min_hole_clearance": HOLE_CLEARANCE,
                        "min_hole_to_hole": 0.25,
                        "min_through_hole_diameter": self.min_via_drill,
                        "min_track_width": JLC_MIN_TRACK,
                        "min_via_annular_width": JLC_MIN_ANNULAR,
                        "min_via_diameter": self.min_via_dia,
                        "min_resolved_spokes": 1,
                        "min_silk_clearance": 0.15,
                        "min_text_height": 1.0,
                        "min_text_thickness": 0.15,
                        "solder_mask_to_copper_clearance": 0.0,
                    },
                }
            },
            "meta": {"filename": path.name, "version": 3},
            "net_settings": {
                "classes": classes,
                "meta": {"version": 5},
                "netclass_assignments": {n: [self._nc(n)] for n in self.design.nets if self._nc(n) != "Default"},
                "netclass_patterns": [],
            },
        }
        path.write_text(json.dumps(proj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def write_rules(self, path: Path) -> None:
        dam_rule = ""
        if not self.pofv:
            cond = "A.Type == 'Via' && B.Type == 'Pad' && B.Pad_Type == 'SMD'"
            if self.ep_via_array:
                cond += " && !(A.NetName == 'GND' && (B.NetName == 'GND' || B.NetName == '') && A.intersectsCourtyard('U1') && B.intersectsCourtyard('U1'))"
            dam_rule = f"""
(rule "Solder-mask dam between a via and an SMD pad, own net included"
    (condition "{cond}")
    (constraint physical_clearance (min {self.via_pad_gap_floor}mm))
)
"""
        path.write_text(
            f"""(version 1)
(rule "JLC multilayer minimum track"
    (constraint track_width (min {JLC_MIN_TRACK}mm))
)
(rule "JLC via rules"
    (condition "A.Type == 'Via'")
    (constraint hole_size (min {self.min_via_drill}mm))
    (constraint via_diameter (min {self.min_via_dia}mm))
    (constraint annular_width (min {JLC_MIN_ANNULAR}mm))
)
(rule "JLC plated component hole to other copper"
    (condition "A.Type == 'Pad' && A.Pad_Type == 'Through-hole'")
    (constraint hole_clearance (min {JLC_PTH_CLEARANCE}mm))
)
{dam_rule}
""",
            encoding="utf-8",
        )

    def autoroute(self, passes: int, timeout: int, threads: int) -> tuple[bool, list[str]]:
        src = self.work / "board.kicad_pcb"
        routed = self.work / "board-routed.kicad_pcb"
        temp_keepouts: list[pcbnew.ZONE] = []
        temp_zones: list[pcbnew.ZONE] = []

        if self.layers == 4:
            # Export solid internal GND & +3V3 planes so Freerouting gets native Spectra (plane ...) directives.
            full = (EDGE_CLEARANCE, EDGE_CLEARANCE, self.L - EDGE_CLEARANCE, self.W - EDGE_CLEARANCE)
            temp_zones.append(self._add_zone("GND", self.gnd_layer, full, priority=0, solid=True))
            temp_zones.append(self._add_zone("+3V3", self.v33_layer, full, priority=0, solid=True))
            for net, lay, w, a, b in self.tracks + self.temp_raw_tracks:
                self._emit_track(net, lay, w, a, b)
            for net, x, y, dia, dr in self.vias:
                self._emit_via(net, x, y, dia, dr)
        else:
            # Emit +8V_RAW pre-routes as LIVE copper on the 6L router board; only keepout stripped plane nets.
            for net, lay, w, a, b in self.tracks + self.temp_raw_tracks:
                if net == "+8V_RAW":
                    self._emit_track(net, lay, w, a, b)
            for net, x, y, dia, dr in self.vias:
                if net == "+8V_RAW":
                    self._emit_via(net, x, y, dia, dr)

            via_ko_layers = (F, IN2, IN3, B)
            for net, x, y, dia, _dr in self.vias:
                if net == "+8V_RAW":
                    continue
                rad = dia / 2.0 + KEEPOUT_GROW
                ring = [(x + rad * math.cos(math.radians(a)), y + rad * math.sin(math.radians(a))) for a in range(0, 360, 30)]
                ko = self._keepout(ring, via_ko_layers)
                if ko is not None:
                    temp_keepouts.append(ko)
            for net, lay, w, a, b in self.tracks:
                if net == "+8V_RAW":
                    continue
                ln = math.dist(a, b)
                if ln < 1e-4:
                    continue
                ux, uy = (b[0] - a[0]) / ln, (b[1] - a[1]) / ln
                half = w / 2.0 + KEEPOUT_GROW
                nx, ny = -uy * half, ux * half
                ax, ay = a[0] - ux * half, a[1] - uy * half
                bx, by = b[0] + ux * half, b[1] + uy * half
                ko = self._keepout([(ax + nx, ay + ny), (bx + nx, by + ny), (bx - nx, by - ny), (ax - nx, ay - ny)], (lay,))
                if ko is not None:
                    temp_keepouts.append(ko)

        if self.layers == 4:
            rx0 = round(self.j1_via_x + RAW_FEED_INSET + 0.65, 3)
            rx1 = round(self.j2_via_x - RAW_FEED_INSET - 0.65, 3)
            ko = self._keepout([(rx0, 0.95), (rx1, 0.95), (rx1, 2.25), (rx0, 2.25)], (B,))
            if ko is not None:
                temp_keepouts.append(ko)

        temp_keepouts.extend(self._emit_rf_keepouts(permanent=False))

        # Note: 6L uses post-route In2/In3 +8V_RAW solid zones (no separate keepout box needed).

        for p in self.pads:
            if p["fiducial"]:
                x, y = p["center"]
                ring = [(x + FIDUCIAL_KEEPOUT * math.cos(math.radians(a)), y + FIDUCIAL_KEEPOUT * math.sin(math.radians(a))) for a in range(0, 360, 30)]
                lays = tuple(p["layers"] & {F, B})
                if lays:
                    ko = self._keepout(ring, lays)
                    if ko is not None:
                        temp_keepouts.append(ko)
            elif not self.pofv and p["smd"] and not p["fiducial"] and not (self.ep_via_array and p["ref"] == "U1" and p["number"] == "57"):
                lays = tuple(p["layers"] & {F, B})
                if lays:
                    x0, y0, x1, y1 = p["rect"]
                    d = 0.045 if len(self.footprints[p["ref"]].Pads()) >= 3 else 0.035
                    ko = self._keepout([(x0 - d, y0 - d), (x1 + d, y0 - d), (x1 + d, y1 + d), (x0 - d, y1 + d)], lays, tracks=False)
                    if ko is not None:
                        temp_keepouts.append(ko)
            elif p["ref"] == "J_PROG" and p["npth"]:
                x0, y0, x1, y1 = p["rect"]
                m = EDGE_CLEARANCE + 0.05
                ko_t = self._keepout([(x0 - m, y0 - m), (x1 + m, y0 - m), (x1 + m, y1 + m), (x0 - m, y1 + m)], (B,), tracks=True)
                if ko_t is not None:
                    temp_keepouts.append(ko_t)
            elif p["ref"] == "J3" and p["npth"]:
                x0, y0, x1, y1 = p["rect"]
                m = EDGE_CLEARANCE + 0.04
                mv = EDGE_CLEARANCE + self.min_via_dia / 2.0 + 0.04
                lays = (F, IN2, IN3, B) if self.layers == 6 else (F, B)
                ko_t = self._keepout([(x0 - m, y0 - m), (x1 + m, y0 - m), (x1 + m, y1 + m), (x0 - m, y1 + m)], lays, tracks=True)
                if ko_t is not None:
                    temp_keepouts.append(ko_t)
                ko_v = self._keepout([(x0 - mv, y0 - mv), (x1 + mv, y0 - mv), (x1 + mv, y1 + mv), (x0 - mv, y1 + mv)], lays, tracks=False)
                if ko_v is not None:
                    temp_keepouts.append(ko_v)

        # On 6L, strip GND, already-fanned +3V3 pads, and locked pre-routed nets; on 4L keep all nets so pre-routes keep real netclasses.
        stripped = []
        if self.layers != 4:
            for fp in self.footprints.values():
                for pad in fp.Pads():
                    nn = pad.GetNetname()
                    key = (fp.GetReference(), str(pad.GetNumber()))
                    if nn == "GND" or (nn == "+3V3" and key in self.plane_connected) or nn in self.locked_preroute_nets:
                        stripped.append((pad, nn))
                        pad.SetNetCode(0)

        pcbnew.SaveBoard(str(src), self.board)
        self.write_project(src.with_suffix(".kicad_pro"))
        for pad, nn in stripped:
            pad.SetNet(self.nets[nn])
        for ko in temp_keepouts:
            self.board.Remove(ko)
        for tz in temp_zones:
            self.board.Remove(tz)
        # Clear temporary pre-emitted items from self.board before finalize_and_drc re-emits everything cleanly
        for tr in list(self.board.GetTracks()):
            self.board.Remove(tr)

        routed.unlink(missing_ok=True)
        vip = "true" if self.pofv else "false"
        cmd = [
            sys.executable, str(AUTOROUTE_PY), str(src), "-o", str(routed),
            "--passes", str(passes), "--timeout", str(timeout),
            "--route-layers", ",".join(self.route_layers),
            "--threads", str(threads),
            "--keep-partial",
            "--set", "optimizer.enabled=false",
            "--set", f"copper_to_edge_clearance_um={round((EDGE_CLEARANCE + 0.05) * 1000)}",
            "--set", f"autorouter.via_in_pad={vip}",
            "--set", f"autorouter.via_touching_pad={vip}",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if not routed.exists():
            tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()[-4:]
            return False, [f"autorouter_no_output: {' | '.join(tail)}"]

        rb = pcbnew.LoadBoard(str(routed))
        pre_v_keys = {(n, round(x, 3), round(y, 3)) for n, x, y, _d, _h in self.vias if (self.layers == 4 or n == "+8V_RAW")}
        y_top = 0.95 if self.multi_pass_vias else 0.70
        for tr in rb.GetTracks():
            nn = tr.GetNetname()
            if tr.GetClass() == "PCB_VIA":
                pos = tr.GetPosition()
                vx, vy = ToMM(pos.x), ToMM(pos.y)
                if nn in self.locked_preroute_nets or (nn, round(vx, 3), round(vy, 3)) in pre_v_keys:
                    continue
                vdia = ToMM(tr.GetWidth(F))
                if not self.pofv:
                    vdia = max(self.min_via_dia, vdia)
                self.routed_vias.append((nn, vx, vy, vdia, ToMM(tr.GetDrillValue())))
            elif tr.GetClass() == "PCB_TRACK":
                s, e = tr.GetStart(), tr.GetEnd()
                pt_a, pt_b = (ToMM(s.x), ToMM(s.y)), (ToMM(e.x), ToMM(e.y))
                if (
                    nn in self.locked_preroute_nets
                    or (nn == "+8V_RAW" and abs(pt_a[1] - y_top) < 0.05 and abs(pt_b[1] - y_top) < 0.05)
                    or any(
                        on == nn and ol == tr.GetLayer()
                        and ((math.dist(pt_a, oa) < 0.01 and math.dist(pt_b, ob) < 0.01) or (math.dist(pt_a, ob) < 0.01 and math.dist(pt_b, oa) < 0.01))
                        for on, ol, _ow, oa, ob in self.tracks + self.temp_raw_tracks
                    )
                ):
                    continue
                self.routed_tracks.append((nn, tr.GetLayer(), max(JLC_MIN_TRACK + 0.005, ToMM(tr.GetWidth())), pt_a, pt_b))

        ignore_unr = () if self.layers == 4 else tuple({"GND", "+3V3"} | self.locked_preroute_nets)
        unrouted = sorted(self._unrouted_nets(routed, ignore=ignore_unr, refill=(self.layers == 4)))
        return len(unrouted) == 0, unrouted

    def _run_drc(self, path: Path, refill: bool = False, save: bool = True) -> dict:
        rep = self.work / "drc.json"
        cmd = ["kicad-cli", "pcb", "drc", "--format", "json", "--severity-all"]
        if refill:
            cmd.append("--refill-zones")
            if save:
                cmd.append("--save-board")
        cmd.extend(["--output", str(rep), str(path)])
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        return json.loads(rep.read_text(encoding="utf-8"))

    def _unrouted_nets(self, path: Path, ignore: tuple[str, ...] = (), refill: bool = False) -> set[str]:
        report = self._run_drc(path, refill=refill, save=False)
        found: set[str] = set()
        for grp in report.get("unconnected_items", []):
            for item in grp.get("items", []):
                m = re.search(r"\[([^\]]+)\]", item.get("description", ""))
                if m and m.group(1) in self.nets and m.group(1) not in ignore:
                    found.add(m.group(1))
        return found

    def _nudge_close_vias(self) -> None:
        if self.pofv:
            return
        offsets = []
        for r in (0.08, 0.14, 0.22, 0.32, 0.44, 0.58):
            for deg in range(0, 360, 30):
                offsets.append((round(r * math.cos(math.radians(deg)), 3), round(r * math.sin(math.radians(deg)), 3)))
        for idx, (net, vx, vy, dia, dr) in enumerate(list(self.routed_vias)):
            rad = dia / 2.0
            too_close = any(
                (
                    p["smd"]
                    and not p["fiducial"]
                    and (_rect_point_dist(p["rect"], vx, vy) - rad) < 0.115
                )
                or (
                    (not p["smd"])
                    and (not p["fiducial"])
                    and (p["net"] != net)
                    and (_rect_point_dist(p["rect"], vx, vy) - rad)
                    < ((EDGE_CLEARANCE + 0.05) if p["npth"] else (HOLE_CLEARANCE + 0.08))
                )
                for p in self.pads
            )
            if not too_close:
                continue
            orig_via = self.routed_vias[idx]
            # Temporarily move this via far away so via_ok() checks don't collide with its old position
            self.routed_vias[idx] = ("", -999.0, -999.0, 0.0, 0.0)
            attached = [
                (ti, tn, tl, tw, ta, tb, math.dist(ta, (vx, vy)) < 0.02, math.dist(tb, (vx, vy)) < 0.02)
                for ti, (tn, tl, tw, ta, tb) in enumerate(self.routed_tracks)
                if tn == net and (math.dist(ta, (vx, vy)) < 0.02 or math.dist(tb, (vx, vy)) < 0.02)
            ]
            moved = False
            for try_band in (True, False):
                nudged = False
                for dx, dy in offsets:
                    nx, ny = round(vx + dx, 3), round(vy + dy, 3)
                    if not self.via_ok(net, nx, ny, dia, dr, clearance=0.11, dam=0.115, allow_in_pad=False, check_raw_band=try_band):
                        continue
                    # Ensure moved connected track segments keep valid clearance
                    segs_ok = all(
                        self.track_ok(
                            tn,
                            tl,
                            tw,
                            (nx, ny) if move_a else ta,
                            (nx, ny) if move_b else tb,
                            clearance=0.105,
                        )
                        for _ti, tn, tl, tw, ta, tb, move_a, move_b in attached
                    )
                    if not segs_ok:
                        continue
                    self.routed_vias[idx] = (net, nx, ny, dia, dr)
                    for ti, tn, tl, tw, ta, tb, move_a, move_b in attached:
                        na = (nx, ny) if move_a else ta
                        nb = (nx, ny) if move_b else tb
                        self.routed_tracks[ti] = (tn, tl, tw, na, nb)
                    nudged = True
                    moved = True
                    break
                if nudged:
                    break
            if not moved:
                self.routed_vias[idx] = orig_via

    def finalize_and_drc(self, board_path: Path) -> tuple[bool, dict, dict[str, int]]:
        self._nudge_close_vias()
        for tr in list(self.board.GetTracks()):
            self.board.Remove(tr)
        # Emit all pre-routes (+8V_RAW spine already in self.tracks) + routed signal tracks/vias
        for net, lay, w, a, b in self.tracks + self.routed_tracks:
            self._emit_track(net, lay, w, a, b)
        for net, x, y, dia, dr in self.vias + self.routed_vias:
            self._emit_via(net, x, y, dia, dr)

        # Connect remaining unfanned GND/+3V3 pads post-routing on 6L (4L already routed native planes)
        if self.layers == 6:
            offsets = self._fan_offsets()
            post_dam = None
            for p in sorted(self.pads, key=lambda q: (q["ref"], q["number"])):
                if p["net"] in ("GND", "+3V3") and p["smd"] and not p["fiducial"] and (p["ref"], p["number"]) not in self.plane_connected:
                    before_t, before_v = len(self.tracks), len(self.vias)
                    if self._fan_pad(p, offsets, clearance=0.11, reach=2.8, check_raw_band=True, dam=post_dam) or self._fan_pad(
                        p, offsets, clearance=0.11, reach=2.8, check_raw_band=False, dam=post_dam
                    ):
                        for net, lay, w, a, b in self.tracks[before_t:]:
                            self._emit_track(net, lay, w, a, b)
                        for net, x, y, dia, dr in self.vias[before_v:]:
                            self._emit_via(net, x, y, dia, dr)

        # Add internal planes + outer GND pours
        full = (EDGE_CLEARANCE, EDGE_CLEARANCE, self.L - EDGE_CLEARANCE, self.W - EDGE_CLEARANCE)
        self._add_zone("GND", self.gnd_layer, full, priority=0, solid=True)
        if self.layers == 4:
            self._add_zone("+3V3", IN2, full, priority=0, solid=True)
            self._add_zone("+8V_RAW", B, self.raw_island_rect, priority=2, solid=True)
        else:
            self._add_zone("+3V3", IN4, full, priority=0, solid=True)
            self._add_zone("+8V_RAW", IN2, self.raw_island_rect, priority=2, solid=True)
            self._add_zone("+8V_RAW", IN3, self.raw_island_rect, priority=2, solid=True)
        if self.layers == 6:
            self._add_zone("GND", F, full, priority=0, clearance=POUR_CLEARANCE, min_width=POUR_MIN_WIDTH, solid=False)
        self._add_zone("GND", B, full, priority=0, clearance=POUR_CLEARANCE, min_width=POUR_MIN_WIDTH, solid=False)
        self._emit_rf_keepouts(permanent=True)
        self._add_orientation_silkscreen()

        # Add GND stitching vias across board
        pitch = 2.4
        nx = int((self.L - 2.0) / pitch) + 1
        ny = int((self.W - 2.0) / pitch) + 1
        for iy in range(ny):
            for ix in range(nx):
                sx = round(1.0 + ix * pitch, 3)
                sy = round(1.0 + iy * pitch, 3)
                if self.via_ok("GND", sx, sy, self.tie_via[0], self.tie_via[1], clearance=0.16, allow_in_pad=False):
                    if all(math.hypot(sx - vx, sy - vy) > 1.8 for on, vx, vy, _d, _h in self.vias if on == "GND"):
                        self.vias.append(("GND", sx, sy, self.tie_via[0], self.tie_via[1]))
                        self.stitches.append((sx, sy))
                        self._emit_via("GND", sx, sy, self.tie_via[0], self.tie_via[1])

        self._save_board(board_path)
        report = self._run_drc(board_path, refill=True)

        # Phase 1: prune dangling stitches and tie explicit unconnected GND/+3V3 pads while keeping pours.
        # Phase 2: if optional outer F.Cu/B.Cu GND pours still leave isolated zone islands, strip those
        # optional outer pours and re-run cleanup so any newly exposed pads / stitch vias get handled cleanly.
        for _phase in range(3):
            for _round in range(6):
                changed = False
                dangling = {
                    (round(item["pos"]["x"], 2), round(item["pos"]["y"], 2))
                    for v in report.get("violations", [])
                    if v.get("type") == "via_dangling"
                    for item in v.get("items", [])
                }
                if dangling:
                    for tr in list(self.board.GetTracks()):
                        if tr.GetClass() == "PCB_VIA":
                            pt = (round(ToMM(tr.GetPosition().x), 2), round(ToMM(tr.GetPosition().y), 2))
                            if pt in dangling and any(math.dist(pt, st) < 0.03 for st in self.stitches):
                                self.board.Remove(tr)
                                changed = True

                dangling_tracks = [
                    (float(item["pos"]["x"]), float(item["pos"]["y"]))
                    for v in report.get("violations", [])
                    if v.get("type") == "track_dangling"
                    for item in v.get("items", [])
                    if "pos" in item
                ]
                if dangling_tracks:
                    for tr in list(self.board.GetTracks()):
                        if tr.GetClass() == "PCB_TRACK" and tr.GetNetname() in ("GND", "+3V3", "+8V_RAW"):
                            sx_t, sy_t = ToMM(tr.GetStart().x), ToMM(tr.GetStart().y)
                            ex_t, ey_t = ToMM(tr.GetEnd().x), ToMM(tr.GetEnd().y)
                            if math.hypot(ex_t - sx_t, ey_t - sy_t) < 2.0:
                                mx_t, my_t = (sx_t + ex_t) * 0.5, (sy_t + ey_t) * 0.5
                                if any(
                                    min(math.dist((sx_t, sy_t), dp), math.dist((ex_t, ey_t), dp), math.dist((mx_t, my_t), dp)) < 0.15
                                    for dp in dangling_tracks
                                ):
                                    self.board.Remove(tr)
                                    changed = True

                unconn_gnd = self._tie_unconnected_pads(report, "GND")
                unconn_3v3 = self._tie_unconnected_pads(report, "+3V3")
                if unconn_gnd or unconn_3v3:
                    changed = True

                if not changed:
                    break
                self._save_board(board_path)
                report = self._run_drc(board_path, refill=True)

            bad_layers: set[int] = set()
            for grp in report.get("unconnected_items", []):
                for it in grp.get("items", []):
                    d = it.get("description", "")
                    if d.startswith("Zone [GND] on F.Cu"):
                        bad_layers.add(F)
                    elif d.startswith("Zone [GND] on B.Cu"):
                        bad_layers.add(B)
            removed_zone = False
            if bad_layers:
                for z in list(self.board.Zones()):
                    if not z.GetIsRuleArea() and z.GetNetname() == "GND" and z.GetLayer() in bad_layers:
                        self.board.Remove(z)
                        removed_zone = True
            if not removed_zone:
                break
            self._save_board(board_path)
            report = self._run_drc(board_path, refill=True)

        viols = report.get("violations", [])
        unconn = report.get("unconnected_items", [])

        summary = dict(Counter(v.get("type", "unknown") for v in viols))
        if unconn:
            summary["unconnected_items"] = len(unconn)
        return (len(viols) == 0 and len(unconn) == 0), report, summary

    def _unconnected_pad_targets(self, report: dict, nets: tuple[str, ...]) -> list[dict]:
        wanted: list[dict] = []
        seen: set[int] = set()
        for grp in report.get("unconnected_items", []):
            for item in grp.get("items", []):
                desc = item.get("description", "")
                m = re.match(r"^Pad\s+(\S+)\s+\[([^\]]+)\]\s+of\s+(\S+)", desc)
                if not m or m.group(2) not in nets or "pos" not in item:
                    continue
                num, net, ref = m.group(1), m.group(2), m.group(3)
                at = (item["pos"]["x"], item["pos"]["y"])
                cands = [
                    p for p in self.pads
                    if p["ref"] == ref and p["number"] == num and p["net"] == net and p["smd"] and not p["fiducial"]
                ]
                if not cands:
                    continue
                pad = min(cands, key=lambda p: math.dist(p["center"], at))
                if math.dist(pad["center"], at) < 0.7 and id(pad) not in seen:
                    seen.add(id(pad))
                    wanted.append(pad)
        return wanted

    def _tie_unconnected_pads(self, report: dict, net: str) -> int:
        wanted = self._unconnected_pad_targets(report, (net,))
        if not wanted:
            return 0
        added = 0
        post_dam = None if self.pofv else self.via_pad_gap_floor + 0.015
        for p in wanted:
            (layer,) = p["layers"] & {F, B}
            if self._bfs_plane_tie(p, net, layer, 0.12, clearance=0.105, radius=7.0, check_raw_band=(net != "+8V_RAW"), emit_live=True, dam=post_dam) or self._bfs_plane_tie(
                p, net, layer, 0.105, clearance=0.10, radius=7.0, check_raw_band=False, emit_live=True, dam=post_dam
            ):
                added += 1
        return added

    def _add_zone(self, net: str, layer: int, rect: tuple[float, float, float, float], priority: int = 0, clearance: float = 0.20, min_width: float = 0.20, solid: bool = False) -> pcbnew.ZONE:
        z = pcbnew.ZONE(self.board)
        z.SetNet(self.nets[net])
        z.SetLayer(layer)
        z.SetAssignedPriority(priority)
        z.SetLocalClearance(MM(clearance))
        z.SetMinThickness(MM(min_width))
        z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL if solid else pcbnew.ZONE_CONNECTION_THERMAL)
        if not solid:
            z.SetThermalReliefGap(MM(0.20))
            z.SetThermalReliefSpokeWidth(MM(0.25))
            z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)
        o = z.Outline()
        o.NewOutline()
        for px, py in ((rect[0], rect[1]), (rect[2], rect[1]), (rect[2], rect[3]), (rect[0], rect[3])):
            o.Append(MM(px), MM(py))
        self.board.Add(z)
        return z

    def _add_orientation_silkscreen(self) -> None:
        """Add CONSOLE (J1) / MOTOR (J2) / pin-1 / J_PROG silkscreen markings in pad-free regions."""
        if self.W > 18.5:
            return

        def _pad_clear(lay: int, bx0: float, by0: float, bx1: float, by1: float, margin: float = 0.25) -> bool:
            if bx0 < 0.35 or by0 < 0.35 or bx1 > self.L - 0.35 or by1 > self.W - 0.35:
                return False
            for p in self.pads:
                if lay in p["layers"] or p["drill"] > 0 or p["npth"]:
                    px0, py0, px1, py1 = p["rect"]
                    if (bx0 - margin) < px1 and (bx1 + margin) > px0 and (by0 - margin) < py1 and (by1 + margin) > py0:
                        return False
            return True

        def _emit_text(txt_s: str, lay_silk: int, lay_cu: int, x: float, y: float, rot_deg: float, h_mm: float = 0.80, th_mm: float = 0.15) -> None:
            half_len = 0.5 * len(txt_s) * h_mm * 0.82
            half_h = 0.65 * h_mm
            if abs(rot_deg % 180.0 - 90.0) < 1.0:
                bx0, by0, bx1, by1 = x - half_h, y - half_len, x + half_h, y + half_len
            else:
                bx0, by0, bx1, by1 = x - half_len, y - half_h, x + half_len, y + half_h
            if not _pad_clear(lay_cu, bx0, by0, bx1, by1, margin=0.22):
                return
            t = pcbnew.PCB_TEXT(self.board)
            t.SetText(txt_s)
            t.SetLayer(lay_silk)
            t.SetPosition(VECTOR2I(MM(x), MM(y)))
            t.SetTextSize(VECTOR2I(MM(h_mm), MM(h_mm)))
            t.SetTextThickness(MM(th_mm))
            t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_CENTER)
            t.SetVertJustify(pcbnew.GR_TEXT_V_ALIGN_CENTER)
            if lay_silk == pcbnew.B_SilkS:
                t.SetMirrored(True)
            t.SetTextAngleDegrees(rot_deg)
            self.board.Add(t)

        def _emit_dot(lay_silk: int, lay_cu: int, x: float, y: float, r_mm: float = 0.22) -> None:
            if not _pad_clear(lay_cu, x - r_mm, y - r_mm, x + r_mm, y + r_mm, margin=0.20):
                return
            sh = pcbnew.PCB_SHAPE(self.board)
            sh.SetShape(pcbnew.SHAPE_T_CIRCLE)
            sh.SetLayer(lay_silk)
            sh.SetFilled(True)
            sh.SetWidth(MM(0.12))
            sh.SetCenter(VECTOR2I(MM(x), MM(y)))
            sh.SetEnd(VECTOR2I(MM(x + r_mm), MM(y)))
            self.board.Add(sh)

        yc = round(self.W * 0.5, 3)
        _emit_text("CONSOLE J1", pcbnew.F_SilkS, F, 1.95, yc, 90.0, 0.80, 0.15)
        _emit_text("MOTOR J2", pcbnew.F_SilkS, F, round(self.L - 1.95, 3), yc, 270.0, 0.80, 0.15)
        _emit_text("CONSOLE J1", pcbnew.B_SilkS, B, 2.20, yc, 90.0, 0.80, 0.15)
        _emit_text("MOTOR J2", pcbnew.B_SilkS, B, round(self.L - 2.20, 3), yc, 270.0, 0.80, 0.15)
        _emit_text("TREDDY 4L REV A", pcbnew.B_SilkS, B, round(self.L * 0.5, 3), 1.25, 0.0, 0.80, 0.15)

        if any(p["ref"] == "K1" and p["number"] == "1" for p in self.pads):
            kp1 = self.pad("K1", "1")["center"]
            for dx, dy in ((-1.30, 0.0), (0.0, -0.95), (-1.15, -0.65)):
                if _pad_clear(F, kp1[0] + dx - 0.22, kp1[1] + dy - 0.22, kp1[0] + dx + 0.22, kp1[1] + dy + 0.22, 0.20):
                    _emit_dot(pcbnew.F_SilkS, F, round(kp1[0] + dx, 3), round(kp1[1] + dy, 3), 0.22)
                    break
        if "U1" in self.footprints:
            u1p = self.footprints["U1"].GetPosition()
            ux, uy = ToMM(u1p.x), ToMM(u1p.y)
            for dx, dy in ((3.95, 3.65), (4.05, 3.25), (3.65, 3.95)):
                if _pad_clear(F, ux + dx - 0.22, uy + dy - 0.22, ux + dx + 0.22, uy + dy + 0.22, 0.20):
                    _emit_dot(pcbnew.F_SilkS, F, round(ux + dx, 3), round(uy + dy, 3), 0.22)
                    break
        if any(p["ref"] == "J_PROG" and p["number"] == "1" for p in self.pads):
            jp1 = self.pad("J_PROG", "1")["center"]
            _emit_dot(pcbnew.B_SilkS, B, round(jp1[0], 3), round(jp1[1] - 0.85, 3), 0.20)
            _emit_text("J_PROG", pcbnew.B_SilkS, B, round(jp1[0] - 2.65, 3), round(jp1[1] + 0.63, 3), 90.0, 0.72, 0.14)

    def _save_board(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        pcbnew.SaveBoard(str(path), self.board)
        if self.define_jlc_stackup:
            if self.layers == 4:
                _inject_jlc_4l_stackup(path)
            elif self.layers == 6:
                _inject_jlc_6l_stackup(path)
        self.write_project(path.with_suffix(".kicad_pro"), margin=0.0)
        self.write_rules(path.with_suffix(".kicad_dru"))

    @staticmethod
    def _interval_union_len(intervals: list[tuple[float, float]]) -> float:
        if not intervals:
            return 0.0
        intervals.sort()
        total = 0.0
        cur_a, cur_b = intervals[0]
        for a, b in intervals[1:]:
            if a <= cur_b:
                if b > cur_b:
                    cur_b = b
            else:
                total += cur_b - cur_a
                cur_a, cur_b = a, b
        return total + (cur_b - cur_a)

    def _route_leftover_signals(self, routed_path: Path, unrouted_nets: list[str]) -> bool:
        """Route 1-5 leftover 2-pin signal connections using 2-layer BFS on F.Cu/B.Cu."""
        report = self._run_drc(routed_path, refill=(self.layers == 4), save=False)
        pairs: list[tuple[str, tuple[float, float], int, tuple[float, float], int]] = []
        target_set = set(unrouted_nets)

        def item_layer(desc: str, pos: tuple[float, float], net: str) -> int:
            if "on B.Cu" in desc:
                return B
            if "on F.Cu" in desc:
                return F
            cands = [p for p in self.pads if p["net"] == net and math.dist(p["center"], pos) < 0.8]
            if cands:
                ls = cands[0]["layers"] & {F, B}
                return F if F in ls else (B if B in ls else F)
            return F

        for grp in report.get("unconnected_items", []):
            items = grp.get("items", [])
            if len(items) < 2:
                continue
            m = re.search(r"\[([^\]]+)\]", items[0].get("description", ""))
            if not m or m.group(1) not in target_set:
                continue
            net = m.group(1)
            ia, ib = items[0], items[1]
            if "pos" not in ia or "pos" not in ib:
                continue
            pa = (float(ia["pos"]["x"]), float(ia["pos"]["y"]))
            pb = (float(ib["pos"]["x"]), float(ib["pos"]["y"]))
            la = item_layer(ia.get("description", ""), pa, net)
            lb = item_layer(ib.get("description", ""), pb, net)

            def snap_track_tip(desc: str, pos: tuple[float, float], lay: int) -> tuple[float, float]:
                if not desc.startswith("Track "):
                    return pos
                seg_pts: list[tuple[float, float]] = []
                best_seg = None
                best_d = 1.5
                for onet, olay, _ow, ca, cb in self.routed_tracks:
                    if onet == net and olay == lay:
                        mid = ((ca[0] + cb[0]) * 0.5, (ca[1] + cb[1]) * 0.5)
                        d_m = math.dist(mid, pos)
                        if d_m < best_d:
                            best_d = d_m
                            best_seg = (ca, cb)
                if best_seg is not None:
                    seg_pts.extend(best_seg)
                    return min(seg_pts, key=lambda pt: math.dist(pt, pos))
                return pos

            pa = snap_track_tip(ia.get("description", ""), pa, la)
            pb = snap_track_tip(ib.get("description", ""), pb, lb)
            pairs.append((net, pa, la, pb, lb))

        if not pairs:
            return False

        grid = 0.05
        dia, dr = self.tie_via
        track_w = 0.10
        edge_pad = EDGE_CLEARANCE + track_w / 2.0 + 0.06
        ex0 = int(math.ceil(edge_pad / grid))
        ey0 = int(math.ceil(edge_pad / grid))
        ex1 = int((self.L - edge_pad) / grid)
        ey1 = int((self.W - edge_pad) / grid)

        for net, pa, la, pb, lb in pairs:
            # Build fast occupancy bitmap on F & B within expanded bounding box around pa<->pb
            margin_xy = 8.0
            gx0 = max(ex0, int((min(pa[0], pb[0]) - margin_xy) / grid))
            gx1 = min(ex1, int((max(pa[0], pb[0]) + margin_xy) / grid) + 1)
            gy0 = max(ey0, int((min(pa[1], pb[1]) - margin_xy) / grid))
            gy1 = min(ey1, int((max(pa[1], pb[1]) + margin_xy) / grid) + 1)
            bw = gx1 - gx0 + 1
            bh = gy1 - gy0 + 1
            blocked = {F: bytearray(bw * bh), B: bytearray(bw * bh)}

            def mark_box(lay: int, x0: float, y0: float, x1: float, y1: float, grow: float) -> None:
                arr = blocked[lay]
                ix0 = max(gx0, int((x0 - grow) / grid))
                ix1 = min(gx1, int((x1 + grow) / grid) + 1)
                iy0 = max(gy0, int((y0 - grow) / grid))
                iy1 = min(gy1, int((y1 + grow) / grid) + 1)
                for ix in range(ix0, ix1 + 1):
                    px = ix * grid
                    off = (ix - gx0) * bh
                    for iy in range(iy0, iy1 + 1):
                        if _rect_point_dist((x0, y0, x1, y1), px, iy * grid) < grow:
                            arr[off + (iy - gy0)] = 1

            def mark_seg(lay: int, ca: tuple[float, float], cb: tuple[float, float], grow: float) -> None:
                arr = blocked[lay]
                ix0 = max(gx0, int((min(ca[0], cb[0]) - grow) / grid))
                ix1 = min(gx1, int((max(ca[0], cb[0]) + grow) / grid) + 1)
                iy0 = max(gy0, int((min(ca[1], cb[1]) - grow) / grid))
                iy1 = min(gy1, int((max(ca[1], cb[1]) + grow) / grid) + 1)
                for ix in range(ix0, ix1 + 1):
                    px = ix * grid
                    off = (ix - gx0) * bh
                    for iy in range(iy0, iy1 + 1):
                        if _seg_point_dist(ca, cb, (px, iy * grid)) < grow:
                            arr[off + (iy - gy0)] = 1

            for krect, klays, nt, _nv in self.fp_keepouts:
                if nt:
                    for kl in klays & {F, B}:
                        mark_box(kl, *krect, track_w / 2.0 + 0.05)

            for p in self.pads:
                if p["net"] == net and not p["fiducial"]:
                    continue
                p_clr = max(0.105, 0.135) if _net_class(p["net"]) in ("Power", "Vin") else 0.105
                grow = track_w / 2.0 + p_clr + (0.35 if p["fiducial"] else (0.08 if not p["smd"] else 0.0))
                if not p["smd"] or p["fiducial"]:
                    mark_box(F, *p["rect"], grow)
                    mark_box(B, *p["rect"], grow)
                    if not p["fiducial"] and p["drill"] > 0:
                        h_grow = track_w / 2.0 + p["drill"] / 2.0 + HOLE_CLEARANCE + 0.025
                        mark_box(F, p["center"][0], p["center"][1], p["center"][0], p["center"][1], h_grow)
                        mark_box(B, p["center"][0], p["center"][1], p["center"][0], p["center"][1], h_grow)
                else:
                    for pl in p["layers"] & {F, B}:
                        mark_box(pl, *p["rect"], grow)

            for onet, olay, ow, ca, cb in self.tracks + self.routed_tracks:
                if onet != net and olay in (F, B):
                    t_clr = max(0.105, 0.135) if _net_class(onet) in ("Power", "Vin") else 0.105
                    mark_seg(olay, ca, cb, track_w / 2.0 + ow / 2.0 + t_clr)

            for onet, vx, vy, vd, vdr in self.vias + self.routed_vias:
                if onet != net:
                    v_clr = max(0.105, 0.135) if _net_class(onet) in ("Power", "Vin") else 0.105
                    grow = track_w / 2.0 + max(vd / 2.0 + v_clr, vdr / 2.0 + HOLE_CLEARANCE + 0.025)
                    mark_box(F, vx, vy, vx, vy, grow)
                    mark_box(B, vx, vy, vx, vy, grow)

            if self.layers == 4 and net != "+8V_RAW":
                rx0, ry0, rx1, ry1 = self.raw_island_rect
                mark_box(B, rx0, ry0, rx1, ry1, 0.25)

            sx, sy = max(gx0, min(gx1, round(pa[0] / grid))), max(gy0, min(gy1, round(pa[1] / grid)))
            tx, ty = max(gx0, min(gx1, round(pb[0] / grid))), max(gy0, min(gy1, round(pb[1] / grid)))
            blocked[la][(sx - gx0) * bh + (sy - gy0)] = 0
            blocked[lb][(tx - gx0) * bh + (ty - gy0)] = 0
            for p in self.pads:
                if p["net"] == net and not p["fiducial"]:
                    for target_pt, target_lay in ((pa, la), (pb, lb)):
                        if _rect_point_dist(p["rect"], target_pt[0], target_pt[1]) < 0.05 and target_lay in p["layers"]:
                            px0, py0, px1, py1 = p["rect"]
                            for ix in range(max(gx0, int(px0 / grid)), min(gx1, int(px1 / grid) + 1)):
                                for iy in range(max(gy0, int(py0 / grid)), min(gy1, int(py1 / grid) + 1)):
                                    if px0 <= ix * grid <= px1 and py0 <= iy * grid <= py1:
                                        blocked[target_lay][(ix - gx0) * bh + (iy - gy0)] = 0

            def octile(ix: int, iy: int) -> float:
                dx_a, dy_a = abs(ix - tx), abs(iy - ty)
                return max(dx_a, dy_a) + 0.4142 * min(dx_a, dy_a)

            start = (sx, sy, la)
            pq: list[tuple[float, float, int, int, int]] = [(1.5 * octile(sx, sy), 0.0, sx, sy, la)]
            g_best: dict[tuple[int, int, int], float] = {start: 0.0}
            parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {start: None}
            via_cache: dict[tuple[int, int], bool] = {}
            goal: tuple[int, int, int] | None = None
            steps = 0
            while pq and steps < 250000:
                _f, g, ix, iy, lay = heapq.heappop(pq)
                if g > g_best.get((ix, iy, lay), float("inf")) + 1e-6:
                    continue
                steps += 1
                if lay == lb and abs(ix - tx) <= 1 and abs(iy - ty) <= 1:
                    goal = (ix, iy, lay)
                    break
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
                    nix, niy = ix + dx, iy + dy
                    if gx0 <= nix <= gx1 and gy0 <= niy <= gy1:
                        if not blocked[lay][(nix - gx0) * bh + (niy - gy0)]:
                            ng = g + (1.4142 if (dx and dy) else 1.0)
                            nxt = (nix, niy, lay)
                            if ng + 1e-6 < g_best.get(nxt, float("inf")):
                                g_best[nxt] = ng
                                parent[nxt] = (ix, iy, lay)
                                heapq.heappush(pq, (ng + 1.5 * octile(nix, niy), ng, nix, niy, lay))
                if ix % 2 == 0 and iy % 2 == 0:
                    other_lay = B if lay == F else F
                    if not blocked[other_lay][(ix - gx0) * bh + (iy - gy0)]:
                        nxt_v = (ix, iy, other_lay)
                        ng = g + 12.0
                        if ng + 1e-6 < g_best.get(nxt_v, float("inf")):
                            vkey = (ix, iy)
                            if vkey not in via_cache:
                                vx_mm, vy_mm = round(ix * grid, 3), round(iy * grid, 3)
                                via_cache[vkey] = self.via_ok(net, vx_mm, vy_mm, dia, dr, clearance=0.11, allow_in_pad=self.pofv, check_raw_band=(net != "+8V_RAW"))
                            if via_cache[vkey]:
                                g_best[nxt_v] = ng
                                parent[nxt_v] = (ix, iy, lay)
                                heapq.heappush(pq, (ng + 1.5 * octile(ix, iy), ng, ix, iy, other_lay))

            if goal is None:
                return False

            rev_path: list[tuple[int, int, int]] = []
            cur: tuple[int, int, int] | None = goal
            while cur is not None:
                rev_path.append(cur)
                cur = parent[cur]
            rev_path.reverse()

            pts = [(round(pa[0], 3), round(pa[1], 3), la)] + [(round(c[0] * grid, 3), round(c[1] * grid, 3), c[2]) for c in rev_path] + [(round(pb[0], 3), round(pb[1], 3), lb)]
            # Collapse collinear runs on the same layer before emitting tracks/vias
            run_lay = pts[0][2]
            run_pts: list[tuple[float, float]] = [(pts[0][0], pts[0][1])]
            for px, py, pl in pts[1:]:
                if pl == run_lay:
                    run_pts.append((px, py))
                else:
                    simp = self._simplify_path(run_pts)
                    for a, b in zip(simp, simp[1:]):
                        if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4:
                            self.routed_tracks.append((net, run_lay, track_w, a, b))
                    last_pt = simp[-1]
                    self.routed_vias.append((net, last_pt[0], last_pt[1], dia, dr))
                    run_lay = pl
                    run_pts = [(px, py)]
            simp = self._simplify_path(run_pts)
            for a, b in zip(simp, simp[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4:
                    self.routed_tracks.append((net, run_lay, track_w, a, b))
        return True

    def thermal_check(self) -> tuple[bool, float, float, float, float]:
        # 1. Via checks (per pass-through pin: 3x 0.55/0.30 mm when multi_pass_vias, else 1x 0.70/0.40 mm)
        t = PLATING_UM / 1000.0
        pass_dr = 0.30 if self.multi_pass_vias else PASS_VIA[1]
        pass_n = 3 if self.multi_pass_vias else 1
        via_area = pass_n * math.pi * (pass_dr + t) * t
        via_1a_c = _rise_c(1.0, via_area, IPC2221_K_EXTERNAL)
        via_2a_c = _rise_c(PASS_CURRENT_A, via_area, IPC2221_K_EXTERNAL)

        # 2. +8V_RAW narrowest Y-slice between J1_via and J2_via (exact Y-interval union complement)
        rx0, ry0, rx1, ry1 = self.raw_island_rect
        raw_cu_um = INNER_COPPER_UM if self.layers == 6 else OUTER_COPPER_UM
        raw_k = IPC2221_K_INTERNAL if self.layers == 6 else IPC2221_K_EXTERNAL
        raw_band_h = ry1 - ry0
        raw_min_w = raw_band_h
        raw_vias = [v for v in (self.vias + self.routed_vias) if v[0] != "+8V_RAW" and rx0 <= v[1] <= rx1]
        sx = self.j1_via_x + 0.5
        while sx <= self.j2_via_x - 0.5:
            ivs = []
            for _n, vx, vy, vd, _dr in raw_vias:
                antipad_r = vd / 2.0 + 0.20
                if abs(vx - sx) < antipad_r:
                    dy = math.sqrt(max(0.0, antipad_r * antipad_r - (vx - sx) ** 2))
                    y0 = max(ry0, vy - dy)
                    y1 = min(ry1, vy + dy)
                    if y1 > y0:
                        ivs.append((y0, y1))
            net_w = max(0.05, raw_band_h - self._interval_union_len(ivs))
            if net_w < raw_min_w:
                raw_min_w = net_w
            sx += 0.25
        n_raw_layers = 2 if self.layers == 6 else 1
        raw_c = _rise_c(PASS_CURRENT_A, n_raw_layers * raw_min_w * raw_cu_um / 1000.0, raw_k)
        if self.layers == 4 and self.multi_pass_vias:
            feeder_c = _rise_c(PASS_CURRENT_A, 1.30 * raw_cu_um / 1000.0, raw_k)
            raw_c = max(raw_c, feeder_c)

        # 3. GND In1.Cu narrowest Y-slice between J1_via and J2_via (exact Y-interval union complement)
        g_y0, g_y1 = EDGE_CLEARANCE, self.W - EDGE_CLEARANCE
        g_band_h = g_y1 - g_y0
        gnd_min_w = g_band_h
        all_vias = [v for v in (self.vias + self.routed_vias) if v[0] != "GND"]
        sx = self.j1_via_x + 0.5
        while sx <= self.j2_via_x - 0.5:
            ivs = []
            for _n, vx, vy, vd, _dr in all_vias:
                antipad_r = vd / 2.0 + 0.20
                if abs(vx - sx) < antipad_r:
                    dy = math.sqrt(max(0.0, antipad_r * antipad_r - (vx - sx) ** 2))
                    y0 = max(g_y0, vy - dy)
                    y1 = min(g_y1, vy + dy)
                    if y1 > y0:
                        ivs.append((y0, y1))
            net_w = max(0.05, g_band_h - self._interval_union_len(ivs))
            if net_w < gnd_min_w:
                gnd_min_w = net_w
            sx += 0.25
        gnd_c = _rise_c(PASS_CURRENT_A, gnd_min_w * INNER_COPPER_UM / 1000.0, IPC2221_K_INTERNAL)

        ok = (
            raw_c <= THERMAL_LIMIT_SHARED_C
            and gnd_c <= THERMAL_LIMIT_SHARED_C
            and via_1a_c <= THERMAL_LIMIT_SHARED_C
            and via_2a_c <= THERMAL_LIMIT_FAULT_C
        )
        return ok, raw_c, gnd_c, via_1a_c, via_2a_c


def evaluate(
    variant_name: str,
    board_l: float,
    board_w: float,
    out_dir: Path | None = None,
    passes: int = 20,
    timeout: int = 140,
    threads: int = 2,
    place_res: packer.PlacementResult | None = None,
    max_attempts: int | None = None,
    rf_keepout_rects: list[tuple[float, float, float, float]] | None = None,
    rf_fcu_notrack_rects: list[tuple[float, float, float, float]] | None = None,
    rf_match_fcu_ko: list[tuple[float, float, float, float]] | None = None,
    ep_via_array: bool = False,
    multi_pass_vias: bool = False,
    define_jlc_stackup: bool = False,
    critical_preroutes: bool = False,
    safety_netclass: bool = False,
    rf_antenna_side: str = "F",
    bcu_rf_xtal_preroutes: bool = False,
    fcu_rf_xtal_preroutes: bool = False,
) -> OracleResult:
    t_total = time.monotonic()
    stage_t: dict[str, float] = {}

    t0 = time.monotonic()
    design = variants.build_variant(variant_name)
    spec = design.spec
    if place_res is None:
        place_res = packer.pack_variant(design, board_l, board_w)
    stage_t["place"] = round(time.monotonic() - t0, 3)

    area = round(board_l * board_w, 2)
    if not place_res.ok:
        return OracleResult(
            status="FAIL_PLACE",
            variant=variant_name,
            board_l=board_l,
            board_w=board_w,
            area_mm2=area,
            layers=spec.copper_layers,
            sides=spec.sides,
            unrouted_nets=[],
            drc_violations=0,
            drc_unconnected=0,
            drc_summary={},
            thermal_raw_c=0.0,
            thermal_gnd_c=0.0,
            thermal_via_1a_c=0.0,
            thermal_via_2a_c=0.0,
            utilization=place_res.utilization,
            stage_times_s=stage_t,
            total_time_s=round(time.monotonic() - t_total, 3),
            fail_reason=place_res.fail_reason,
        )

    keep_out = out_dir is not None
    tmp_ctx = tempfile.TemporaryDirectory(prefix=f"pareto_{variant_name}_") if not keep_out else None
    work_dir = Path(out_dir) if keep_out else Path(tmp_ctx.name)
    work_dir.mkdir(parents=True, exist_ok=True)
    route_work = work_dir / "route_work"
    route_work.mkdir(parents=True, exist_ok=True)

    try:
        board_path = work_dir / "board.kicad_pcb"
        extra_ties: set[tuple[str, str]] = set()
        prev_drc_state = None
        retry_route = False
        n_attempts = max_attempts if max_attempts is not None else (2 if spec.copper_layers == 4 else 4)
        for attempt in range(n_attempts):
            t0 = time.monotonic()
            ob = OracleBoard(
                design,
                place_res,
                route_work,
                extra_ties=extra_ties,
                rf_keepout_rects=rf_keepout_rects,
                rf_fcu_notrack_rects=rf_fcu_notrack_rects,
                rf_match_fcu_ko=rf_match_fcu_ko,
                ep_via_array=ep_via_array,
                multi_pass_vias=multi_pass_vias,
                define_jlc_stackup=define_jlc_stackup,
                critical_preroutes=critical_preroutes,
                safety_netclass=safety_netclass,
                rf_antenna_side=rf_antenna_side,
                bcu_rf_xtal_preroutes=bcu_rf_xtal_preroutes,
                fcu_rf_xtal_preroutes=fcu_rf_xtal_preroutes,
            )
            ob.build_base()
            ob.add_pass_through()
            ob.add_usb_ground()
            if ob.bcu_rf_xtal_preroutes:
                ob.add_bcu_rf_xtal_preroutes()
            if ob.fcu_rf_xtal_preroutes:
                ob.add_fcu_rf_xtal_preroutes()
            ob.fan_out_planes()
            if ob.critical_preroutes:
                ob.add_critical_preroutes()
            stage_t["build"] = round(stage_t.get("build", 0.0) + time.monotonic() - t0, 3)

            t0 = time.monotonic()
            route_passes = passes if attempt == 0 else (max(passes, 32) if retry_route else min(passes, 20))
            route_ok, unrouted = ob.autoroute(passes=route_passes, timeout=timeout, threads=threads)
            if not route_ok and 1 <= len(unrouted) <= 6 and not any(u.startswith("autorouter_no_output") for u in unrouted):
                routed_file = route_work / "board-routed.kicad_pcb"
                if routed_file.exists() and ob._route_leftover_signals(routed_file, unrouted):
                    unrouted = []
                    route_ok = True
            stage_t["route"] = round(stage_t.get("route", 0.0) + time.monotonic() - t0, 3)
            if not route_ok:
                if attempt == 0 and attempt < n_attempts - 1 and 1 <= len(unrouted) <= 3 and not any(u.startswith("autorouter_no_output") for u in unrouted):
                    retry_route = True
                    continue
                if prev_drc_state is not None:
                    ob, report, drc_summary, drc_ok, n_viol, n_unconn = prev_drc_state
                    break
                return OracleResult(
                    status="FAIL_ROUTE",
                    variant=variant_name,
                    board_l=board_l,
                    board_w=board_w,
                    area_mm2=area,
                    layers=spec.copper_layers,
                    sides=spec.sides,
                    unrouted_nets=unrouted,
                    drc_violations=0,
                    drc_unconnected=len(unrouted),
                    drc_summary={"unrouted_nets": len(unrouted)},
                    thermal_raw_c=0.0,
                    thermal_gnd_c=0.0,
                    thermal_via_1a_c=0.0,
                    thermal_via_2a_c=0.0,
                    utilization=place_res.utilization,
                    stage_times_s=stage_t,
                    total_time_s=round(time.monotonic() - t_total, 3),
                    fail_reason=f"unrouted: {', '.join(unrouted[:6])}",
                )

            t0 = time.monotonic()
            drc_ok, report, drc_summary = ob.finalize_and_drc(board_path)
            stage_t["drc"] = round(stage_t.get("drc", 0.0) + time.monotonic() - t0, 3)

            n_viol = len(report.get("violations", []))
            n_unconn = len(report.get("unconnected_items", []))
            prev_drc_state = (ob, report, drc_summary, drc_ok, n_viol, n_unconn)

            only_dangling = all(v.get("type") in ("via_dangling", "track_dangling") for v in report.get("violations", []))
            if attempt < n_attempts - 1 and not drc_ok and only_dangling and 1 <= n_unconn <= 18:
                trapped: set[tuple[str, str]] = set()
                for pad in ob._unconnected_pad_targets(report, ("GND", "+3V3")):
                    pad_w = min(pad["rect"][2] - pad["rect"][0], pad["rect"][3] - pad["rect"][1])
                    if ob.pofv or pad_w >= 0.30:
                        trapped.add((pad["ref"], pad["number"]))
                if (trapped - extra_ties) and len(extra_ties | trapped) <= 28:
                    extra_ties |= trapped
                    continue
            break

        t0 = time.monotonic()
        th_ok, raw_c, gnd_c, via1_c, via2_c = ob.thermal_check()
        stage_t["thermal"] = round(time.monotonic() - t0, 3)

        if not drc_ok:
            status = "FAIL_DRC"
            reason = ", ".join(f"{k}={v}" for k, v in sorted(drc_summary.items()))
        elif not th_ok:
            status = "FAIL_THERMAL"
            reason = f"raw={raw_c}C gnd={gnd_c}C via1A={via1_c}C via2A={via2_c}C"
        else:
            status = "PASS"
            reason = ""

        res = OracleResult(
            status=status,
            variant=variant_name,
            board_l=board_l,
            board_w=board_w,
            area_mm2=area,
            layers=spec.copper_layers,
            sides=spec.sides,
            unrouted_nets=[],
            drc_violations=n_viol,
            drc_unconnected=n_unconn,
            drc_summary=drc_summary,
            thermal_raw_c=raw_c,
            thermal_gnd_c=gnd_c,
            thermal_via_1a_c=via1_c,
            thermal_via_2a_c=via2_c,
            utilization=place_res.utilization,
            stage_times_s=stage_t,
            total_time_s=round(time.monotonic() - t_total, 3),
            fail_reason=reason,
            board_path=str(board_path) if keep_out else "",
        )
        if keep_out:
            shutil.rmtree(route_work, ignore_errors=True)
            (work_dir / "result.json").write_text(json.dumps(asdict(res), indent=2) + "\n", encoding="utf-8")
        return res
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def main() -> int:
    ap = argparse.ArgumentParser(description="Fast routability + KiCad DRC + thermal oracle")
    ap.add_argument("--variant", required=True, choices=sorted(variants.VARIANTS))
    ap.add_argument("--length", type=float, required=True)
    ap.add_argument("--width", type=float, required=True)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--passes", type=int, default=20)
    ap.add_argument("--timeout", type=int, default=140)
    ap.add_argument("--threads", type=int, default=2)
    args = ap.parse_args()
    res = evaluate(args.variant, args.length, args.width, args.out, args.passes, args.timeout, args.threads)
    print(json.dumps(asdict(res), indent=2))
    return 0 if res.status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
