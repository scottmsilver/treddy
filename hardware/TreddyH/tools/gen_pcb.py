#!/usr/bin/python3
"""Generate the Treddy (Rev H, 6-layer POFV) PCB from tools/design.py.

Run with the KiCad python (needs pcbnew):

    /usr/bin/python3 tools/gen_pcb.py            # rebuild; reuses kicad/Treddy.routes.json
    /usr/bin/python3 tools/gen_pcb.py --reroute  # run the autorouter again
    /usr/bin/python3 tools/gen_pcb.py --no-route # placement + plane fan-out preview in kicad/.route/

Pipeline
  1. place every design.py part (PLACE in layout.py; bottom parts are flipped),
  2. tie every plane-net pad (GND on In4.Cu, +3V3 / +8V_RAW on In1.Cu) to its
     plane using POFV via-in-pad (falling back to a short stub where needed),
  3. hand the signal nets to Freerouting (tools/route/autoroute.py) on
     F.Cu, In2.Cu, In3.Cu, B.Cu: plane nets are hidden and their stubs/vias
     become keep-outs on all routed layers,
  4. add the planes (In1 +3V3/+8V_RAW; In4 GND), outer GND pours, stitching
     vias, fiducials and silkscreen, refill and save.

Outputs: kicad/Treddy.kicad_pcb, .kicad_pro, .kicad_dru and
.routes.json (the pinned autorouter result).  All are generated; do not edit
them by hand.  Exit status is 1 unless DRC is clean and everything is routed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pcbnew
from pcbnew import FromMM as MM
from pcbnew import ToMM, VECTOR2I

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from gen_footprints import coupler_design  # noqa: E402

from layout import (  # noqa: E402
    BOARD_AREA,
    BOARD_H,
    BOARD_THICKNESS_MM,
    BOARD_W,
    COMPASS,
    COPPER_LAYERS,
    EDGE_CLEARANCE,
    FIDUCIAL,
    FIDUCIAL_KEEPOUT,
    FIDUCIALS,
    HOLE_CLEARANCE,
    BOARD_NAME,
    FONT_DIR,
    GND_VIA_PADS,
    GROUND_TIE_CLEARANCE,
    DRC_MARGIN,
    GND_TIE_VIA,
    GND_TIE_PADS,
    VIA_DAM_KEEPOUTS,
    VIA_DAM_KEEPOUT,
    GROUND_ROUNDS,
    GND_FIRST,
    POFV,
    POUR_CLEARANCE,
    POUR_MIN_WIDTH,
    USB_GROUND_FIRST,
    JUMPER_CLEARANCE,
    JUMPER_GRID,
    JUMPER_WIDTH,
    INNER_COPPER_UM,
    STITCH_PITCH_IN_BAND,
    STITCH_GAP,
    J1_VIA_X,
    J2_VIA_X,
    JLC_MIN_ANNULAR,
    JLC_MIN_CLEARANCE,
    JLC_MIN_TRACK,
    JLC_MIN_VIA_DIAMETER,
    JLC_MIN_VIA_DRILL,
    JLC_PTH_CLEARANCE,
    KEEPOUT_GROW,
    NAME,
    NETCLASSES,
    PASS_PINS,
    PASS_VIA,
    PLACE,
    PLANE_AREAS,
    PLANE_NETS,
    REPAIR_ROUNDS,
    REPAIR_VIA_GROW,
    ROUTE_LAYERS,
    ROUTER_MARGIN,
    RAW_ISLAND,
    REVISION,
    SILK_CLEARANCE,
    SILK_DOT,
    SILK_FONT,
    SILK_FONT_FILE,
    LABELS,
    PIN1_DOTS,
    PIN1_DOTS_OPTIONAL,
    SILK_DOT_SMALL,
    JLC_MIN_SILK_HEIGHT,
    JLC_MIN_SILK_LINE,
    REUSE_REACH,
    RULE_SEVERITIES,
    STITCH_MARGIN,
    STITCH_PITCH,
    VIA_PAD_GAP,
    VIA_PAD_GAP_FLOOR,
    net_class,
)

design = coupler_design()
design.validate()

KICAD_DIR = ROOT / "kicad"
BOARD_PATH = KICAD_DIR / f"{NAME}.kicad_pcb"
PROJECT_PATH = KICAD_DIR / f"{NAME}.kicad_pro"
RULES_PATH = KICAD_DIR / f"{NAME}.kicad_dru"
# The autorouter is slow and not repeatable, so its result is pinned next to
# the board and reused while the router's input (placement, fan-out, rules)
# is unchanged.
ROUTES_PATH = KICAD_DIR / f"{NAME}.routes.json"
AUTOROUTE = HERE / "route" / "autoroute.py"
AUTOROUTE_MODULE = design._load("couplertapg_autoroute", AUTOROUTE)
ROUTER_THREADS = int(os.environ.get("TREDDY_ROUTER_THREADS", min(8, os.cpu_count() or 1)))
ROUTER_PASSES = 200
ROUTER_TIMEOUT = 1800
KIID_SEED = 0x54524448  # "TRDH": stable UUIDs across runs

F, IN1, IN2, IN3, IN4, B = (
    pcbnew.F_Cu,
    pcbnew.In1_Cu,
    pcbnew.In2_Cu,
    pcbnew.In3_Cu,
    pcbnew.In4_Cu,
    pcbnew.B_Cu,
)
ALL_COPPER = (F, IN1, IN2, IN3, IN4, B)
SIGNAL_LAYERS = (F, IN2, IN3, B)
LAYER_BY_NAME = {"F.Cu": F, "In1.Cu": IN1, "In2.Cu": IN2, "In3.Cu": IN3, "In4.Cu": IN4, "B.Cu": B}
LAYER_NAME = {v: k for k, v in LAYER_BY_NAME.items()}


# --- Geometry helpers (mm, axis-aligned: every part sits at a right angle) ----
def rect_point_distance(rect, x, y) -> float:
    x0, y0, x1, y1 = rect
    dx = max(x0 - x, 0.0, x - x1)
    dy = max(y0 - y, 0.0, y - y1)
    return math.hypot(dx, dy)


def segment_point_distance(a, b, p) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def segment_rect_distance(a, b, rect) -> float:
    """Distance from segment a-b to an axis-aligned rectangle (0 if they touch)."""
    x0, y0, x1, y1 = rect
    steps = max(2, int(math.dist(a, b) / 0.04) + 1)
    best = float("inf")
    for i in range(steps + 1):
        t = i / steps
        best = min(best, rect_point_distance(rect, a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
        if best == 0.0:
            break
    return best


def segment_segment_distance(a, b, c, d) -> float:
    steps = max(2, int(math.dist(a, b) / 0.04) + 1)
    return min(
        segment_point_distance(c, d, (a[0] + i / steps * (b[0] - a[0]), a[1] + i / steps * (b[1] - a[1])))
        for i in range(steps + 1)
    )


def in_rect(rect, x, y, margin=0.0) -> bool:
    return rect[0] + margin <= x <= rect[2] - margin and rect[1] + margin <= y <= rect[3] - margin


class Generator:
    def __init__(self) -> None:
        pcbnew.KIID.SeedGenerator(KIID_SEED)
        self.board = pcbnew.NewBoard("")
        self.board.SetCopperLayerCount(COPPER_LAYERS)
        self.board.SetLayerType(IN1, pcbnew.LT_POWER)
        self.board.SetLayerType(IN2, pcbnew.LT_SIGNAL)
        self.board.SetLayerType(IN3, pcbnew.LT_SIGNAL)
        self.board.SetLayerType(IN4, pcbnew.LT_POWER)
        settings = self.board.GetDesignSettings()
        settings.SetBoardThickness(MM(BOARD_THICKNESS_MM))
        settings.m_CopperEdgeClearance = MM(EDGE_CLEARANCE)
        settings.m_HoleClearance = MM(HOLE_CLEARANCE)
        settings.m_HoleToHoleMin = MM(0.25)
        settings.m_MinThroughDrill = MM(JLC_MIN_VIA_DRILL)
        settings.m_TrackMinWidth = MM(JLC_MIN_TRACK)
        settings.m_MinClearance = MM(JLC_MIN_CLEARANCE)
        settings.m_ViasMinSize = MM(JLC_MIN_VIA_DIAMETER)
        settings.m_ViasMinAnnularWidth = MM(JLC_MIN_ANNULAR)
        title = self.board.GetTitleBlock()
        title.SetTitle("Treddy - in-line ESP32-S3 Precor serial-bus tap")
        title.SetRevision(REVISION)
        title.SetCompany("precor-9.3x")
        title.SetComment(
            0,
            f"STACKUP: JLC 6-layer {BOARD_THICKNESS_MM} mm (JLC061211-7628), ENIG, free POFV, "
            f"1 oz outer / {INNER_COPPER_UM:g} um inner",
        )

        net_settings = settings.m_NetSettings
        for name, (track, clearance, via, drill) in NETCLASSES.items():
            netclass = net_settings.GetDefaultNetclass() if name == "Default" else pcbnew.NETCLASS(name)
            netclass.SetTrackWidth(MM(track))
            netclass.SetClearance(MM(clearance))
            netclass.SetViaDiameter(MM(via))
            netclass.SetViaDrill(MM(drill))
            if name != "Default":
                net_settings.SetNetclass(name, netclass)
        for name in design.NETS:
            if net_class(name) != "Default":
                net_settings.SetNetclassPatternAssignment(name, net_class(name))

        self.nets: dict[str, pcbnew.NETINFO_ITEM] = {}
        for name in design.NETS:
            self._net(name)
        self.pad_net = {endpoint: name for name, endpoints in design.NETS.items() for endpoint in endpoints}
        for ref, pad in design.NC:
            name = f"unconnected-({ref}-{design.COMPONENTS[ref][7][pad]}-Pad{pad})"
            self._net(name)
            self.pad_net[(ref, pad)] = name
        self.footprints: dict[str, pcbnew.FOOTPRINT] = {}
        # Pre-routed copper, kept as data so it can be re-created after the
        # autorouter round trip: (net, layer, width, a, b) and (net, x, y, d, drill).
        self.tracks: list[tuple[str, int, float, tuple[float, float], tuple[float, float]]] = []
        self.vias: list[tuple[str, float, float, float, float]] = []
        self.pads: list[dict] = []
        self.routed_tracks: list = []
        self.routed_vias: list = []
        self.stitches: list[tuple[float, float]] = []
        self.autoroute_exit: int | None = None
        self.vias_moved = 0
        self.vias_moved_sweep = 0
        self.via_grow = 0.0
        self.grown: frozenset[str] = frozenset()  # nets the router gets wider vias for
        self.floor_vias: set[tuple[str, float, float]] = set()  # vias held at VIA_PAD_GAP_FLOOR
        self.unrouted: set[str] = set()
        self.repairs: list[list[str]] = []

    def _net(self, name: str) -> pcbnew.NETINFO_ITEM:
        if name not in self.nets:
            item = pcbnew.NETINFO_ITEM(self.board, name)
            self.board.Add(item)
            self.nets[name] = item
        return self.nets[name]

    # --- footprints ----------------------------------------------------------
    def _load(self, lib: str, name: str) -> pcbnew.FOOTPRINT:
        path = design.footprint_file(lib, name)
        if path is None:
            raise ValueError(f"no footprint {lib}:{name}")
        footprint = pcbnew.FootprintLoad(str(path.parent), name)
        footprint.SetFPIDAsString(f"{lib}:{name}")
        return footprint

    @staticmethod
    def _strip_silk(footprint: pcbnew.FOOTPRINT) -> None:
        for item in list(footprint.GraphicalItems()):
            if item.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS):
                footprint.Remove(item)
        for field in footprint.GetFields():
            field.SetVisible(False)
            field.SetLayer(pcbnew.F_Fab)

    def add_footprints(self) -> None:
        missing = set(design.COMPONENTS) - set(PLACE)
        extra = set(PLACE) - set(design.COMPONENTS)
        if missing or extra:
            raise ValueError(f"placement mismatch missing={sorted(missing)} extra={sorted(extra)}")
        for ref, component in design.COMPONENTS.items():
            value, lib, name, lcsc, jlc_class, cost, description, _pins = component
            footprint = self._load(lib, name)
            footprint.SetReference(ref)
            footprint.SetValue(value)
            footprint.SetDNP(ref in design.DNP)
            footprint.SetExcludedFromBOM(ref in design.DNP or jlc_class == "none")
            footprint.SetExcludedFromPosFiles(ref in design.DNP or jlc_class == "none")
            footprint.SetField("LCSC", lcsc)
            footprint.SetField("JLC Class", jlc_class)
            footprint.SetField("Unit Cost USD", f"{cost:.4f}")
            footprint.SetField("Description", description)
            self._strip_silk(footprint)
            x, y, orientation, side = PLACE[ref]
            footprint.SetPosition(VECTOR2I(MM(x), MM(y)))
            self.board.Add(footprint)
            if side == "B":
                footprint.Flip(footprint.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            if isinstance(orientation, str):
                self._point_pad_one(footprint, COMPASS[orientation])
            else:
                footprint.SetOrientationDegrees(orientation)
            self.footprints[ref] = footprint
            for pad in footprint.Pads():
                net = self.pad_net.get((ref, str(pad.GetNumber())))
                if net:
                    pad.SetNet(self.nets[net])
        for ref, (x, y, side) in FIDUCIALS.items():
            footprint = self._load(*FIDUCIAL)
            footprint.SetReference(ref)
            footprint.SetValue("Fiducial")
            footprint.SetBoardOnly(True)
            footprint.SetExcludedFromBOM(True)
            footprint.SetExcludedFromPosFiles(True)
            self._strip_silk(footprint)
            footprint.SetPosition(VECTOR2I(MM(x), MM(y)))
            self.board.Add(footprint)
            if side == "B":
                footprint.Flip(footprint.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            self.footprints[ref] = footprint
        self._collect_pads()
        self._check_courtyards()

    @staticmethod
    def _point_pad_one(footprint: pcbnew.FOOTPRINT, direction: tuple[int, int]) -> None:
        for angle in (0, 90, 180, 270):
            footprint.SetOrientationDegrees(angle)
            pad = next(p for p in footprint.Pads() if str(p.GetNumber()) == "1")
            dx = ToMM(pad.GetPosition().x - footprint.GetPosition().x)
            dy = ToMM(pad.GetPosition().y - footprint.GetPosition().y)
            if dx * direction[0] + dy * direction[1] > 0.1:
                return
        raise ValueError(f"cannot orient {footprint.GetReference()}")

    def _collect_pads(self) -> None:
        self.pads = []
        for ref, footprint in self.footprints.items():
            for pad in footprint.Pads():
                box = pad.GetBoundingBox()
                layers = {layer for layer in ALL_COPPER if pad.IsOnLayer(layer)}
                drill = ToMM(pad.GetDrillSize().x)
                if drill and not layers:  # NPTH: blocks every layer
                    layers = set(ALL_COPPER)
                self.pads.append(
                    {
                        "ref": ref,
                        "number": str(pad.GetNumber()),
                        "net": pad.GetNetname(),
                        "rect": (ToMM(box.GetLeft()), ToMM(box.GetTop()), ToMM(box.GetRight()), ToMM(box.GetBottom())),
                        "center": (ToMM(pad.GetPosition().x), ToMM(pad.GetPosition().y)),
                        "layers": layers,
                        "drill": drill,
                        "smd": drill == 0,
                        "fiducial": ref.startswith("FID"),
                    }
                )

    def pad(self, ref: str, number: str) -> dict:
        return next(p for p in self.pads if p["ref"] == ref and p["number"] == number)

    def _courtyard(self, footprint: pcbnew.FOOTPRINT):
        layer = pcbnew.B_CrtYd if footprint.IsFlipped() else pcbnew.F_CrtYd
        box = footprint.GetCourtyard(layer).BBox()
        return (ToMM(box.GetLeft()), ToMM(box.GetTop()), ToMM(box.GetRight()), ToMM(box.GetBottom()))

    def _check_courtyards(self) -> None:
        problems = []
        boxes = {ref: (fp.IsFlipped(), self._courtyard(fp)) for ref, fp in self.footprints.items()}
        refs = list(boxes)
        for i, a in enumerate(refs):
            side_a, ra = boxes[a]
            for b in refs[i + 1 :]:
                side_b, rb = boxes[b]
                if side_a != side_b:
                    continue
                if ra[0] < rb[2] - 1e-6 and rb[0] < ra[2] - 1e-6 and ra[1] < rb[3] - 1e-6 and rb[1] < ra[3] - 1e-6:
                    problems.append(f"{a}/{b}")
        if problems:
            raise ValueError("courtyards overlap: " + ", ".join(problems))

    # --- primitives ----------------------------------------------------------
    def add_outline(self) -> None:
        corners = [(0, 0), (BOARD_W, 0), (BOARD_W, BOARD_H), (0, BOARD_H)]
        for start, end in zip(corners, corners[1:] + corners[:1]):
            segment = pcbnew.PCB_SHAPE(self.board)
            segment.SetShape(pcbnew.SHAPE_T_SEGMENT)
            segment.SetStart(VECTOR2I(MM(start[0]), MM(start[1])))
            segment.SetEnd(VECTOR2I(MM(end[0]), MM(end[1])))
            segment.SetLayer(pcbnew.Edge_Cuts)
            segment.SetWidth(MM(0.10))
            self.board.Add(segment)

    def _emit_track(self, board, net, layer, width, a, b) -> None:
        track = pcbnew.PCB_TRACK(board)
        track.SetStart(VECTOR2I(MM(a[0]), MM(a[1])))
        track.SetEnd(VECTOR2I(MM(b[0]), MM(b[1])))
        track.SetWidth(MM(width))
        track.SetLayer(layer)
        track.SetNet(board.FindNet(net))
        board.Add(track)

    def _emit_via(self, board, net, x, y, diameter, drill) -> None:
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(VECTOR2I(MM(x), MM(y)))
        via.SetViaType(pcbnew.VIATYPE_THROUGH)
        via.SetLayerPair(F, B)
        via.SetWidth(F, MM(diameter))
        via.SetDrill(MM(drill))
        if POFV:
            via.SetFillingMode(pcbnew.FILLING_MODE_FILLED)
            via.SetCappingMode(pcbnew.CAPPING_MODE_CAPPED)
        via.SetNet(board.FindNet(net))
        board.Add(via)

    def add_zone(self, board, net, layer, rect, priority=0, clearance=0.2, min_width=0.2, solid=False):
        zone = pcbnew.ZONE(board)
        zone.SetLayer(layer)
        zone.SetNet(board.FindNet(net))
        zone.SetAssignedPriority(priority)
        zone.SetLocalClearance(MM(clearance))
        zone.SetMinThickness(MM(min_width))
        zone.SetThermalReliefGap(MM(0.2))
        zone.SetThermalReliefSpokeWidth(MM(0.25))
        zone.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL if solid else pcbnew.ZONE_CONNECTION_THERMAL)
        zone.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)
        zone.SetZoneName(f"{net}_{board.GetLayerName(layer)}")
        outline = zone.Outline()
        outline.NewOutline()
        if not isinstance(rect[0], tuple):
            x0, y0, x1, y1 = rect
            rect = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
        for x, y in rect:
            outline.Append(MM(x), MM(y))
        board.Add(zone)
        return zone

    # --- clearance model for the fan-out --------------------------------------
    @staticmethod
    def _need(clearance: float | None, net: str, other: str) -> float:
        """A fixed clearance, or (None) what KiCad's DRC asks of this pair of nets."""
        if clearance == "margin":  # copper the generator adds after routing
            return max(NETCLASSES[net_class(net)][1], NETCLASSES[net_class(other)][1]) + DRC_MARGIN
        if clearance is not None:
            return clearance
        return max(NETCLASSES[net_class(net)][1], NETCLASSES[net_class(other)][1])

    def via_ok(
        self,
        net: str,
        x: float,
        y: float,
        diameter: float,
        clearance: float | None = 0.15,
        dam: float = VIA_PAD_GAP,
        drill: float = JLC_MIN_VIA_DRILL,
        allow_in_pad: bool | None = None,
    ) -> bool:
        if allow_in_pad is None:
            allow_in_pad = POFV
        radius = diameter / 2
        if not in_rect((0, 0, BOARD_W, BOARD_H), x, y, EDGE_CLEARANCE + radius):
            return False
        areas = PLANE_AREAS.get(net)
        if areas and not any(in_rect(area, x, y, radius + 0.2) for area in areas):
            return False
        if net == "+3V3" and any(in_rect(a, x, y, -(radius + 0.45)) for group in PLANE_AREAS.values() for a in group):
            return False
        for pad in self.pads:
            gap = rect_point_distance(pad["rect"], x, y) - radius
            hole_gap = rect_point_distance(pad["rect"], x, y) - drill / 2
            if pad["fiducial"]:
                need = 0.45
            elif not pad["smd"]:
                need = HOLE_CLEARANCE + 0.05
                if gap < need:
                    return False
                continue
            elif pad["net"] == net:
                if allow_in_pad:
                    continue
                need = dam
            else:
                need = self._need(clearance, net, pad["net"]) if allow_in_pad else max(self._need(clearance, net, pad["net"]), dam)
                if hole_gap < HOLE_CLEARANCE + 0.01:
                    return False
            if gap < need:
                return False
        for other_net, vx, vy, vd, vdrill in self.vias:
            dist = math.hypot(vx - x, vy - y)
            if dist - (drill + vdrill) / 2 < 0.25 + 0.01:
                return False
            if other_net == net:
                continue
            need = max(
                self._need(clearance, net, other_net),
                HOLE_CLEARANCE - (min(diameter, vd) - max(drill, vdrill)) / 2 + 0.01,
            )
            if dist - radius - vd / 2 < max(need, 0.0):
                return False
        for other_net, _layer, width, a, b in self.tracks:
            if other_net == net:
                continue
            d_seg = segment_point_distance(a, b, (x, y)) - width / 2
            if d_seg - radius < self._need(clearance, net, other_net) or d_seg - drill / 2 < HOLE_CLEARANCE + 0.01:
                return False
        return True

    def track_ok(self, net: str, layer: int, width: float, a, b, clearance: float | None = 0.15) -> bool:
        for pad in self.pads:
            if pad["net"] == net and not pad["fiducial"]:
                continue
            if layer not in pad["layers"]:
                continue
            need = 0.45 if pad["fiducial"] else (HOLE_CLEARANCE if not pad["smd"] else self._need(clearance, net, pad["net"]))
            if segment_rect_distance(a, b, pad["rect"]) - width / 2 < need:
                return False
        for other_net, vx, vy, vd, _drill in self.vias:
            if other_net != net and segment_point_distance(a, b, (vx, vy)) - vd / 2 - width / 2 < self._need(
                clearance, net, other_net
            ):
                return False
        for other_net, other_layer, other_width, c, d in self.tracks:
            if other_net == net or other_layer != layer:
                continue
            if segment_segment_distance(a, b, c, d) - (width + other_width) / 2 < self._need(clearance, net, other_net):
                return False
        return True

    def route(self, net: str, layer: int, width: float, points) -> None:
        points = list(points)
        for a, b in zip(points, points[1:]):
            if not self.track_ok(net, layer, width, a, b):
                raise ValueError(f"manual {net} track {a}->{b} violates clearance")
            self.tracks.append((net, layer, width, a, b))

    def via(self, net: str, x: float, y: float, size=None) -> None:
        diameter, drill = size or NETCLASSES["Plane"][2:]
        if not self.via_ok(net, x, y, diameter, drill=drill):
            raise ValueError(f"manual {net} via at ({x}, {y}) violates clearance")
        self.vias.append((net, x, y, diameter, drill))

    # --- plane fan-out ---------------------------------------------------------
    def add_pass_through(self) -> None:
        """+8V_RAW and GND between the jacks: one large via per jack pin, into
        the In1 +8V_RAW island or the In4 GND plane, fed by a pad-wide F.Cu stub."""
        for ref, via_x in (("J1", J1_VIA_X), ("J2", J2_VIA_X)):
            for number, net in PASS_PINS.items():
                pad = self.pad(ref, number)
                x, y = pad["center"]
                x0, y0, x1, y1 = pad["rect"]
                self.via(net, via_x, y, PASS_VIA)
                # As wide as the pad, so the stub is no narrower than the contact.
                if math.dist((x, y), (via_x, y)) > 1e-3:
                    self.route(net, F, round(min(x1 - x0, y1 - y0), 3), [(x, y), (via_x, y)])

    def add_usb_ground(self) -> None:
        """J3's GND: one via between the two shell pads on each side, under the
        connector body and away from the signal row, with a stub to each shell
        pad; the GND end pins (A1/B12, A12/B1) go straight across to the shell
        pad beside them."""
        shells = [p for p in self.pads if p["ref"] == "J3" and p["number"] == "SH"]
        self.plane_connected = getattr(self, "plane_connected", set())
        for side in (min, max):
            x = side(p["center"][0] for p in shells)
            pair = sorted((p for p in shells if abs(p["center"][0] - x) < 0.1), key=lambda p: p["center"][1])
            mid = round((pair[0]["rect"][3] + pair[1]["rect"][1]) / 2, 3)
            spots = [(round(x + dx, 3), round(mid + dy, 3)) for dy in (0.0, 0.3, -0.3) for dx in (0.0, -0.6, 0.6, -0.9, 0.9)]
            vx, vy = next(s for s in spots if self.via_ok("GND", s[0], s[1], GND_TIE_VIA[0], drill=GND_TIE_VIA[1]))
            self.via("GND", vx, vy, GND_TIE_VIA)
            for pad in pair:
                self.route("GND", B, 0.3, [(vx, pad["center"][1]), (vx, vy)])
            front = pair[0]  # the shell pad beside the signal row
            for end in (p for p in self.pads if p["ref"] == "J3" and p["net"] == "GND" and p["number"] != "SH"):
                if abs(end["center"][0] - x) < 2.5 and (end["center"], front["center"]) not in getattr(self, "_usb_done", set()):
                    y = end["center"][1]
                    self.tracks.append(("GND", B, 0.25, end["center"], (front["center"][0], y)))
            self.plane_connected |= {("J3", "SH")}
        self.plane_connected |= {("J3", n) for n in ("A1", "A12", "B1", "B12")}

    def add_ground_ties(self) -> None:
        """Hand-place GND vias and short stubs for pads that otherwise get boxed
        in during routing (top edge pull-downs, USB strip, bus ESD, U7, U4).
        Placed relative to each pad toward open board or under its body so they
        do not wall off signal corridors, and marked plane_connected so generic
        fan_out() skips them."""
        self.plane_connected = getattr(self, "plane_connected", set())
        groups = [
            # R24.2: south between R24.2 and R9.2, leaving the north/west PIN4_PASS corridor clear
            ([("R24", "2")], lambda ps: (ps[0]["center"][0], ps[0]["center"][1] + 0.775)),
            # C13.2 + C14.2: one shared via west into the part-free band
            ([("C13", "2"), ("C14", "2")], lambda ps: (ps[0]["center"][0] - 0.70, (ps[0]["center"][1] + ps[1]["center"][1]) / 2)),
            # R29.2: north toward the open gap below SW2 (outside +8V_RAW band)
            ([("R29", "2")], lambda ps: (ps[0]["center"][0], ps[0]["center"][1] - 0.72)),
            # R4.2 + R5.2: one shared via north between the two pads
            ([("R4", "2"), ("R5", "2")], lambda ps: ((ps[0]["center"][0] + ps[1]["center"][0]) / 2, ps[0]["center"][1] - 0.65)),
            # U3.2: west under U3's body center
            ([("U3", "2")], lambda ps: (ps[0]["center"][0] - 0.70, ps[0]["center"][1])),
            # C21.2 + C23.2: one shared via centered between their facing GND pads
            ([("C21", "2"), ("C23", "2")], lambda ps: ((ps[0]["center"][0] + ps[1]["center"][0]) / 2, (ps[0]["center"][1] + ps[1]["center"][1]) / 2)),
            # D5.2, D7.2: west under each diode's body (keeps the east band clear)
            ([("D5", "2")], lambda ps: (ps[0]["center"][0] - 0.70, ps[0]["center"][1])),
            ([("D7", "2")], lambda ps: (ps[0]["center"][0] - 0.70, ps[0]["center"][1])),
            # U7.3 + R28.2: shared via east/southeast of U7.3
            ([("U7", "3"), ("R28", "2")], lambda ps: (ps[0]["center"][0] + 0.90, ps[0]["center"][1] + 0.45)),
            # U4.2: west under U4's body center
            ([("U4", "2")], lambda ps: (ps[0]["center"][0] - 1.05, ps[0]["center"][1])),
        ]
        diameter, _drill = GND_TIE_VIA
        for pad_keys, spot_fn in groups:
            pads = [self.pad(ref, num) for ref, num in pad_keys]
            cx, cy = spot_fn(pads)
            spots = [
                (round(cx + dx, 3), round(cy + dy, 3))
                for dy in (0.0, 0.05, -0.05, 0.10, -0.10)
                for dx in (0.0, 0.05, -0.05, 0.10, -0.10)
            ]
            chosen = None
            for vx, vy in spots:
                if not self.via_ok("GND", vx, vy, diameter):
                    continue
                if all(
                    self.track_ok("GND", next(iter(p["layers"] & {F, B})), self._stub_width(p), p["center"], (vx, vy))
                    for p in pads
                ):
                    chosen = (vx, vy)
                    break
            if chosen is None:
                raise ValueError(f"no legal hand-placed GND via spot for {pad_keys} near ({cx:.3f}, {cy:.3f})")
            vx, vy = chosen
            self.via("GND", vx, vy, GND_TIE_VIA)
            for p in pads:
                (layer,) = p["layers"] & {F, B}
                self.route("GND", layer, self._stub_width(p), [p["center"], (vx, vy)])
                self.plane_connected.add((p["ref"], p["number"]))

    def _stub_width(self, pad: dict) -> float:
        x0, y0, x1, y1 = pad["rect"]
        return max(0.15, min(NETCLASSES["Plane"][0], x1 - x0, y1 - y0))

    def _fan_pad(self, pad: dict, connected: set, offsets, clearance: float = 0.15, reach: float = REUSE_REACH,
                 size: tuple[float, float] | None = None) -> bool:
        """Tie one plane-net SMD pad to its plane: with POFV, put a via inside
        the pad first (or reuse a close same-net via), else place a via beside
        the pad with a short stub."""
        net = pad["net"]
        key = (pad["ref"], pad["number"])
        (layer,) = pad["layers"] & {F, B}
        width = self._stub_width(pad)
        # Every +8V_RAW via is a pass-through-sized one (the DRC rule asks it).
        diameter, drill = PASS_VIA if net == "+8V_RAW" else (size or NETCLASSES["Plane"][2:])
        cx, cy = pad["center"]
        if POFV:
            # Prefer via-in-pad at the pad centre (or slightly shifted inside the pad);
            # reuse an adjacent same-net via only if it is very close (e.g. adjacent IC pins).
            if self.via_ok(net, cx, cy, diameter, clearance, drill=drill, allow_in_pad=True):
                self.vias.append((net, round(cx, 4), round(cy, 4), diameter, drill))
                connected.add(key)
                return True
        targets = [(vx, vy) for n, vx, vy, _d, _h in self.vias if n == net]
        targets += [
            p["center"]
            for p in self.pads
            if p["net"] == net and (not p["smd"] or ((p["ref"], p["number"]) in connected and layer in p["layers"]))
        ]
        reuse_limit = 0.65 if POFV else reach
        targets = sorted((t for t in targets if math.dist(t, (cx, cy)) <= reuse_limit), key=lambda t: math.dist(t, (cx, cy)))
        for target in targets:
            if self.track_ok(net, layer, width, (cx, cy), target, clearance):
                self.tracks.append((net, layer, width, (cx, cy), target))
                connected.add(key)
                return True
        for dx, dy in offsets:
            x, y = round(cx + dx, 3), round(cy + dy, 3)
            if self.via_ok(net, x, y, diameter, clearance, drill=drill) and (
                math.dist((cx, cy), (x, y)) < 1e-4 or self.track_ok(net, layer, width, (cx, cy), (x, y), clearance)
            ):
                self.vias.append((net, x, y, diameter, drill))
                if math.dist((cx, cy), (x, y)) >= 1e-4:
                    self.tracks.append((net, layer, width, (cx, cy), (x, y)))
                connected.add(key)
                return True
        return False

    @staticmethod
    def _fan_offsets():
        return sorted(
            ((dx * 0.05, dy * 0.05) for dx in range(-60, 61) for dy in range(-60, 61)),
            key=lambda o: (round(math.hypot(*o), 3), o),
        )

    def fan_out(self) -> None:
        """Give every plane-net SMD pad (+3V3, +8V_RAW, and with POFV all GND
        pads) a via to its plane before routing."""
        offsets = self._fan_offsets()
        self.plane_connected = getattr(self, "plane_connected", set()) | {(ref, number) for ref in ("J1", "J2") for number in PASS_PINS}
        failures = []
        for pad in sorted(self.pads, key=lambda p: (p["ref"] != "U1", p["ref"], p["number"], p["center"])):
            net = pad["net"]
            key = (pad["ref"], pad["number"])
            if net not in PLANE_NETS or not pad["smd"] or key in self.plane_connected:
                continue
            if POFV:
                must = (
                    net != "GND"
                    or key in GND_VIA_PADS
                    or (pad["ref"], None) in GND_VIA_PADS
                    or key in getattr(self, "extra_ties", ())
                )
                size = None if must else GND_TIE_VIA
                if must:
                    if not (
                        self._fan_pad(pad, self.plane_connected, offsets, clearance=0.20, size=size)
                        or self._fan_pad(pad, self.plane_connected, offsets, clearance=0.17, size=size)
                    ):
                        failures.append(f"{pad['ref']}.{pad['number']} ({net})")
                elif pad["ref"] != "U1":
                    # Place only a clean centered POFV via-in-pad (no off-pad search); tight
                    # GND pads defer to connect_ground() after routing so keepouts don't wall off U6/U2/U3.
                    diameter, drill = GND_TIE_VIA
                    cx, cy = pad["center"]
                    if self.via_ok("GND", cx, cy, diameter, clearance=0.25, drill=drill, allow_in_pad=True):
                        self.vias.append(("GND", round(cx, 4), round(cy, 4), diameter, drill))
                        self.plane_connected.add(key)
                continue
            tie = net == "GND" and (key in GND_TIE_PADS or key in getattr(self, "extra_ties", ()) or GND_FIRST) and key not in GND_VIA_PADS and (pad["ref"], None) not in GND_VIA_PADS
            if net == "GND" and not tie and key not in GND_VIA_PADS and (pad["ref"], None) not in GND_VIA_PADS:
                continue
            if not self._fan_pad(pad, self.plane_connected, offsets, size=GND_TIE_VIA if tie else None):
                failures.append(f"{pad['ref']}.{pad['number']} ({net})")
        if failures:
            raise ValueError("no room for a plane via at: " + ", ".join(failures))
        self.preroute_tracks, self.preroute_vias = len(self.tracks), len(self.vias)

    def connect_ground(self) -> tuple[int, list[str]]:
        """After routing: give every GND pad that has no via yet a stub and a
        via (or a stub to a via already there), wherever one still fits.
        Returns (pads tied in, pads left to the outer pours).  DRC then has to
        find every one of the latter connected through a pour."""
        offsets = self._fan_offsets()
        added, left = 0, []
        for pad in sorted(self.pads, key=lambda p: (p["ref"], p["number"], p["center"])):
            key = (pad["ref"], pad["number"])
            if pad["net"] != "GND" or not pad["smd"] or pad["fiducial"] or key in self.plane_connected:
                continue
            tracks, vias = len(self.tracks), len(self.vias)
            # First at the fan-out's 0.15 mm, then at the signal classes' 0.10 mm plus a margin.
            # (both with GND_TIE_VIA, JLC's smallest via: more pads find room for it)
            if self._fan_pad(pad, self.plane_connected, offsets, size=GND_TIE_VIA) or self._fan_pad(
                    pad, self.plane_connected, offsets, clearance=GROUND_TIE_CLEARANCE, reach=2 * REUSE_REACH,
                    size=GND_TIE_VIA):
                for net, layer, width, a, b in self.tracks[tracks:]:
                    self._emit_track(self.board, net, layer, width, a, b)
                for net, x, y, diameter, drill in self.vias[vias:]:
                    self._emit_via(self.board, net, x, y, diameter, drill)
                added += 1
            else:
                left.append(f"{pad['ref']}.{pad['number']}")
                self.ground_left_keys = getattr(self, "ground_left_keys", set()) | {key}
        return added, left

    def ground_jumpers(self, path: Path) -> int:
        """Once the pours are filled: for each GND pad DRC still finds
        unconnected, a JUMPER_WIDTH track on the pad's own layer to the
        nearest GND via, or to the nearest spot where a new GND_TIE_VIA is
        legal, found by a breadth-first search on a JUMPER_GRID grid that
        keeps JUMPER_CLEARANCE from all other copper and holes."""
        report = run_drc(path)
        wanted = []
        for group in report["unconnected_items"]:
            for item in group["items"]:
                if "[GND]" not in item["description"] or not item["description"].startswith("Pad"):
                    continue
                at = (item["pos"]["x"], item["pos"]["y"])
                pad = min((p for p in self.pads if p["net"] == "GND" and p["smd"]), key=lambda p: math.dist(p["center"], at))
                if math.dist(pad["center"], at) < 0.6 and pad not in wanted:
                    wanted.append(pad)
        # A pour island DRC names only as "zone": try every pad that was left to the pours.
        if any("[GND]" in item["description"] and item["description"].startswith("Zone")
               for group in report["unconnected_items"] for item in group["items"]):
            tried = getattr(self, "_island_pads_tried", set())
            for pad in self.pads:
                key = (pad["ref"], pad["number"], pad["center"])
                if (pad["net"] == "GND" and pad["smd"] and not pad["fiducial"] and key not in tried
                        and (pad["ref"], pad["number"]) not in self.plane_connected and pad not in wanted):
                    wanted.append(pad)
                    tried.add(key)
            self._island_pads_tried = tried
        grid = JUMPER_GRID
        nx, ny = int(BOARD_W / grid) + 1, int(BOARD_H / grid) + 1
        filled_board = pcbnew.LoadBoard(str(path))
        filled_gnd_vias = [
            item.GetPosition()
            for item in filled_board.GetTracks()
            if item.GetClass() == "PCB_VIA" and item.GetNetname() == "GND"
        ]
        island_outlines: dict[int, list] = {F: [], B: []}
        for zone in filled_board.Zones():
            if zone.GetNetname() != "GND" or zone.GetIsRuleArea():
                continue
            for lay in (F, B):
                if not zone.IsOnLayer(lay):
                    continue
                fill = zone.GetFilledPolysList(lay)
                for idx in range(fill.OutlineCount()):
                    outline = fill.Outline(idx)
                    if not any(outline.PointInside(v) for v in filled_gnd_vias):
                        island_outlines[lay].append(outline)
        added = 0
        for pad in wanted:
            (layer,) = pad["layers"] & {F, B}
            blocked = bytearray(nx * ny)

            def block(x0, y0, x1, y1, grow):
                for ix in range(max(0, int((x0 - grow) / grid)), min(nx - 1, int((x1 + grow) / grid) + 1) + 1):
                    for iy in range(max(0, int((y0 - grow) / grid)), min(ny - 1, int((y1 + grow) / grid) + 1) + 1):
                        if rect_point_distance((x0, y0, x1, y1), ix * grid, iy * grid) < grow:
                            blocked[ix * ny + iy] = 1

            def keep_for(other_net: str) -> float:
                return JUMPER_WIDTH / 2 + max(JUMPER_CLEARANCE, self._need(None, "GND", other_net)) + grid * 0.71

            edge = EDGE_CLEARANCE + JUMPER_WIDTH / 2
            for ix in range(nx):
                for iy in range(ny):
                    if not in_rect((0, 0, BOARD_W, BOARD_H), ix * grid, iy * grid, edge):
                        blocked[ix * ny + iy] = 1
            for other in self.pads:
                if other["net"] == "GND" and other["smd"] and not other["fiducial"]:
                    continue
                if layer in other["layers"] or not other["smd"]:
                    extra_g = 0.35 if other["fiducial"] else (0.1 if not other["smd"] else 0.0)
                    block(*other["rect"], keep_for(other["net"]) + extra_g)
            for net, vx, vy, vd, vh in self.vias:
                if net != "GND":
                    grow_v = max(vd / 2 + keep_for(net), vh / 2 + HOLE_CLEARANCE + JUMPER_WIDTH / 2 + grid * 0.71)
                    block(vx, vy, vx, vy, grow_v)
            for net, tlayer, width, a, b in self.tracks:
                if net == "GND" or tlayer != layer:
                    continue
                grow_t = width / 2 + keep_for(net)
                steps = max(1, int(math.dist(a, b) / (grid / 2)))
                for i in range(steps + 1):
                    px, py = a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps
                    block(px, py, px, py, grow_t)
            goals = {}
            for item in self.board.GetTracks():  # the vias really on the board
                if item.GetClass() == "PCB_VIA" and item.GetNetname() == "GND":
                    vx, vy = ToMM(item.GetPosition().x), ToMM(item.GetPosition().y)
                    goals[(round(vx / grid), round(vy / grid))] = (vx, vy)
            # ... or any GND pad on this layer that has its own via already.
            for other in self.pads:
                if (other is not pad and other["net"] == "GND" and other["smd"] and layer in other["layers"]
                        and (other["ref"], other["number"]) in self.plane_connected
                        and (other["ref"], other["number"]) not in getattr(self, "ground_left_keys", set())):
                    goals.setdefault((round(other["center"][0] / grid), round(other["center"][1] / grid)), other["center"])
            start_pad = (round(pad["center"][0] / grid), round(pad["center"][1] / grid))
            starts = [start_pad]
            # If the pad sits in an isolated GND pour island on this layer, every
            # unblocked cell inside that island is already electrically tied to
            # the pad, so a short track or via from anywhere on the island ties it in.
            pad_pt = VECTOR2I(MM(pad["center"][0]), MM(pad["center"][1]))
            for outline in island_outlines[layer]:
                if not outline.Collide(pad_pt, MM(0.5)):
                    continue
                bb = outline.BBox()
                ix0, ix1 = max(0, int(ToMM(bb.GetLeft()) / grid)), min(nx - 1, int(ToMM(bb.GetRight()) / grid) + 1)
                iy0, iy1 = max(0, int(ToMM(bb.GetTop()) / grid)), min(ny - 1, int(ToMM(bb.GetBottom()) / grid) + 1)
                for ix in range(ix0, ix1 + 1):
                    for iy in range(iy0, iy1 + 1):
                        if blocked[ix * ny + iy]:
                            continue
                        if outline.PointInside(VECTOR2I(MM(ix * grid), MM(iy * grid))):
                            starts.append((ix, iy))
            if POFV:
                cx, cy = round(pad["center"][0], 4), round(pad["center"][1], 4)
                if self.via_ok("GND", cx, cy, GND_TIE_VIA[0], "margin", drill=GND_TIE_VIA[1], allow_in_pad=True):
                    self.vias.append(("GND", cx, cy, *GND_TIE_VIA))
                    self._emit_via(self.board, "GND", cx, cy, *GND_TIE_VIA)
                    added += 1
                    continue
            for dam in (VIA_PAD_GAP, VIA_PAD_GAP_FLOOR):  # the mask dam, then JLC's floor for it
                came = {s: None for s in starts}
                queue = list(starts)
                found = None
                while queue and found is None:
                    nxt = []
                    for cell in queue:
                        if cell in goals:
                            found = cell
                            break
                        # Or a spot on the way where a new GND_TIE_VIA is legal (tried on a 0.1 mm grid).
                        if cell[0] % 2 == 0 and cell[1] % 2 == 0 and not blocked[cell[0] * ny + cell[1]]:
                            x, y = round(cell[0] * grid, 4), round(cell[1] * grid, 4)
                            if (POFV or not in_rect(pad["rect"], x, y, -0.4)) and self.via_ok(
                                "GND", x, y, GND_TIE_VIA[0], "margin", dam
                            ):
                                goals[cell] = (x, y)
                                self.vias.append(("GND", x, y, *GND_TIE_VIA))
                                self._emit_via(self.board, "GND", x, y, *GND_TIE_VIA)
                                found = cell
                                break
                        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            c = (cell[0] + dx, cell[1] + dy)
                            if c in came or not (0 <= c[0] < nx and 0 <= c[1] < ny):
                                continue
                            # Cells on the pad itself, and the goal via's own, are free ground.
                            free = c in goals or in_rect(pad["rect"], c[0] * grid, c[1] * grid)
                            if blocked[c[0] * ny + c[1]] and not free:
                                continue
                            came[c] = cell
                            nxt.append(c)
                    queue = nxt
                if found is not None:
                    break
            if found is None:
                continue
            cells = []
            cell = found
            while cell is not None:
                cells.append(cell)
                cell = came[cell]
            if len(cells) >= 2:
                end_pt = pad["center"] if cells[-1] == start_pad else (round(cells[-1][0] * grid, 4), round(cells[-1][1] * grid, 4))
                points = [goals[found]] + [(round(c[0] * grid, 4), round(c[1] * grid, 4)) for c in cells[1:-1]] + [end_pt]
                corners = [points[0]]
                for prev, here, after in zip(points, points[1:], points[2:]):
                    if abs((here[0] - prev[0]) * (after[1] - here[1]) - (here[1] - prev[1]) * (after[0] - here[0])) > 1e-9:
                        corners.append(here)
                corners.append(points[-1])
                for a, b in zip(corners, corners[1:]):
                    if math.dist(a, b) > 1e-6:
                        self.tracks.append(("GND", layer, JUMPER_WIDTH, a, b))
                        self._emit_track(self.board, "GND", layer, JUMPER_WIDTH, a, b)
            added += 1
        return added

    # --- autoroute ---------------------------------------------------------------
    def _keepout(self, points, layers, tracks: bool = True) -> pcbnew.ZONE:
        area = pcbnew.ZONE(self.board)
        area.SetIsRuleArea(True)
        area.SetDoNotAllowTracks(tracks)
        area.SetDoNotAllowVias(True)
        area.SetDoNotAllowPads(False)
        area.SetDoNotAllowZoneFills(False)
        area.SetDoNotAllowFootprints(False)
        layer_set = pcbnew.LSET()
        for layer in layers:
            layer_set.AddLayer(layer)
        area.SetLayerSet(layer_set)
        outline = area.Outline()
        outline.NewOutline()
        for x, y in points:
            outline.Append(MM(x), MM(y))
        self.board.Add(area)
        return area

    def autoroute(self, work: Path, passes: int, timeout: int) -> None:
        """Route the signal nets with Freerouting and copy the result in.

        The router gets a copy of the board in which the plane nets do not
        exist: their pads carry no net and their stubs and vias are keep-outs
        (grown by the clearance), so it can neither move nor reuse them.
        Nets in ``self.grown`` get vias ``self.via_grow`` wider (router
        only).  Nets left unrouted are recorded in ``self.unrouted``.
        """
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        source, routed = work / f"{NAME}.kicad_pcb", work / f"{NAME}-routed.kicad_pcb"
        grow = KEEPOUT_GROW
        temporary = []
        for net, x, y, diameter, _drill in self.vias:
            radius = diameter / 2 + grow
            circle = [(x + radius * math.cos(math.radians(a)) / math.cos(math.radians(11.25)),
                       y + radius * math.sin(math.radians(a)) / math.cos(math.radians(11.25)))
                      for a in [k * 22.5 for k in range(16)]]
            temporary.append(self._keepout(circle, SIGNAL_LAYERS))
        for net, layer, width, a, b in self.tracks:
            length = math.dist(a, b)
            if length == 0:
                continue
            ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
            half = width / 2 + grow
            ax, ay, bx, by = a[0] - ux * half, a[1] - uy * half, b[0] + ux * half, b[1] + uy * half
            nx, ny = -uy * half, ux * half
            temporary.append(
                self._keepout([(ax + nx, ay + ny), (bx + nx, by + ny), (bx - nx, by - ny), (ax - nx, ay - ny)], (layer,))
            )
        for pad in self.pads:
            if pad["fiducial"]:  # keep the 1 mm mask opening and its margin free of copper
                x, y = pad["center"]
                ring = [(x + FIDUCIAL_KEEPOUT * math.cos(math.radians(a)), y + FIDUCIAL_KEEPOUT * math.sin(math.radians(a)))
                        for a in range(0, 360, 30)]
                temporary.append(self._keepout(ring, pad["layers"] & {F, B}))
        if VIA_DAM_KEEPOUTS and not POFV:
            # The mask dam's floor, as the router sees it: no via within VIA_DAM_KEEPOUT of
            # any SMD pad, its own net's included (tracks may still reach the pad).
            dam = VIA_DAM_KEEPOUT
            for pad in self.pads:
                if pad["smd"] and not pad["fiducial"]:
                    x0, y0, x1, y1 = pad["rect"]
                    box = [(x0 - dam, y0 - dam), (x1 + dam, y0 - dam), (x1 + dam, y1 + dam), (x0 - dam, y1 + dam)]
                    temporary.append(self._keepout(box, pad["layers"] & {F, B}, tracks=False))
        stripped = []
        for footprint in self.footprints.values():
            for pad in footprint.Pads():
                name = pad.GetNetname()
                if name in PLANE_NETS:
                    stripped.append((pad, name))
                    pad.SetNetCode(0)
        pcbnew.SaveBoard(str(source), self.board)
        # SaveBoard writes its own project; ours wins, with the router's wider vias.
        write_project(source.with_suffix(".kicad_pro"), via_grow=self.via_grow, grown=self.grown, margin=ROUTER_MARGIN)
        for pad, net in stripped:
            pad.SetNet(self.nets[net])
        for area in temporary:
            self.board.Remove(area)
        # Plane layers (In1.Cu, In4.Cu) are inactive for tracks; vias still pass through.
        vip = "true" if POFV else "false"
        command = [sys.executable, str(AUTOROUTE), str(source), "-o", str(routed),
                   "--passes", str(passes), "--timeout", str(timeout), "--route-layers", ",".join(ROUTE_LAYERS),
                   "--threads", str(ROUTER_THREADS),
                   # The repair rounds read the routed board even with connections left.
                   "--keep-partial",
                   "--set", f"copper_to_edge_clearance_um={round((EDGE_CLEARANCE + 0.05) * 1000)}",
                   "--set", f"autorouter.via_in_pad={vip}", "--set", f"autorouter.via_touching_pad={vip}"]
        result = subprocess.run(command)
        if not routed.exists():
            raise RuntimeError(f"autorouter produced no board (exit {result.returncode})")
        self.autoroute_exit = result.returncode
        self.routed_tracks, self.routed_vias = [], []
        self.load_route(work)
        self.unrouted = unrouted_nets(routed, self.nets) if result.returncode else set()

    def router_input_digest(self) -> str:
        """Hash of everything the router result depends on."""
        payload = {
            "pads": sorted(
                (p["ref"], p["number"], p["net"], [round(v, 4) for v in p["rect"]], sorted(p["layers"])) for p in self.pads
            ),
            "tracks": self.tracks[: self.preroute_tracks],
            "vias": self.vias[: self.preroute_vias],
            # Only what the router sees: it never gets the plane nets.
            "netclasses": {name: values for name, values in NETCLASSES.items() if name != "Plane"},
            "classes": {net: net_class(net) for net in design.NETS if net not in PLANE_NETS},
            "rules": [KEEPOUT_GROW, FIDUCIAL_KEEPOUT, EDGE_CLEARANCE, BOARD_W, BOARD_H,
                      "pofv" if POFV else "no-via-at-pad", list(ROUTE_LAYERS), COPPER_LAYERS,
                      BOARD_THICKNESS_MM, ROUTER_MARGIN, VIA_DAM_KEEPOUTS, VIA_DAM_KEEPOUT,
                      VIA_PAD_GAP, REPAIR_VIA_GROW],
            "router": AUTOROUTE_MODULE.FR_VERSION,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def write_pinned_route(self, path: Path) -> None:
        data = {
            "comment": "Freerouting result for the signal nets; written by tools/gen_pcb.py, do not edit",
            "router": f"freerouting {AUTOROUTE_MODULE.FR_VERSION}",
            "input_sha256": self.router_input_digest(),
            "gnd_tie_pads": sorted(list(key) for key in getattr(self, "extra_ties", ())),
            "tracks": [
                [net, LAYER_NAME[layer], round(width, 6), round(a[0], 6), round(a[1], 6), round(b[0], 6), round(b[1], 6)]
                for net, layer, width, a, b in self.routed_tracks
            ],
            "vias": [[net, round(x, 6), round(y, 6), round(d, 6), round(h, 6)] for net, x, y, d, h in self.routed_vias],
        }
        path.write_text(json.dumps(data, separators=(",", ":")).replace("],[", "],\n[") + "\n", encoding="utf-8")

    def load_pinned_route(self, path: Path) -> bool:
        """Use the checked-in router result if it was made for this exact input."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        if data["input_sha256"] != self.router_input_digest():
            return False
        self.routed_tracks = [(net, LAYER_BY_NAME[layer], w, (x1, y1), (x2, y2)) for net, layer, w, x1, y1, x2, y2 in data["tracks"]]
        self.routed_vias = [tuple(via) for via in data["vias"]]
        return True

    def load_route(self, work: Path) -> None:
        result_board = pcbnew.LoadBoard(str(work / f"{NAME}-routed.kicad_pcb"))
        for item in result_board.GetTracks():
            net = item.GetNetname()
            if net not in self.nets or net in PLANE_NETS:
                raise RuntimeError(f"autorouter returned copper on unexpected net {net!r}")
            if item.GetClass() == "PCB_VIA":
                position = item.GetPosition()
                # Built without the router-only growth.  The router may pick any
                # net class's via, grown or not.
                sizes = {round(values[2], 4) for values in NETCLASSES.values()}
                width = round(ToMM(item.GetWidth(F)), 4)
                grown = round(width - self.via_grow, 4)
                order = (grown, width) if net in self.grown else (width, grown)
                diameter = next((d for d in order if d in sizes), None)
                if diameter is None:
                    raise RuntimeError(f"router via on {net} is {width} mm, not a net class via")
                self.routed_vias.append((net, ToMM(position.x), ToMM(position.y), diameter, ToMM(item.GetDrill())))
            else:
                if item.GetLayer() not in SIGNAL_LAYERS:
                    raise RuntimeError(f"autorouter ran {net} on a plane layer {result_board.GetLayerName(item.GetLayer())}")
                start, end = item.GetStart(), item.GetEnd()
                # Freerouting necks a few pad entries down to 0.09 mm.
                width = max(ToMM(item.GetWidth()), JLC_MIN_TRACK)
                self.routed_tracks.append(
                    (net, item.GetLayer(), width, (ToMM(start.x), ToMM(start.y)), (ToMM(end.x), ToMM(end.y)))
                )
        # pcbnew hands tracks back in no fixed order; sort so equal routes give equal files.
        self.routed_tracks.sort()
        self.routed_vias.sort()

    def separate_vias_from_pads(self) -> tuple[int, set[str]]:
        """Move router vias that come within VIA_PAD_GAP of any SMD pad.

        Freerouting keeps via centres out of SMD pads but lets the annular
        ring run up to (and onto) a pad of its own net, and only keeps the
        net-class clearance from other nets.  Each such via moves to the
        nearest spot that clears every SMD pad by VIA_PAD_GAP and everything
        else by the routing clearance; the tracks ending on it follow.  Runs
        on the merged clearance model.
        """
        clearance = None  # what DRC asks of each pair of nets
        offsets = sorted(
            {(round(dx * 0.02, 4), round(dy * 0.02, 4)) for dx in range(-60, 61) for dy in range(-60, 61)}
            # and a fine ring: a via 0.09 mm from a pad needs 0.01 mm, not 0.02
            | {(round(dx * 0.005, 4), round(dy * 0.005, 4)) for dx in range(-16, 17) for dy in range(-16, 17)},
            key=lambda o: (round(math.hypot(*o), 4), o),
        )
        moved, stuck = 0, set()
        self.vias_moved_sweep = 0
        # A via that is stuck may get room once its neighbours have moved.
        for _sweep in range(3):
            before, stuck = moved, set()
            self._settle_sweep(offsets, clearance, stuck)
            moved = self.vias_moved_sweep
            if not stuck or moved == before:
                break
        return moved, stuck

    def _clear_of_pads(self, x: float, y: float, diameter: float, dam: float = VIA_PAD_GAP) -> bool:
        return all(
            rect_point_distance(pad["rect"], x, y) - diameter / 2 >= dam - 1e-9
            for pad in self.pads
            if pad["smd"] and not pad["fiducial"]
        )

    def _try_move(self, index: int, offsets, clearance, away: float = 0.0, dam: float = VIA_PAD_GAP) -> bool:
        """Move routed via ``index`` to the nearest legal spot (at least ``away`` from where it is).

        Two ways to keep it connected, tried in turn at each spot: stretch the
        tracks that end on it to the new spot, or leave them where they are
        and add a short jog from the old spot to the new one on each layer
        they use.  A pad of its own net the via only touched (no track) gets a
        stub from the pad centre to the new spot.
        """
        net, x, y, diameter, drill = self.vias[index]
        ends = [
            (t, which)
            for t in range(self.preroute_tracks, len(self.tracks))
            if self.tracks[t][0] == net
            for which in (3, 4)
            if math.dist(self.tracks[t][which], (x, y)) < 1e-3
        ]
        jog_width = {}
        for t, _which in ends:
            layer, width = self.tracks[t][1], self.tracks[t][2]
            jog_width[layer] = max(jog_width.get(layer, 0.0), width)
        touching = [
            pad for pad in self.pads
            if pad["smd"] and pad["net"] == net and rect_point_distance(pad["rect"], x, y) - diameter / 2 <= 1e-3
        ]
        stub_width = NETCLASSES[net_class(net)][0]
        self.vias[index] = (net, -100.0, -100.0, diameter, drill)  # out of its own way
        for dx, dy in offsets:
            if away and math.hypot(dx, dy) < away:
                continue
            new = (round(x + dx, 4), round(y + dy, 4))
            if not self.via_ok(net, new[0], new[1], diameter, clearance, dam):
                continue
            stubs = []
            for pad in touching:
                (layer,) = pad["layers"] & {F, B}
                stubs.append((net, layer, stub_width, pad["center"], new))
            if not all(self.track_ok(*stub, clearance) for stub in stubs):
                continue
            trial = {}
            for t, which in ends:
                track = list(trial.get(t, self.tracks[t]))
                track[which] = new
                trial[t] = tuple(track)
            if all(self.track_ok(net, tr[1], tr[2], tr[3], tr[4], clearance) for tr in trial.values()):
                for t, track in trial.items():
                    self.tracks[t] = track
                self.tracks += stubs
                self.vias[index] = (net, new[0], new[1], diameter, drill)
                return True
            # Jog: straight, or an L through either corner.
            for corner in (None, (new[0], y), (x, new[1])):
                path = [(x, y), new] if corner is None else [(x, y), corner, new]
                jogs = [
                    (net, layer, width, a, b)
                    for layer, width in sorted(jog_width.items())
                    for a, b in zip(path, path[1:])
                    if math.dist(a, b) > 1e-6
                ]
                if all(self.track_ok(*jog, clearance) for jog in jogs):
                    self.tracks += jogs + stubs
                    self.vias[index] = (net, new[0], new[1], diameter, drill)
                    return True
        self.vias[index] = (net, x, y, diameter, drill)
        return False

    def _settle_sweep(self, offsets, clearance, stuck: set[str]) -> None:
        for index in range(self.preroute_vias, len(self.vias)):
            net, x, y, diameter, _drill = self.vias[index]
            if self._clear_of_pads(x, y, diameter) or (net, x, y) in self.floor_vias:
                continue
            if self._try_move(index, offsets, clearance):
                self.vias_moved_sweep += 1
                continue
            # Make room: shift one neighbouring router via (it must stay legal
            # itself), then try again; undo the shift if that does not help.
            for other in range(self.preroute_vias, len(self.vias)):
                ox, oy = self.vias[other][1:3]
                if other == index or math.dist((ox, oy), (x, y)) > 1.5:
                    continue
                saved_vias, saved_tracks = list(self.vias), list(self.tracks)
                if self._try_move(other, offsets[:2000], clearance, away=0.1) and self._try_move(index, offsets, clearance):
                    self.vias_moved_sweep += 2
                    break
                self.vias, self.tracks = saved_vias, saved_tracks
            else:
                # Last resort: JLC's minimum mask bridge (VIA_PAD_GAP_FLOOR).
                if self._clear_of_pads(x, y, diameter, VIA_PAD_GAP_FLOOR):
                    self.floor_vias.add((net, x, y))
                elif self._try_move(index, offsets, clearance, dam=VIA_PAD_GAP_FLOOR):
                    self.vias_moved_sweep += 1
                    self.floor_vias.add(tuple(self.vias[index][:3]))
                elif self._try_move(index, self._far_offsets(), clearance, away=1.2):
                    self.vias_moved_sweep += 1  # a longer jog, before giving the net back to the router
                elif self._walk_via(index):
                    self.vias_moved_sweep += 1  # around the other copper
                else:
                    stuck.add(net)
                    if os.environ.get("TREDDY_DEBUG"):
                        near = sorted((round(rect_point_distance(p["rect"], x, y) - diameter / 2, 3), p["ref"], p["number"], p["net"])
                                      for p in self.pads if p["smd"])[:3]
                        print(f"stuck via {net} at ({x:.3f}, {y:.3f}) d={diameter}: nearest pads {near}", flush=True)

    def _blocked_grid(self, layer: int, net: str):
        """Cells of a JUMPER_GRID grid a JUMPER_WIDTH track of ``net`` on
        ``layer`` may not enter: within the track clearance of other nets'
        pads, vias and tracks, of any hole, or of the board edge."""
        grid = JUMPER_GRID
        nx, ny = int(BOARD_W / grid) + 1, int(BOARD_H / grid) + 1
        blocked = bytearray(nx * ny)

        def block(x0, y0, x1, y1, grow):
            for ix in range(max(0, int((x0 - grow) / grid)), min(nx - 1, int((x1 + grow) / grid) + 1) + 1):
                for iy in range(max(0, int((y0 - grow) / grid)), min(ny - 1, int((y1 + grow) / grid) + 1) + 1):
                    if rect_point_distance((x0, y0, x1, y1), ix * grid, iy * grid) < grow:
                        blocked[ix * ny + iy] = 1

        def keep_for(other_net: str) -> float:
            return JUMPER_WIDTH / 2 + max(JUMPER_CLEARANCE, self._need(None, net, other_net)) + grid * 0.71

        edge = EDGE_CLEARANCE + JUMPER_WIDTH / 2
        lo, hi_x, hi_y = int(edge / grid) + 1, int((BOARD_W - edge) / grid), int((BOARD_H - edge) / grid)
        for ix in range(nx):
            for iy in range(ny):
                if not (lo <= ix <= hi_x and lo <= iy <= hi_y):
                    blocked[ix * ny + iy] = 1
        for other in self.pads:
            if other["net"] == net and other["smd"] and not other["fiducial"]:
                continue
            if layer in other["layers"] or not other["smd"]:
                extra_g = 0.35 if other["fiducial"] else (0.1 if not other["smd"] else 0.0)
                block(*other["rect"], keep_for(other["net"]) + extra_g)
        for vnet, vx, vy, vd, vh in self.vias:
            if vnet != net:
                grow_v = max(vd / 2 + keep_for(vnet), vh / 2 + HOLE_CLEARANCE + JUMPER_WIDTH / 2 + grid * 0.71)
                block(vx, vy, vx, vy, grow_v)
        for tnet, tlayer, width, a, b in self.tracks:
            if tnet == net or tlayer != layer:
                continue
            grow_t = width / 2 + keep_for(tnet)
            steps = max(1, int(math.dist(a, b) / (grid / 2)))
            for i in range(steps + 1):
                px, py = a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps
                block(px, py, px, py, grow_t)
        return blocked, nx, ny

    @staticmethod
    def _grid_search(blocked, nx, ny, start, accept, limit=40000):
        """Breadth-first from cell ``start`` over free cells; the first cell
        ``accept`` likes, and the cell path back to the start, or None."""
        came = {start: None}
        queue = [start]
        while queue and len(came) < limit:
            nxt = []
            for cell in queue:
                if cell != start and accept(cell):
                    path = []
                    while cell is not None:
                        path.append(cell)
                        cell = came[cell]
                    return path
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    c = (cell[0] + dx, cell[1] + dy)
                    if c in came or not (0 <= c[0] < nx and 0 <= c[1] < ny) or blocked[c[0] * ny + c[1]]:
                        continue
                    came[c] = cell
                    nxt.append(c)
            queue = nxt
        return None

    @staticmethod
    def _corners(points):
        out = [points[0]]
        for prev, here, after in zip(points, points[1:], points[2:]):
            if abs((here[0] - prev[0]) * (after[1] - here[1]) - (here[1] - prev[1]) * (after[0] - here[0])) > 1e-9:
                out.append(here)
        out.append(points[-1])
        return out

    def _walk_via(self, index: int) -> bool:
        """Move routed via ``index`` to the nearest spot that keeps the mask
        dam and that a track can reach from where the via is, on every layer
        its tracks use (and on the layer of an own-net pad it touched):
        a grid search around the other copper instead of a straight jog."""
        net, x, y, diameter, drill = self.vias[index]
        grid = JUMPER_GRID
        layers = {self.tracks[t][1] for t in range(self.preroute_tracks, len(self.tracks))
                  if self.tracks[t][0] == net and min(math.dist(self.tracks[t][3], (x, y)), math.dist(self.tracks[t][4], (x, y))) < 1e-3}
        for pad in self.pads:
            if pad["smd"] and pad["net"] == net and rect_point_distance(pad["rect"], x, y) - diameter / 2 <= 1e-3:
                layers |= pad["layers"] & {F, B}
        if not layers:
            return False
        self.vias[index] = (net, -100.0, -100.0, diameter, drill)
        grids = {layer: self._blocked_grid(layer, net) for layer in layers}
        start = (round(x / grid), round(y / grid))
        first = sorted(layers)[0]
        blocked, nx, ny = grids[first]
        paths = {}

        def good(cell) -> bool:
            if cell[0] % 2 or cell[1] % 2:
                return False
            cx, cy = round(cell[0] * grid, 4), round(cell[1] * grid, 4)
            if not self.via_ok(net, cx, cy, diameter, None, VIA_PAD_GAP):
                return False
            for layer in sorted(layers)[1:]:
                b2, _nx, _ny = grids[layer]
                other = self._grid_search(b2, nx, ny, start, lambda c: c == cell, limit=6000)
                if other is None:
                    return False
                paths[layer] = other
            return True

        path = self._grid_search(blocked, nx, ny, start, good, limit=6000)
        if path is None:
            self.vias[index] = (net, x, y, diameter, drill)
            return False
        paths[first] = path
        new = (round(path[0][0] * grid, 4), round(path[0][1] * grid, 4))
        width = NETCLASSES[net_class(net)][0] if NETCLASSES[net_class(net)][0] <= JUMPER_WIDTH else JUMPER_WIDTH
        for layer, cells in paths.items():
            points = [new] + [(round(c[0] * grid, 4), round(c[1] * grid, 4)) for c in cells[1:-1]] + [(x, y)]
            corners = self._corners(points)
            for a, b in zip(corners, corners[1:]):
                if math.dist(a, b) > 1e-6:
                    self.tracks.append((net, layer, width, a, b))
        self.vias[index] = (net, new[0], new[1], diameter, drill)
        return True

    @staticmethod
    def _far_offsets():
        return sorted(((dx * 0.05, dy * 0.05) for dx in range(-50, 51) for dy in range(-50, 51)),
                      key=lambda o: (round(math.hypot(*o), 4), o))

    def settle(self) -> set[str]:
        """Move the routed vias clear of the pads when POFV is disabled; with POFV,
        via-in-pad and via-touching-pad are allowed so no mask-dam shift runs."""
        if POFV:
            return set()
        self.floor_vias = set()  # a new route: no via has been held at the floor yet
        pre_tracks, pre_vias = self.tracks[: self.preroute_tracks], self.vias[: self.preroute_vias]
        self.tracks, self.vias = pre_tracks + self.routed_tracks, pre_vias + self.routed_vias
        try:
            moved, stuck = self.separate_vias_from_pads()
            self.routed_tracks = self.tracks[self.preroute_tracks :]
            self.routed_vias = self.vias[self.preroute_vias :]
        finally:
            self.tracks, self.vias = pre_tracks, pre_vias
        self.vias_moved += moved
        return stuck

    def repair(self, work: Path, passes: int, timeout: int) -> bool:
        """Settle the vias; route again from scratch until nothing fails.

        A net whose via could not be settled, or that the router left
        unfinished, joins ``self.grown``: in every later run its vias are
        handed to the router REPAIR_VIA_GROW wider than built (a twin net
        class), so the router keeps the mask dam for it itself.  Re-routing
        from scratch lets the router move every other net out of the way.
        """
        grown: set[str] = set()
        for round_ in range(REPAIR_ROUNDS):
            failing = self.settle() | self.unrouted
            if not failing:
                return True
            grown |= failing
            self.repairs.append(sorted(grown))
            print(f"repair round {round_ + 1}: failing {sorted(failing)}; wider vias for {sorted(grown)}", flush=True)
            self.via_grow, self.grown = REPAIR_VIA_GROW, frozenset(grown)
            try:
                self.autoroute(work / f"repair{round_ + 1}", passes, timeout)
            finally:
                self.via_grow, self.grown = 0.0, frozenset()
        return not (self.settle() | self.unrouted)

    def emit_routed(self) -> None:
        """Merge the settled router copper into the clearance model and the board."""
        self.tracks += self.routed_tracks
        self.vias += self.routed_vias
        for net, layer, width, a, b in self.tracks[self.preroute_tracks :]:
            self._emit_track(self.board, net, layer, width, a, b)
        for net, x, y, diameter, drill in self.vias[self.preroute_vias :]:
            self._emit_via(self.board, net, x, y, diameter, drill)

    def stitch(self) -> None:
        """Tie the outer GND pours to the In4 GND plane wherever a GND_TIE_VIA fits:
        coarser over the +8V_RAW band, where every GND via is a hole in it."""
        diameter, drill = GND_TIE_VIA
        self.stitches = []
        steps_x = int((BOARD_W - 2 * STITCH_MARGIN) / STITCH_PITCH)
        steps_y = int((BOARD_H - 2 * STITCH_MARGIN) / STITCH_PITCH)
        coarse = round(STITCH_PITCH_IN_BAND / STITCH_PITCH)
        for iy in range(steps_y + 1):
            for ix in range(steps_x + 1):
                x = round(STITCH_MARGIN + ix * STITCH_PITCH, 3)
                y = round(STITCH_MARGIN + iy * STITCH_PITCH, 3)
                in_band = any(in_rect(area, x, y, -0.6) for area in PLANE_AREAS["+8V_RAW"])
                if in_band and (ix % coarse or iy % coarse):
                    continue
                if self.via_ok("GND", x, y, diameter, clearance="margin", drill=drill, allow_in_pad=False) and all(
                    math.hypot(x - vx, y - vy) > STITCH_GAP for n, vx, vy, _d, _h in self.vias if n == "GND"
                ):
                    self.vias.append(("GND", x, y, diameter, drill))
                    self.stitches.append((x, y))
                    self._emit_via(self.board, "GND", x, y, diameter, drill)

    def prune_stitches(self, path: Path) -> int:
        """Drop stitching vias that ended up outside both outer pours."""
        report = run_drc(path)
        dangling = {
            (round(item["pos"]["x"], 2), round(item["pos"]["y"], 2))
            for violation in report["violations"]
            if violation["type"] == "via_dangling"
            for item in violation["items"]
        }
        removed = 0
        for item in list(self.board.GetTracks()):
            if item.GetClass() != "PCB_VIA":
                continue
            position = (round(ToMM(item.GetPosition().x), 2), round(ToMM(item.GetPosition().y), 2))
            if position in dangling and any(math.dist(position, stitch) < 0.02 for stitch in self.stitches):
                self.board.Remove(item)
                self.vias = [v for v in self.vias if not (v[0] == "GND" and math.dist(v[1:3], position) < 0.02)]
                removed += 1
        return removed

    # --- output ----------------------------------------------------------------
    def emit_preroutes(self, board) -> None:
        for net, layer, width, a, b in self.tracks:
            self._emit_track(board, net, layer, width, a, b)
        for net, x, y, diameter, drill in self.vias:
            self._emit_via(board, net, x, y, diameter, drill)

    def add_planes(self) -> None:
        full = BOARD_AREA
        self.add_zone(self.board, "GND", IN4, full, solid=True)
        self.add_zone(self.board, "+3V3", IN1, full, priority=0, solid=True)
        self.add_zone(self.board, "+8V_RAW", IN1, RAW_ISLAND, priority=2, solid=True)
        self.add_zone(self.board, "GND", F, full, clearance=POUR_CLEARANCE, min_width=POUR_MIN_WIDTH)
        self.add_zone(self.board, "GND", B, full, clearance=POUR_CLEARANCE, min_width=POUR_MIN_WIDTH)

    # --- silkscreen ------------------------------------------------------------
    def _text(self, board, text: str, x: float, y: float, size: float, side: str, angle: float = 0.0):
        item = pcbnew.PCB_TEXT(board)
        item.SetText(text)
        item.SetPosition(VECTOR2I(MM(x), MM(y)))
        item.SetLayer(pcbnew.F_SilkS if side == "F" else pcbnew.B_SilkS)
        item.SetTextSize(VECTOR2I(MM(size), MM(size)))
        item.SetTextThickness(MM(max(JLC_MIN_SILK_LINE, round(size * 0.15, 3))))
        item.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_CENTER)
        item.SetVertJustify(pcbnew.GR_TEXT_V_ALIGN_CENTER)
        item.SetTextAngleDegrees(angle)
        item.SetMirrored(side == "B")
        board.Add(item)
        return item

    def _measure_text(self, wanted: set[tuple[str, float]]) -> dict[tuple[str, float], tuple[float, float, float]]:
        """(width, height, y offset of the ink centre from the text position) of
        each (text, size) in the silkscreen font, measured by KiCad itself."""
        keys = sorted(wanted)
        board = pcbnew.NewBoard("")
        for index, (text, size) in enumerate(keys):
            self._text(board, text, 0.0, 10.0 * index, size, "F")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "measure.kicad_pcb"
            pcbnew.SaveBoard(str(path), board)
            path.write_text(with_silk_font(path.read_text(encoding="utf-8")), encoding="utf-8")
            loaded = pcbnew.LoadBoard(str(path))
            sizes = {}
            for item in loaded.GetDrawings():
                if item.GetClass() != "PCB_TEXT":
                    continue
                index = round(ToMM(item.GetPosition().y) / 10.0)
                if not item.GetFontName():
                    raise RuntimeError("KiCad did not take the silkscreen font")
                box = item.GetEffectiveTextShape().BBox()
                centre = ToMM(box.GetTop() + box.GetBottom()) / 2 - 10.0 * index
                sizes[keys[index]] = (ToMM(box.GetWidth()), ToMM(box.GetHeight()), centre)
        return sizes

    def _silk_obstacles(self, side: str) -> list[tuple[float, float, float, float]]:
        """Rectangles silkscreen on this side must stay out of: pads and holes
        (plus SILK_CLEARANCE) and every courtyard (so a label is never under a part)."""
        layer = F if side == "F" else B
        rects = []
        for pad in self.pads:
            if layer in pad["layers"] or not pad["smd"]:
                grow = 0.3 if pad["fiducial"] else 0.0  # the 1 mm mask opening
                x0, y0, x1, y1 = pad["rect"]
                rects.append((x0 - grow, y0 - grow, x1 + grow, y1 + grow))
        for footprint in self.footprints.values():
            if footprint.IsFlipped() == (side == "B"):
                rects.append(self._courtyard(footprint))
        return rects

    @staticmethod
    def _hits(box, rects, gap: float) -> bool:
        x0, y0, x1, y1 = box
        return any(x0 < r[2] + gap and r[0] - gap < x1 and y0 < r[3] + gap and r[1] - gap < y1 for r in rects)

    def add_silkscreen(self) -> None:
        """Pin-1 dots and the labels of layout.LABELS, each in the free spot
        nearest its anchor: clear of pads, holes, courtyards, the edge and
        each other.  Fails if a label finds no room within reach."""
        obstacles = {side: self._silk_obstacles(side) for side in "FB"}
        taken: dict[str, list] = {"F": [], "B": []}
        self.silk_report: list[tuple] = []
        edge = EDGE_CLEARANCE + 0.1
        # Pin-1 dots first: they have the least freedom.
        steps = sorted(((dx * 0.1, dy * 0.1) for dx in range(-22, 23) for dy in range(-22, 23)),
                       key=lambda o: (round(math.hypot(*o), 3), o))
        self.silk_missing: list[str] = []
        for ref in PIN1_DOTS:
            footprint = self.footprints[ref]
            side = "B" if footprint.IsFlipped() else "F"
            pad = self.pad(ref, "1")
            px, py = pad["center"]
            cx, cy = ToMM(footprint.GetPosition().x), ToMM(footprint.GetPosition().y)
            own = self._courtyard(footprint)
            others = [r for r in obstacles[side] if r != own]
            reach = math.dist((px, py), (cx, cy))
            spot = None
            for radius in (SILK_DOT / 2, SILK_DOT_SMALL / 2):
                for dx, dy in steps:
                    x, y = round(px + dx, 3), round(py + dy, 3)
                    box = (x - radius, y - radius, x + radius, y + radius)
                    if math.dist((x, y), (cx, cy)) < reach + 0.1:  # outward of pad 1, not under the body
                        continue
                    if not in_rect((0, 0, BOARD_W, BOARD_H), x, y, edge + radius):
                        continue
                    if self._hits(box, others, SILK_CLEARANCE) or self._hits(box, taken[side], SILK_CLEARANCE):
                        continue
                    spot = (x, y, radius, box)
                    break
                if spot:
                    break
            if not spot:
                self.silk_missing.append(ref)
                continue
            x, y, radius, box = spot
            dot = pcbnew.PCB_SHAPE(self.board)
            dot.SetShape(pcbnew.SHAPE_T_CIRCLE)
            dot.SetCenter(VECTOR2I(MM(x), MM(y)))
            dot.SetEnd(VECTOR2I(MM(x + radius), MM(y)))
            dot.SetFilled(True)
            dot.SetWidth(0)
            dot.SetLayer(pcbnew.F_SilkS if side == "F" else pcbnew.B_SilkS)
            self.board.Add(dot)
            taken[side].append(box)
            self.silk_report.append(("dot", ref, side, x, y, 2 * radius))
        if set(self.silk_missing) - set(PIN1_DOTS_OPTIONAL):
            raise ValueError(f"no room for the pin-1 dot of {sorted(set(self.silk_missing) - set(PIN1_DOTS_OPTIONAL))}")
        sizes = self._measure_text({(text, size) for text, _anchor, size, _side, _rot in LABELS})
        grid = sorted(((dx * 0.2, dy * 0.2) for dx in range(-130, 131) for dy in range(-80, 81)),
                      key=lambda o: (round(math.hypot(*o), 3), o))
        placed: dict[str, tuple] = {}
        for text, anchor, size, side, rotations in LABELS:
            if isinstance(anchor, str) and anchor in self.footprints:
                footprint = self.footprints[anchor]
                side = "B" if footprint.IsFlipped() else "F"
                ax, ay = ToMM(footprint.GetPosition().x), ToMM(footprint.GetPosition().y)
            elif isinstance(anchor, str):  # beside an earlier label
                ax, ay = placed[anchor][:2]
            else:
                ax, ay = anchor
            width, height, _centre = sizes[(text, size)]
            if height < JLC_MIN_SILK_HEIGHT * 0.75:  # lower-case and digits are judged by the capital height
                raise ValueError(f"label {text!r} is {height:.2f} mm high")
            best = None
            fixed = [r for r in rotations if isinstance(r, str)]
            if fixed:  # a set place beside the anchor pad: try preferred side(s) and 0/90 deg
                pad = self.pad(anchor, "1")["rect"]
                others = [r for r in obstacles[side] if r != self._courtyard(self.footprints[anchor])]
                for angle in (0, 90):
                    w, h = (height, width) if angle == 90 else (width, height)
                    reach_x = (pad[2] - pad[0]) / 2 + 0.3 + w / 2
                    reach_y = (pad[3] - pad[1]) / 2 + 0.3 + h / 2
                    for direction in fixed:
                        ux, uy = COMPASS[direction]
                        x, y = round(ax + ux * reach_x, 3), round(ay + uy * reach_y, 3)
                        box = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
                        if box[0] < edge or box[1] < edge or box[2] > BOARD_W - edge or box[3] > BOARD_H - edge:
                            continue
                        if not (self._hits(box, others, SILK_CLEARANCE) or self._hits(box, taken[side], 0.2)):
                            best = (x, y, angle, box)
                            break
                    if best:
                        break
            for dx, dy in ([] if fixed else grid):
                for angle in rotations:
                    w, h = (height, width) if angle == 90 else (width, height)
                    x, y = round(ax + dx, 3), round(ay + dy, 3)
                    box = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
                    if box[0] < edge or box[1] < edge or box[2] > BOARD_W - edge or box[3] > BOARD_H - edge:
                        continue
                    if self._hits(box, obstacles[side], SILK_CLEARANCE) or self._hits(box, taken[side], 0.25):
                        continue
                    best = (x, y, angle, box)
                    break
                if best:
                    break
            if not best and os.environ.get("TREDDY_SILK_SOFT"):  # placement study only
                print(f"NO ROOM for the label {text!r} near {anchor}", flush=True)
                continue
            if not best:
                raise ValueError(f"no room for the label {text!r} ({width:.2f} x {height:.2f}) near {anchor}; placed so far: {self.silk_report}")
            x, y, angle, box = best
            # KiCad centres the line box, not the ink: shift so the ink is centred on (x, y).
            _w, _h, centre = sizes[(text, size)]
            ox, oy = (centre, 0.0) if angle == 90 else (0.0, -centre)
            self._text(self.board, text, x + ox, y + oy, size, side, angle)
            taken[side].append(box)
            placed[text] = (x, y, side)
            self.silk_report.append(("text", text, side, x, y, angle))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_rules(path.with_suffix(".kicad_dru"))
        with tempfile.TemporaryDirectory(prefix=f".{path.stem}-", dir=path.parent) as staging:
            temporary = Path(staging) / path.name
            pcbnew.SaveBoard(str(temporary), self.board)
            source = temporary.read_text(encoding="utf-8")
            source = re.sub(r"\(general\s*\n\s*\(thickness [^\)]+\)", f"(general\n\t\t(thickness {BOARD_THICKNESS_MM:g})", source, count=1)
            if "(stackup" in source:
                raise ValueError("pcbnew unexpectedly emitted stackup metadata")
            source = source.replace("\t(setup\n", "\t(setup\n" + STACKUP, 1)
            temporary.write_text(with_silk_font(source), encoding="utf-8")
            # Embed the font file (found through the private fontconfig set up in
            # main) so later runs need nothing installed.
            embedded = pcbnew.LoadBoard(str(temporary))
            embedded.EmbedFonts()
            pcbnew.SaveBoard(str(temporary), embedded)
            if f'(name "{SILK_FONT_FILE}")' not in temporary.read_text(encoding="utf-8"):
                raise ValueError(f"{SILK_FONT_FILE} was not embedded in the board")
            write_project(temporary.with_suffix(".kicad_pro"))
            write_rules(temporary.with_suffix(".kicad_dru"))
            # Refill with kicad-cli: it applies the project's edge and hole
            # clearances, which the scripted filler does not.
            subprocess.run(
                ["kicad-cli", "pcb", "drc", "--refill-zones", "--save-board", "--format", "json",
                 "--output", str(Path(staging) / "drc.json"), str(temporary)],
                check=True,
                capture_output=True,
            )
            check = pcbnew.LoadBoard(str(temporary))
            if check is None or check.GetCopperLayerCount() != COPPER_LAYERS:
                raise ValueError("generated board failed the KiCad round trip")
            os.replace(temporary, path)
        write_project(path.with_suffix(".kicad_pro"))


# JLC061211-7628 6-layer 1.2 mm (1.202 mm nominal) stackup (ENIG, free POFV, 1 oz inner):
# Sig (F.Cu) / PWR (In1.Cu) / Sig (In2.Cu) / Sig (In3.Cu) / GND (In4.Cu) / Sig (B.Cu).
# JLC specifies 0.035 mm outer copper, 0.030 mm finished inner copper (1 oz nominal),
# 0.203 mm 7628*1 outer prepregs, 0.10 mm cores, and 0.406 mm 7628*2 center prepreg.
STACKUP = f"""\
\t\t(stackup
\t\t\t(layer "F.SilkS" (type "Top Silk Screen") (color "White"))
\t\t\t(layer "F.Paste" (type "Top Solder Paste"))
\t\t\t(layer "F.Mask" (type "Top Solder Mask") (color "Black") (thickness 0.01))
\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))
\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.203)
\t\t\t\t(material "7628*1") (epsilon_r 4.4) (loss_tangent 0.02))
\t\t\t(layer "In1.Cu" (type "copper") (thickness {INNER_COPPER_UM / 1000:g}))
\t\t\t(layer "dielectric 2" (type "core") (thickness 0.1)
\t\t\t\t(material "NP-155F") (epsilon_r 4.6) (loss_tangent 0.02))
\t\t\t(layer "In2.Cu" (type "copper") (thickness {INNER_COPPER_UM / 1000:g}))
\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.406)
\t\t\t\t(material "7628*2") (epsilon_r 4.4) (loss_tangent 0.02))
\t\t\t(layer "In3.Cu" (type "copper") (thickness {INNER_COPPER_UM / 1000:g}))
\t\t\t(layer "dielectric 4" (type "core") (thickness 0.1)
\t\t\t\t(material "NP-155F") (epsilon_r 4.6) (loss_tangent 0.02))
\t\t\t(layer "In4.Cu" (type "copper") (thickness {INNER_COPPER_UM / 1000:g}))
\t\t\t(layer "dielectric 5" (type "prepreg") (thickness 0.203)
\t\t\t\t(material "7628*1") (epsilon_r 4.4) (loss_tangent 0.02))
\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))
\t\t\t(layer "B.Mask" (type "Bottom Solder Mask") (color "Black") (thickness 0.01))
\t\t\t(layer "B.Paste" (type "Bottom Solder Paste"))
\t\t\t(layer "B.SilkS" (type "Bottom Silk Screen") (color "White"))
\t\t\t(copper_finish "ENIG")
\t\t\t(dielectric_constraints no)
\t\t)
"""


def with_silk_font(source: str) -> str:
    """Board text with every silkscreen text set in the outline font, bold,
    and the board told to embed its fonts."""
    def face(match: re.Match) -> str:
        block = match.group(0)
        if "(face " in block:
            return block
        block = block.replace("(font", f'(font\n\t\t\t\t(face "{SILK_FONT}")', 1)
        if "(bold yes)" not in block:
            block = re.sub(r"(\(thickness [^)]*\))", r"\1\n\t\t\t\t(bold yes)", block, count=1)
        return block

    source = re.sub(r"\(gr_text (?:(?!\n\t\)\n).)*?\n\t\)\n", face, source, flags=re.S)
    head, sep, tail = source.rpartition("(embedded_fonts no)")
    return head + "(embedded_fonts yes)" + tail if sep else source


def use_repo_fonts(work: Path) -> None:
    """Point fontconfig at the repo's font directory only, for this process
    and the kicad-cli runs it starts, so the silkscreen font is the app's
    own file whatever is installed on the machine."""
    if not (FONT_DIR / SILK_FONT_FILE).exists():
        raise ValueError(f"missing {FONT_DIR / SILK_FONT_FILE}")
    work.mkdir(parents=True, exist_ok=True)
    config = work / "fonts.conf"
    config.write_text(
        '<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n<fontconfig>\n'
        f"  <dir>{FONT_DIR}</dir>\n  <cachedir>{work / 'fontcache'}</cachedir>\n</fontconfig>\n",
        encoding="utf-8",
    )
    os.environ["FONTCONFIG_FILE"] = str(config)


def run_drc(board: Path) -> dict:
    """kicad-cli DRC, every severity, as the parsed JSON report."""
    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "drc.json"
        subprocess.run(
            ["kicad-cli", "pcb", "drc", "--format", "json", "--severity-all", "--output", str(report), str(board)],
            check=True,
            capture_output=True,
        )
        return json.loads(report.read_text(encoding="utf-8"))


def unrouted_nets(board: Path, nets) -> set[str]:
    """Names of the nets DRC finds unrouted connections on."""
    found = set()
    for item in (i for group in run_drc(board)["unconnected_items"] for i in group["items"]):
        name = re.search(r"\[([^\]]+)\]", item["description"])
        if name and name.group(1) in nets:
            found.add(name.group(1))
    return found


def write_project(path: Path, via_grow: float = 0.0, grown: frozenset[str] = frozenset(), margin: float = 0.0) -> None:
    """The project file.  For the router only: nets in ``grown`` get their
    class's twin whose vias are ``via_grow`` wider, and every class asks
    ``margin`` more clearance than DRC will (Freerouting's own geometry left
    0.096 mm where 0.100 was asked)."""
    classes = []
    table = list(NETCLASSES.items())
    if grown:
        table += [(f"{name}_dam", values) for name, values in NETCLASSES.items()]
    for index, (name, (track, clearance, via, drill)) in enumerate(table):
        classes.append(
            {
                "name": name,
                "priority": 2147483647 if name == "Default" else index,
                "track_width": track,
                "clearance": round(clearance + margin, 4),
                "via_diameter": round(via + (via_grow if name.endswith("_dam") else 0.0), 4),
                "via_drill": drill,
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
            }
        )
    project = {
        "board": {
            "design_settings": {
                "defaults": {"zones": {"min_clearance": POUR_CLEARANCE}},
                "rule_severities": RULE_SEVERITIES,
                "rules": {
                    "min_clearance": JLC_MIN_CLEARANCE,
                    "min_copper_edge_clearance": EDGE_CLEARANCE,
                    "min_hole_clearance": HOLE_CLEARANCE,
                    "min_hole_to_hole": 0.25,
                    "min_through_hole_diameter": JLC_MIN_VIA_DRILL,
                    "min_track_width": JLC_MIN_TRACK,
                    "min_via_annular_width": JLC_MIN_ANNULAR,
                    "min_via_diameter": JLC_MIN_VIA_DIAMETER,
                    # Every GND pad already reaches the In1 plane through a via
                    # (fan_out), so one thermal spoke into a pour is enough.
                    "min_resolved_spokes": 1,
                    "min_silk_clearance": SILK_CLEARANCE,
                    "min_text_height": JLC_MIN_SILK_HEIGHT,
                    "min_text_thickness": JLC_MIN_SILK_LINE,
                    "solder_mask_to_copper_clearance": 0.0,
                },
            },
        },
        "meta": {"filename": path.name, "version": 3},
        "net_settings": {
            "classes": classes,
            "meta": {"version": 5},
            "netclass_assignments": {
                net: [net_class(net) + ("_dam" if net in grown else "")]
                for net in design.NETS
                if net_class(net) != "Default" or net in grown
            },
            "netclass_patterns": [],
        },
    }
    path.write_text(json.dumps(project, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_rules(path: Path) -> None:
    mask_dam_rule = ""
    if not POFV:
        mask_dam_rule = f"""
