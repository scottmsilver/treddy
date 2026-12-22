#!/usr/bin/env python3
"""Block floorplan for a coupler-sized Esp32Tap.

This is a size study, not a layout. It checks that every Rev E part, in the
smaller package proposed in README.md, fits on a coupler-shaped board at its
real KiCad courtyard size. It does not route anything, so treat the result as
the smallest outline worth routing, not as a finished board.

Courtyards come from the installed KiCad footprint library and the
project's pinned footprints, so the numbers can be re-measured rather than
trusted. Run:  python3 floorplan.py   (writes floorplan.svg + floorplan.json,
and floorplan_inline.svg + floorplan_inline.json for variant_inline());
python3 floorplan.py compact   (floorplan_compact.svg/.json, the knob sweep);
python3 floorplan.py stack   (floorplan_stack.svg/.json, two stacked jack-wide boards);
python3 floorplan.py inline2   (floorplan_inline2.svg/.json, the inline board with the
stacked variant's parts).
"""
from __future__ import annotations

import functools
import importlib.util
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
TAP = HERE.parent.parent
COUPLER = TAP.parent / "CouplerTap"  # the routed Rev F board
SYS_FP = Path("/usr/share/kicad/footprints")
GAP = 0.35  # mm between neighbouring courtyards inside a packed block
# Footprint search order.  HERE/footprints holds footprints only this study
# uses (the MJ56881 short jack, converted from LCSC's EasyEDA library).
FP_ROOTS = (TAP / "kicad", COUPLER / "kicad", TAP / "tools/footprint_sources/stock",
            HERE / "footprints", SYS_FP)

_cache: dict[str, tuple[float, float]] = {}


@functools.cache
def footprint_text(lib: str, name: str) -> str:
    for root in FP_ROOTS:
        f = root / f"{lib}.pretty" / f"{name}.kicad_mod"
        if f.exists():
            return f.read_text()
    raise FileNotFoundError(f"{lib}:{name}")


def bbox(lib: str, name: str, layer: str = "CrtYd") -> tuple[float, float, float, float]:
    """(xmin, ymin, xmax, ymax) of a footprint's lines/rects on `layer`."""
    s = footprint_text(lib, name)
    xs: list[float] = []
    ys: list[float] = []
    pat = (r"\(fp_(?:line|rect|poly)\s*\(start ([-\d.]+) ([-\d.]+)\)\s*"
           r"\(end ([-\d.]+) ([-\d.]+)\)(.*?)\(layer \"?([\w.]+)\"?\)")
    for m in re.finditer(pat, s, re.S):
        if layer in m.group(6):
            xs += [float(m.group(1)), float(m.group(3))]
            ys += [float(m.group(2)), float(m.group(4))]
    if not xs:
        raise ValueError(f"no {layer} in {lib}:{name}")
    return min(xs), min(ys), max(xs), max(ys)


def courtyard(lib: str, name: str) -> tuple[float, float]:
    """Courtyard bounding box (w, h) in mm of a KiCad footprint."""
    key = f"{lib}:{name}"
    if key not in _cache:
        x0, y0, x1, y1 = bbox(lib, name)
        _cache[key] = (round(x1 - x0, 2), round(y1 - y0, 2))
    return _cache[key]


@dataclass
class Pad:
    num: str
    kind: str  # smd / thru_hole / np_thru_hole
    x: float
    y: float
    w: float
    h: float


@functools.cache
def pads(lib: str, name: str) -> list[Pad]:
    """Pads of a footprint (KiCad 5 and KiCad 10 syntax), in footprint coordinates."""
    pat = (r"\(pad\s+\"?([^\"\s]*)\"?\s+(\w+)\s+\w+\s*\(at ([-\d.]+) ([-\d.]+)(?: ([-\d.]+))?\)"
           r"\s*\(size ([-\d.]+) ([-\d.]+)\)")
    out = []
    for m in re.finditer(pat, footprint_text(lib, name)):
        w, h = float(m.group(6)), float(m.group(7))
        if m.group(5) and round(float(m.group(5))) % 180 == 90:
            w, h = h, w
        out.append(Pad(m.group(1), m.group(2), float(m.group(3)), float(m.group(4)), w, h))
    return out


R0402 = ("Resistor_SMD", "R_0402_1005Metric")
C0402 = ("Capacitor_SMD", "C_0402_1005Metric")
C0603 = ("Capacitor_SMD", "C_0603_1608Metric")
C0805 = ("Capacitor_SMD", "C_0805_2012Metric")
C1206 = ("Capacitor_SMD", "C_1206_3216Metric")
SOT323 = ("Package_TO_SOT_SMD", "SOT-323_SC-70")
SC70_5 = ("Package_TO_SOT_SMD", "SOT-353_SC-70-5")
SOT23 = ("Package_TO_SOT_SMD", "SOT-23")
SOT23_5 = ("Package_TO_SOT_SMD", "SOT-23-5")
SOT23_6 = ("Package_TO_SOT_SMD", "SOT-23-6")
SOT666 = ("Package_TO_SOT_SMD", "SOT-666")
VSSOP8 = ("Package_SO", "VSSOP-8_2.3x2mm_P0.5mm")
L3015 = ("Inductor_SMD", "L_Sunlord_SWPA3015S")
F1206 = ("Fuse", "Fuse_1206_3216Metric")
SOD123F = ("Diode_SMD", "D_SOD-123F")
SOD323 = ("Diode_SMD", "D_SOD-323")
SOD523 = ("Diode_SMD", "D_SOD-523")
LED0402 = ("LED_SMD", "LED_0402_1005Metric")
TP = ("TestPoint", "TestPoint_Pad_1.0x1.0mm")


@dataclass
class Part:
    ref: str
    w: float
    h: float
    x: float = 0.0
    y: float = 0.0
    note: str = ""


def parts(spec: list[tuple[str, tuple[str, str]]]) -> list[Part]:
    return [Part(ref, *courtyard(*fp)) for ref, fp in spec]


def r(*refs: str) -> list[tuple[str, tuple[str, str]]]:
    return [(x, R0402) for x in refs]


def c(*refs: str) -> list[tuple[str, tuple[str, str]]]:
    return [(x, C0402) for x in refs]


def pack(region: tuple[float, float, float, float], ps: list[Part]) -> float:
    """Shelf-pack parts into region (x0, y0, x1, y1); returns fill fraction.

    Raises if anything does not fit, so a passing run means the block fits.
    """
    x0, y0, x1, y1 = region
    ps.sort(key=lambda p: -max(p.w, p.h))
    cx, cy, row_h = x0, y0, 0.0
    for p in ps:
        if p.h > p.w:
            p.w, p.h = p.h, p.w  # lay long side along x
        if p.w > x1 - x0:
            p.w, p.h = p.h, p.w
        if cx + p.w > x1 + 1e-9:
            cx, cy, row_h = x0, cy + row_h + GAP, 0.0
        if cy + p.h > y1 + 1e-9 or cx + p.w > x1 + 1e-9:
            raise SystemExit(f"{p.ref} does not fit in region {region}")
        p.x, p.y = cx, cy
        cx += p.w + GAP
        row_h = max(row_h, p.h)
    area = (x1 - x0) * (y1 - y0)
    return sum(p.w * p.h for p in ps) / area


def overlap(a: Part, b: Part) -> bool:
    return not (a.x + a.w <= b.x + 1e-9 or b.x + b.w <= a.x + 1e-9
                or a.y + a.h <= b.y + 1e-9 or b.y + b.h <= a.y + 1e-9)


def variant_coupler() -> dict:
    """Back-to-back jacks on top, electronics underneath."""
    jack_w, jack_d = 15.4, 19.0  # Molex 44144-0003 incl. pads (EasyEDA C585890 bbox)
    L, W = 2 * jack_d + 0.4, 25.0
    top: dict[str, list[Part]] = {}
    bot: dict[str, list[Part]] = {}

    j1 = Part("J1 CONSOLE", jack_d, jack_w, 0.0, 0.0, "Molex 44144-0003")
    j2 = Part("J2 MOTOR", jack_d, jack_w, L - jack_d, 0.0, "Molex 44144-0003")
    w3, h3 = courtyard("Connector_USB", "USB_C_Receptacle_HRO_TYPE-C-31-M-12")
    j3 = Part("J3 USB-C", w3, h3, 0.3, W - h3, "opens off the long edge")
    kw, kh = courtyard("Relay_SMD", "Relay_DPDT_Omron_G6K-2F-Y")
    k1 = Part("K1 G6K", max(kw, kh), min(kw, kh), 13.95, W - min(kw, kh) - 0.05,
              "over the jack seam, next to both pin-6 pads")
    top["fixed"] = [j1, j2, j3, k1]

    strip = (k1.x + k1.w + 0.3, jack_w + 0.3, L - 0.3, W - 0.3)
    top["taps+LEDs"] = parts([("D5", SOD523), ("D6", SOD523), ("D7", SOD523),
                              ("LED1", LED0402), ("LED2", LED0402),
                              ("TP1", TP), ("TP2", TP), ("TP3", TP), ("TP4", TP), ("TP5", TP)]
                             + r("R6", "R7", "R8", "R11", "R12"))
    fills = {"top taps+LEDs": pack(strip, top["taps+LEDs"])}

    # Bottom. ESP32-S3-MINI-1U-N8: 15.7 x 15.4 mm EasyEDA bbox (C2980299) + 0.25 mm courtyard.
    u1 = Part("U1 S3-MINI-1U", 16.2, 15.9, 0.3, 0.3, "u.FL to an FPC antenna on the lid")
    bot["fixed"] = [u1]
    regions = {
        "mcu+usb": ((0.3, 16.5, 16.5, W - 0.3),
                    [("C8", C0603), ("U3", SOT666), ("Q2", SOT323), ("SW1 pad", TP), ("SW2 pad", TP)]
                    + [(t, TP) for t in ("TP10", "TP11", "TP12", "TP13")]
                    + c("C9", "C10", "C11") + r("R13", "R31", "R4", "R5", "R15", "R16", "R29", "R30")),
        # Keeps the simulated TPS54202 (sim/decks/buck_averaged.cir) and its 10 uH;
        # only the inductor body shrinks (4x4 -> 3x3 mm) and protection moves to SOD-123F.
        "power": ((16.9, 0.3, L - 0.3, 9.6),
                  [("F1", F1206), ("D1", SOD123F), ("D3", SOD123F), ("C1", C1206),
                   ("C2", C0805), ("C3", C0805), ("U2 TPS54202", SOT23_6), ("L1", L3015),
                   ("C6", C0805), ("C7", C0805)] + c("C4", "C5", "C12") + r("R1", "R2", "R3", "R14")),
        "supervisor+gates": ((16.9, 9.9, L - 0.3, 16.6),
                             [("U4", SOT23_6), ("U6", VSSOP8), ("U7", SC70_5)]
                             + [("TP7", TP)]
                             + r("R17", "R18", "R19", "R20", "R21", "R22", "R33",
                                 "R23", "R24", "R25", "R26", "R27", "R28", "R32")
                             + c("C17", "C18", "C19", "C20", "C21")),
        "relay drive": ((16.9, 16.9, L - 0.3, W - 0.3),
                        [("U5", SOT23_5), ("Q1", SOT323), ("Q3", SOT23), ("D8", SOT323),
                         ("D4", SOD323), ("C16", C0603)]
                        + [(t, TP) for t in ("TP6", "TP8", "TP9")]
                        + c("C15", "C22", "C23") + r("R9", "R10", "R34", "R35")),
    }
    for name, (reg, spec) in regions.items():
        bot[name] = parts(spec)
        fills[f"bottom {name}"] = pack(reg, bot[name])

    for side, groups in (("top", top), ("bottom", bot)):
        flat = [p for g in groups.values() for p in g]
        for i, a in enumerate(flat):
            assert 0 <= a.x and a.x + a.w <= L + 1e-9 and 0 <= a.y and a.y + a.h <= W + 1e-9, a
            for b in flat[i + 1:]:
                assert not overlap(a, b), (side, a.ref, b.ref)

    count = sum(len(g) for side in (top, bot) for g in side.values())
    # Height stack: jack 13.4 above board (enclosure/DIMENSIONS.md), 1.6 mm board,
    # 2.4 mm module + ~1.6 mm u.FL plug and cable bend below.
    wall, board_t = 1.5, 1.6  # 1.5 mm MJF PA12 wall (Rev E uses 2.5 mm)
    stack = {"jack above board": 13.4, "board": board_t, "below board (module + u.FL)": 4.0}
    enclosure = (round(L + 2 * wall, 1), round(W + 2 * wall + 0.8, 1),
                 round(sum(stack.values()) + 2 * wall + 0.5, 1))
    return {"name": "coupler", "board": (L, W), "parts_placed": count, "fills": fills,
            "stack_mm": stack, "enclosure_mm": enclosure, "top": top, "bottom": bot}


# --- Inline variant ------------------------------------------------------------
# Board as wide as one jack.  J1 and J2 still face opposite short ends, but sit
# apart along the length with K1 in the seam between their signal-pin rows.
# J3 USB-C is on the bottom under J1's mouth.  Parts come from the routed Rev F
# design (hardware/CouplerTap/tools/design.py), not from the Rev E-era list
# variant_coupler() uses.

EDGE = 0.3  # copper to board edge (CouplerTap layout.EDGE_CLEARANCE)
MODULE_BODY = 15.4  # ESP32-S3-MINI-1U body, datasheet; its courtyard is 15.9
WALL, BOARD_T, BELOW = 1.5, 1.6, 4.0  # same enclosure rules as variant_coupler
J3_HEIGHT = 3.2  # HRO TYPE-C-31-M-12 body height (drawing; no 3D model installed)

_rev_f: dict = {}


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rev_f():
    """(design, layout) modules of the routed CouplerTap board."""
    if not _rev_f:
        _rev_f["design"] = _load("couplertap_design", COUPLER / "tools/design.py")
        _rev_f["layout"] = _load("couplertap_layout", COUPLER / "tools/layout.py")
    return _rev_f["design"], _rev_f["layout"]


def fp_of(ref: str) -> tuple[str, str]:
    design, _ = rev_f()
    return design.COMPONENTS[ref][1], design.COMPONENTS[ref][2]


def rparts(*refs: str) -> list[Part]:
    """Rev F parts at the courtyard of the footprint the routed board uses."""
    return [Part(ref, *courtyard(*fp_of(ref))) for ref in refs]


# kind: (lib, footprint, label, height above board)
JACKS = {
    "molex": ("RJ45_SMD", "RJ45-SMD_441440003", "Molex 44144-0003 (C585890)", 13.4),
    # Height is the EasyEDA 3D model's (C501473), not a drawing.
    "mj56881": ("RJ45_SMD", "RJ45-SMD_MJ56881-B011-HXRN1-C", "HanRun MJ56881-B011 (C501473)", 12.5),
}
SIGNAL = {str(n) for n in range(1, 9)}


@dataclass
class JackGeom:
    label: str
    height: float
    mouth: float  # courtyard y at the mouth (footprint frame: mouth toward +y)
    body: float  # courtyard depth from the mouth
    depth: float  # mouth to the tips of the signal pads, which overhang the courtyard
    half_w: float  # half width of courtyard or copper, whichever is wider
    row_half: float  # half width of the signal-pad row
    pins: dict[str, tuple[float, float]]
    tabs: list[Pad]
    holes: list[Pad]


def jack_geom(kind: str) -> JackGeom:
    lib, name, label, height = JACKS[kind]
    x0, y0, x1, y1 = bbox(lib, name)
    ps = pads(lib, name)
    sig = [p for p in ps if p.num in SIGNAL]
    tip = min(p.y - p.h / 2 for p in sig)
    half = max([abs(x0), abs(x1)] + [abs(p.x) + p.w / 2 for p in ps if p.kind == "smd"])
    return JackGeom(label, height, y1, y1 - y0, round(y1 - tip, 2), half,
                    max(abs(p.x) + p.w / 2 for p in sig), {p.num: (p.x, p.y) for p in sig},
                    [p for p in ps if p.num in ("9", "10")], [p for p in ps if p.kind != "smd"])


def pack_many(regions: list[tuple[float, float, float, float]], ps: list[Part]) -> float:
    """pack() over several regions, first fit in order; fill over their total area.

    A region taller than it is wide is packed in columns instead of rows, so a
    narrow slice is not wasted one part per shelf.
    """
    frames = []
    for x0, y0, x1, y1 in regions:
        tr = y1 - y0 > x1 - x0
        fr = (y0, x0, y1, x1) if tr else (x0, y0, x1, y1)
        frames.append((tr, fr, [fr[0], fr[1], 0.0]))
    ps.sort(key=lambda p: -max(p.w, p.h))
    for p in ps:
        for tr, (x0, y0, x1, y1), st in frames:
            w, h = max(p.w, p.h), min(p.w, p.h)
            if w > x1 - x0:
                w, h = h, w
            if w > x1 - x0 + 1e-9 or h > y1 - y0 + 1e-9:
                continue
            cx, cy, rh = st
            if cx + w > x1 + 1e-9:
                cx, cy, rh = x0, cy + rh + GAP, 0.0
            if cy + h > y1 + 1e-9:
                continue
            p.x, p.y, p.w, p.h = (cy, cx, h, w) if tr else (cx, cy, w, h)
            st[:] = [cx + w + GAP, cy, max(rh, h)]
            break
        else:
            raise SystemExit(f"{p.ref} does not fit in regions {regions}")
    return sum(p.w * p.h for p in ps) / sum((r[2] - r[0]) * (r[3] - r[1]) for r in regions)


def _rot(lx: float, ly: float, deg: float) -> tuple[float, float]:
    """KiCad footprint rotation (y down, positive = counter-clockwise on screen)."""
    c, s = round(math.cos(math.radians(deg))), round(math.sin(math.radians(deg)))
    return lx * c + ly * s, -lx * s + ly * c


def _pad_xy(ref: str, pad: str, at: tuple[float, float, float]) -> tuple[float, float]:
    p = next(q for q in pads(*fp_of(ref)) if q.num == pad)
    dx, dy = _rot(p.x, p.y, at[2])
    return at[0] + dx, at[1] + dy


def manhattan(a: tuple[float, float], b: tuple[float, float]) -> float:
    return round(abs(a[0] - b[0]) + abs(a[1] - b[1]), 1)


