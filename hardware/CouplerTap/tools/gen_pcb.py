#!/usr/bin/python3
"""Generate the CouplerTap (Esp32Tap Rev F) PCB from tools/design.py.

Run with the KiCad python (needs pcbnew):

    /usr/bin/python3 tools/gen_pcb.py            # rebuild; reuses kicad/CouplerTap.routes.json
    /usr/bin/python3 tools/gen_pcb.py --reroute  # run the autorouter again (about 5 minutes)
    /usr/bin/python3 tools/gen_pcb.py --no-route # placement + plane fan-out preview in kicad/.route/

Pipeline
  1. place every design.py part (PLACE below; bottom parts are flipped),
  2. tie every plane-net pad (GND, +3V3, VIN, +8V_RAW) to its plane with a
     short stub and a through via placed beside the pad (never in a pad),
  3. hand the signal nets to Freerouting (tools/route/autoroute.py) on F.Cu
     and B.Cu only: the plane nets are hidden from the router and their stubs
     and vias become keep-outs, so the router cannot move or reuse them,
  4. add the planes (In1 GND; In2 +3V3 / VIN / +8V_RAW), GND pours on both
     outer layers, stitching vias, fiducials and silkscreen, refill and save.

Outputs: kicad/CouplerTap.kicad_pcb, .kicad_pro, .kicad_dru and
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
    BOARD_W,
    COMPASS,
    EDGE_CLEARANCE,
    FIDUCIAL,
    FIDUCIAL_KEEPOUT,
    FIDUCIALS,
    HOLE_CLEARANCE,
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
    RAW_ISLAND,
    REUSE_REACH,
    RULE_SEVERITIES,
    SILK_TEXT,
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
AUTOROUTE_MODULE = design._load("couplertap_autoroute", AUTOROUTE)
ROUTER_THREADS = min(8, os.cpu_count() or 1)
ROUTER_PASSES = 200
ROUTER_TIMEOUT = 1800
KIID_SEED = 0x43504C54  # "CPLT": stable UUIDs across runs

F, IN1, IN2, B = pcbnew.F_Cu, pcbnew.In1_Cu, pcbnew.In2_Cu, pcbnew.B_Cu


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
        self.board.SetCopperLayerCount(4)
        self.board.SetLayerType(IN1, pcbnew.LT_POWER)
        self.board.SetLayerType(IN2, pcbnew.LT_POWER)
        settings = self.board.GetDesignSettings()
        settings.m_CopperEdgeClearance = MM(EDGE_CLEARANCE)
        settings.m_HoleClearance = MM(HOLE_CLEARANCE)
        settings.m_HoleToHoleMin = MM(0.25)
        settings.m_MinThroughDrill = MM(JLC_MIN_VIA_DRILL)
        settings.m_TrackMinWidth = MM(JLC_MIN_TRACK)
        settings.m_MinClearance = MM(JLC_MIN_CLEARANCE)
        settings.m_ViasMinSize = MM(JLC_MIN_VIA_DIAMETER)
        settings.m_ViasMinAnnularWidth = MM(JLC_MIN_ANNULAR)
        title = self.board.GetTitleBlock()
        title.SetTitle("CouplerTap - coupler-sized ESP32-S3 Precor serial-bus tap")
        title.SetRevision("F")
        title.SetCompany("precor-9.3x")
        title.SetComment(0, "STACKUP: JLC04161H-7628, 1.6 mm, 1 oz outer / 0.5 oz inner")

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
                layers = {layer for layer in (F, IN1, IN2, B) if pad.IsOnLayer(layer)}
                drill = ToMM(pad.GetDrillSize().x)
                if drill and not layers:  # NPTH: blocks every layer
                    layers = {F, IN1, IN2, B}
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
        if clearance is not None:
            return clearance
        return max(NETCLASSES[net_class(net)][1], NETCLASSES[net_class(other)][1])

    def via_ok(
        self, net: str, x: float, y: float, diameter: float, clearance: float | None = 0.15, dam: float = VIA_PAD_GAP
    ) -> bool:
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
            if pad["fiducial"]:
                need = 0.45
            elif not pad["smd"]:
                need = HOLE_CLEARANCE + 0.1
            else:
                # Own net too: the gap is the solder-mask dam (VIA_PAD_GAP).
                need = max(self._need(clearance, net, pad["net"]), dam) if pad["net"] != net else dam
            if gap < need:
                return False
        for other_net, vx, vy, vd, _drill in self.vias:
            need = 0.10 if other_net == net else self._need(clearance, net, other_net)
            if math.hypot(vx - x, vy - y) - radius - vd / 2 < max(need, 0.0):
                return False
        for other_net, _layer, width, a, b in self.tracks:
            if other_net == net:
                continue
            if segment_point_distance(a, b, (x, y)) - radius - width / 2 < self._need(clearance, net, other_net):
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
        if not self.via_ok(net, x, y, diameter):
            raise ValueError(f"manual {net} via at ({x}, {y}) violates clearance")
        self.vias.append((net, x, y, diameter, drill))

    # --- plane fan-out ---------------------------------------------------------
    def add_pass_through(self) -> None:
        """+8V_RAW and GND between the jacks: one large via per jack pin."""
        for ref, via_x in (("J1", J1_VIA_X), ("J2", J2_VIA_X)):
            for number, net in PASS_PINS.items():
                pad = self.pad(ref, number)
                x, y = pad["center"]
                x0, y0, x1, y1 = pad["rect"]
                self.via(net, via_x, y, PASS_VIA)
                # As wide as the pad, so the stub is no narrower than the contact.
                self.route(net, F, round(min(x1 - x0, y1 - y0), 3), [(x, y), (via_x, y)])
        # Local +8 V branch: fuse pad straight to the J2 pin-8 via.
        f1 = self.pad("F1", "1")["center"]
        j2 = self.pad("J2", "8")["center"]
        self.route("+8V_RAW", B, 0.5, [f1, (J2_VIA_X, f1[1]), (J2_VIA_X, j2[1])])
        # U1 3V3 pad straight to its 100 nF cap, between two pass-through vias.
        u1 = self.pad("U1", "3")["center"]
        c9 = self.pad("C9", "1")["center"]
        self.route("+3V3", B, 0.2, [(u1[0] + 0.3, u1[1] + 0.1), (u1[0] + 0.65, c9[1]), c9])

    def _stub_width(self, pad: dict) -> float:
        x0, y0, x1, y1 = pad["rect"]
        return max(0.15, min(NETCLASSES["Plane"][0], x1 - x0, y1 - y0))

    def fan_out(self) -> None:
        """Give every remaining plane-net SMD pad a stub and a via to its plane."""
        diameter, drill = NETCLASSES["Plane"][2:]
        offsets = sorted(
            ((dx * 0.05, dy * 0.05) for dx in range(-60, 61) for dy in range(-60, 61)),
            key=lambda o: (round(math.hypot(*o), 3), o),
        )
        connected = {
            (ref, number)
            for ref in ("J1", "J2")
            for number in PASS_PINS
        } | {("F1", "1")}
        failures = []
        for pad in sorted(self.pads, key=lambda p: (p["ref"] != "U1", p["ref"], p["number"], p["center"])):
            net = pad["net"]
            key = (pad["ref"], pad["number"])
            if net not in PLANE_NETS or not pad["smd"] or key in connected:
                continue
            (layer,) = pad["layers"] & {F, B}
            width = self._stub_width(pad)
            cx, cy = pad["center"]
            # Reuse a same-net via or through-hole pad that is already close.
            targets = [(vx, vy) for n, vx, vy, _d, _h in self.vias if n == net]
            targets += [
                p["center"]
                for p in self.pads
                if p["net"] == net and (not p["smd"] or ((p["ref"], p["number"]) in connected and layer in p["layers"]))
            ]
            targets = sorted((t for t in targets if math.dist(t, (cx, cy)) <= REUSE_REACH), key=lambda t: math.dist(t, (cx, cy)))
            for target in targets:
                if self.track_ok(net, layer, width, (cx, cy), target):
                    self.tracks.append((net, layer, width, (cx, cy), target))
                    connected.add(key)
                    break
            else:
                for dx, dy in offsets:
                    x, y = round(cx + dx, 3), round(cy + dy, 3)
                    if self.via_ok(net, x, y, diameter) and self.track_ok(net, layer, width, (cx, cy), (x, y)):
                        self.vias.append((net, x, y, diameter, drill))
                        self.tracks.append((net, layer, width, (cx, cy), (x, y)))
                        connected.add(key)
                        break
                else:
                    failures.append(f"{pad['ref']}.{pad['number']} ({net})")
        if failures:
            raise ValueError("no room for a plane via at: " + ", ".join(failures))
        self.preroute_tracks, self.preroute_vias = len(self.tracks), len(self.vias)

    # --- autoroute ---------------------------------------------------------------
    def _keepout(self, points, layers) -> pcbnew.ZONE:
        area = pcbnew.ZONE(self.board)
        area.SetIsRuleArea(True)
        area.SetDoNotAllowTracks(True)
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
            circle = [(x + radius * math.cos(math.radians(a)) / math.cos(math.radians(22.5)),
                       y + radius * math.sin(math.radians(a)) / math.cos(math.radians(22.5)))
                      for a in range(0, 360, 45)]
            temporary.append(self._keepout(circle, (F, B)))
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
        stripped = []
        for footprint in self.footprints.values():
            for pad in footprint.Pads():
                name = pad.GetNetname()
                if name in PLANE_NETS:
                    stripped.append((pad, name))
                    pad.SetNetCode(0)
        pcbnew.SaveBoard(str(source), self.board)
        # SaveBoard writes its own project; ours wins, with the router's wider vias.
        write_project(source.with_suffix(".kicad_pro"), via_grow=self.via_grow, grown=self.grown)
        for pad, net in stripped:
            pad.SetNet(self.nets[net])
        for area in temporary:
            self.board.Remove(area)
        # Inner layers are planes: vias may pass through, tracks may not.
        command = [sys.executable, str(AUTOROUTE), str(source), "-o", str(routed),
                   "--passes", str(passes), "--timeout", str(timeout), "--route-layers", "F.Cu,B.Cu",
                   "--threads", str(ROUTER_THREADS),
                   # The repair rounds read the routed board even with connections left.
                   "--keep-partial",
                   "--set", f"copper_to_edge_clearance_um={round((EDGE_CLEARANCE + 0.05) * 1000)}",
                   # No via in or against an SMD pad: avoids JLC's paid filled-via option.
                   "--set", "autorouter.via_in_pad=false", "--set", "autorouter.via_touching_pad=false"]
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
            "rules": [KEEPOUT_GROW, FIDUCIAL_KEEPOUT, EDGE_CLEARANCE, BOARD_W, BOARD_H, "no-via-at-pad",
                      VIA_PAD_GAP, REPAIR_VIA_GROW, REPAIR_ROUNDS],
            "router": AUTOROUTE_MODULE.FR_VERSION,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def write_pinned_route(self, path: Path) -> None:
        names = {F: "F.Cu", B: "B.Cu"}
        data = {
            "comment": "Freerouting result for the signal nets; written by tools/gen_pcb.py, do not edit",
            "router": f"freerouting {AUTOROUTE_MODULE.FR_VERSION}",
            "input_sha256": self.router_input_digest(),
            "tracks": [
                [net, names[layer], round(width, 6), round(a[0], 6), round(a[1], 6), round(b[0], 6), round(b[1], 6)]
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
        layers = {"F.Cu": F, "B.Cu": B}
        self.routed_tracks = [(net, layers[layer], w, (x1, y1), (x2, y2)) for net, layer, w, x1, y1, x2, y2 in data["tracks"]]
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
                if item.GetLayer() not in (F, B):
                    raise RuntimeError(f"autorouter ran {net} on a plane layer")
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
            ((dx * 0.02, dy * 0.02) for dx in range(-60, 61) for dy in range(-60, 61)),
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
                else:
                    stuck.add(net)

    def settle(self) -> set[str]:
        """Move the routed vias clear of the pads; return the nets that could not be."""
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
        """Tie the outer GND pours to the In1 plane on a grid, wherever a via fits."""
        diameter, drill = NETCLASSES["Default"][2:]
        self.stitches = []
        steps_x = int((BOARD_W - 2 * STITCH_MARGIN) / STITCH_PITCH)
        steps_y = int((BOARD_H - 2 * STITCH_MARGIN) / STITCH_PITCH)
        for iy in range(steps_y + 1):
            for ix in range(steps_x + 1):
                x = round(STITCH_MARGIN + ix * STITCH_PITCH + (STITCH_PITCH / 2 if iy % 2 else 0.0), 3)
                y = round(STITCH_MARGIN + iy * STITCH_PITCH, 3)
                if x > BOARD_W - STITCH_MARGIN:
                    continue
                if self.via_ok("GND", x, y, diameter, clearance=0.2) and all(
                    math.hypot(x - vx, y - vy) > 1.0 for n, vx, vy, _d, _h in self.vias if n == "GND"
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
        self.add_zone(self.board, "GND", IN1, full, solid=True)
        self.add_zone(self.board, "+3V3", IN2, full, priority=0, solid=True)
        self.add_zone(self.board, "+8V_RAW", IN2, RAW_ISLAND, priority=2, solid=True)
        self.add_zone(self.board, "GND", F, full)
        self.add_zone(self.board, "GND", B, full)

    def add_silkscreen(self) -> None:
        for text, x, y, size, side in SILK_TEXT:
            item = pcbnew.PCB_TEXT(self.board)
            item.SetText(text)
            item.SetPosition(VECTOR2I(MM(x), MM(y)))
            item.SetLayer(pcbnew.F_SilkS if side == "F" else pcbnew.B_SilkS)
            item.SetTextSize(VECTOR2I(MM(size), MM(size)))
            item.SetTextThickness(MM(0.15))
            item.SetMirrored(side == "B")
            self.board.Add(item)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_rules(path.with_suffix(".kicad_dru"))
        with tempfile.TemporaryDirectory(prefix=f".{path.stem}-", dir=path.parent) as staging:
            temporary = Path(staging) / path.name
            pcbnew.SaveBoard(str(temporary), self.board)
            source = temporary.read_text(encoding="utf-8")
            source = re.sub(r"\(general\s*\n\s*\(thickness [^\)]+\)", "(general\n\t\t(thickness 1.59)", source, count=1)
            if "(stackup" in source:
                raise ValueError("pcbnew unexpectedly emitted stackup metadata")
            source = source.replace("\t(setup\n", "\t(setup\n" + STACKUP, 1)
            temporary.write_text(source, encoding="utf-8")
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
            if check is None or check.GetCopperLayerCount() != 4:
                raise ValueError("generated board failed the KiCad round trip")
            os.replace(temporary, path)
        write_project(path.with_suffix(".kicad_pro"))


# JLC04161H-7628 (same stackup as Rev E).
STACKUP = """\
\t\t(stackup
\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))
\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.2104)
\t\t\t\t(material "7628 RC49%") (epsilon_r 4.4) (loss_tangent 0.02))
\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.0152))
\t\t\t(layer "dielectric 2" (type "core") (thickness 1.065)
\t\t\t\t(material "NP-155F") (epsilon_r 4.38) (loss_tangent 0.02))
\t\t\t(layer "In2.Cu" (type "copper") (thickness 0.0152))
\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.2104)
\t\t\t\t(material "7628 RC49%") (epsilon_r 4.4) (loss_tangent 0.02))
\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))
\t\t\t(copper_finish "ENIG")
\t\t\t(dielectric_constraints no)
\t\t)
"""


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


def write_project(path: Path, via_grow: float = 0.0, grown: frozenset[str] = frozenset()) -> None:
    """The project file.  For the router only: nets in ``grown`` get their
    class's twin whose vias are ``via_grow`` wider."""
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
                "clearance": clearance,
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
                "defaults": {"zones": {"min_clearance": 0.2}},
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
                    "min_text_height": 0.8,
                    "min_text_thickness": 0.08,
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
    path.write_text(
        f"""(version 1)

# JLCPCB multilayer capability floor (jlcpcb.com/capabilities/pcb-capabilities,
# read 2026-11-28).  Net-class clearances in the project file are wider and
# still apply.  Generated by tools/gen_pcb.py.
(rule "JLC multilayer minimum track"
    (constraint track_width (min {JLC_MIN_TRACK}mm))
)

(rule "JLC via without the small-via surcharge"
    (condition "A.Type == 'Via'")
    (constraint hole_size (min {JLC_MIN_VIA_DRILL}mm))
    (constraint via_diameter (min {JLC_MIN_VIA_DIAMETER}mm))
    (constraint annular_width (min {JLC_MIN_ANNULAR}mm))
)

(rule "JLC plated component hole to other copper"
    (condition "A.Type == 'Pad' && A.Pad_Type == 'Through-hole'")
    (constraint hole_clearance (min {JLC_PTH_CLEARANCE}mm))
)

(rule "Solder-mask dam between a via and an SMD pad, own net included"
    (condition "A.Type == 'Via' && B.Type == 'Pad' && B.Pad_Type == 'SMD'")
    (constraint physical_clearance (min {VIA_PAD_GAP_FLOOR}mm))
)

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
    parser.add_argument("--work", type=Path, default=KICAD_DIR / ".route", help="scratch directory for the router")
    args = parser.parse_args()
    generator = Generator()
    generator.add_footprints()
    generator.add_outline()
    generator.add_pass_through()
    generator.fan_out()
    plane_vias = len(generator.vias)
    if args.no_route:
        # A preview is never the deliverable: keep it out of kicad/ unless asked.
        if args.output == BOARD_PATH:
            args.output = args.work / f"{NAME}-preview.kicad_pcb"
    elif not (args.reroute or args.reuse_route) and generator.load_pinned_route(ROUTES_PATH):
        print(f"using the pinned route {ROUTES_PATH.name} (router input unchanged)")
        # The pinned route was settled when it was made; only check it.
        close = [v for v in generator.routed_vias if not generator._clear_of_pads(v[1], v[2], v[3], VIA_PAD_GAP_FLOOR)]
        if close:
            raise RuntimeError(f"the pinned route has vias against pads: {close}; run again with --reroute")
    else:
        if args.reuse_route:
            generator.load_route(args.work)
            generator.unrouted = unrouted_nets(args.work / f"{NAME}-routed.kicad_pcb", generator.nets)
        else:
            generator.autoroute(args.work, args.passes, args.timeout)
        if generator.repair(args.work, args.passes, args.timeout):
            generator.write_pinned_route(ROUTES_PATH)
        else:
            # Keep the last good board and pinned route; leave the evidence in --work.
            args.output = args.work / f"{NAME}-incomplete.kicad_pcb"
            print(f"autorouter left connections unrouted; writing {args.output} instead", file=sys.stderr)
    generator.emit_preroutes(generator.board)
    generator.emit_routed()
    generator.stitch()
    generator.add_planes()
    generator.add_silkscreen()
    generator.save(args.output)
    for _ in range(4):
        if not generator.prune_stitches(args.output):
            break
        generator.save(args.output)
    report = run_drc(args.output)
    errors = [v for v in report["violations"]]
    print(
        f"wrote {args.output}: {len(generator.routed_tracks)} routed tracks, {len(generator.routed_vias)} routed vias, "
        f"{generator.vias_moved} moved off a pad, {plane_vias} plane vias, {len(generator.stitches)} stitching vias tried; "
        f"DRC {len(errors)} violations, {len(report['unconnected_items'])} unconnected"
    )
    return 1 if errors or report["unconnected_items"] else 0


if __name__ == "__main__":
    sys.exit(main())