(rule "Solder-mask dam between a via and an SMD pad, own net included"
    (condition "A.Type == 'Via' && B.Type == 'Pad' && B.Pad_Type == 'SMD'")
    (constraint physical_clearance (min {VIA_PAD_GAP_FLOOR}mm))
)
"""
    path.write_text(
        f"""(version 1)

# JLCPCB 6-layer POFV capability floor (jlcpcb.com/capabilities/pcb-capabilities).
# Net-class clearances in the project file still apply.  Generated by tools/gen_pcb.py.
(rule "JLC multilayer minimum track"
    (constraint track_width (min {JLC_MIN_TRACK}mm))
)

(rule "JLC 6-layer via rules (POFV filled and capped)"
    (condition "A.Type == 'Via'")
    (constraint hole_size (min {JLC_MIN_VIA_DRILL}mm))
    (constraint via_diameter (min {JLC_MIN_VIA_DIAMETER}mm))
    (constraint annular_width (min {JLC_MIN_ANNULAR}mm))
)

(rule "JLC plated component hole to other copper"
    (condition "A.Type == 'Pad' && A.Pad_Type == 'Through-hole'")
    (constraint hole_clearance (min {JLC_PTH_CLEARANCE}mm))
)
{mask_dam_rule}
(rule "2 A pass-through vias"
    (condition "A.Type == 'Via' && A.NetName == '+8V_RAW'")
    (constraint hole_size (min {PASS_VIA[1]}mm))
)
""",
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-route", action="store_true", help="stop after placement and plane fan-out")
    parser.add_argument("-o", "--output", type=Path, default=BOARD_PATH)
    parser.add_argument("--reroute", action="store_true", help="run the autorouter even if the pinned route still fits")
    parser.add_argument("--reuse-route", action="store_true", help="pin the router result already in --work")
    parser.add_argument("--passes", type=int, default=ROUTER_PASSES)
    parser.add_argument("--timeout", type=int, default=ROUTER_TIMEOUT)
    parser.add_argument("--grow-all", action="store_true",
                        help="hand the router every via grown by the mask dam from the first run (default: Rev F's way, only in repair rounds)")
    parser.add_argument("--probe", action="store_true",
                        help="placement study: one router run (--passes), report what is left, write a partial board to --work")
    parser.add_argument("--routes", type=Path, default=ROUTES_PATH, help="pinned router result to read and write")
    parser.add_argument("--work", type=Path, default=KICAD_DIR / ".route", help="scratch directory for the router")
    args = parser.parse_args()
    use_repo_fonts(Path(tempfile.mkdtemp(prefix="treddy-fonts-")))
    # GND pads that earlier rounds found cut off (see build() below) travel with the pinned route.
    try:
        extra = {tuple(key) for key in json.loads(args.routes.read_text(encoding="utf-8")).get("gnd_tie_pads", [])}
    except FileNotFoundError:
        extra = set()
    status, output = 1, args.output
    for round_ in range(GROUND_ROUNDS + 1):
        args.output = output
        status, routed_here, isolated = build(args, extra)
        if status == 0 or not routed_here or not isolated or round_ == GROUND_ROUNDS:
            break
        extra |= isolated
        print(f"ground round {round_ + 1}: {sorted(isolated)} cut off from GND; routing again with a via placed first "
              f"at {sorted(extra)}", flush=True)
        args.reroute = True
    return status


def isolated_ground_pads(path: Path) -> set[tuple[str, str]]:
    """GND SMD pads the finished board leaves without a way to the plane:
    pads DRC lists as unconnected, and pads on an outer-pour island that
    holds no via."""
    found = set()
    board = pcbnew.LoadBoard(str(path))
    pads = [(fp.GetReference(), str(pad.GetNumber()), pad) for fp in board.GetFootprints() for pad in fp.Pads()
            if pad.GetNetname() == "GND" and pad.GetDrillSize().x == 0 and not fp.GetReference().startswith("FID")]
    for group in run_drc(path)["unconnected_items"]:
        for item in group["items"]:
            if item["description"].startswith("Pad") and "[GND]" in item["description"]:
                at = (item["pos"]["x"], item["pos"]["y"])
                ref, number, _pad = min(pads, key=lambda p: math.dist((ToMM(p[2].GetPosition().x), ToMM(p[2].GetPosition().y)), at))
                found.add((ref, number))
    vias = [item.GetPosition() for item in board.GetTracks() if item.GetClass() == "PCB_VIA" and item.GetNetname() == "GND"]
    for zone in board.Zones():
        if zone.GetNetname() != "GND" or zone.GetIsRuleArea():
            continue
        for layer in (F, B):
            if not zone.IsOnLayer(layer):
                continue
            fill = zone.GetFilledPolysList(layer)
            for index in range(fill.OutlineCount()):
                outline = fill.Outline(index)
                if any(outline.PointInside(via) for via in vias):
                    continue
                found |= {(ref, number) for ref, number, pad in pads if pad.IsOnLayer(layer) and outline.PointInside(pad.GetPosition())}
    return found


def build(args, extra: set) -> tuple[int, bool, set]:
    """One board from placement to DRC.  Returns (exit status, whether the
    router ran, GND pads left cut off)."""
    generator = Generator()
    generator.extra_ties = set(extra)
    generator.add_footprints()
    generator.add_outline()
    generator.add_pass_through()
    if USB_GROUND_FIRST:
        generator.add_usb_ground()
    if not POFV:
        generator.add_ground_ties()
    generator.fan_out()
    plane_vias = len(generator.vias)
    routed_here = False
    if args.probe:
        generator.autoroute(args.work, args.passes, args.timeout)
        generator.unrouted = unrouted_nets(args.work / f"{NAME}-routed.kicad_pcb", generator.nets)
        print(f"probe: {len(generator.unrouted)} nets unrouted after {args.passes} passes: {sorted(generator.unrouted)}")
        args.output = args.work / f"{NAME}-probe.kicad_pcb"
    elif args.no_route:
        # A preview is never the deliverable: keep it out of kicad/ unless asked.
        if args.output == BOARD_PATH:
            args.output = args.work / f"{NAME}-preview.kicad_pcb"
    elif not (args.reroute or args.reuse_route) and generator.load_pinned_route(args.routes):
        print(f"using the pinned route {args.routes.name} (router input unchanged)")
        # The pinned route was settled when it was made; only check it when open-via dam applies.
        if not POFV:
            close = [v for v in generator.routed_vias if not generator._clear_of_pads(v[1], v[2], v[3], VIA_PAD_GAP_FLOOR)]
            if close:
                raise RuntimeError(f"the pinned route has vias against pads: {close}; run again with --reroute")
    else:
        routed_here = True
        if args.reuse_route:
            generator.load_route(args.work)
            generator.unrouted = unrouted_nets(args.work / f"{NAME}-routed.kicad_pcb", generator.nets)
        else:
            if args.grow_all:
                # Hand the router every via REPAIR_VIA_GROW wider than built from the
                # start, so it keeps the mask dam itself and little is left to repair.
                generator.via_grow = REPAIR_VIA_GROW
                generator.grown = frozenset(net for net in design.NETS if net not in PLANE_NETS)
            try:
                generator.autoroute(args.work, args.passes, args.timeout)
            finally:
                generator.via_grow, generator.grown = 0.0, frozenset()
        if generator.repair(args.work, args.passes, args.timeout):
            generator.write_pinned_route(args.routes)
        else:
            # Keep the last good board and pinned route; leave the evidence in --work.
            args.output = args.work / f"{NAME}-incomplete.kicad_pcb"
            routed_here = False  # nothing to build on: no ground round after a failed route
            print(f"autorouter left connections unrouted; writing {args.output} instead", file=sys.stderr)
    generator.emit_preroutes(generator.board)
    generator.emit_routed()
    ground_vias, ground_left = generator.connect_ground()
    generator.stitch()
    generator.add_planes()
    generator.add_silkscreen()
    generator.save(args.output)
    for _ in range(4):
        if not generator.prune_stitches(args.output):
            break
        generator.save(args.output)
    late_ground = 0
    for _ in range(12):
        added = generator.ground_jumpers(args.output)
        if not added:
            break
        late_ground += added
        generator.save(args.output)
    for kind, what, side, x, y, extra in generator.silk_report:
        print(f"silk {kind:4} {what:8} {side} ({x:.2f}, {y:.2f}) {extra}")
    if generator.silk_missing:
        print(f"no pin-1 dot (no room): {', '.join(generator.silk_missing)}")
    report = run_drc(args.output)
    errors = [v for v in report["violations"]]
    print(
        f"wrote {args.output}: {len(generator.routed_tracks)} routed tracks, {len(generator.routed_vias)} routed vias, "
        f"{generator.vias_moved} moved off a pad, {plane_vias} plane vias, {ground_vias} GND pads tied in after routing "
        f"({len(ground_left)} left to the pours, {late_ground} of them given a track to a GND via once the pours were filled), "
        f"{len(generator.stitches)} stitching vias tried; "
        f"DRC {len(errors)} violations, {len(report['unconnected_items'])} unconnected"
    )
    isolated = isolated_ground_pads(args.output) if report["unconnected_items"] else set()
    return (1 if errors or report["unconnected_items"] else 0), routed_here, isolated


if __name__ == "__main__":
    sys.exit(main())