def rev_f_pin6() -> dict:
    """Pad-to-pad Manhattan lengths of the pin-6 path on the routed board."""
    _, layout = rev_f()
    at = {r: layout.PLACE[r][:3] for r in ("J1", "J2", "K1")}
    return {"CONS6 J1.6-K1.2": manhattan(_pad_xy("J1", "6", at["J1"]), _pad_xy("K1", "2", at["K1"])),
            "MOT6 J2.6-K1.3": manhattan(_pad_xy("J2", "6", at["J2"]), _pad_xy("K1", "3", at["K1"]))}


# Bottom groups, in order along the board from the module.  The test pads go
# with the circuit they probe.  Every Rev F ref is placed exactly once
# (asserted below).
INLINE_TOP = ("D5", "D6", "D7", "LED1", "LED2", "R11", "R12")
INLINE_USB_STRIPS = ("R4", "R5", "C11", "R29", "C13", "C14")  # beside J3
INLINE_GROUPS = {
    "mcu+usb": ("U3", "Q2", "R13", "R31", "R15", "R16", "R30", "C8", "C9", "C10",
                "TP1", "TP2", "TP3", "TP4", "TP14", "TP15"),
    "relay drive": ("U5", "Q1", "Q3", "D8", "D4", "C16", "C15", "C22", "C23", "R9", "R10",
                    "R34", "R35", "R6", "R7", "R8", "TP6", "TP8", "TP9", "TP10", "TP11",
                    "TP12", "TP13"),
    "supervisor+gates": ("U4", "U6", "U7", "R17", "R18", "R19", "R20", "R21", "R22", "R23",
                         "R24", "R25", "R26", "R27", "R28", "R32", "R33",
                         "C17", "C18", "C19", "C20", "C21", "TP7"),
    "power": ("F1", "D1", "D3", "C1", "C2", "C3", "U2", "L1", "C6", "C7", "C4", "C5", "C12",
              "R1", "R2", "R3", "R14", "TP5"),
}


def _partition(tp_top: bool, top_groups: tuple[str, ...]) -> tuple[list[str], dict[str, list[str]]]:
    """(refs packed into the top seam, bottom groups)."""
    groups = {k: list(v) for k, v in INLINE_GROUPS.items()}
    top_refs = list(INLINE_TOP)
    if tp_top:
        for k in groups:
            top_refs += [r for r in groups[k] if r.startswith("TP")]
            groups[k] = [r for r in groups[k] if not r.startswith("TP")]
    for k in top_groups:
        top_refs += groups.pop(k)
    return top_refs, groups


def _outline(g: JackGeom, extra: float) -> tuple[float, float]:
    u1h = courtyard(*fp_of("U1"))[1]
    kw = courtyard(*fp_of("K1"))[0]
    W = math.ceil(max(2 * (g.half_w + EDGE), MODULE_BODY + 2 * EDGE, u1h) * 10 - 1e-6) / 10
    L = math.ceil((2 * g.depth + kw + 2 * GAP + extra) * 10 - 1e-6) / 10
    return L, W


def inline_demand(jack: str = "molex", tp_top: bool = False, top_groups: tuple[str, ...] = ()) -> dict:
    """Courtyard area each side must hold on the shortest inline board (no extra seam).

    Used where variant_inline() cannot place the parts at all, to say by how much.
    """
    g = jack_geom(jack)
    L, W = _outline(g, 0.0)
    top_refs, groups = _partition(tp_top, top_groups)
    area = lambda refs: sum(w * h for w, h in (courtyard(*fp_of(r)) for r in refs))  # noqa: E731
    fab, cy3 = bbox(*fp_of("J3"), layer="Fab"), bbox(*fp_of("J3"))
    j3 = (fab[3] - cy3[1]) * courtyard(*fp_of("J3"))[0]
    bottom = area(["U1"]) + j3 + area(INLINE_USB_STRIPS) + sum(area(v) for v in groups.values())
    kw, kh = courtyard(*fp_of("K1"))
    seam = (L - 2 * g.body) * W - kw * kh - 2 * (g.depth - g.body) * 2 * g.row_half
    return {"board": (L, W), "bottom_courtyard_mm2": round(bottom, 1),
            "bottom_side_fill": round(bottom / (L * W), 2),
            "top_seam_courtyard_mm2": round(area(top_refs), 1),
            "top_seam_fill": round(area(top_refs) / seam, 2)}


def variant_inline(jack: str = "molex", extra: float = 0.0, tp_top: bool = False,
                   top_groups: tuple[str, ...] = ()) -> dict:
    """Jack-wide board: J1 | K1 | J2 in a line on top, everything else below.

    extra: mm of seam added beyond K1 (between K1 and J2's pin row).
    tp_top: put the test pads on top, in the seam, instead of the bottom.
    top_groups: bottom groups (INLINE_GROUPS keys) moved to the top seam too.
    """
    g = jack_geom(jack)
    u1w, u1h = courtyard(*fp_of("U1"))
    kw, kh = courtyard(*fp_of("K1"))  # 9.3 x 10.5: pad rows along the 10.5 side
    L, W = _outline(g, extra)
    top: dict[str, list[Part]] = {}
    bot: dict[str, list[Part]] = {}
    fills: dict[str, float] = {}

    # Top.  J1 mouth at x = 0, J2 mouth at x = L; KiCad rotations 270 / 90 as on Rev F.
    jw = 2 * g.half_w
    jy = (W - jw) / 2
    pin_h = 2 * g.row_half
    j1 = Part("J1 CONSOLE", g.body, jw, 0.0, jy, g.label)
    j1p = Part("J1 pins", g.depth - g.body, pin_h, g.body, (W - pin_h) / 2, "pads outside the courtyard")
    j2 = Part("J2 MOTOR", g.body, jw, L - g.body, jy, g.label)
    j2p = Part("J2 pins", g.depth - g.body, pin_h, L - g.depth, (W - pin_h) / 2, "pads outside the courtyard")
    # K1 at rotation 0: the 9.3 mm side along the board, pad rows facing the jacks,
    # pole A (pins 2/3/4) facing J1.
    k1 = Part("K1 G6K", kw, kh, g.depth + GAP, (W - kh) / 2, "in the seam, pole A toward J1")
    top["fixed"] = [j1, j1p, j2, j2p, k1]
    at = {"J1": (g.mouth, W / 2, 270), "J2": (L - g.mouth, W / 2, 90),
          "K1": (k1.x + kw / 2, k1.y + kh / 2, 0)}
    pin6 = {"CONS6 J1.6-K1.2": manhattan(_pad_xy("J1", "6", at["J1"]), _pad_xy("K1", "2", at["K1"])),
            "MOT6 J2.6-K1.3": manhattan(_pad_xy("J2", "6", at["J2"]), _pad_xy("K1", "3", at["K1"]))}

    regions = [(g.body, EDGE, L - g.body, k1.y - GAP),  # strips along both long edges,
               (g.body, k1.y + kh + GAP, L - g.body, W - EDGE)]  # beside the pin rows and K1
    if L - g.depth - GAP - (k1.x + kw + GAP) > 1.0:  # seam left over beyond K1
        regions.append((k1.x + kw + GAP, k1.y, L - g.depth - GAP, k1.y + kh))
    top_refs, groups = _partition(tp_top, top_groups)
    top["seam"] = rparts(*top_refs)
    fills["top seam"] = pack_many(regions, top["seam"])

    # Bottom.  J3 at the J1 end; its courtyard's 0.5 mm overhang past the body
    # front stays off the board, as on Rev F (body front on the edge).
    j3w, _ = courtyard(*fp_of("J3"))
    fab = bbox(*fp_of("J3"), layer="Fab")
    cy3 = bbox(*fp_of("J3"))
    j3 = Part("J3 USB-C", fab[3] - cy3[1], j3w, 0.0, (W - j3w) / 2, "under J1's mouth")
    bot["fixed"] = [j3]
    holes = []
    for name, (X, Y, deg) in (("J1", at["J1"]), ("J2", at["J2"])):
        for h in g.holes:
            dx, dy = _rot(h.x, h.y, deg)
            holes.append(Part(f"{name} peg", h.w, h.h, X + dx - h.w / 2, Y + dy - h.h / 2))
    bot["fixed"] += holes
    u1x = max([j3.w] + [h.x + h.w for h in holes if h.x < L / 2]) + GAP
    u1 = Part("U1 S3-MINI-1U", u1w, u1h, u1x, (W - u1h) / 2, "u.FL/W.FL to an antenna on the lid")
    bot["fixed"].append(u1)
    bot["usb strips"] = rparts(*INLINE_USB_STRIPS)
    fills["bottom usb strips"] = pack_many(
        [(EDGE, EDGE, j3.w, j3.y - GAP), (EDGE, j3.y + j3.h + GAP, j3.w, W - EDGE)], bot["usb strips"])

    # The rest of the bottom, after U1, is one band cut into one slice per group
    # in proportion to its courtyard area (so every group gets the same fill);
    # the band skips the columns of J2's peg holes.
    x0, x1 = u1.x + u1w + GAP, L - EDGE
    cuts = sorted((h.x - GAP, h.x + h.w + GAP) for h in holes if h.x > u1.x)
    segs, cur = [], x0
    for a, b in cuts:
        if a > cur:
            segs.append((cur, a))
        cur = max(cur, b)
    segs.append((cur, x1))
    usable = sum(b - a for a, b in segs) - GAP * (len(groups) - 1)
    need = {k: sum(p.w * p.h for p in rparts(*v)) for k, v in groups.items()}
    total = sum(need.values())
    si, pos = 0, segs[0][0]
    for k, refs in groups.items():
        left = usable * need[k] / total
        rects = []
        while left > 1e-6:
            if pos >= segs[si][1] - 1e-6:
                si += 1
                pos = segs[si][0]
                continue
            take = min(left, segs[si][1] - pos)
            rects.append((pos, EDGE, pos + take, W - EDGE))
            left -= take
            pos += take
        pos += GAP
        bot[k] = rparts(*refs)
        fills[f"bottom {k}"] = pack_many(rects, bot[k])

    placed = [p.ref.split() for side in (top, bot) for grp in side.values() for p in grp]
    design, _ = rev_f()
    real = [r[0] for r in placed if r[-1] not in ("pins", "peg")]
    assert sorted(real) == sorted(design.COMPONENTS), set(design.COMPONENTS) ^ set(real)
    for side, gs in (("top", top), ("bottom", bot)):
        flat = [p for grp in gs.values() for p in grp]
        for i, a in enumerate(flat):
            assert 0 <= a.x and a.x + a.w <= L + 1e-9 and 0 <= a.y and a.y + a.h <= W + 1e-9, a
            for b in flat[i + 1:]:
                assert not overlap(a, b), (side, a.ref, b.ref)

    # J3's plated shell tabs come through the board under J1's body: the closest
    # F.Cu gap between them and J1's hold-down pads.
    gaps = []
    for t in (p for p in pads(*fp_of("J3")) if p.kind == "thru_hole"):
        tx, ty = fab[3] - t.y, W / 2 + t.x  # bottom side: x mirrors, tabs are symmetric
        for jt in g.tabs:
            dx, dy = _rot(jt.x, jt.y, 270)
            jx, jy2 = at["J1"][0] + dx, at["J1"][1] + dy
            jw2, jh2 = _rot(jt.w, jt.h, 270)
            gx = abs(tx - jx) - (t.h + abs(jw2)) / 2
            gy = abs(ty - jy2) - (t.w + abs(jh2)) / 2
            gaps.append(round(math.hypot(gx, gy) if gx > 0 and gy > 0 else max(gx, gy), 2))

    def side_fill(gs: dict[str, list[Part]], skip: tuple[str, ...]) -> float:
        return sum(p.w * p.h for grp in gs.values() for p in grp if not p.ref.startswith(skip)) / (L * W)

    stack = {"jack above board": g.height, "board": BOARD_T, "below board (module + u.FL)": BELOW}
    enclosure = (round(L + 2 * WALL, 1), round(W + 2 * WALL + 0.8, 1),
                 round(sum(stack.values()) + 2 * WALL + 0.5, 1))
    return {"name": f"inline/{jack}", "jack": g.label, "board": (L, W), "extra_seam_mm": extra,
            "tp_top": tp_top, "top_groups": list(top_groups), "parts_placed": len(real),
            "fills": fills, "max_fill": max(fills.values()),
            "bottom_side_fill": side_fill(bot, ("J1 peg", "J2 peg")),
            "pin6_manhattan_mm": pin6, "j3_tab_to_j1_holddown_mm": min(gaps),
            "stack_mm": stack, "enclosure_mm": enclosure,
            "volume_cm3": round(enclosure[0] * enclosure[1] * enclosure[2] / 1000, 1),
            "top": top, "bottom": bot}


def try_inline(**kw) -> dict | None:
    try:
        return variant_inline(**kw)
    except SystemExit:
        return None


def sweep_inline(jack: str, tp_top: bool, top_groups: tuple[str, ...]) -> dict:
    """Shortest board that packs, and shortest at max region fill <= 0.60 / 0.55."""
    out: dict[str, dict | None] = {"as drawn (no extra seam)": try_inline(jack=jack, tp_top=tp_top,
                                                                       top_groups=top_groups)}
    found: dict[str, dict | None] = {"packs": None, "max fill <= 0.60": None, "max fill <= 0.55": None}
    extra = 0.0
    while extra <= 40 and not all(found.values()):
        v = try_inline(jack=jack, extra=extra, tp_top=tp_top, top_groups=top_groups)
        if v:
            found["packs"] = found["packs"] or v
            if v["max_fill"] <= 0.60:
                found["max fill <= 0.60"] = found["max fill <= 0.60"] or v
            if v["max_fill"] <= 0.55:
                found["max fill <= 0.55"] = found["max fill <= 0.55"] or v
        extra += 0.5
    out.update(found)
    return out


def summarize(v: dict | None) -> dict | None:
    if v is None:
        return None
    keys = ("name", "jack", "board", "extra_seam_mm", "tp_top", "top_groups", "parts_placed",
            "fills", "max_fill", "bottom_side_fill", "pin6_manhattan_mm",
            "j3_tab_to_j1_holddown_mm", "stack_mm", "enclosure_mm", "volume_cm3")
    s = {k: v[k] for k in keys}
    s["fills"] = {k: round(x, 2) for k, x in v["fills"].items()}
    s["max_fill"] = round(v["max_fill"], 2)
    s["bottom_side_fill"] = round(v["bottom_side_fill"], 2)
    return s


def svg(v: dict) -> str:
    L, W = v["board"]
    s, pad = 14, 30
    colors = {"fixed": "#c9d6e3", "taps+LEDs": "#f3d9a4", "mcu+usb": "#cfe8cf",
              "power": "#f4c2b8", "supervisor+gates": "#d9cff0", "relay drive": "#bfe3ea",
              "seam": "#f3d9a4", "usb strips": "#cfe8cf",
              "esd": "#f3d9a4", "leds": "#fbe7a1", "test pads": "#e8d4b8",
              # stacked variant
              "connector": "#e3c6e8", "keepout": "#efefef", "mount": "#bbbbbb",
              "pin ESD": "#f3d9a4", "RX series": "#f3d9a4", "UART test pads": "#e8d4b8",
              "K1 NC feedback": "#d9cff0", "K1 NO feedback": "#d9cff0", "TX buffer": "#d9cff0",
              "U1 decoupling": "#cfe8cf", "EN RC": "#cfe8cf", "coil flyback": "#bfe3ea"}
    out = []
    vw = int(2 * L * s + 3 * pad)
    vh = int(W * s + 2 * pad + 20)
    out.append(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vw} {vh}" '
               f'font-family="system-ui,sans-serif" font-size="9">')
    for k, (side, groups) in enumerate((("TOP (jacks up)", v["top"]),
                                         ("BOTTOM (seen through the board)", v["bottom"]))):
        ox = pad + k * (L * s + pad)
        oy = pad + 10

        def Y(y: float, h: float = 0.0) -> float:
            return oy + (W - y - h) * s

        out.append(f'<text x="{ox}" y="{oy - 8}" font-size="12" font-weight="600">{side} '
                   f'{L:.1f} × {W:.1f} mm</text>')
        out.append(f'<rect x="{ox}" y="{oy}" width="{L * s}" height="{W * s}" fill="#2f5d3a" '
                   f'fill-opacity="0.12" stroke="#2f5d3a" stroke-width="1.5"/>')
        for g, ps in groups.items():
            for p in ps:
                big = p.w * p.h > 60
                out.append(f'<rect x="{ox + p.x * s:.1f}" y="{Y(p.y, p.h):.1f}" '
                           f'width="{p.w * s:.1f}" height="{p.h * s:.1f}" '
                           f'fill="{colors.get(g, "#ddd")}" stroke="#555" stroke-width="0.6"/>')
                if (big or p.w * s > 30) and not p.ref.endswith("keepout"):
                    fs = 11 if big else 7
                    out.append(f'<text x="{ox + (p.x + p.w / 2) * s:.1f}" '
                               f'y="{Y(p.y, p.h) + p.h * s / 2 + fs / 3:.1f}" text-anchor="middle" '
                               f'font-size="{fs}">{p.ref}</text>')
    out.append("</svg>")
    return "\n".join(out)


def svg_stack(vs: list[tuple[str, dict]]) -> str:
    """Several svg() drawings one above the other, each under a caption."""
    parts, y, width = [], 0, 0
    for caption, v in vs:
        body = svg(v).splitlines()
        vw, vh = (int(x) for x in re.search(r'viewBox="0 0 (\d+) (\d+)"', body[0]).groups())
        cap = caption.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        parts.append(f'<text x="30" y="{y + 22}" font-size="14" font-weight="700">{cap}</text>')
        parts.append(f'<g transform="translate(0 {y + 24})">')
        parts += body[1:-1]
        parts.append("</g>")
        y += vh + 30
        width = max(width, vw)
    return "\n".join([f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {y}" '
                      f'font-family="system-ui,sans-serif" font-size="9">', *parts, "</svg>"])


def routed_length(net: str) -> float:
    """Total track length of a net on the routed CouplerTap board (all branches)."""
    s = (COUPLER / "kicad/CouplerTap.kicad_pcb").read_text()
    pat = (r'\(segment\s*\(start ([-\d.]+) ([-\d.]+)\)\s*\(end ([-\d.]+) ([-\d.]+)\)\s*'
           r'\(width [\d.]+\)\s*\(layer "[^"]+"\)\s*\(net "' + re.escape(net) + r'"\)')
    return round(sum(math.hypot(float(m[2]) - float(m[0]), float(m[3]) - float(m[1]))
                     for m in re.findall(pat, s)), 1)


INLINE_CONFIGS = {
    "as specified (test pads on the bottom)": dict(tp_top=False),
    "test pads on top": dict(tp_top=True),
    "test pads + relay drive on top": dict(tp_top=True, top_groups=("relay drive",)),
    "test pads + supervisor/gates on top": dict(tp_top=True, top_groups=("supervisor+gates",)),
    "test pads + power on top": dict(tp_top=True, top_groups=("power",)),
}
INLINE_DRAWN = (("molex", "as specified (test pads on the bottom)"),
                ("molex", "test pads on top"),
                ("mj56881", "test pads + relay drive on top"))


def main_inline() -> dict:
    out: dict = {"rev_f_reference": {
        "board": [38.4, 25.0], "enclosure_mm": [41.9, 28.9, 22.5], "volume_cm3": 27.2,
        "pin6_manhattan_mm": rev_f_pin6(),
        "pin6_routed_mm": {n: routed_length(n) for n in ("CONS6", "MOT6")}},
        "sweeps": {}}
    drawn = []
    for jack in JACKS:
        for name, cfg in INLINE_CONFIGS.items():
            r = sweep_inline(jack, cfg.get("tp_top", False), cfg.get("top_groups", ()))
            row = {"as drawn (no extra seam)": summarize(r["as drawn (no extra seam)"])
                   or {"packs": False, **inline_demand(jack, **cfg)}}
            row.update({k: summarize(v) for k, v in r.items() if k != "as drawn (no extra seam)"})
            out["sweeps"][f"{jack}: {name}"] = row
            if (jack, name) in INLINE_DRAWN:
                v = r["max fill <= 0.55"]
                drawn.append((f"{JACKS[jack][2]}, {name}: board {v['board'][0]:.1f} x "
                              f"{v['board'][1]:.1f} mm (shortest with every region ≤ 55 %)", v))
    (HERE / "floorplan_inline.svg").write_text(svg_stack(drawn))
    (HERE / "floorplan_inline.json").write_text(json.dumps(out, indent=2) + "\n")
    return out


# --- Compact sweep -------------------------------------------------------------
# Rev F's shape (J1 and J2 back to back on top, U1 under J1), with each part
# change as an independent knob, and the outline searched in 0.1 mm steps for
# the smallest enclosure that packs every ref with every region at or under
# MAX_FILL.  Parts are the routed Rev F set (design.py) unless a knob swaps them.
#
# Placement, per (L, W):
#   top:    J1/J2 with their overhanging pin rows; K1 (relay_side="top-strip")
#           over the seam right beside the jack band; J3 HRO (usb_side="top") at
#           the J1 end, mouth on the y = W edge; a TC2050 (test="tagconnect")
#           first-fit in the strip, its whole courtyard kept clear on the bottom.
#   bottom: U1 under J1 (first fit from x = 0 past any jack pegs); K1
#           (relay_side="bottom") under the seam, centred on the pin rows; J3
#           (usb_side="bottom") first fit along the y = W edge, its plated shell
#           tabs checked against the jacks' copper on top; a TC2030 (usb="pads")
#           first-fit, for a plug through the enclosure floor, with only its
#           three alignment holes kept clear on top.
#   The rest is free space, cut into rectangles.  Each block of parts (the
#   bottom groups, and the ESD / LED / test-pad blocks that sit on top today)
#   gets a slice in proportion to its courtyard area on its side, so blocks on
#   one side come out at the same fill.  Blocks may change side: every
#   assignment is tried, fewest moves first (LEDs off the top cost most).

MAX_FILL = 0.55  # region fill the README treats as routable on 4 layers
JACK_MOUTH_INSET = 0.13  # Rev F: jack courtyard mouth 0.13 inside each board end
JACK_PAD_GAP = 0.4  # Rev F: the two jacks' signal pads face each other 0.4 apart
K1_HEIGHT = 5.6  # G6K estimate in CouplerTap/enclosure/DIMENSIONS.md
COURTYARD_MARGIN = 0.25  # KiCad courtyard past the copper: a K1 courtyard may come EDGE - this from the edge
PIN6_TARGET = 6.0  # mm Manhattan, K1 pad to each jack's pin-6 pad (reported, not enforced)
L_SPAN, W_MAX = 16.0, 40.0  # search range: L_min .. L_min + L_SPAN, W .. W_MAX
COMPACT_JACKS = {"molex": "molex", "short": "mj56881"}
TC2050 = ("Connector", "Tag-Connect_TC2050-IDC-NL_2x05_P1.27mm_Vertical")  # 10 contacts
TC2030 = ("Connector", "Tag-Connect_TC2030-IDC-NL_2x03_P1.27mm_Vertical")  # 6 contacts
TEST_PADS = tuple(f"TP{i}" for i in range(1, 16))
RELAY_LDO = ("U5", "C15", "C16", "R24")  # gone with a 3 V coil run from +3V3
# usb="pads": the receptacle and its CC pull-downs go.  U3, R15/R16, C13/C14
# (DNP) and the VBUS detect (Q2, R29, R30, C11) stay; VBUS, GND, D+, D-, EN
# and IO0 come in on the TC2030.
USB_C_ONLY = ("J3", "R4", "R5")
POWER_REFS = ("F1", "D1", "D3", "C1", "C2", "C3", "U2", "L1", "C6", "C7", "C4", "C5",
              "C12", "R1", "R2", "R3", "R14")
COMPACT_TOP = {"esd": ("D5", "D6", "D7"), "leds": ("LED1", "LED2", "R11", "R12")}
COMPACT_GROUPS = {
    "mcu+usb": tuple(r for r in INLINE_GROUPS["mcu+usb"] if not r.startswith("TP")) + INLINE_USB_STRIPS,
    "relay drive": tuple(r for r in INLINE_GROUPS["relay drive"] if not r.startswith("TP")),
    "supervisor+gates": tuple(r for r in INLINE_GROUPS["supervisor+gates"] if not r.startswith("TP")),
    "power": POWER_REFS,
}
# Cost of moving a block off its home side.  LEDs on the bottom need light
# pipes through the case floor.
MOVE_COST = {"esd": 1, "leds": 3, "test pads": 1}
BASELINE = dict(jack="molex", relay_side="top-strip", usb="hro16", usb_side="top",
                test="pads", power_scale=1.0, power=None, relay_ldo="tps70950")


@dataclass(frozen=True)
class PowerSection:
    """A replacement for the whole power group (POWER_REFS).

    parts: (ref, (lib, footprint)) for a library part, or (ref, (w, h)) for a
    bare courtyard, e.g. a buck module.  Refs may be new.
    """
    label: str
    parts: tuple[tuple[str, tuple], ...]


# Research pick (coordinator, 2026-11-29): TPS62933 at 1.2 MHz with a 2.2 uH
# 2520 inductor.  R3/R14 (EN divider), C12, C3 and C7 go; C24 is the new
# soft-start cap.  F1 becomes an 0805 PTC and D1 a B5819WS.
TPS62933 = PowerSection("TPS62933DRL + 2.2 uH 2520", (
    ("F1", ("Fuse", "Fuse_0805_2012Metric")), ("D1", SOD323), ("D3", SOD123F), ("C1", C1206),
    ("U2", ("Package_TO_SOT_SMD", "SOT-563")), ("L1", ("Inductor_SMD", "L_Sunlord_SWPA252012S")),
    ("C2", C0805), ("C4", C0402), ("C6", C1206), ("C5", C0402), ("C24", C0402),
    ("R1", R0402), ("R2", R0402)))


def _wh(ref: str, fp: tuple | None = None) -> tuple[float, float]:
    if fp is None:
        return courtyard(*fp_of(ref))
    return courtyard(*fp) if isinstance(fp[0], str) else (float(fp[0]), float(fp[1]))


def _rect(p: Part, grow: float = 0.0) -> tuple[float, float, float, float]:
    return p.x - grow, p.y - grow, p.x + p.w + grow, p.y + p.h + grow


def _hits(p: Part, others: list[Part], grow: float = GAP) -> bool:
    a = _rect(p, grow)
    return any(not (a[2] <= b.x + 1e-9 or b.x + b.w <= a[0] + 1e-9
                    or a[3] <= b.y + 1e-9 or b.y + b.h <= a[1] + 1e-9) for b in others)


def free_rects(bounds: tuple[float, float, float, float], obstacles: list[Part],
               min_side: float = 1.0) -> list[tuple[float, float, float, float]]:
    """Free space in bounds, GAP clear of the obstacles, as column rectangles."""
    X0, Y0, X1, Y1 = bounds
    obs = [(max(X0, a), max(Y0, b), min(X1, c), min(Y1, d))
           for a, b, c, d in (_rect(o, GAP) for o in obstacles)]
    obs = [o for o in obs if o[0] < o[2] - 1e-9 and o[1] < o[3] - 1e-9]
    xs = sorted({round(x, 6) for x in (X0, X1, *(o[0] for o in obs), *(o[2] for o in obs))})
    cols: list[list] = []
    for xa, xb in zip(xs, xs[1:]):
        free, cur = [], Y0
        for a, b in sorted((o[1], o[3]) for o in obs if o[0] < xb - 1e-9 and o[2] > xa + 1e-9):
            if a > cur + 1e-9:
                free.append((round(cur, 6), round(a, 6)))
            cur = max(cur, b)
        if Y1 > cur + 1e-9:
            free.append((round(cur, 6), round(Y1, 6)))
        if cols and cols[-1][2] == free:
            cols[-1][1] = xb
        else:
            cols.append([xa, xb, free])
    rects = [(xa, a, xb, b) for xa, xb, free in cols for a, b in free]
    return [r for r in rects if min(r[2] - r[0], r[3] - r[1]) >= min_side]


def _area(r: tuple[float, float, float, float]) -> float:
    return (r[2] - r[0]) * (r[3] - r[1])


def slice_rects(rects: list, needs: dict[str, float]) -> dict[str, list]:
    """Cut rects, in order, into one run per block in proportion to its need.

    Each rectangle is cut across its long side; blocks are GAP apart.
    """
    out: dict[str, list] = {k: [] for k in needs}
    keys = [k for k in needs if needs[k] > 0]
    total, avail = sum(needs[k] for k in keys), sum(_area(r) for r in rects)
    i, pos = 0, None
    for n, k in enumerate(keys):
        left, last = avail * needs[k] / total, n == len(keys) - 1
        while i < len(rects) and (left > 1e-6 or last):
            r = rects[i]
            along_x = r[2] - r[0] >= r[3] - r[1]
            lo, hi = (r[0], r[2]) if along_x else (r[1], r[3])
            short = r[3] - r[1] if along_x else r[2] - r[0]
            pos = lo if pos is None else pos
            if pos >= hi - 1e-6:
                i, pos = i + 1, None
                continue
            take = hi - pos if last else min(hi - pos, left / short)
            if hi - (pos + take) < 1.0:  # don't leave a sliver nobody can use
                take = hi - pos
            out[k].append((pos, r[1], pos + take, r[3]) if along_x else (r[0], pos, r[2], pos + take))
            left -= take * short
            pos += take
        if pos is not None:
            pos += GAP
    return out


def pack_fit(regions: list[tuple[float, float, float, float]], ps: list[Part], stand: bool = False) -> float:
    """pack_many(), but a part that does not fit lying along the shelf is tried
    standing across it.  stand=True tries standing first (two SOD-523s side by
    side in a 2.5 mm jack pocket)."""
    frames = []
    for x0, y0, x1, y1 in regions:
        tr = y1 - y0 > x1 - x0
        fr = (y0, x0, y1, x1) if tr else (x0, y0, x1, y1)
        frames.append((tr, fr, [fr[0], fr[1], 0.0]))
    ps.sort(key=lambda p: -max(p.w, p.h))
    for p in ps:
        done = False
        for tr, (x0, y0, x1, y1), st in frames:
            ways = [(max(p.w, p.h), min(p.w, p.h)), (min(p.w, p.h), max(p.w, p.h))]
            for w, h in ways[::-1] if stand else ways:
                cx, cy, rh = st
                if cx + w > x1 + 1e-9:
                    cx, cy, rh = x0, cy + rh + GAP, 0.0
                if cx + w > x1 + 1e-9 or cy + h > y1 + 1e-9:
                    continue
                p.x, p.y, p.w, p.h = (cy, cx, h, w) if tr else (cx, cy, w, h)
                st[:] = [cx + w + GAP, cy, max(rh, h)]
                done = True
                break
            if done:
                break
        if not done:
            raise SystemExit(f"{p.ref} does not fit in regions {regions}")
    return sum(p.w * p.h for p in ps) / sum((r[2] - r[0]) * (r[3] - r[1]) for r in regions)


def _pad_at(fp: tuple[str, str], pad: str, cx: float, cy: float, deg: float,
            bottom: bool) -> tuple[float, float]:
    p = next(q for q in pads(*fp) if q.num == pad)
    dx, dy = _rot(-p.x if bottom else p.x, p.y, deg)
    return cx + dx, cy + dy


def _compact_parts(knobs: dict) -> tuple[dict[str, list[tuple[str, float, float]]], set[str]]:
    """(blocks of (ref, w, h), refs removed from Rev F) for these knobs."""
    blocks: dict[str, list[tuple[str, float, float]]] = {}
    removed: set[str] = set()
    if knobs["relay_ldo"] == "none":
        removed |= set(RELAY_LDO)
    if knobs["usb"] == "pads":
        removed |= set(USB_C_ONLY)
    for name, refs in COMPACT_TOP.items():
        blocks[name] = [(r, *_wh(r)) for r in refs]
    if knobs["test"] == "pads":
        blocks["test pads"] = [(r, *_wh(r)) for r in TEST_PADS]
    for name, refs in COMPACT_GROUPS.items():
        if name == "power" and knobs["power"] is not None:
            removed |= set(refs)
            spec = [(r, *_wh(r, fp)) for r, fp in knobs["power"].parts]
        else:
            spec = [(r, *_wh(r)) for r in refs if r not in removed]
        if name == "power":
            k = math.sqrt(knobs["power_scale"])
            spec = [(r, w * k, h * k) for r, w, h in spec]
        blocks[name] = spec
    return blocks, removed


def layout_compact(L: float, W: float, jack: str = "molex", relay_side: str = "top-strip",
                   usb: str = "hro16", usb_side: str = "top", test: str = "pads",
                   power_scale: float = 1.0, power: PowerSection | None = None,
                   relay_ldo: str = "tps70950", pegs: str = "block") -> dict:
    """One outline.  Raises SystemExit if anything does not fit at <= MAX_FILL.

    jack: "molex" (44144-0003) or "short" (MJ56881-B011).
    relay_side: "top-strip" or "bottom".  usb: "hro16" (J3 as on Rev F) or
    "pads" (J3, R4, R5 go; a TC2030-NL "TC2" on the bottom carries VBUS, GND,
    D+, D-, EN, IO0).  usb_side: where an HRO J3 goes.
    test: "pads" (TP1-TP15) or "tagconnect" (one TC2050-NL, informational: it
    has 10 contacts for 15 nets).  power_scale: courtyard area factor on the
    power group (each side scaled by its square root).  power: a PowerSection
    that replaces the power group.  relay_ldo: "tps70950" or "none".
    pegs: "block" (MJ56881 peg holes keep U1 off them) or "ignore".
    """
    knobs = dict(jack=jack, relay_side=relay_side, usb=usb, usb_side=usb_side, test=test,
                 power_scale=power_scale, power=power, relay_ldo=relay_ldo)
    g = jack_geom(COMPACT_JACKS[jack])
    jw, yc = 2 * g.half_w, EDGE + g.half_w
    pin_h = 2 * g.row_half
    top: dict[str, list[Part]] = {"fixed": []}
    bot: dict[str, list[Part]] = {"fixed": []}
    T, B = top["fixed"], bot["fixed"]
    inner = (EDGE, EDGE, L - EDGE, W - EDGE)

    def inside(p: Part) -> bool:
        return p.x >= -1e-9 and p.y >= -1e-9 and p.x + p.w <= L + 1e-9 and p.y + p.h <= W + 1e-9

    # Top: the jacks (KiCad 270 / 90, as on Rev F) and their pin rows.
    x1 = JACK_MOUTH_INSET + g.mouth
    x2 = L - JACK_MOUTH_INSET - g.mouth
    at = {"J1": (x1, yc, 270), "J2": (x2, yc, 90)}
    T += [Part("J1 CONSOLE", g.body, jw, JACK_MOUTH_INSET, EDGE, g.label),
          Part("J1 pins", g.depth - g.body, pin_h, JACK_MOUTH_INSET + g.body, yc - g.row_half),
          Part("J2 MOTOR", g.body, jw, L - JACK_MOUTH_INSET - g.body, EDGE, g.label),
          Part("J2 pins", g.depth - g.body, pin_h, L - JACK_MOUTH_INSET - g.depth, yc - g.row_half)]
    if T[1].x + T[1].w + JACK_PAD_GAP > T[3].x + 1e-9:
        raise SystemExit("jacks overlap")
    jack_pads = []  # jack copper on top, for the J3-on-bottom tab check
    for name in ("J1", "J2"):
        X, Y, deg = at[name]
        for p in pads(*JACKS[COMPACT_JACKS[jack]][:2]):
            dx, dy = _rot(p.x, p.y, deg)
            w, h = (p.h, p.w) if deg % 180 else (p.w, p.h)
            jack_pads.append(Part(f"{name} pad", w, h, X + dx - w / 2, Y + dy - h / 2))
            if p.kind != "smd" and pegs == "block":
                B.append(Part(f"{name} peg", w, h, X + dx - w / 2, Y + dy - h / 2))

    kfp = fp_of("K1")
    kw, kh = courtyard(*kfp)
    j1p6 = _pad_at(JACKS[COMPACT_JACKS[jack]][:2], "6", *at["J1"], False)
    j2p6 = _pad_at(JACKS[COMPACT_JACKS[jack]][:2], "6", *at["J2"], False)

    def k1_best(cands: list[tuple[float, float, float]], bottom: bool, avoid: list[Part]):
        """Best K1 (Part, pin6 dict) over candidate (cx, cy, deg); None if none fit."""
        best = None
        for cx, cy, deg in cands:
            w, h = (kh, kw) if deg % 180 else (kw, kh)
            p = Part("K1 G6K", w, h, cx - w / 2, cy - h / 2, "relay")
            m = EDGE - COURTYARD_MARGIN
            if not (p.x >= m and p.y >= m and p.x + p.w <= L - m and p.y + p.h <= W - m) or _hits(p, avoid):
                continue
            d = {"CONS6 J1.6-K1.2": manhattan(j1p6, _pad_at(kfp, "2", cx, cy, deg, bottom)),
                 "MOT6 J2.6-K1.3": manhattan(j2p6, _pad_at(kfp, "3", cx, cy, deg, bottom))}
            if best is None or max(d.values()) < max(best[1].values()):
                best = (p, d)
        return best

    if relay_side == "top-strip":  # beside the jack band, over the seam (Rev F: 270)
        cy = EDGE + jw + GAP + kw / 2
        k = k1_best([(L / 2, cy, 90), (L / 2, cy, 270)], False, T)
        if k is None:
            raise SystemExit("K1 does not fit in the strip")
        T.append(k[0])
    if usb == "hro16" and usb_side == "top":
        fab, cy3 = bbox(*fp_of("J3"), layer="Fab"), bbox(*fp_of("J3"))
        d3, j3w = fab[3] - cy3[1], courtyard(*fp_of("J3"))[0]
        j3 = Part("J3 USB-C", j3w, d3, EDGE, W - d3, "HRO, mouth on the long edge")
        if _hits(j3, T):
            raise SystemExit("J3 does not fit in the strip")
        T.append(j3)
        for t in (p for p in pads(*fp_of("J3")) if p.kind != "smd"):  # shell tabs and pegs
            B.append(Part("J3 tab", t.w, t.h, j3.x + j3w / 2 + t.x - t.w / 2,
                          W - fab[3] + t.y - t.h / 2))

    # Bottom: U1 under J1, first fit past any pegs.
    u1w, u1h = courtyard(*fp_of("U1"))
    u1 = Part("U1 S3-MINI-1U", u1w, u1h, 0.0, 0.0, "W.FL to an antenna on the lid")
    while _hits(u1, B):
        u1.x = round(u1.x + 0.1, 1)
    if not inside(u1):
        raise SystemExit("U1 does not fit")
    B.append(u1)
    if relay_side == "bottom":  # under the seam, on the pin rows
        cands = []
        for deg in (0, 90, 180, 270):
            w, h = (kh, kw) if deg % 180 else (kw, kh)
            cy = min(max(yc, EDGE + h / 2), W - EDGE - h / 2)
            cx0 = max(L / 2, u1.x + u1.w + GAP + w / 2)
            cands += [(cx0 + i / 10, cy, deg) for i in range(0, 80)]
        k = k1_best(cands, True, B)
        if k is None:
            raise SystemExit("K1 does not fit on the bottom")
        B.append(k[0])
    j3_tab_gap = None
    if usb == "hro16" and usb_side == "bottom":
        fab, cy3 = bbox(*fp_of("J3"), layer="Fab"), bbox(*fp_of("J3"))
        d3, j3w = fab[3] - cy3[1], courtyard(*fp_of("J3"))[0]
        for i in range(int((L - j3w) * 10)):
            j3 = Part("J3 USB-C", j3w, d3, EDGE + i / 10, W - d3, "HRO on the bottom, long edge")
            if j3.x + j3.w > L - EDGE or _hits(j3, B):
                continue
            tabs = [Part("J3 tab", t.w, t.h, j3.x + j3w / 2 - t.x - t.w / 2, W - fab[3] + t.y - t.h / 2)
                    for t in pads(*fp_of("J3")) if t.kind != "smd"]
            gaps = [math.hypot(max(0, max(a.x, b.x) - min(a.x + a.w, b.x + b.w)),
                               max(0, max(a.y, b.y) - min(a.y + a.h, b.y + b.h)))
                    for a in tabs for b in jack_pads]
            others = [p for p in T if not p.ref.startswith(("J1", "J2"))]
            if min(gaps) < 0.28 or any(_hits(t, others) for t in tabs):
                continue  # 0.28: JLC plated hole to copper
            B.append(j3)
            T.extend(tabs)
            j3_tab_gap = round(min(gaps), 2)
            break
        else:
            raise SystemExit("J3 does not fit on the bottom")

    # TC2050 (test=tagconnect): in the top strip, its whole courtyard kept clear
    # on the bottom.
    if test == "tagconnect":
        tw, th = courtyard(*TC2050)
        placed = False
        for w, h in ((tw, th), (th, tw)):
            for y in (W - EDGE - h, EDGE + jw + GAP):
                for i in range(int((L - 2 * EDGE - w) * 10) + 1):
                    p = Part("TC1 Tag-Connect", w, h, L - EDGE - w - i / 10, y, "TC2050-NL for TP1-TP15")
                    if (p.y >= EDGE - 1e-9 and p.y + h <= W - EDGE + 1e-9 and p.x >= EDGE - 1e-9
                            and not _hits(p, T) and not _hits(p, B)):
                        T.append(p)
                        B.append(Part("TC1 keepout", w, h, p.x, p.y))
                        placed = True
                        break
                if placed:
                    break
            if placed:
                break
        if not placed:
            raise SystemExit("TC1 Tag-Connect does not fit")
    # TC2 (usb=pads): TC2030-NL on the bottom, reached by the plug through an
    # ~8 mm hole in the enclosure floor.  Only its three alignment holes need
    # the top clear above them.
    if usb == "pads":
        tw, th = courtyard(*TC2030)
        holes = [q for q in pads(*TC2030) if q.kind == "np_thru_hole"]
        placed = False
        for r in free_rects(inner, B, min(tw, th)):
            for w, h, deg in ((tw, th, 0), (th, tw, 90)):
                if w > r[2] - r[0] + 1e-9 or h > r[3] - r[1] + 1e-9:
                    continue
                for x, y in ((r[0], r[1]), (r[2] - w, r[1]), (r[0], r[3] - h), (r[2] - w, r[3] - h)):
                    p = Part("TC2 Tag-Connect", w, h, x, y, "USB + EN/IO0 over TC2030-NL, floor access")
                    hs = []
                    for q in holes:
                        dx, dy = _rot(-q.x, q.y, deg)
                        hs.append(Part("TC2 hole", q.w, q.h, x + w / 2 + dx - q.w / 2, y + h / 2 + dy - q.h / 2))
                    if not any(_hits(q, T) for q in hs):
                        B.append(p)
                        T.extend(hs)
                        placed = True
                        break
                if placed:
                    break
            if placed:
                break
        if not placed:
            raise SystemExit("TC2 Tag-Connect does not fit")

    # Movable blocks into the free space.
    blocks, removed = _compact_parts(knobs)
    home = {k: ("top" if k in COMPACT_TOP or k == "test pads" else "bottom") for k in blocks}
    rects = {"top": sorted(free_rects(inner, T), key=_area),
             "bottom": sorted(free_rects(inner, B), key=lambda r: (r[0], r[1]))}
    avail = {s: sum(_area(r) for r in rs) for s, rs in rects.items()}
    need = {k: sum(w * h for _, w, h in v) for k, v in blocks.items()}
    names = list(blocks)
    cands = []
    for mask in range(1 << len(names)):
        moved = [n for i, n in enumerate(names) if mask >> i & 1]
        side = {n: ({"top": "bottom", "bottom": "top"}[home[n]] if n in moved else home[n]) for n in names}
        fill = {s: sum(need[n] for n in names if side[n] == s) / max(avail[s], 1e-9) for s in ("top", "bottom")}
        if max(fill.values()) <= MAX_FILL:
            cost = sum(MOVE_COST.get(n, 1) for n in moved)
            cands.append((cost, max(fill.values()), side))
    cands.sort(key=lambda c: (c[0], c[1]))
    for _, _, side in cands[:8]:
        fills: dict[str, float] = {}
        try:
            placed_blocks = {"top": {}, "bottom": {}}
            for s in ("top", "bottom"):
                order = [n for n in names if side[n] == s]
                cut = slice_rects(rects[s], {n: need[n] for n in order})
                for n in order:
                    if not cut[n]:
                        raise SystemExit(f"{n}: no room")
                    for stand in (False, True):
                        ps = [Part(r, w, h) for r, w, h in blocks[n]]
                        try:
                            fills[f"{s} {n}"] = pack_fit(cut[n], ps, stand)
                            break
                        except SystemExit:
                            if stand:
                                raise
                    placed_blocks[s][n] = ps
        except SystemExit:
            continue
        if max(fills.values()) > MAX_FILL:
            continue
        top.update(placed_blocks["top"])
        bot.update(placed_blocks["bottom"])
        break
    else:
        raise SystemExit("blocks do not pack")

    # Every Rev F ref exactly once, minus what the knobs remove, plus what they add.
    design, _ = rev_f()
    expect = set(design.COMPONENTS) - removed
    if usb == "pads":
        expect |= {"TC2"}
    if test == "tagconnect":
        expect = (expect - set(TEST_PADS)) | {"TC1"}
    if power is not None:
        expect |= {r for r, _ in power.parts}
    skip = ("pins", "peg", "tab", "pad", "keepout", "hole")
    real = [p.ref.split()[0] for gs in (top, bot) for grp in gs.values() for p in grp
            if p.ref.split()[-1] not in skip]
    assert sorted(real) == sorted(expect), set(real) ^ expect
    for s, gs in (("top", top), ("bottom", bot)):
        flat = [p for grp in gs.values() for p in grp]
        for i, a in enumerate(flat):
            assert inside(a), (s, a)
            for b in flat[i + 1:]:
                pair = sorted((a.ref, b.ref), key=lambda r: r.endswith("tab"))
                if not (pair[1].endswith("tab") and pair[0].startswith(("J1", "J2"))):
                    assert not overlap(a, b), (s, a.ref, b.ref)  # tabs may sit under a jack body

    below = max(BELOW, K1_HEIGHT if relay_side == "bottom" else 0.0)
    stack = {"jack above board": g.height, "board": BOARD_T, "below board": below}
    enclosure = (round(L + 2 * WALL, 1), round(W + 2 * WALL + 0.8, 1),
                 round(sum(stack.values()) + 2 * WALL + 0.5, 1))
    pin6 = k[1]
    flags = []
    if j3_tab_gap is not None and any(_hits(t, [q for q in T if q.ref.startswith(("J1 C", "J2 M"))], 0)
                                      for t in T if t.ref == "J3 tab"):
        flags.append("J3 shell tabs come up under a jack body")
    if jack == "short":
        flags.append("MJ56881 pegs " + ("keep U1 off them" if pegs == "block" else
                                        "land over U1 (peg length undimensioned)"))
    if test == "tagconnect":
        flags.append("informational: TC2050 has 10 contacts for 15 test nets")
    if relay_side == "bottom":
        flags.append(f"K1 on the bottom: below-board budget {below} mm")
    on_top = sorted(n for n in names if side[n] == "top")
    if "leds" not in on_top:
        flags.append("LEDs on the bottom (light pipe through the floor)")
    if usb == "pads":
        flags.append("TC2030 on the bottom: plug through an ~8 mm floor hole")
    return {"name": "compact", "knobs": {**knobs, "power": power.label if power else None, "pegs": pegs},
            "board": (L, W), "fills": fills, "max_fill": max(fills.values()),
            "blocks_on_top": on_top, "pin6_manhattan_mm": pin6,
            "pin6_within_target": max(pin6.values()) <= PIN6_TARGET,
            "j3_tab_to_jack_copper_mm": j3_tab_gap, "flags": flags,
            "parts_placed": len(real), "stack_mm": stack, "enclosure_mm": enclosure,
            "volume_cm3": round(enclosure[0] * enclosure[1] * enclosure[2] / 1000, 2),
            "top": top, "bottom": bot}


def try_compact(L: float, W: float, **knobs) -> dict | None:
    try:
        return layout_compact(round(L, 1), round(W, 1), **knobs)
    except SystemExit:
        return None


def variant_compact(**knobs) -> dict | None:
    """Smallest-volume outline (0.1 mm grid) that packs for these knobs.

    L runs up from the jacks' minimum; for each L the smallest W is found by
    bisection (fit is taken to be monotonic in W, and W never needs to grow as
    L grows), then the winner is re-checked 1 mm downward in W.
    """
    k = {**BASELINE, **knobs}
    g = jack_geom(COMPACT_JACKS[k["jack"]])
    l0 = math.ceil((2 * (JACK_MOUTH_INSET + g.depth) + JACK_PAD_GAP) * 10 - 1e-6)
    w0 = math.ceil((2 * g.half_w + 2 * EDGE) * 10 - 1e-6)
    h = g.height + BOARD_T + max(BELOW, K1_HEIGHT if k["relay_side"] == "bottom" else 0) + 2 * WALL + 0.5

    def vol(li: int, wi: int) -> float:
        return (li / 10 + 2 * WALL) * (wi / 10 + 2 * WALL + 0.8) * h

    best, hi = None, int(W_MAX * 10)
    for li in range(l0, l0 + int(L_SPAN * 10) + 1):
        if best and vol(li, w0) >= vol(*best[:2]):
            break
        top_fit = try_compact(li / 10, hi / 10, **k)
        if top_fit is None:
            continue
        lo_i, hi_i, fit = w0 - 1, hi, top_fit
        while hi_i - lo_i > 1:
            mid = (lo_i + hi_i) // 2
            v = try_compact(li / 10, mid / 10, **k)
            if v:
                hi_i, fit = mid, v
            else:
                lo_i = mid
        hi = hi_i
        if best is None or vol(li, hi_i) < vol(*best[:2]):
            best = (li, hi_i, fit)
    if best is None:
        return None
    li, wi, fit = best
    for d in range(1, 11):  # guard against a non-monotonic dip just below
        v = try_compact(li / 10, (wi - d) / 10, **k)
        if v:
            fit = v
    return fit


def summarize_compact(v: dict | None) -> dict | None:
    if v is None:
        return None
    keys = ("knobs", "board", "enclosure_mm", "volume_cm3", "max_fill", "blocks_on_top",
            "pin6_manhattan_mm", "pin6_within_target", "j3_tab_to_jack_copper_mm", "flags",
            "parts_placed", "stack_mm")
    s = {k: v[k] for k in keys}
    s["fills"] = {k: round(x, 2) for k, x in v["fills"].items()}
    s["max_fill"] = round(v["max_fill"], 2)
    return s


SWEEP = {
    "jack": ("molex", "short"),
    "relay_side": ("top-strip", "bottom"),
    "usb": (("hro16", "top"), ("hro16", "bottom"), ("pads", "top")),
    "test": ("pads", "tagconnect"),
    "power_scale": (1.0, 0.7, 0.5, 0.35),
    "relay_ldo": ("tps70950", "none"),
}


def _knob_rows() -> list[dict]:
    import itertools
    rows = []
    for jack, rs, (usb, us), test, ps, ldo in itertools.product(*SWEEP.values()):
        rows.append(dict(jack=jack, relay_side=rs, usb=usb, usb_side=us, test=test,
                         power_scale=ps, relay_ldo=ldo))
    return rows


def _changes(k: dict) -> list[str]:
    out = []
    for key in ("jack", "relay_side", "usb", "usb_side", "test", "relay_ldo"):
        if k.get(key) != BASELINE[key] and not (key == "usb_side" and k.get("usb") == "pads"):
            out.append(f"{key}={k[key]}")
    if k.get("pegs", "block") != "block":
        out.append(f"pegs={k['pegs']}")
    if k.get("power") is not None:
        out.append(f"power={k['power'].label if isinstance(k['power'], PowerSection) else k['power']}")
    elif k.get("power_scale", 1.0) != 1.0:
        out.append(f"power_scale={k['power_scale']}")
    return out


def _row(k: dict, v: dict | None) -> dict:
    s = summarize_compact(v) or {"fits": False}
    return {"changes": _changes(k) or ["(baseline)"], **s}


def _md(rows: list[dict]) -> list[str]:
    out = ["| Changes from today | Board L x W | Enclosure L x W x H | cm³ | Max fill | K1 to pin 6 (CONS/MOT) | Top blocks | Flags |",
           "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if "board" not in r:
            out.append(f"| {', '.join(r['changes'])} | no fit | | | | | | |")
            continue
        p = r["pin6_manhattan_mm"]
        out.append(f"| {', '.join(r['changes'])} | {r['board'][0]:.1f} x {r['board'][1]:.1f} | "
                   f"{' x '.join(f'{x:.1f}' for x in r['enclosure_mm'])} | {r['volume_cm3']:.1f} | "
                   f"{r['max_fill']:.2f} | {p['CONS6 J1.6-K1.2']:.1f} / {p['MOT6 J2.6-K1.3']:.1f} | "
                   f"{', '.join(r['blocks_on_top']) or '-'} | {'; '.join(r['flags'])} |")
    return out


def main_compact() -> dict:
    import time
    t0 = time.time()
    base = variant_compact(**BASELINE)
    sweep = []
    for k in _knob_rows():
        sweep.append((k, variant_compact(**k)))
    buildable = [(k, v) for k, v in sweep if v and k["test"] == "pads"]
    vb = base["volume_cm3"]

    # Pareto front over (volume, number of knob changes), buildable rows only.
    front = []
    for k, v in sorted(buildable, key=lambda kv: (len(_changes(kv[0])), kv[1]["volume_cm3"])):
        if not front or v["volume_cm3"] < front[-1][1]["volume_cm3"] - 1e-9:
            front.append((k, v))

    # Each knob changed alone from today.
    single = []
    for key, values in SWEEP.items():
        for val in values:
            k = dict(BASELINE)
            if key == "usb":
                k["usb"], k["usb_side"] = val
            else:
                k[key] = val
            if _changes(k):
                v = next((v for kk, v in sweep if all(kk.get(x) == k.get(x) for x in kk)), None)
                single.append((k, v))
    single.sort(key=lambda kv: kv[1]["volume_cm3"] if kv[1] else 1e9)

    # The researched part set: TPS62933 power, no relay LDO, no USB-C (TC2030
    # on the bottom, user decision 2026-11-29), test pads kept.
    realistic = []
    for jack in ("molex", "short"):
        for rs in ("top-strip", "bottom"):
            for pg in (("block", "ignore") if jack == "short" else ("block",)):
                k = dict(BASELINE, jack=jack, relay_side=rs, usb="pads",
                         power=TPS62933, relay_ldo="none", pegs=pg)
                realistic.append((k, variant_compact(**k)))
    real_ok = sorted([kv for kv in realistic if kv[1]], key=lambda kv: kv[1]["volume_cm3"])
    real_molex = [kv for kv in real_ok if kv[0]["jack"] == "molex"]

    best = sorted(buildable, key=lambda kv: kv[1]["volume_cm3"])
    drawn = [("Today's parts under the compact rules", base),
             (f"Smallest in the knob sweep: {', '.join(_changes(best[0][0]))}", best[0][1])]
    if real_molex:
        drawn.append((f"Realistic (TPS62933, no relay LDO), Molex: {', '.join(_changes(real_molex[0][0]))}",
                      real_molex[0][1]))
    drawn = [(f"{c}: board {v['board'][0]:.1f} x {v['board'][1]:.1f}, {v['volume_cm3']:.1f} cm³", v)
             for c, v in drawn]
    (HERE / "floorplan_compact.svg").write_text(svg_stack(drawn))

    tps_area = sum(w * h for _, w, h in _compact_parts(dict(BASELINE, power=TPS62933))[0]["power"])
    rev_area = sum(w * h for _, w, h in _compact_parts(BASELINE)[0]["power"])
    out = {"rules": {"MAX_FILL": MAX_FILL, "GAP": GAP, "EDGE": EDGE, "WALL": WALL, "BELOW": BELOW,
                     "K1_HEIGHT": K1_HEIGHT, "JACK_MOUTH_INSET": JACK_MOUTH_INSET,
                     "JACK_PAD_GAP": JACK_PAD_GAP, "PIN6_TARGET": PIN6_TARGET},
           "rev_f_reference": {"board": [38.4, 25.0], "enclosure_mm": [41.94, 28.87, 22.5],
                               "pin6_manhattan_mm": rev_f_pin6()},
           "power_courtyard_mm2": {"rev_f": round(rev_area, 1), "tps62933": round(tps_area, 1)},
           "baseline": _row(BASELINE, base),
           "sweep": [_row(k, v) | {"knobs": {**k, "power": None}} for k, v in sweep],
           "pareto_front": [_row(k, v) for k, v in front],
           "single_knob": [_row(k, v) | {"delta_cm3": round(v["volume_cm3"] - vb, 2) if v else None}
                           for k, v in single],
           "realistic": [_row(k, v) for k, v in realistic],
           "seconds": round(time.time() - t0, 1)}
    (HERE / "floorplan_compact.json").write_text(json.dumps(out, indent=2) + "\n")

    print(f"compact sweep: {len(sweep)} knob sets in {out['seconds']} s, MAX_FILL {MAX_FILL}")
    print(f"power group courtyard: Rev F {out['power_courtyard_mm2']['rev_f']} mm², "
          f"TPS62933 set {out['power_courtyard_mm2']['tps62933']} mm²")
    print("\n## Today under the compact rules")
    print("\n".join(_md([out["baseline"]])))
    print("\n## Each knob alone (delta vs today)")
    print("\n".join(_md([_row(k, v) for k, v in single])))
    print("\n## Pareto front (volume vs number of changes; test pads kept)")
    print("\n".join(_md(out["pareto_front"])))
    print("\n## Realistic part set")
    print("\n".join(_md(sorted(out["realistic"], key=lambda r: r.get("volume_cm3", 1e9)))))
    print("\n## Full sweep (sorted by volume)")
    print("\n".join(_md(sorted([_row(k, v) for k, v in sweep], key=lambda r: r.get("volume_cm3", 1e9)))))
    return out


# --- Stacked two-board variant -------------------------------------------------
# Two jack-wide boards, one above the other.  Board A: J1/J2 back to back on
# top and nothing beside them; U1 (under J1), K1 (beside it, at the pin-6 pads)
# and the A half of a board-to-board connector on its bottom.  Board B, parallel
# below: everything else on both sides, the B half of the connector on its top
# and the TC2030 on its bottom, facing a hole in the enclosure floor.
#
# Base config (user, 2026-11-29): jack="short" with the MJ56881 pegs allowed
# over U1 (they reach 0.8 mm into the 1.6 mm board, per HanRun's 3D model),
# usb="pads", TPS62933 power, K1 G6K-2F-Y DC5 with the TPS70950 relay LDO kept,
# every safety part kept.
#
# One plan frame for all four faces: x along the board from J1's mouth end, y
# across, seen from above (bottom faces seen through the board, as svg() draws
# them).  z = 0 at B's bottom face.

@dataclass(frozen=True)
class BTB:
    """Board-to-board connector pair.  Courtyards are (long side, across the rows)."""
    label: str
    a_w: float  # half on A's bottom
    a_h: float
    b_w: float  # half on B's top
    b_h: float
    a_t: float  # body height of each half (for the 3D frame)
    b_t: float
    stack: float  # mated height = A's bottom face to B's top face = the board gap
    pins: int


# Coordinator research, 2026-11-29: Hong Cheng 1.27 mm dual-row SMD pair, no
# alignment features.  Courtyard = pad span or body, + 0.25 mm each side:
# female pads span 6.0 across the rows, body ~13.1 long; male pads span 6.5,
# ~13.0 long.  The 4.3 mm female goes on A, the male (1.5 mm body + 4.0 mm pins)
# on B.  Mated stack 5.8 mm +/- 0.3.  1 A per pin.
BTB_HC_2X10 = BTB("Hong Cheng HC-PM127-4.3H-2x10PS (C27985222) on A + HC-PZ127-7.2L-2x10PS "
                  "(C41375929) on B", 13.6, 6.5, 13.5, 7.0, 4.3, 1.5, 5.8, 20)
BTB_HC_2X8 = BTB("Hong Cheng 2x8: female C41376129 on A + male C41376040 on B (length scaled "
                 "from the 2x10 by 2 x 1.27 mm)", 11.1, 6.5, 11.0, 7.0, 4.3, 1.5, 5.8, 16)
BTB_PLACEHOLDER = BTB("2x10 1.27 mm SMD header + socket (placeholder)", 13.5, 4.0, 13.5, 4.0, 3.0, 3.0, 6.0, 20)
BTB_DEFAULT = BTB_HC_2X10


@dataclass(frozen=True)
class Mount:
    """Mounting holes.  mode: "both" (one M2 standoff through A and B at the same
    xy, keepout on all four faces), "b-only" (B screwed to enclosure bosses at
    its ends; A held by the connector and its jacks in the end-wall cutouts) or
    "none"."""
    mode: str
    hole: float = 2.2
    keepout: float = 4.5


MOUNT_HEAD_H = 1.6  # M2 pan head above B's top, for mode "b-only"
STACK_KNOBS = dict(BASELINE, jack="short", usb="pads", power=TPS62933, relay_ldo="tps70950")
K1_BODY_H = 5.2  # G6K-2F-Y body (Omron datasheet; DIMENSIONS.md carries a 5.6 estimate)
U1_ASSY_H = BELOW  # 2.4 mm module + W.FL plug and cable bend, the single-board budget, over all of U1
STACK_CLEAR = 0.3  # between a part and the face (or part) opposite it across the gap
NPTH_COPPER = 0.3  # peg hole edge to K1 pad copper
FLOOR_HOLE_R = 4.0  # ~8 mm enclosure floor hole for the TC2030 plug
WALL_GAP_W = 0.4  # case inner wall to board edge across the width (the +0.8 in W)
# Extra pins beyond one per crossing net (1 A per pin).  +8V (< 0.5 A) and
# +3V3 (module RF peaks) get a second pin; GND gets two more as signal returns.
EXTRA_PINS = {"+8V_RAW": 1, "GND": 2, "+3V3": 1}
# Nominal package heights (typical datasheet values, not per MPN).
PART_HEIGHT = {
    "R_0402_1005Metric": 0.35, "C_0402_1005Metric": 0.5, "LED_0402_1005Metric": 0.45,
    "C_0603_1608Metric": 0.8, "C_0805_2012Metric": 1.25, "C_1206_3216Metric": 1.6,
    "Fuse_0805_2012Metric": 1.0, "D_SOD-523": 0.7, "D_SOD-323": 1.0, "D_SOD-123F": 1.1,
    "SOT-23": 1.15, "SOT-23-5": 1.15, "SOT-23-6": 1.15, "SOT-323_SC-70": 1.0,
    "SOT-353_SC-70-5": 1.0, "SOT-563": 0.6, "SOT-666": 0.6, "VSSOP-8_2.3x2mm_P0.5mm": 1.0,
    "L_Sunlord_SWPA252012S": 1.2, "TestPoint_Pad_1.0x1.0mm": 0.05,
    "Tag-Connect_TC2030-IDC-NL_2x03_P1.27mm_Vertical": 0.05,
    "USB_C_Receptacle_HRO_TYPE-C-31-M-12": 3.26,
}
# Parts that may move from B up to A, tried in this order (each kept only if it
# fits at <= MAX_FILL and does not raise the interconnect count), with the face
# of A tried first.  The first two are the brief's (pin ESD and series R).
# R6 rides with U7 + TP11: alone on A it would add TX_BUF to the crossing nets.
STACK_A_GROUPS = (
    ("pin ESD", ("D5", "D6", "D7"), "top"),  # at the jack pins
    ("RX series", ("R7", "R8"), "bottom"),
    ("UART test pads", ("TP1", "TP2"), "top"),
    ("K1 NC feedback", ("R25", "TP12"), "bottom"),
    ("K1 NO feedback", ("R26", "TP13"), "bottom"),
    ("TX buffer", ("R6", "U7", "TP11"), "bottom"),
    ("U1 decoupling", ("C8", "C9"), "bottom"),  # no pin saving: +3V3 crosses anyway
    ("EN RC", ("C10", "R13"), "bottom"),  # no pin saving: EN goes to TC2 on B anyway
    ("coil flyback", ("D4",), "bottom"),  # no pin saving: shortens the flyback loop
)
TC2_NETS = ("VBUS", "USB_DP", "USB_DN", "EN", "IO0", "GND")
STACK_SKIP = ("pins", "peg", "hole", "shadow", "keepout")


def _stack_fp(ref: str, knobs: dict) -> tuple[str, str]:
    if ref == "TC2":
        return TC2030
    if knobs.get("power") is not None:
        for r, fp in knobs["power"].parts:
            if r == ref and isinstance(fp[0], str):
                return fp
    return fp_of(ref)


def _height(ref: str, knobs: dict) -> float:
    return PART_HEIGHT[_stack_fp(ref, knobs)[1]]


def stack_nets(knobs: dict) -> dict[str, set[str]]:
    """Rev F nets as sets of refs, for the stacked part set.

    Refs the knobs remove leave their nets; TC2 joins VBUS, D+, D-, EN, IO0 and
    GND in J3's place.  The TPS62933 section reuses Rev F's power refs on Rev F's
    power nets (C24 joins GND); all of it sits on B, so this approximation does
    not change which nets cross.
    """
    design, _ = rev_f()
    _, removed = _compact_parts(knobs)
    kept = set(design.COMPONENTS) - removed
    if knobs.get("power") is not None:
        kept |= {r for r, _ in knobs["power"].parts}
    nets = {n: {r for r, _ in m if r in kept} for n, m in design.NETS.items()}
    for n in TC2_NETS:
        nets[n].add("TC2")
    if "C24" in kept:
        nets["GND"].add("C24")
    return {n: m for n, m in nets.items() if len(m) > 1}


def crossing(nets: dict[str, set[str]], on_a: set[str]) -> list[str]:
    """Nets with pads on both boards."""
    return sorted(n for n, m in nets.items() if m & on_a and m - on_a)


def btb_pins(cross: list[str]) -> dict[str, int]:
    pins = {n: 1 for n in cross}
    for n, k in EXTRA_PINS.items():
        if n in pins:
            pins[n] += k
    return pins


def _keepout(name: str, cx: float, cy: float, d: float, n: int = 6) -> list[Part]:
    """A round keepout as 2n disjoint horizontal slabs that cover the circle."""
    r, out = d / 2, []
    for i in range(n):
        y0, y1 = r * i / n, r * (i + 1) / n
        hw = math.sqrt(r * r - y0 * y0)
        out += [Part(name, 2 * hw, y1 - y0, cx - hw, cy + y0), Part(name, 2 * hw, y1 - y0, cx - hw, cy - y1)]
    return out


def _faces_ok(faces: dict[str, list[Part]], bounds: dict[str, tuple], allowed) -> None:
    for face, flat in faces.items():
        x0, y0, x1, y1 = bounds[face]
        for i, a in enumerate(flat):
            assert a.x >= x0 - 1e-9 and a.y >= y0 - 1e-9 and a.x + a.w <= x1 + 1e-9 \
                and a.y + a.h <= y1 + 1e-9, (face, a)
            for b in flat[i + 1:]:
                if not allowed(a.ref, b.ref):
                    assert not overlap(a, b), (face, a.ref, b.ref)


def _pack_groups(groups: dict[str, tuple[tuple[str, ...], str]], rects: dict[str, list],
                 wh: dict[str, tuple[float, float]]) -> dict | None:
    """Pack the groups' parts face by face into that face's free rects, or None."""
    out = {}
    for face in ("top", "bottom"):
        refs = [r for refs, f in groups.values() if f == face for r in refs]
        if not refs:
            out[face] = (0.0, [])
            continue
        if not rects[face]:
            return None
        fill = None
        for stand in (False, True):
            ps = [Part(r, *wh[r]) for r in refs]
            try:
                fill = pack_fit(rects[face], ps, stand)
                break
            except SystemExit:
                fill = None
        if fill is None or fill > MAX_FILL:
            return None
        out[face] = (fill, ps)
    return out


def layout_stack(LA: float, W: float, LB: float | None = None, btb: BTB = BTB_DEFAULT,
                 mount: Mount = Mount("both"), knobs: dict | None = None, k1_evals: int = 120) -> dict:
    """One stacked outline.  Raises SystemExit if anything does not fit.

    LA, W: board A (B has the same width).  LB: board B's length (default LA);
    a shorter B sits under the end of A that holds the connector.
    """
    knobs = dict(STACK_KNOBS if knobs is None else knobs)
    LB = LA if LB is None else LB
    g = jack_geom(COMPACT_JACKS[knobs["jack"]])
    jfp = JACKS[COMPACT_JACKS[knobs["jack"]]][:2]
    jw, yc, pin_h = 2 * g.half_w, EDGE + g.half_w, 2 * g.row_half
    if jw + 2 * EDGE > W + 1e-9:
        raise SystemExit("board narrower than the jacks")
    gap = btb.stack
    inner_a = (EDGE, EDGE, LA - EDGE, W - EDGE)
    mr = mount.keepout / 2

    # A top: the jacks only.
    x1, x2 = JACK_MOUTH_INSET + g.mouth, LA - JACK_MOUTH_INSET - g.mouth
    at = {"J1": (x1, yc, 270), "J2": (x2, yc, 90)}
    a_top_fixed = [Part("J1 CONSOLE", g.body, jw, JACK_MOUTH_INSET, EDGE, g.label),
                   Part("J1 pins", g.depth - g.body, pin_h, JACK_MOUTH_INSET + g.body, yc - g.row_half),
                   Part("J2 MOTOR", g.body, jw, LA - JACK_MOUTH_INSET - g.body, EDGE, g.label),
                   Part("J2 pins", g.depth - g.body, pin_h, LA - JACK_MOUTH_INSET - g.depth, yc - g.row_half)]
    if a_top_fixed[1].x + a_top_fixed[1].w + JACK_PAD_GAP > a_top_fixed[3].x + 1e-9:
        raise SystemExit("jacks overlap")
    pegs = []
    for name in ("J1", "J2"):
        X, Y, deg = at[name]
        for h in g.holes:
            dx, dy = _rot(h.x, h.y, deg)
            pegs.append(Part(f"{name} peg", h.w, h.h, X + dx - h.w / 2, Y + dy - h.h / 2))

    # Mounting-hole centres that clear A's top (mode "both" only): on a 0.25 grid.
    hole_grid = [(i * 0.25, j * 0.25) for i in range(int(LA / 0.25) + 1) for j in range(int(W / 0.25) + 1)
                 if mr - 1e-9 <= i * 0.25 <= LA - mr + 1e-9 and mr - 1e-9 <= j * 0.25 <= W - mr + 1e-9]
    if mount.mode == "both":
        hole_grid = [c for c in hole_grid if not any(_hits(q, a_top_fixed, 0) for q in _keepout("", *c, mount.keepout))]
        if len(hole_grid) < 2:
            raise SystemExit("no room for mounting holes on A's top")

    # A bottom: U1 under J1, over J1's pegs (user decision).
    u1w, u1h = courtyard(*fp_of("U1"))
    u1 = Part("U1 S3-MINI-1U", u1w, u1h, 0.0, (W - u1h) / 2, "W.FL to an antenna on a side wall")

    # K1 candidates under the pin-6 pads, by pin-6 length.  K1's courtyard may
    # cover a peg hole as long as its pad copper stays clear of it.
    kfp = fp_of("K1")
    kw, kh = courtyard(*kfp)
    kpads = pads(*kfp)
    j1p6, j2p6 = _pad_at(jfp, "6", *at["J1"], False), _pad_at(jfp, "6", *at["J2"], False)
    m = EDGE - COURTYARD_MARGIN
    cands = []
    for deg in (0, 90, 180, 270):
        w, h = (kh, kw) if deg % 180 else (kw, kh)
        for i in range(int((LA - 2 * m - w) / 0.25) + 1):
            for j in range(int((W - 2 * m - h) / 0.25) + 1):
                p = Part("K1 G6K", w, h, m + i * 0.25, m + j * 0.25, "relay, pole A toward the seam")
                if _hits(p, [u1]):
                    continue
                cx, cy = p.x + w / 2, p.y + h / 2
                bad = False
                for q in kpads:
                    px, py = _pad_at(kfp, q.num, cx, cy, deg, True)
                    pw, ph = (q.h, q.w) if deg % 180 else (q.w, q.h)
                    if _hits(Part("pad", pw, ph, px - pw / 2, py - ph / 2), pegs, NPTH_COPPER):
                        bad = True
                        break
                if bad:
                    continue
                d = {"CONS6 J1.6-K1.2": manhattan(j1p6, _pad_at(kfp, "2", cx, cy, deg, True)),
                     "MOT6 J2.6-K1.3": manhattan(j2p6, _pad_at(kfp, "3", cx, cy, deg, True))}
                cands.append((max(d.values()), sum(d.values()), p, d, deg))
    if not cands:
        raise SystemExit("K1 does not fit on A")
    cands.sort(key=lambda c: c[:2])

    def b_range(btb_part: Part) -> tuple[float, float]:
        """B's extent along x: the end of A that holds the connector."""
        if LB >= LA - 1e-9:
            return 0.0, LA
        return (LA - LB, LA) if btb_part.x + btb_part.w / 2 > LA / 2 else (0.0, LB)

    def hang(p: Part) -> float:  # how far an A-bottom part reaches down into the gap
        r = p.ref
        return (U1_ASSY_H if r.startswith("U1") else K1_BODY_H if r.startswith("K1") else
                btb.stack if r.startswith("BTB") else 0.0 if r.split()[-1] in STACK_SKIP else _height(r, knobs))

    def holes_for(obst_a: list[Part], btb_b: Part, bx: tuple[float, float]) -> list | None:
        """Two hole centres, as far apart as possible, or None."""
        if mount.mode == "none":
            return []
        ok = []
        for c in hole_grid:
            if not bx[0] + mr - 1e-9 <= c[0] <= bx[1] - mr + 1e-9:
                continue
            ko = _keepout("", *c, mount.keepout)
            if any(_hits(q, [btb_b], 0) for q in ko):
                continue
            if mount.mode == "both" and any(_hits(q, obst_a, 0) for q in ko):
                continue
            if mount.mode == "b-only" and any(hang(pa) > gap - MOUNT_HEAD_H - STACK_CLEAR
                                              and any(overlap(q, pa) for q in ko) for pa in obst_a):
                continue
            ok.append(c)
        ok.sort()
        ends = ok[:40] + ok[40:][-40:]  # the farthest pair is among the x extremes
        best_pair = None
        for i, a in enumerate(ends):
            for b in ends[i + 1:]:
                d = math.hypot(a[0] - b[0], a[1] - b[1])
                if d >= mount.keepout + GAP and (best_pair is None or d > best_pair[0] + 1e-9):
                    best_pair = (d, [a, b])
        return best_pair[1] if best_pair else None

    nets = stack_nets(knobs)
    a_fixed_refs = {"J1", "J2", "U1", "K1"}
    power_refs = {x for x, _ in knobs["power"].parts}
    wh = {r: _wh(r, _stack_fp(r, knobs) if r in power_refs else None)
          for r in {x for gr in STACK_A_GROUPS for x in gr[1]}}

    def n_cross(acc):
        return len(crossing(nets, a_fixed_refs | {r for refs, _ in acc.values() for r in refs}))

    def pair_left(obst_a: list[Part]) -> bool:
        """Mode "both": do two hole spots still clear A after these parts?"""
        ok = [c for c in hole_grid if not any(_hits(q, obst_a, 0) for q in _keepout("", *c, mount.keepout))]
        return any(math.hypot(a[0] - b[0], a[1] - b[1]) >= mount.keepout + GAP
                   for i, a in enumerate(ok) for b in ok[i + 1:])

    best, evals = None, 0
    for tried, (_, _, k1, pin6, kdeg) in enumerate(cands):
        if evals >= k1_evals or tried >= 6 * k1_evals:
            break
        obst = [u1, k1] + pegs
        if mount.mode == "both" and not pair_left(obst):
            continue
        # Connector half: corner positions in A's free bottom space, most usable
        # area left first; the first one that also leaves room for the holes.
        opts = []
        for r in free_rects(inner_a, obst, min(btb.a_w, btb.a_h)):
            for w, h in ((btb.a_w, btb.a_h), (btb.a_h, btb.a_w)):
                if w > r[2] - r[0] + 1e-9 or h > r[3] - r[1] + 1e-9:
                    continue
                for x, y in ((r[0], r[1]), (r[2] - w, r[1]), (r[0], r[3] - h), (r[2] - w, r[3] - h),
                             (r[0], (W - h) / 2), (r[2] - w, (W - h) / 2)):
                    p = Part("BTB-A", w, h, x, y, btb.label)
                    if y < EDGE - 1e-9 or y + h > W - EDGE + 1e-9 or _hits(p, obst):
                        continue
                    bx = b_range(p)
                    bw, bh = (btb.b_w, btb.b_h) if w >= h else (btb.b_h, btb.b_w)
                    pb = Part("BTB-B", bw, bh, x + w / 2 - bw / 2, y + h / 2 - bh / 2, btb.label)
                    if (min(p.x, pb.x) < bx[0] + EDGE - 1e-9 or max(p.x + w, pb.x + bw) > bx[1] - EDGE + 1e-9
                            or pb.y < EDGE - 1e-9 or pb.y + bh > W - EDGE + 1e-9):
                        continue
                    opts.append((sum(_area(q) for q in free_rects(inner_a, obst + [p])), p, pb, bx))
        opts.sort(key=lambda o: -o[0])
        chosen = None
        for _, p, pb, bx in opts:
            # Holes through B only do not touch A's packing: placed once, below.
            hs = holes_for(obst + [p], pb, bx) if mount.mode == "both" else []
            if hs is not None:
                chosen = (p, pb, bx, hs)
                break
        if chosen is None:
            continue
        evals += 1  # only placements that fit count against the budget
        btb_a, btb_b, bx, hole_xy = chosen
        kos = [q for i, c in enumerate(hole_xy) for q in _keepout(f"MH{i + 1} keepout", *c, mount.keepout)]
        a_kos = kos if mount.mode == "both" else []
        rects = {"top": sorted(free_rects(inner_a, a_top_fixed + a_kos), key=lambda q: (q[0], q[1])),
                 "bottom": sorted(free_rects(inner_a, obst + [btb_a] + a_kos), key=lambda q: (q[0], q[1]))}
        # Greedy: each group joins A if it packs and does not add pins.
        accepted: dict[str, tuple[tuple[str, ...], str]] = {}
        packed = _pack_groups(accepted, rects, wh)
        for name, refs, pref in STACK_A_GROUPS:
            for face in (pref, {"top": "bottom", "bottom": "top"}[pref]):
                trial = {**accepted, name: (refs, face)}
                res = _pack_groups(trial, rects, wh)
                if res is not None and n_cross(trial) <= n_cross(accepted):
                    accepted, packed = trial, res
                    break
        score = (n_cross(accepted), max(pin6.values()), sum(pin6.values()))
        if best is None or score < best[0]:
            best = (score, k1, pin6, kdeg, btb_a, btb_b, bx, hole_xy, kos, accepted, packed)
    if best is None:
        raise SystemExit("no K1 + connector + holes placement on A")
    _, k1, pin6, kdeg, btb_a, btb_b, (bx0, bx1), hole_xy, kos, accepted, packed = best
    if mount.mode == "b-only":
        hang_a = [u1, k1, btb_a] + [p for face in ("bottom",) for p in packed[face][1]]
        hole_xy = holes_for(hang_a, btb_b, (bx0, bx1))
        if hole_xy is None:
            raise SystemExit("no room for B's mounting holes")
        kos = [q for i, c in enumerate(hole_xy) for q in _keepout(f"MH{i + 1} keepout", *c, mount.keepout)]
    on_a = a_fixed_refs | {r for refs, _ in accepted.values() for r in refs}
    cross = crossing(nets, on_a)
    pins = btb_pins(cross)

    a_top = {"fixed": a_top_fixed}
    a_bot = {"fixed": [u1, k1] + pegs, "connector": [btb_a]}
    if mount.mode == "both":
        a_top["mount"] = [Part(q.ref, q.w, q.h, q.x, q.y) for q in kos]
        a_bot["mount"] = [Part(q.ref, q.w, q.h, q.x, q.y) for q in kos]
    a_fill: dict[str, float] = {}
    for face, store in (("top", a_top), ("bottom", a_bot)):
        fill, ps = packed[face]
        if ps:
            names = {r: n for n, (refs, f) in accepted.items() if f == face for r in refs}
            for p in ps:
                store.setdefault(names[p.ref], []).append(p)
            a_fill[f"A {face} extras"] = fill

    # Board B.  Keepouts on its top: K1 fills the gap above it (5.2 + 0.3 of
    # 5.8 mm); the mounting holes.
    inner_b = (bx0 + EDGE, EDGE, bx1 - EDGE, W - EDGE)
    b_top: dict[str, list[Part]] = {"fixed": [btb_b]}
    b_bot: dict[str, list[Part]] = {"fixed": []}
    x0c, x1c = max(k1.x, bx0), min(k1.x + k1.w, bx1)
    if x1c > x0c:
        b_top["keepout"] = [Part("K1 shadow", x1c - x0c, k1.h, x0c, k1.y, "keepout: K1 fills the gap")]
    if mount.mode != "none":
        b_top["mount"] = [Part(q.ref, q.w, q.h, q.x, q.y) for q in kos]
        b_bot["mount"] = [Part(q.ref, q.w, q.h, q.x, q.y) for q in kos]
    a_hang = [(p, hang(p)) for grp in a_bot.values() for p in grp if hang(p) > 0]

    # TC2 on B's bottom: the floor hole must clear the case walls and the
    # mounting bosses, its three alignment holes keep B's top clear, and the
    # plug's guide pins come up through B into the gap, so keep the most
    # clearance above them.
    tw, th = courtyard(*TC2030)
    tholes = [q for q in pads(*TC2030) if q.kind == "np_thru_hole"]
    btop_flat = [pp for grp in b_top.values() for pp in grp]
    tc_best = None
    for deg, w, h in ((0, tw, th), (90, th, tw)):
        for i in range(int((bx1 - bx0) / 0.25) + 1):
            for j in range(int(W / 0.25) + 1):
                cx, cy = bx0 + i * 0.25, j * 0.25
                p = Part("TC2 Tag-Connect", w, h, cx - w / 2, cy - h / 2, "USB + EN/IO0, floor access")
                if (p.x < bx0 + EDGE - 1e-9 or p.x + w > bx1 - EDGE + 1e-9 or p.y < EDGE - 1e-9
                        or p.y + h > W - EDGE + 1e-9 or cx < FLOOR_HOLE_R - 1e-9
                        or cx > LA - FLOOR_HOLE_R + 1e-9 or cy < FLOOR_HOLE_R - WALL_GAP_W - 1e-9
                        or cy > W + WALL_GAP_W - FLOOR_HOLE_R + 1e-9 or _hits(p, b_bot["fixed"] + b_bot.get("mount", []))
                        or any(math.hypot(cx - a, cy - b) < FLOOR_HOLE_R + mr for a, b in hole_xy)):
                    continue
                hs = []
                for q in tholes:
                    dx, dy = _rot(-q.x, q.y, deg)
                    hs.append(Part("TC2 hole", q.w, q.h, cx + dx - q.w / 2, cy + dy - q.h / 2))
                if any(_hits(q, btop_flat) for q in hs):
                    continue
                above = max([hh for pa, hh in a_hang if any(_hits(q, [pa], 0.5) for q in hs)] + [0.0])
                key = (round(gap - above, 2), -abs(cy - W / 2), -cx)
                if tc_best is None or key > tc_best[0]:
                    tc_best = (key, p, hs)
    if tc_best is None:
        raise SystemExit("TC2 does not fit on B")
    tc2_clear = tc_best[0][0]
    b_bot["fixed"].append(tc_best[1])
    b_top["fixed"] += tc_best[2]

    # Everything else: blocks on B, each block whole on one face.  The LEDs go
    # on the bottom (a light pipe or window in the floor; on top they would face
    # board A).  Test pads prefer the bottom, where they stay reachable.  Under
    # U1 only parts up to gap - U1_ASSY_H - STACK_CLEAR tall fit, so B's top is
    # cut with the U1 shadow last and the blocks holding taller parts first.
    blocks, _ = _compact_parts(knobs)
    blocks = {n: [(r, w, h) for r, w, h in v if r not in on_a] for n, v in blocks.items()}
    blocks = {n: v for n, v in blocks.items() if v}
    tall = {n: max(_height(r, knobs) for r, _, _ in v) for n, v in blocks.items()}
    u1_lim = gap - U1_ASSY_H - STACK_CLEAR
    top_obst = [p for grp in b_top.values() for p in grp]
    u1_shadow = Part("U1 shadow", u1.w, u1.h, u1.x, u1.y)
    sb = (max(u1.x, inner_b[0]), max(u1.y, inner_b[1]), min(u1.x + u1.w, inner_b[2]), min(u1.y + u1.h, inner_b[3]))
    shadow_rects = free_rects(sb, top_obst) if sb[2] > sb[0] + 1.0 else []
    rects = {"top": sorted(free_rects(inner_b, top_obst + [u1_shadow]), key=_area) + sorted(shadow_rects, key=_area),
             "bottom": sorted(free_rects(inner_b, b_bot["fixed"] + b_bot.get("mount", [])), key=lambda q: (q[0], q[1]))}
    avail = {s: sum(_area(q) for q in rs) for s, rs in rects.items()}
    need = {n: sum(w * h for _, w, h in v) for n, v in blocks.items()}
    names = list(blocks)
    options = []
    for mask in range(1 << len(names)):
        side = {n: "top" if mask >> i & 1 else "bottom" for i, n in enumerate(names)}
        if side.get("leds") == "top":
            continue
        fill = {s: sum(need[n] for n in names if side[n] == s) / max(avail[s], 1e-9) for s in ("top", "bottom")}
        if max(fill.values()) > MAX_FILL:
            continue
        below = max([tall[n] for n in names if side[n] == "bottom"] + [_height("TC2", knobs)])
        cost = int(side.get("test pads") == "top")
        options.append((round(below, 2), cost, round(max(fill.values()), 3), side))
    options.sort(key=lambda o: o[:3])
    chosen = None
    for below, _, _, side in options:
        try:
            placed = {"top": {}, "bottom": {}}
            fills = {}
            for s in ("top", "bottom"):
                order = sorted((n for n in names if side[n] == s), key=lambda n: tall[n] <= u1_lim)
                cut = slice_rects(rects[s], {n: need[n] for n in order})
                for n in order:
                    if not cut[n]:
                        raise SystemExit(f"{n}: no room")
                    for stand in (False, True):
                        ps = [Part(r, w, h) for r, w, h in blocks[n]]
                        try:
                            fills[f"B {s} {n}"] = pack_fit(cut[n], ps, stand)
                            break
                        except SystemExit:
                            if stand:
                                raise
                    placed[s][n] = ps
        except SystemExit:
            continue
        if max(fills.values()) > MAX_FILL:
            continue
        # Clearance across the gap: each A-bottom part alone, and over any B-top part.
        worst = max([hh + STACK_CLEAR for pa, hh in a_hang if not pa.ref.startswith("BTB")]
                    + [hh + _height(pb.ref, knobs) + STACK_CLEAR
                       for pa, hh in a_hang if not pa.ref.startswith("BTB")
                       for grp in placed["top"].values() for pb in grp if overlap(pa, pb)])
        if worst > gap + 1e-9:
            continue
        chosen = (below, side, placed, fills, worst)
        break
    if chosen is None:
        raise SystemExit("B blocks do not pack")
    below_b, side, placed, b_fill, need_gap = chosen
    b_top.update(placed["top"])
    b_bot.update(placed["bottom"])

    # Every Rev F ref exactly once (minus J3/R4/R5 and the replaced power
    # parts, plus TC2 and C24), and no overlaps on any face.
    design, _ = rev_f()
    _, removed = _compact_parts(knobs)
    expect = (set(design.COMPONENTS) - removed) | {"TC2"} | power_refs
    faces = {"A top": a_top, "A bottom": a_bot, "B top": b_top, "B bottom": b_bot}
    real = [p.ref.split()[0] for gs in faces.values() for grp in gs.values() for p in grp
            if p.ref.split()[-1] not in STACK_SKIP and not p.ref.startswith("BTB")]
    assert sorted(real) == sorted(expect), set(real) ^ expect
    bounds = {"A top": (0, 0, LA, W), "A bottom": (0, 0, LA, W),
              "B top": (bx0, 0, bx1, W), "B bottom": (bx0, 0, bx1, W)}

    def allowed(a: str, b: str) -> bool:  # peg holes may sit under U1 and K1's courtyards
        ta, tb = a.split(), b.split()
        return (ta[-1] == "peg" and tb[0] in ("U1", "K1")) or (tb[-1] == "peg" and ta[0] in ("U1", "K1"))
    _faces_ok({f: [p for grp in gs.values() for p in grp] for f, gs in faces.items()}, bounds, allowed)

    # Height and enclosure.
    stack = {"jack above A": g.height, "board A": BOARD_T, "gap (connector stack)": gap,
             "board B": BOARD_T, "below B": below_b}
    H = round(sum(stack.values()) + 2 * WALL + 0.5, 2)
    enclosure = (round(LA + 2 * WALL, 1), round(W + 2 * WALL + 2 * WALL_GAP_W, 1), H)
    zb = {"B": (0.0, BOARD_T), "A": (BOARD_T + gap, 2 * BOARD_T + gap)}

    def parts3d(face: str, gs: dict) -> list[dict]:
        out = []
        for grp, ps in gs.items():
            for p in ps:
                ref = p.ref
                if ref.startswith(("J1 C", "J2 M")):
                    h = g.height
                elif ref.startswith("U1"):
                    h = U1_ASSY_H
                elif ref.startswith("K1 G"):
                    h = K1_BODY_H
                elif ref == "BTB-A":
                    h = btb.a_t
                elif ref == "BTB-B":
                    h = btb.b_t
                elif ref.split()[-1] in STACK_SKIP:
                    h = 0.0
                else:
                    h = _height(ref.split()[0], knobs)
                z = zb[face[0]][1] if face.endswith("top") else zb[face[0]][0]
                z0, z1 = (z, z + h) if face.endswith("top") else (z - h, z)
                out.append({"ref": ref, "group": grp, "x": round(p.x, 3), "y": round(p.y, 3),
                            "w": round(p.w, 3), "h": round(p.h, 3), "z0": round(z0, 3), "z1": round(z1, 3)})
        return out

    pin6_routed = {k: round(v + BOARD_T, 1) for k, v in pin6.items()}
    flags = ["MJ56881 pegs land over U1 (0.8 mm into a 1.6 mm board, per HanRun's 3D model)",
             "LEDs on B's bottom: light pipe or window in the enclosure floor",
             f"TC2030 guide pins need <= {tc2_clear} mm above B's top (gap minus the A part over the holes)",
             "test pads on A's bottom and B's top are reachable only with the boards apart"]
    if sum(pins.values()) > btb.pins:
        flags.insert(0, f"interconnect needs {sum(pins.values())} pins, connector has {btb.pins}")
    return {"name": "stack", "knobs": {**knobs, "power": knobs["power"].label}, "connector": btb.__dict__,
            "mount": mount.__dict__, "mount_holes_xy": [list(c) for c in hole_xy],
            "board_a": (LA, W), "board_b": (round(bx1 - bx0, 1), W), "board_b_x": (bx0, bx1),
            "fills": {**a_fill, **b_fill}, "max_fill": max([*a_fill.values(), *b_fill.values()]),
            "a_groups": {n: {"refs": list(refs), "face": f} for n, (refs, f) in accepted.items()},
            "b_blocks": {n: side[n] for n in names},
            "crossing_nets": cross, "pins": pins, "pin_count": sum(pins.values()),
            "nets_detail": {n: {"A": sorted(nets[n] & on_a), "B": sorted(nets[n] - on_a)} for n in cross},
            "k1_rotation_deg": kdeg, "pin6_plan_manhattan_mm": pin6, "pin6_routed_with_via_mm": pin6_routed,
            "tc2_guide_pin_clearance_mm": tc2_clear, "gap_needed_mm": round(need_gap, 2), "gap_mm": gap,
            "stack_mm": stack, "enclosure_mm": enclosure,
            "volume_cm3": round(enclosure[0] * enclosure[1] * enclosure[2] / 1000, 2),
            "flags": flags, "parts_placed": len(real),
            "z_mm": {"B bottom face": 0.0, "B top face": zb["B"][1], "A bottom face": zb["A"][0],
                     "A top face": zb["A"][1], "jack top": round(zb["A"][1] + g.height, 3),
                     "enclosure outer z0": round(-below_b - 0.25 - WALL, 3),
                     "enclosure outer z1": round(-below_b - 0.25 - WALL + H, 3)},
            "enclosure_outer_xy": [[-WALL, -WALL - WALL_GAP_W], [LA + WALL, W + WALL + WALL_GAP_W]],
            "parts3d": {f: parts3d(f, gs) for f, gs in faces.items()},
            "faces": faces}


def try_stack(LA: float, W: float, **kw) -> dict | None:
    try:
        return layout_stack(round(LA, 1), round(W, 1), **kw)
    except SystemExit:
        return None


def variant_stack(btb: BTB = BTB_DEFAULT, mount: Mount = Mount("both"), l_span: float = 10.0,
                  shorten_b: bool = True) -> dict:
    """Shortest stacked outline that packs, and shortest whose interconnect fits btb.pins.

    W is the jack width + 2 EDGE (16.2 for the MJ56881).  L_A starts at the
    two jacks back to back (30.5) and grows in 0.1 mm steps.  Then board B is
    shortened in 0.1 mm steps while it still packs.
    """
    g = jack_geom(COMPACT_JACKS[STACK_KNOBS["jack"]])
    W = math.ceil((2 * g.half_w + 2 * EDGE) * 10 - 1e-6) / 10
    l0 = math.ceil((2 * (JACK_MOUTH_INSET + g.depth) + JACK_PAD_GAP) * 10 - 1e-6)
    first = within = None
    for li in range(l0, l0 + int(l_span * 10) + 1):
        v = try_stack(li / 10, W, btb=btb, mount=mount)
        if v is None:
            continue
        first = first or v
        if v["pin_count"] <= btb.pins:
            within = v
            break
    out = {"shortest": first, "within_connector": within, "b_shorter": None}
    base = within or first
    if base and shorten_b:
        # Bisection on B's length (fit taken as monotonic), then 1 mm checked below.
        LA = base["board_a"][0]
        la_i = int(round(LA * 10))
        lo_i, hi_i, shorter = 0, la_i, None
        while hi_i - lo_i > 1:
            mid = (lo_i + hi_i) // 2
            v = try_stack(LA, W, LB=mid / 10, btb=btb, mount=mount)
            if v:
                hi_i, shorter = mid, v
            else:
                lo_i = mid
        for d in range(1, 4):
            v = try_stack(LA, W, LB=(hi_i - d) / 10, btb=btb, mount=mount)
            if v:
                shorter = v
        out["b_shorter"] = shorter if shorter and shorter["board_b"][0] < LA - 1e-9 else None
    print(f"  stack {btb.label[:24]}.., mount {mount.mode}: "
          + ", ".join(f"{k} {v['board_a'][0]:.1f}/{v['board_b'][0]:.1f}" for k, v in out.items() if v), flush=True)
    return out


def _stack_svg(rows: list[tuple[str, dict]]) -> str:
    """Board A (top, bottom) and board B (top, bottom) for each row, B in its own frame."""
    drawn = []
    for caption, v in rows:
        LA, W = v["board_a"]
        bx0, bx1 = v["board_b_x"]
        f = v["faces"]
        drawn.append((f"{caption}: board A {LA:.1f} x {W:.1f} mm", {"board": (LA, W), "top": f["A top"],
                                                                     "bottom": f["A bottom"]}))
        shift = {face: {grp: [Part(p.ref, p.w, p.h, p.x - bx0, p.y, p.note) for p in ps]
                        for grp, ps in f[face].items()} for face in ("B top", "B bottom")}
        drawn.append((f"{caption}: board B {bx1 - bx0:.1f} x {W:.1f} mm (x {bx0:.1f}..{bx1:.1f} under A; "
                      f"B top faces A's bottom)",
                      {"board": (bx1 - bx0, W), "top": shift["B top"], "bottom": shift["B bottom"]}))
    return svg_stack(drawn)


def summarize_stack(v: dict | None) -> dict | None:
    if v is None:
        return None
    s = {k: x for k, x in v.items() if k != "faces"}
    s["fills"] = {k: round(x, 2) for k, x in v["fills"].items()}
    s["max_fill"] = round(v["max_fill"], 2)
    return s


def _stack_md(rows: list[tuple[str, dict | None]]) -> list[str]:
    out = ["| Variant | Board A | Board B | Enclosure L x W x H | cm³ | Max fill | Pins (nets) | "
           "Pin 6 CONS / MOT, plan + via (mm) |", "|---|---|---|---|---|---|---|---|"]
    for name, v in rows:
        if v is None:
            out.append(f"| {name} | no fit | | | | | | |")
            continue
        p = v["pin6_routed_with_via_mm"]
        out.append(f"| {name} | {v['board_a'][0]:.1f} x {v['board_a'][1]:.1f} | "
                   f"{v['board_b'][0]:.1f} x {v['board_b'][1]:.1f} | "
                   f"{' x '.join(f'{x:.1f}' for x in v['enclosure_mm'])} | {v['volume_cm3']:.1f} | "
                   f"{v['max_fill']:.2f} | {v['pin_count']} ({len(v['crossing_nets'])}) | "
                   f"{p['CONS6 J1.6-K1.2']:.1f} / {p['MOT6 J2.6-K1.3']:.1f} |")
    return out


def main_stack() -> dict:
    import time
    t0 = time.time()
    both = variant_stack(BTB_DEFAULT, Mount("both"))
    bonly = variant_stack(BTB_DEFAULT, Mount("b-only"))
    none = variant_stack(BTB_DEFAULT, Mount("none"), shorten_b=False)
    x8 = variant_stack(BTB_HC_2X8, Mount("both"), shorten_b=False)
    # The single-board config this is based on, for comparison.
    single = variant_compact(**dict(STACK_KNOBS, relay_side="top-strip", pegs="ignore"))
    rows = [("2x10, holes through A and B: shortest A that packs", both["shortest"]),
            ("2x10, holes through A and B: shortest with ≤ 20 pins", both["within_connector"]),
            ("2x10, holes through A and B, B shortened", both["b_shorter"]),
            ("2x10, B on floor bosses, A by its jacks", bonly["within_connector"] or bonly["shortest"]),
            ("2x10, B on floor bosses, B shortened", bonly["b_shorter"]),
            ("2x10, no mounting holes (reference)", none["within_connector"] or none["shortest"]),
            ("2x8, holes through A and B", x8["within_connector"] or x8["shortest"])]
    drawn, seen = [], set()
    for n, v in rows[1:5]:  # headline, B shortened, and the floor-boss alternative
        if v is None:
            continue
        key = (v["board_a"], v["board_b_x"], tuple(map(tuple, v["mount_holes_xy"])))
        if key not in seen:
            seen.add(key)
            drawn.append((n, v))
    (HERE / "floorplan_stack.svg").write_text(_stack_svg(drawn))
    out = {"rules": {"MAX_FILL": MAX_FILL, "GAP": GAP, "EDGE": EDGE, "WALL": WALL,
                     "BOARD_T": BOARD_T, "K1_BODY_H": K1_BODY_H, "U1_ASSY_H": U1_ASSY_H,
                     "STACK_CLEAR": STACK_CLEAR, "EXTRA_PINS": EXTRA_PINS, "MOUNT_HEAD_H": MOUNT_HEAD_H,
                     "PART_HEIGHT": PART_HEIGHT,
                     "frame": "x from J1's mouth end, y across, seen from above; bottom faces seen "
                              "through the board; z = 0 at B's bottom face"},
           "connector": BTB_DEFAULT.__dict__, "connector_2x8": BTB_HC_2X8.__dict__,
           "single_board_reference": summarize_compact(single),
           "rev_f_pin6_plan_mm": rev_f_pin6(),
           "variants": {n: summarize_stack(v) for n, v in rows},
           "seconds": round(time.time() - t0, 1)}
    (HERE / "floorplan_stack.json").write_text(json.dumps(out, indent=2) + "\n")
    print(f"stack variant in {out['seconds']} s")
    if single:
        print(f"single-board reference (short, K1 top strip, pegs over U1, LDO kept): board "
              f"{single['board'][0]:.1f} x {single['board'][1]:.1f}, enclosure "
              f"{' x '.join(f'{x:.1f}' for x in single['enclosure_mm'])}, {single['volume_cm3']:.1f} cm³, "
              f"max fill {single['max_fill']:.2f}, pin 6 {single['pin6_manhattan_mm']}")
    print("\n".join(_stack_md(rows)))
    for n, v in rows:
        if v is None:
            continue
        print(f"\n## {n}")
        print("fills:", {k: round(x, 2) for k, x in v["fills"].items()})
        print("A groups:", {k: (g["face"], g["refs"]) for k, g in v["a_groups"].items()})
        print("B blocks:", v["b_blocks"])
        print("stack:", v["stack_mm"], "gap needed", v["gap_needed_mm"], "holes", v["mount_holes_xy"])
        print("pins:", v["pin_count"], v["pins"])
        print("pin 6 plan:", v["pin6_plan_manhattan_mm"], "K1 rot", v["k1_rotation_deg"])
        print("TC2 guide-pin clearance:", v["tc2_guide_pin_clearance_mm"])
        print("flags:", v["flags"])
    return out


# --- Inline variant, new part choices ------------------------------------------
# variant_inline()'s shape (J1 | K1 | J2 in a line on top, board one jack
# wide, U1 under J1) with the parts the stacked variant uses: usb="pads" (J3,
# R4, R5 gone; TC2030 on the bottom facing a floor hole, its guide holes under
# free top area), TPS62933 power, TPS70950 relay LDO kept, test pads on top or
# on the bottom.  Free space is cut and blocks are packed as in
# layout_compact(): blocks may change side, fewest moves first; the LEDs stay
# on top (no light pipe) and the test pads stay where `tp_top` puts them.
# Same rules: GAP, EDGE, MAX_FILL, jack mouth inset, 1.5 mm walls, 4.0 mm under
# the board.  The MJ56881 pegs may sit over U1 (user decision) but not under
# any other bottom part; the Molex footprint has none.

INLINE2_JACKS = {"short": "mj56881", "molex": "molex"}
# All-SMD J3 (j3_smd): Hroparts TYPE-C-31-M-22, LCSC C530612 (USB4110 pattern).
# Datasheet: shell pads 10.14 mm centre to centre, 2.5 mm wide -> 12.64 mm; the
# pad field runs 6.05 mm back from 1.98 mm behind the mouth.  Courtyard adds
# 0.25 mm on each side; the mouth sits on the board edge.  Two 0.5 mm NPTH
# pegs, 0.63 mm long, stay inside the 1.6 mm board.
J3_SMD_COURTYARD = (12.64 + 2 * 0.25, 1.98 + 6.05 + 0.25)


def _jack_pad_xy(jfp: tuple[str, str], at: tuple[float, float, float]) -> dict[str, tuple[float, float]]:
    return {str(n): _pad_at(jfp, str(n), *at, False) for n in range(1, 9)}


def pass_through(jfp: tuple[str, str], at1: tuple, at2: tuple) -> dict[str, float]:
    """Pad-to-pad Manhattan length of each J1-J2 pass-through (+8V pins 2/8, GND 1/7, 3, 4, 5)."""
    a, b = _jack_pad_xy(jfp, at1), _jack_pad_xy(jfp, at2)
    names = {"1": "GND", "2": "+8V", "3": "PIN3", "4": "PIN4", "5": "PIN5", "7": "GND", "8": "+8V"}
    return {f"{names[n]} J1.{n}-J2.{n}": manhattan(a[n], b[n]) for n in names}


def layout_inline2(L: float, jack: str = "short", tp_top: bool = True, usb: str = "pads",
                   j3_end: str = "J1", j3_smd: bool = False) -> dict:
    """One inline outline.  Raises SystemExit if anything does not fit at <= MAX_FILL.

    usb: "pads" (TC2030 on the bottom) or "side" (Rev F's HRO J3 and R4/R5 back,
    on top between the jack pin rows, mouth on the y = W long edge, beside the
    pin row of `j3_end`; K1 takes the rest of the seam), or "bottom" (J3 under
    the board, first fit along the y = W edge from the `j3_end` end).
    j3_smd: an all-SMD receptacle in J3's courtyard, so no shell tabs go through.
    """
    knobs = dict(STACK_KNOBS, jack=jack, usb="pads" if usb == "pads" else "hro16")
    g = jack_geom(INLINE2_JACKS[jack])
    jfp = JACKS[INLINE2_JACKS[jack]][:2]
    u1w, u1h = courtyard(*fp_of("U1"))
    W = math.ceil(max(2 * (g.half_w + EDGE), MODULE_BODY + 2 * EDGE, u1h) * 10 - 1e-6) / 10
    inner = (EDGE, EDGE, L - EDGE, W - EDGE)
    jw, yc, pin_h = 2 * g.half_w, W / 2, 2 * g.row_half
    top: dict[str, list[Part]] = {"fixed": []}
    bot: dict[str, list[Part]] = {"fixed": []}
    T, B = top["fixed"], bot["fixed"]

    x1, x2 = JACK_MOUTH_INSET + g.mouth, L - JACK_MOUTH_INSET - g.mouth
    at = {"J1": (x1, yc, 270), "J2": (x2, yc, 90)}
    T += [Part("J1 CONSOLE", g.body, jw, JACK_MOUTH_INSET, yc - g.half_w, g.label),
          Part("J1 pins", g.depth - g.body, pin_h, JACK_MOUTH_INSET + g.body, yc - g.row_half),
          Part("J2 MOTOR", g.body, jw, L - JACK_MOUTH_INSET - g.body, yc - g.half_w, g.label),
          Part("J2 pins", g.depth - g.body, pin_h, L - JACK_MOUTH_INSET - g.depth, yc - g.row_half)]
    pegs = []
    for name in ("J1", "J2"):
        X, Y, deg = at[name]
        for h in g.holes:
            dx, dy = _rot(h.x, h.y, deg)
            pegs.append(Part(f"{name} peg", h.w, h.h, X + dx - h.w / 2, Y + dy - h.h / 2))

    j3, j3_tabs = None, []
    if usb == "side":
        fab, cy3 = bbox(*fp_of("J3"), layer="Fab"), bbox(*fp_of("J3"))
        d3, j3w = fab[3] - cy3[1], courtyard(*fp_of("J3"))[0]
        if j3_smd:
            j3w, d3 = J3_SMD_COURTYARD
        x3 = T[1].x + T[1].w + GAP if j3_end == "J1" else T[3].x - GAP - j3w
        j3 = Part("J3 USB-C", j3w, d3, x3, W - d3, "HRO, mouth on the long edge")
        if _hits(j3, T):
            raise SystemExit("J3 does not fit in the seam")
        T.append(j3)
        j3_tabs = [Part("J3 tab", t.w, t.h, j3.x + j3w / 2 + t.x - t.w / 2, W - fab[3] + t.y - t.h / 2)
                   for t in pads(*fp_of("J3")) if t.kind != "smd" and not j3_smd]

    # K1 in the seam between the pin rows, wherever the longer pin-6 run is shortest.
    kfp = fp_of("K1")
    kw, kh = courtyard(*kfp)
    j1p6, j2p6 = _pad_at(jfp, "6", *at["J1"], False), _pad_at(jfp, "6", *at["J2"], False)
    kbest = None
    for deg in (0, 90, 180, 270):
        w, h = (kh, kw) if deg % 180 else (kw, kh)
        lo, hi = T[1].x + T[1].w + GAP, T[3].x - GAP - w
        for i in range(int((hi - lo) / 0.1 + 1e-6) + 1 if hi >= lo - 1e-9 else 0):
            p = Part("K1 G6K", w, h, lo + i * 0.1, yc - h / 2, "in the seam")
            if j3 is not None and _hits(p, [j3]):
                continue
            cx, cy = p.x + w / 2, p.y + h / 2
            d = {"CONS6 J1.6-K1.2": manhattan(j1p6, _pad_at(kfp, "2", cx, cy, deg, False)),
                 "MOT6 J2.6-K1.3": manhattan(j2p6, _pad_at(kfp, "3", cx, cy, deg, False))}
            if kbest is None or (max(d.values()), sum(d.values())) < kbest[0]:
                kbest = ((max(d.values()), sum(d.values())), p, d, deg)
    if kbest is None:
        raise SystemExit("K1 does not fit between the pin rows")
    _, k1, pin6, kdeg = kbest
    T.append(k1)

    # U1 under J1 (past any pegs for the Molex rule; the MJ56881 pegs may sit over it).
    u1 = Part("U1 S3-MINI-1U", u1w, u1h, 0.0, (W - u1h) / 2, "W.FL to an antenna on the lid")
    if jack != "short":
        while _hits(u1, pegs):
            u1.x = round(u1.x + 0.1, 1)
    B.append(u1)
    B += pegs
    if any(_hits(t, B) for t in j3_tabs):
        raise SystemExit("J3 shell tabs hit a bottom part")
    B += j3_tabs
    j3_tab_gap = None
    if usb == "bottom":  # J3 under the board, mouth on the y = W edge; its tabs come through on top
        fab, cy3 = bbox(*fp_of("J3"), layer="Fab"), bbox(*fp_of("J3"))
        d3, j3w = fab[3] - cy3[1], courtyard(*fp_of("J3"))[0]
        if j3_smd:
            j3w, d3 = J3_SMD_COURTYARD
        jack_pads = []
        for name in ("J1", "J2"):
            X, Y, deg = at[name]
            for q in pads(*jfp):
                dx, dy = _rot(q.x, q.y, deg)
                w, h = (q.h, q.w) if deg % 180 else (q.w, q.h)
                jack_pads.append(Part(f"{name} pad", w, h, X + dx - w / 2, Y + dy - h / 2))
        others = [q for q in T if not q.ref.endswith("pins")]  # jack bodies sit on the board too
        xs = [EDGE + i / 10 for i in range(int((L - 2 * EDGE - j3w) * 10) + 1)]
        for x in (xs if j3_end == "J1" else xs[::-1]):
            j3b = Part("J3 USB-C", j3w, d3, x, W - d3, "HRO on the bottom, long edge")
            if _hits(j3b, B):
                continue
            tabs = [Part("J3 tab", t.w, t.h, x + j3w / 2 - t.x - t.w / 2, W - fab[3] + t.y - t.h / 2)
                    for t in pads(*fp_of("J3")) if t.kind != "smd" and not j3_smd]
            if not tabs:
                B.append(j3b)
                break
            gaps = [math.hypot(max(0, max(a.x, b.x) - min(a.x + a.w, b.x + b.w)),
                               max(0, max(a.y, b.y) - min(a.y + a.h, b.y + b.h)))
                    for a in tabs for b in jack_pads]
            if min(gaps) < 0.28 or any(_hits(t, others) for t in tabs):
                continue  # 0.28: JLC plated hole to copper
            B.append(j3b)
            T.extend(tabs)
            j3_tab_gap = round(min(gaps), 2)
            break
        else:
            raise SystemExit("J3 does not fit on the bottom")

    # TC2 on the bottom: floor hole clear of the walls, guide holes under free top area.
    tw, th = courtyard(*TC2030)
    tholes = [q for q in pads(*TC2030) if q.kind == "np_thru_hole"]
    tc = None
    for deg, w, h in (((0, tw, th), (90, th, tw)) if usb == "pads" else ()):
        for i in range(int(L / 0.25) + 1):
            for j in range(int(W / 0.25) + 1):
                cx, cy = i * 0.25, j * 0.25
                p = Part("TC2 Tag-Connect", w, h, cx - w / 2, cy - h / 2, "USB + EN/IO0, floor access")
                if (p.x < EDGE - 1e-9 or p.x + w > L - EDGE + 1e-9 or p.y < EDGE - 1e-9
                        or p.y + h > W - EDGE + 1e-9 or not FLOOR_HOLE_R <= cx <= L - FLOOR_HOLE_R
                        or not FLOOR_HOLE_R - WALL_GAP_W <= cy <= W + WALL_GAP_W - FLOOR_HOLE_R
                        or _hits(p, B)):
                    continue
                hs = []
                for q in tholes:
                    dx, dy = _rot(-q.x, q.y, deg)
                    hs.append(Part("TC2 hole", q.w, q.h, cx + dx - q.w / 2, cy + dy - q.h / 2))
                if any(_hits(q, T) for q in hs):
                    continue
                key = (cx, abs(cy - W / 2))  # nearest the module end, then centred
                if tc is None or key < tc[0]:
                    tc = (key, p, hs)
    if usb == "pads":
        if tc is None:
            raise SystemExit("TC2 does not fit")
        B.append(tc[1])
        T += tc[2]

    blocks, removed = _compact_parts(knobs)
    home = {n: "top" if n in ("esd", "leds") or (n == "test pads" and tp_top) else "bottom" for n in blocks}
    pinned = {"leds", "test pads"}
    rects = {"top": sorted(free_rects(inner, T), key=_area),
             "bottom": sorted(free_rects(inner, B), key=lambda q: (q[0], q[1]))}
    avail = {s: sum(_area(q) for q in rs) for s, rs in rects.items()}
    need = {n: sum(w * h for _, w, h in v) for n, v in blocks.items()}
    names = list(blocks)
    free_names = [n for n in names if n not in pinned]
    cands = []
    for mask in range(1 << len(free_names)):
        moved = [n for i, n in enumerate(free_names) if mask >> i & 1]
        side = {n: ({"top": "bottom", "bottom": "top"}[home[n]] if n in moved else home[n]) for n in names}
        fill = {s: sum(need[n] for n in names if side[n] == s) / max(avail[s], 1e-9) for s in ("top", "bottom")}
        if max(fill.values()) <= MAX_FILL:
            cands.append((len(moved), max(fill.values()), side))
    cands.sort(key=lambda c: (c[0], c[1]))
    for _, _, side in cands[:12]:
        fills: dict[str, float] = {}
        try:
            placed = {"top": {}, "bottom": {}}
            for s in ("top", "bottom"):
                order = [n for n in names if side[n] == s]
                cut = slice_rects(rects[s], {n: need[n] for n in order})
                for n in order:
                    if not cut[n]:
                        raise SystemExit(f"{n}: no room")
                    for stand in (False, True):
                        ps = [Part(r, w, h) for r, w, h in blocks[n]]
                        try:
                            fills[f"{s} {n}"] = pack_fit(cut[n], ps, stand)
                            break
                        except SystemExit:
                            if stand:
                                raise
                    placed[s][n] = ps
        except SystemExit:
            continue
        if max(fills.values()) > MAX_FILL:
            continue
        top.update(placed["top"])
        bot.update(placed["bottom"])
        break
    else:
        raise SystemExit("blocks do not pack")

    design, _ = rev_f()
    expect = ((set(design.COMPONENTS) - removed) | ({"TC2"} if usb == "pads" else set())
              | {r for r, _ in knobs["power"].parts})
    skip = ("pins", "peg", "hole", "tab")
    real = [p.ref.split()[0] for gs in (top, bot) for grp in gs.values() for p in grp
            if p.ref.split()[-1] not in skip]
    assert sorted(real) == sorted(expect), set(real) ^ expect
    for s, gs in (("top", top), ("bottom", bot)):
        flat = [p for grp in gs.values() for p in grp]
        for i, a in enumerate(flat):
            assert a.x >= -1e-9 and a.y >= -1e-9 and a.x + a.w <= L + 1e-9 and a.y + a.h <= W + 1e-9, (s, a)
            for b in flat[i + 1:]:
                if {a.ref.split()[-1], b.ref.split()[-1]} == {"peg", "S3-MINI-1U"}:
                    continue  # MJ56881 pegs over U1
                assert not overlap(a, b), (s, a.ref, b.ref)

    stack = {"jack above board": g.height, "board": BOARD_T, "below board (module + W.FL)": BELOW}
    H = round(sum(stack.values()) + 2 * WALL + 0.5, 2)
    enclosure = (round(L + 2 * WALL, 1), round(W + 2 * WALL + 2 * WALL_GAP_W, 1), H)

    def parts3d(face: str, gs: dict) -> list[dict]:
        out = []
        for grp, ps in gs.items():
            for p in ps:
                ref = p.ref
                h = (g.height if ref.startswith(("J1 C", "J2 M")) else U1_ASSY_H if ref.startswith("U1")
                     else K1_BODY_H if ref.startswith("K1") else 0.0 if ref.split()[-1] in skip
                     else _height(ref.split()[0], knobs))
                z0, z1 = (BOARD_T, BOARD_T + h) if face == "top" else (-h, 0.0)
                out.append({"ref": ref, "group": grp, "x": round(p.x, 3), "y": round(p.y, 3),
                            "w": round(p.w, 3), "h": round(p.h, 3), "z0": round(z0, 3), "z1": round(z1, 3)})
        return out

    on_top = sorted(n for n in names if side[n] == "top")
    usb_info = ({"usb": "USB-C on the long side"} if usb == "side" else
                {"usb": "USB-C under the board, long side", "j3_tab_to_jack_copper_mm": j3_tab_gap}
                if usb == "bottom" else {})
    return {"name": f"inline2/{jack}" + (f"/usb-c beside {j3_end}" if usb == "side" else
                                         "/usb-c under the board" if usb == "bottom" else ""),
            "jack": g.label, "tp_top": tp_top, "board": (L, W),
            "fills": fills, "max_fill": max(fills.values()), "blocks_on_top": on_top,
            "k1_rotation_deg": kdeg, "pin6_manhattan_mm": pin6,
            "pass_through_manhattan_mm": pass_through(jfp, at["J1"], at["J2"]),
            "tc2_center": [round(tc[1].x + tc[1].w / 2, 2), round(tc[1].y + tc[1].h / 2, 2)] if tc else None,
            "parts_placed": len(real), "stack_mm": stack, "enclosure_mm": enclosure,
            "volume_cm3": round(enclosure[0] * enclosure[1] * enclosure[2] / 1000, 2),
            "flags": (["MJ56881 pegs land over U1 (0.8 mm into a 1.6 mm board, per HanRun's 3D model)"]
                      if jack == "short" else [])
            + (["TC2030 on the bottom: plug through an ~8 mm floor hole"] if usb == "pads"
               else ["USB-C mouth on a long side: needs a ~12 x 8 mm side-wall opening"]
               + (["J3 under the board: shell tabs come through on top"] if usb == "bottom" else []))
            + ["no mounting holes modelled (none are in the single-board variants either)"],
            "z_mm": {"board bottom face": 0.0, "board top face": BOARD_T,
                     "jack top": round(BOARD_T + g.height, 3)},
            "parts3d": {"top": parts3d("top", top), "bottom": parts3d("bottom", bot)},
            "top": top, "bottom": bot} | usb_info


def variant_inline2(jack: str = "short", tp_top: bool = True, l_span: float = 40.0,
                    usb: str = "pads", j3_end: str = "J1", j3_smd: bool = False) -> dict | None:
    """Shortest inline board (0.1 mm steps) that packs at <= MAX_FILL."""
    g = jack_geom(INLINE2_JACKS[jack])
    kw = courtyard(*fp_of("K1"))[0]
    l0 = math.ceil((2 * (JACK_MOUTH_INSET + g.depth) + 2 * GAP + kw) * 10 - 1e-6)
    for li in range(l0, l0 + int(l_span * 10) + 1):
        try:
            return layout_inline2(li / 10, jack, tp_top, usb, j3_end, j3_smd)
        except SystemExit:
            continue
    return None


def main_inline2() -> dict:
    rows = []
    for jack in ("short", "molex"):
        for tp_top in (True, False):
            rows.append((f"{JACKS[INLINE2_JACKS[jack]][2]}, test pads on {'top' if tp_top else 'the bottom'}",
                         variant_inline2(jack, tp_top)))
    drawn = [(f"{n}: board {v['board'][0]:.1f} x {v['board'][1]:.1f} mm, {v['volume_cm3']:.1f} cm³", v)
             for n, v in rows if v]
    (HERE / "floorplan_inline2.svg").write_text(svg_stack(drawn))
    out = {"rules": {"MAX_FILL": MAX_FILL, "GAP": GAP, "EDGE": EDGE, "WALL": WALL, "BELOW": BELOW,
                     "JACK_MOUTH_INSET": JACK_MOUTH_INSET, "PART_HEIGHT": PART_HEIGHT,
                     "frame": "x from J1's mouth end, y across, seen from above; bottom face seen "
                              "through the board; z = 0 at the board's bottom face"},
           "knobs": {**STACK_KNOBS, "power": TPS62933.label},
           "variants": {n: ({k: x for k, x in v.items() if k not in ("top", "bottom")}
                            | {"fills": {k: round(x, 2) for k, x in v["fills"].items()},
                               "max_fill": round(v["max_fill"], 2)}) if v else None for n, v in rows}}
    (HERE / "floorplan_inline2.json").write_text(json.dumps(out, indent=2) + "\n")
    print("| Inline variant | Board | Enclosure L x W x H | cm³ | Max fill | Top blocks | "
          "Pin 6 CONS / MOT (mm) | +8V / GND pass-through (mm) |")
    print("|---|---|---|---|---|---|---|---|")
    for n, v in rows:
        if not v:
            print(f"| {n} | no fit | | | | | | |")
            continue
        p, t = v["pin6_manhattan_mm"], v["pass_through_manhattan_mm"]
        print(f"| {n} | {v['board'][0]:.1f} x {v['board'][1]:.1f} | "
              f"{' x '.join(f'{x:.1f}' for x in v['enclosure_mm'])} | {v['volume_cm3']:.1f} | "
              f"{v['max_fill']:.2f} | {', '.join(v['blocks_on_top'])} | "
              f"{p['CONS6 J1.6-K1.2']:.1f} / {p['MOT6 J2.6-K1.3']:.1f} | "
              f"{t['+8V J1.2-J2.2']:.1f}, {t['+8V J1.8-J2.8']:.1f} / {t['GND J1.1-J2.1']:.1f}, "
              f"{t['GND J1.7-J2.7']:.1f} |")
    for n, v in rows:
        if v:
            print(n, {k: round(x, 2) for k, x in v["fills"].items()}, "TC2 at", v["tc2_center"],
                  "pass-through", v["pass_through_manhattan_mm"])
    return out


def main_inline_usb() -> dict:
    """inline2/short with Rev F's USB-C back on a long side, J3 beside either jack."""
    rows = []
    for end in ("J1", "J2"):
        for tp_top in (True, False):
            rows.append((f"USB-C beside {end}, test pads on {'top' if tp_top else 'the bottom'}",
                         variant_inline2("short", tp_top, usb="side", j3_end=end)))
    for end in ("J1", "J2"):
        for tp_top in (True, False):
            rows.append((f"USB-C under the board, first fit from the {end} end, test pads on "
                         f"{'top' if tp_top else 'the bottom'}",
                         variant_inline2("short", tp_top, usb="bottom", j3_end=end)))
    for usb, ends in (("side", ("J1", "J2")), ("bottom", ("J1", "J2"))):
        for end in ends:
            for tp_top in (True, False):
                where = f"beside {end}" if usb == "side" else f"under the board from the {end} end"
                rows.append((f"all-SMD USB-C (TYPE-C-31-M-22) {where}, test pads on {'top' if tp_top else 'the bottom'}",
                             variant_inline2("short", tp_top, usb=usb, j3_end=end, j3_smd=True)))
    drawn = [(f"{n}: board {v['board'][0]:.1f} x {v['board'][1]:.1f} mm, {v['volume_cm3']:.1f} cm³", v)
             for n, v in rows if v]
    (HERE / "floorplan_inline_usb.svg").write_text(svg_stack(drawn))
    out = {"knobs": {**STACK_KNOBS, "usb": "hro16 on a long side", "power": TPS62933.label},
           "variants": {n: ({k: x for k, x in v.items() if k not in ("top", "bottom")}
                            | {"fills": {k: round(x, 2) for k, x in v["fills"].items()},
                               "max_fill": round(v["max_fill"], 2)}) if v else None for n, v in rows}}
    (HERE / "floorplan_inline_usb.json").write_text(json.dumps(out, indent=2) + "\n")
    for n, v in rows:
        if not v:
            print(f"{n}: no fit")
            continue
        p = v["pin6_manhattan_mm"]
        print(f"{n}: board {v['board'][0]:.1f} x {v['board'][1]:.1f}, box "
              f"{' x '.join(f'{x:.1f}' for x in v['enclosure_mm'])}, {v['volume_cm3']:.1f} cm³, "
              f"fill {v['max_fill']:.2f}, top {v['blocks_on_top']}, "
              f"pin6 {p['CONS6 J1.6-K1.2']:.1f}/{p['MOT6 J2.6-K1.3']:.1f}")
    return out


def main() -> None:
    import sys
    if sys.argv[1:] == ["compact"]:
        main_compact()
        return
    if sys.argv[1:] == ["stack"]:
        main_stack()
        return
    if sys.argv[1:] == ["inline2"]:
        main_inline2()
        return
    if sys.argv[1:] == ["inline-usb"]:
        main_inline_usb()
        return
    v = variant_coupler()
    (HERE / "floorplan.svg").write_text(svg(v))
    summary = {k: v[k] for k in ("name", "board", "parts_placed", "fills", "stack_mm", "enclosure_mm")}
    summary["fills"] = {k: round(x, 2) for k, x in v["fills"].items()}
    (HERE / "floorplan.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    for name, row in main_inline()["sweeps"].items():
        best = row["max fill <= 0.55"]
        print(f"inline {name}: " + (f"{best['board'][0]:.1f} x {best['board'][1]:.1f} mm board, "
                                    f"enclosure {best['enclosure_mm']}" if best else "no fit"))


if __name__ == "__main__":
    main()
