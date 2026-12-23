#!/usr/bin/python3
"""Validate treddy_case.scad against kicad/Treddy.kicad_pcb (Treddy, Rev I).

Run with /usr/bin/python3 (needs KiCad's pcbnew module and numpy):
    /usr/bin/python3 validate_enclosure.py [--pcb PATH | --board PATH] [--no-render] [--write-stl]

1. Re-reads the board (outline, J1/J2/J3, LEDs, SW1/SW2, U1 + W.FL, every
   footprint bbox) and checks the SCAD's board-derived constants against it.
2. Renders base/lid with the pinned OpenSCAD docker image (else a local
   `openscad`, else the CSG steps are reported SKIPPED) and checks the meshes:
   closed manifold, positive volume, outer size.
3. Interference probes done as CSG: the assembled case against a solid envelope
   of every component, plug / jack aperture / USB overmold / button rod / LED
   beam / antenna / pigtail (all must be empty), plus positive probes (ledges,
   feet, light pipes, guide tubes must exist) and wall-thickness columns.
One PASS/FAIL line per probe.  Exit status 0 only if everything that ran passed.
Component heights are datasheet-class numbers, not 3D-model data (see TOP_H).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]                      # mounted into the container: the font lives in kotlin/
DEFAULT_PCB = HERE.parent / "kicad" / "Treddy.kicad_pcb"
SCAD = HERE / "treddy_case.scad"
OPENSCAD_IMAGE = "openscad/openscad@sha256:147e48525bec392bcf628d7a6d5ea4ccac71b16251952328f86e1061cbf47c37"
LW = 0.05                                    # half of the 0.1 mm Fab/Edge line width

# Heights above (top F.Cu) / below (bottom B.Cu) the board face, mm.
# Rev I is single-sided F.Cu-only (B.Cu carries only bare unpopulated test pads TP1..TP13).
TOP_H = {"J1": 12.5, "J2": 12.5, "K1": 5.2,
         "U1": 4.0,          # module 2.4 + W.FL plug + cable bend: the 4.0 budget
         "J3": 3.26, "L1": 2.0, "C1": 1.8, "C6": 1.8, "SW1": 1.6, "SW2": 1.6}
TOP_DEFAULT = 1.2           # everything else on F.Cu is under 1.2 mm
BOT_H: dict[str, float] = {}
BOT_DEFAULT = 0.2           # bare test-pad solder/mask margin under B.Cu
# MJ56881 mouth, measured from the jack STL (heights above the board top, half widths)
APERTURE = [(6.2, 1.9, 9.3), (3.5, 9.3, 10.6), (2.3, 10.6, 12.1)]
FAILS: list[str] = []
NOTES: list[str] = []


def check(ok: bool, msg: str) -> None:
    print(("PASS  " if ok else "FAIL  ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


def scad_num(src: str, name: str) -> float:
    m = re.search(rf"(?<![\w.]){name}\s*=\s*(-?\d+(?:\.\d+)?)\s*;", src)
    if not m:
        raise SystemExit(f"SCAD is missing numeric assignment {name}")
    return float(m.group(1))


def scad_vec(src: str, name: str) -> list[float]:
    m = re.search(rf"(?<![\w.]){name}\s*=\s*\[\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\]\s*;", src)
    if not m:
        raise SystemExit(f"SCAD is missing vector assignment {name}")
    return [float(m.group(1)), float(m.group(2))]


def scad_spans(src: str, name: str) -> list[tuple[str, float, float]]:
    m = re.search(rf"(?<![\w.]){name}\s*=\s*\[(.*?)\]\s*;", src, re.S)
    if not m:
        raise SystemExit(f"SCAD is missing list {name}")
    return [(e, float(a), float(b)) for e, a, b in re.findall(r'\[\s*"(\w+)"\s*,\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\]', m.group(1))]


def load_board(pcb: Path):
    try:
        import pcbnew
    except ImportError:
        raise SystemExit("pcbnew not importable: run with /usr/bin/python3")
    if not pcb.is_file():
        raise SystemExit(f"board file not found: {pcb} (pass --board PATH)")
    b = pcbnew.LoadBoard(str(pcb))
    mm = 1e-6
    edges = [d.GetBoundingBox() for d in b.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
    # Edge.Cuts lines are drawn with 0.1 mm width: the outline is their centre line.
    x0 = min(e.GetLeft() for e in edges) * mm + LW
    y0 = min(e.GetTop() for e in edges) * mm + LW
    x1 = max(e.GetRight() for e in edges) * mm - LW
    y1 = max(e.GetBottom() for e in edges) * mm - LW

    def rel(bb):
        return [bb.GetLeft() * mm - x0, bb.GetTop() * mm - y0, bb.GetRight() * mm - x0, bb.GetBottom() * mm - y0]

    def crt_shapes(f):
        return [rel(g.GetBoundingBox()) for g in f.GraphicalItems() if g.GetClass() == "PCB_SHAPE" and g.GetLayerName() in ("F.Courtyard", "B.Courtyard")]

    def fab_shapes(f):
        return [rel(g.GetBoundingBox()) for g in f.GraphicalItems() if g.GetClass() == "PCB_SHAPE" and g.GetLayerName() in ("F.Fab", "B.Fab")]

    parts = {}
    for f in b.GetFootprints():
        ref = f.GetReference()
        if ref.startswith("FID"):
            continue
        pos = f.GetPosition()
        p = dict(side="top" if f.GetLayerName() == "F.Cu" else "bot", box=rel(f.GetBoundingBox(False, False)),
                 at=(pos.x * mm - x0, pos.y * mm - y0), rot=f.GetOrientationDegrees())
        fab = fab_shapes(f)
        if ref in ("U1", "J3") and fab:
            # footprint bbox includes courtyard/pads: the fab outline is the body
            u = [min(s[0] for s in fab) + LW, min(s[1] for s in fab) + LW, max(s[2] for s in fab) - LW, max(s[3] for s in fab) - LW]
            if ref == "J3":   # the single large fab rect is the shell; the rest are pad marks
                big = max(fab, key=lambda s: (s[2] - s[0]) * (s[3] - s[1]))
                u = [big[0] + LW, big[1] + LW, big[2] - LW, big[3] - LW]
            p["body"] = u
            p["box"] = u
        if ref in ("SW1", "SW2") and fab:
            big = max(fab, key=lambda s: (s[2] - s[0]) * (s[3] - s[1]))
            p["body"] = [big[0] + LW, big[1] + LW, big[2] - LW, big[3] - LW]
        if ref in ("J1", "J2"):   # footprint bbox includes pegs/pins: the courtyard is the body (STL body is 12.95 deep)
            c = crt_shapes(f)
            p["fpbox"] = p["box"]
            p["box"] = [min(s[0] for s in c) + LW, min(s[1] for s in c) + LW, max(s[2] for s in c) - LW, max(s[3] for s in c) - LW]
        if ref == "U1":   # W.FL footprint marker: the ~1.55 mm square on the fab layer, well inside the module outline
            m = p["box"]
            sq = [s for s in fab if 1.3 < s[2] - s[0] < 1.8 and 1.3 < s[3] - s[1] < 1.8
                  and min((s[0] + s[2]) / 2 - m[0], m[2] - (s[0] + s[2]) / 2, (s[1] + s[3]) / 2 - m[1], m[3] - (s[1] + s[3]) / 2) > 1.0]
            if sq:
                s = sq[0]
                p["wfl"] = ((s[0] + s[2]) / 2, (s[1] + s[3]) / 2)
        parts[ref] = p
    return dict(w=x1 - x0, h=y1 - y0, t=b.GetDesignSettings().GetBoardThickness() * mm, parts=parts)


def to_rel(p: Path) -> str:
    return str(p.resolve().relative_to(REPO))


def run_openscad(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    if shutil.which("docker"):
        have = subprocess.run(["docker", "image", "inspect", OPENSCAD_IMAGE], capture_output=True)
        if have.returncode == 0:
            return subprocess.run(["docker", "run", "--rm", "--init", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
                                   "-v", f"{REPO}:/w", "-w", f"/w/{to_rel(cwd)}", OPENSCAD_IMAGE, "openscad", *args],
                                  capture_output=True, text=True)
    if shutil.which("openscad"):
        return subprocess.run(["openscad", *args], capture_output=True, text=True, cwd=cwd)
    return subprocess.CompletedProcess(args, 127, "", "no openscad (docker image or local binary)")


def read_stl(path: Path) -> np.ndarray:
    txt = path.read_text()
    v = re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", txt)
    return np.array(v, dtype=float).reshape(-1, 3, 3)


def mesh_report(tri: np.ndarray):
    if len(tri) == 0:
        return 0.0, None, None, True
    vol = float(np.einsum("ij,ij->i", tri[:, 0], np.cross(tri[:, 1], tri[:, 2])).sum() / 6)
    pts = tri.reshape(-1, 3)
    idx: dict = {}
    ids = np.array([idx.setdefault(tuple(np.round(p, 4)), len(idx)) for p in pts]).reshape(-1, 3)
    directed: dict[tuple[int, int], int] = {}
    for a, b, c in ids:
        for e in ((a, b), (b, c), (c, a)):
            directed[e] = directed.get(e, 0) + 1
    closed = all(n == 1 and (e[1], e[0]) in directed for e, n in directed.items())
    return vol, pts.min(0), pts.max(0), closed


def box_scad(x0, y0, z0, x1, y1, z1):
    return f"translate([{x0:.4f},{y0:.4f},{z0:.4f}]) cube([{x1-x0:.4f},{y1-y0:.4f},{z1-z0:.4f}]);"


def strip_free(boxes, edge, a, b, bw, bl, depth, margin):
    """True if no component box (grown by margin) touches the edge strip [edge, edge+depth] over a..b."""
    for (x0, y0, x1, y1) in boxes:
        x0, y0, x1, y1 = x0 - margin, y0 - margin, x1 + margin, y1 + margin
        if edge == "y0" and x1 > a and x0 < b and y0 < depth and y1 > 0: return False
        if edge == "y1" and x1 > a and x0 < b and y1 > bw - depth and y0 < bw: return False
        if edge == "x0" and y1 > a and y0 < b and x0 < depth and x1 > 0: return False
        if edge == "x1" and y1 > a and y0 < b and x1 > bl - depth and x0 < bl: return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", "--pcb", dest="board", type=Path, default=DEFAULT_PCB, help=f"board file (default {DEFAULT_PCB})")
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--write-stl", action="store_true", help="write treddy_base.stl / treddy_lid.stl here")
    ap.add_argument("--jobs", type=int, default=8)
    opts = ap.parse_args()

    src = SCAD.read_text()
    bd = load_board(opts.board)
    P = bd["parts"]
    L, W = bd["w"], bd["h"]
    print(f"board {opts.board}\n      {L:.2f} x {W:.2f} mm, {bd['t']:.2f} thick, {len(P)} footprints")

    # ---- 1: SCAD constants vs the board ----------------------------------
    n = lambda k: scad_num(src, k)
    check(abs(L - n("board_l")) < 0.02 and abs(W - n("board_w")) < 0.02, f"board_l/board_w match the outline ({L:.2f} x {W:.2f})")
    check(abs(bd["t"] - n("board_t")) < 0.05, f"board_t matches the stackup ({bd['t']:.2f})")
    for ref, key in (("J1", "j1_yc"), ("J2", "j2_yc")):
        check(abs(P[ref]["at"][1] - n(key)) < 0.03, f"{key} = {ref} footprint Y ({P[ref]['at'][1]:.2f})")
    jf = n("jack_front")
    check(abs(P["J1"]["fpbox"][0] + LW - jf) < 0.03, f"J1 mouth {P['J1']['fpbox'][0] + LW:.2f} mm inside X=0 (jack_front {jf})")
    check(abs(L - (P["J2"]["fpbox"][2] - LW) - jf) < 0.03, f"J2 mouth {L - P['J2']['fpbox'][2] + LW:.2f} mm inside X=board_l (jack_front {jf})")
    check(P["J1"]["box"][0] < 0.3 and P["J2"]["box"][2] > L - 0.3, "J1 opens off X=0 (CONSOLE), J2 off X=board_l (MOTOR)")
    check(abs(P["J3"]["at"][0] - n("usb_xc")) < 0.03 and abs((P["J3"]["body"][0] + P["J3"]["body"][2]) / 2 - n("usb_xc")) < 0.03,
          f"usb_xc = J3 X = shell centre ({P['J3']['at'][0]:.2f})")
    check(abs(P["J3"]["body"][3] - n("usb_mouth_y")) < 0.03, f"usb_mouth_y = J3 shell front ({P['J3']['body'][3]:.2f}; board edge {W:.2f})")
    check(abs((P["J3"]["body"][3] - P["J3"]["body"][1]) - 7.35) < 0.15 and abs((P["J3"]["body"][2] - P["J3"]["body"][0]) - 8.94) < 0.15,
          f"J3 shell footprint {P['J3']['body'][2]-P['J3']['body'][0]:.2f} x {P['J3']['body'][3]-P['J3']['body'][1]:.2f} (datasheet 8.94 x 7.35)")
    for key, ref in (("led1", "LED1"), ("led2", "LED2"), ("sw1", "SW1"), ("sw2", "SW2")):
        v = scad_vec(src, key)
        c = P[ref]["at"]
        check(abs(v[0] - c[0]) < 0.03 and abs(v[1] - c[1]) < 0.03, f"{key} = {ref} centre ({c[0]:.2f}, {c[1]:.2f})")
    for key, ref in (("sw1", "SW1"), ("sw2", "SW2")):
        bb = P[ref]["body"]
        cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
        v = scad_vec(src, key)
        check(abs(v[0] - cx) < 0.3 and abs(v[1] - cy) < 0.3, f"{ref} fab body centre ({cx:.2f}, {cy:.2f}) is within 0.3 mm of {key} (button axis)")
    wf = P["U1"].get("wfl")
    wv = scad_vec(src, "wfl")
    check(wf is not None and abs(wv[0] - wf[0]) < 0.03 and abs(wv[1] - wf[1]) < 0.03,
          f"wfl = U1 W.FL footprint marker ({wf[0]:.2f}, {wf[1]:.2f})" if wf else "wfl: U1 has no W.FL marker on the fab layer")
    u1 = P["U1"]["box"]
    check(abs((u1[2] - u1[0]) - 15.4) < 0.1 and abs((u1[3] - u1[1]) - 15.4) < 0.1, f"U1 body {u1[2]-u1[0]:.2f} x {u1[3]-u1[1]:.2f} (module 15.4 x 15.4)")
    bot_populated = [r for r, p in P.items() if p["side"] == "bot" and not r.startswith("TP")]
    check(len(bot_populated) == 0, f"single-sided F.Cu assembly: {len(bot_populated)} populated parts on B.Cu")
    check(abs(n("sw_h") - TOP_H["SW1"]) < 1e-9 and abs(n("j3_h") - TOP_H["J3"]) < 1e-9 and abs(n("jack_h") - TOP_H["J1"]) < 1e-9,
          "scad sw_h / j3_h / jack_h equal the heights the probes use")
    floor_t, under = n("floor_t"), n("under")
    zb0 = floor_t + under
    zbt = zb0 + n("board_t")
    check(under >= 0.4 - 1e-9, f"under-board clearance {under:.2f} mm for bare B.Cu + pad/solder margin (>= 0.4)")
    check(n("head") - n("jack_h") >= 0.2 - 1e-9, f"ceiling {n('head') - n('jack_h'):.2f} mm above the jack tops (>= 0.2)")
    check(n("head") - max(h for r, h in TOP_H.items() if r not in ("J1", "J2")) >= 0.2,
          f"ceiling clear of all F.Cu parts (max non-jack {max(h for r, h in TOP_H.items() if r not in ('J1', 'J2')):.2f} mm)")
    gap = n("gap")
    wall_x, wall_y0, wall_y1, ceil_t = n("wall_x"), n("wall_y0"), n("wall_y1"), n("ceil_t")
    out_l = L + 2 * gap + 2 * wall_x
    out_w = W + 2 * gap + wall_y0 + wall_y1
    z_top = zbt + n("head") + ceil_t
    check(abs(jf) < 0.02, f"RJ45 jack mouths recessed flush with PCB short edges (jack_front {jf:.2f}, wall recess {gap+wall_x:.2f} mm)")
    check(abs(W - n("usb_mouth_y")) < 0.02,
          f"J3 USB-C mouth recessed flush with PCB Y=board_w edge (usb_mouth_y {n('usb_mouth_y'):.2f}, wall recess {gap+wall_y1:.2f} mm)")
    check(wall_y0 - n("groove_depth") >= 0.4 - 1e-9, f"Y=0 wall behind pigtail groove {wall_y0 - n('groove_depth'):.2f} mm (>= 0.4)")
    check(min((wall_x - gap) / 2, (wall_y0 - gap) / 2, (wall_y1 - gap) / 2) >= 0.5 - 1e-9,
          f"lap joint half-wall thickness >= 0.50 mm ({min((wall_x-gap)/2, (wall_y0-gap)/2, (wall_y1-gap)/2):.2f})")
    usb_lip = zbt + n("j3_h") / 2 - n("usb_oh") / 2
    check(usb_lip >= 0.6 - 1e-9, f"wall below USB-C opening {usb_lip:.2f} mm (>= 0.6)")
    check(abs(n("usb_bevel") - 0.4) < 1e-9, f"USB-C outer bevel {n('usb_bevel'):.2f} mm (== 0.40)")
    check(ceil_t - n("lab_depth") >= 0.8 - 1e-9 and floor_t >= 0.8 - 1e-9,
          f"solid plastic behind engraved labels >= 0.8 mm (ceil {ceil_t - n('lab_depth'):.2f}, flat floor {floor_t:.2f})")
    # button access numbers (top lid over F.Cu SW1/SW2)
    sw_tip = zbt + n("sw_h")
    tube_bot = sw_tip + n("btn_gap")
    recess = z_top - sw_tip
    check(recess >= 2.0, f"plunger recess below the outer lid surface {recess:.2f} mm (>= 2.0)")
    check(abs(n("btn_gap") - 0.5) < 1e-9 and n("btn_d") >= 2.2, f"tube stops {n('btn_gap'):.1f} mm above the switch, bore {n('btn_d'):.1f} mm (>= 2.2)")
    check("rotate([180, 0, 0]) lid()" in src and "mirror([0, 0, 1])" not in src,
          "lid_print uses 180 deg rotation (true chirality) rather than mirror([0, 0, 1])")
    # ledges / feet free of components (strip test from the board's own boxes)
    top_boxes = [p["box"] for r, p in P.items() if p["side"] == "top"]
    bot_boxes = [p["box"] for r, p in P.items() if p["side"] == "bot" and not r.startswith("TP")]
    ledges, feet = scad_spans(src, "ledges"), scad_spans(src, "feet")
    li, fi = n("ledge_in"), n("foot_in")
    bad = [s for s in ledges if not strip_free(bot_boxes, s[0], s[1], s[2], W, L, li, 0.15)]
    check(len(ledges) >= 3 and not bad, f"{len(ledges)} ledge spans (>= 3) lie in edge strips free of bottom parts (0.15 margin)" + (f"; bad {bad}" if bad else ""))
    bad = [s for s in feet if not strip_free(top_boxes, s[0], s[1], s[2], W, L, fi, 0.15)]
    check(len(feet) >= 2 and not bad, f"{len(feet)} foot spans (>= 2) lie in edge strips free of top parts (0.15 margin)" + (f"; bad {bad}" if bad else ""))

    # ---- 2/3: render + mesh checks + CSG probes --------------------------
    can_render = not opts.no_render and run_openscad(["--version"], HERE).returncode == 0
    if not can_render:
        NOTES.append("OpenSCAD not available or --no-render: meshes and CSG probes NOT run")
        print("SKIP  mesh + interference checks (no openscad)")
    else:
        tmp = Path(tempfile.mkdtemp(prefix="ttcase_", dir=HERE))
        try:
            meshes = {}

            def render(item):
                part, fname = item
                r = run_openscad(["-D", f'part="{part}"', "-o", fname, "../treddy_case.scad"], tmp)
                return part, fname, r
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                for part, fname, r in ex.map(render, (("base", "treddy_base.stl"), ("lid_print", "treddy_lid.stl"))):
                    if r.returncode != 0 or "WARNING" in r.stderr or "ERROR" in r.stderr:
                        check(False, f"render {part}: rc={r.returncode} {r.stderr[-300:]}")
                        continue
                    tri = read_stl(tmp / fname)
                    vol, lo, hi, closed = mesh_report(tri)
                    meshes[part] = (lo, hi)
                    check(vol > 0 and closed, f"{part}: closed manifold, volume {vol:.0f} mm3, {len(tri)} triangles, no OpenSCAD warnings (font + text rendered)")
                    if opts.write_stl:
                        shutil.copy(tmp / fname, HERE / fname)
            if "base" in meshes:
                size = meshes["base"][1] - meshes["base"][0]
                check(abs(size[0] - out_l) < 0.01 and abs(size[1] - out_w) < 0.01, f"base outer X = {size[0]:.2f}, Y = {size[1]:.2f} (computed {out_l:.2f} x {out_w:.2f})")
                print(f"      base height {size[2]:.2f}")
            if "lid_print" in meshes:
                lo, hi = meshes["lid_print"]
                print(f"      lid (flipped for print) height {hi[2]-lo[2]:.2f}; assembled total height {z_top:.2f}")
                target_h = floor_t + under + bd["t"] + 12.7 + ceil_t
                check(abs(z_top - target_h) <= 0.1, f"assembled height {z_top:.2f} matches Rev I target {target_h:.2f}")

            probes: dict[str, tuple[str, str]] = {}   # name -> (envelope scad, kind)
            tb, bb_ = [], []
            uc, um = n("usb_xc"), n("usb_mouth_y")
            zax = zbt + n("j3_h") / 2
            usb_pill = "\n".join(
                f"translate([{uc + sx * (4.47 - 1.25):.4f},{um - 7.35:.4f},{zax + sz * (n('j3_h') / 2 - 1.25):.4f}]) "
                f"rotate([-90,0,0]) cylinder(h={40 - (um - 7.35):.4f}, r=1.25, $fn=24);"
                for sx in (-1, 1) for sz in (-1, 1)
            )
            for ref, p in P.items():
                x0, y0, x1, y1 = p["box"]
                if p["side"] == "top":
                    if ref == "J3":
                        tb.append(
                            f"hull(){{ "
                            + "\n".join(
                                f"translate([{uc + sx * (4.47 - 1.25):.4f},{y0:.4f},{zax + sz * (n('j3_h') / 2 - 1.25):.4f}]) "
                                f"rotate([-90,0,0]) cylinder(h={y1 - y0:.4f}, r=1.25, $fn=24);"
                                for sx in (-1, 1) for sz in (-1, 1)
                            )
                            + " }"
                        )
                    else:
                        tb.append(box_scad(x0, y0, zbt, x1, y1, zbt + TOP_H.get(ref, TOP_DEFAULT)))
                else:
                    bb_.append(box_scad(x0, y0, zb0 - BOT_H.get(ref, BOT_DEFAULT), x1, y1, zb0))
            probes["top components (J 12.5, K1 5.2, U1 4.0, J3 3.26, L1 2.0, C1/C6 1.8, SW 1.6, rest 1.2)"] = ("\n".join(tb), "empty")
            probes["bottom B.Cu bare test pads (0.2 mm pad/solder margin)"] = ("\n".join(bb_), "empty")
            probes["board"] = (box_scad(0, 0, zb0, L, W, zbt), "empty")
            for tag, yc, xs in (("J1", n("j1_yc"), -15.0), ("J2", n("j2_yc"), L + 15.0)):
                xa, xb = (xs, jf + 2) if tag == "J1" else (L - jf - 2, xs)
                plug = [box_scad(xa, yc - 5.85, zbt + 1.9, xb, yc + 5.85, zbt + 9.3),
                        box_scad(xa, yc - 2.3, zbt + 9.3, xb, yc + 2.3, zbt + 12.1)]
                probes[f"{tag} plug envelope (11.7 wide body + latch)"] = ("\n".join(plug), "empty")
                ap_ = [box_scad(xa, yc - hw, zbt + z0, xb, yc + hw, zbt + z1) for hw, z0, z1 in APERTURE]
                probes[f"{tag} jack mouth aperture (STL: 12.4 x 7.4 + latch slot) clear of wall"] = ("\n".join(ap_), "empty")
            probes["USB-C shell/plug through pill slot (8.94 x 3.26, R1.25)"] = (f"hull(){{ {usb_pill} }}", "empty")
            outer_y1 = W + gap + wall_y1
            probes["USB-C overmold 12.35 x 6.5 outside South outer wall"] = (box_scad(uc - 6.175, outer_y1 + 0.05, zax - 3.25, uc + 6.175, 40, zax + 3.25), "empty")
            for k in (1, 2):
                v = scad_vec(src, f"led{k}")
                probes[f"LED{k} beam"] = (f"translate([{v[0]},{v[1]},{zbt+0.9}]) cylinder(h=30, d=1.4, $fn=24);", "empty")
                probes[f"LED{k} light pipe present above the LED"] = (f"translate([{v[0]},{v[1]},{zbt+2.0}]) cylinder(h=10, d=2.7, $fn=24);", "present")
            for ref, k in (("SW1", "sw1"), ("SW2", "sw2")):
                c = P[ref]["at"]
                probes[f"{ref} 2.0 mm tool: lid top -> pinhole -> guide tube -> plunger tip"] = (
                    f"translate([{c[0]},{c[1]},{sw_tip:.4f}]) cylinder(h={z_top + 6 - sw_tip:.4f}, d=2.0, $fn=32);", "empty")
                probes[f"{ref} guide tube present, bottom {n('btn_gap'):.1f} mm above the switch"] = (
                    f"translate([{c[0]},{c[1]},{tube_bot}]) difference(){{cylinder(h=0.5, d=3.7, $fn=32); translate([0,0,-1]) cylinder(h=2, d=2.5, $fn=32);}}", "present")
            ax0, al = n("ant_x0"), n("ant_l")
            az0 = zbt + float(re.search(r"ant_z0\s*=\s*zbt\s*\+\s*([\d.]+)", src).group(1))
            ah = n("ant_h")
            probes["FPC antenna (35x6x0.2 on the Y=0 wall)"] = (box_scad(ax0, -0.4, az0, ax0 + al, -0.2, az0 + ah), "empty")
            gx = wv[0]
            cz = zbt + 3.2
            probes["W.FL pigtail 1.13 mm: F.Cu U1 connector -> Y=0 wall -> up the groove"] = (
                f"translate([{gx},{wv[1]:.3f},{cz}]) rotate([90,0,0]) cylinder(h={wv[1]+0.72:.3f}, d=1.13, $fn=16);\n"
                f"translate([{gx},-0.72,{cz}]) cylinder(h={az0 + 1 - cz:.3f}, d=1.13, $fn=16);", "empty")
            for e, a, b in ledges:
                if e == "y0": r_ = (a - 0.05, 0, b + 0.05, 1.0)
                elif e == "y1": r_ = (a - 0.05, W - 1.0, b + 0.05, W)
                elif e == "x0": r_ = (0, a - 0.05, 1.0, b + 0.05)
                else: r_ = (L - 1.0, a - 0.05, L, b + 0.05)
                probes[f"ledge {e} {a}..{b} touches the board underside"] = (box_scad(r_[0], r_[1], zb0 - 0.2, r_[2], r_[3], zb0), "present")
            for e, a, b in feet:
                if e == "y0": r_ = (a - 0.05, 0, b + 0.05, 1.0)
                elif e == "y1": r_ = (a - 0.05, W - 1.0, b + 0.05, W)
                elif e == "x0": r_ = (0, a - 0.05, 1.0, b + 0.05)
                else: r_ = (L - 1.0, a - 0.05, L, b + 0.05)
                probes[f"foot {e} {a}..{b} within 0.1 mm over the board top"] = (box_scad(r_[0], r_[1], zbt, r_[2], r_[3], zbt + 0.2), "present")
            # wall thickness: solid volume of a 0.2 x 0.2 mm column through each wall/floor/ceiling
            zc = zbt + n("head")
            px = L - 6.0
            cols = {
                "Y=0 wall": (box_scad(px, -4, 3.0, px + 0.2, 0, 3.2), wall_y0),
                "Y=board_w wall": (box_scad(10.0, W, 3.0, 10.2, W + 4, 3.2), wall_y1),
                "X=0 wall": (box_scad(-4, 2.0, 3.0, 0, 2.2, 3.2), wall_x),
                "X=board_l wall": (box_scad(L, 2.0, 3.0, L + 4, 2.2, 3.2), wall_x),
                "floor": (box_scad(px, 8.0, -1, px + 0.2, 8.2, 3.0), floor_t),
                "ceiling": (box_scad(px, 14.5, zc - 1.0, px + 0.2, 14.7, z_top + 2.0), ceil_t),
            }
            for k, (env, t) in cols.items():
                probes[f"wall thickness: {k}"] = (env, f"thick:{t}")
            probes["@base vs lid do not intersect"] = ("", "empty")
            probes["NEGATIVE CONTROL (box in the floor, must hit)"] = (box_scad(5, 5, 0.5, 10, 10, 2.5), "control")
            wscad = (
                'include <../../treddy_case.scad>\n'
                'module case(){ union(){ base(); lid(); } }\n'
                'module env(){ translate([0, board_w, 0]) mirror([0, 1, 0]) union(){ ENV } }\n'
                'intersection(){ case(); env(); }\n'
            )

            def one(item):
                name, (env, kind) = item
                d = tmp / re.sub(r"\W+", "_", name)[:60]
                d.mkdir()
                (d / "probe.scad").write_text('include <../../treddy_case.scad>\nintersection(){ base(); lid(); }\n' if name.startswith("@") else wscad.replace("ENV", env))
                r = run_openscad(["-D", 'part="none"', "-D", "labels=false", "-o", "out.stl", "probe.scad"], d)
                tri = read_stl(d / "out.stl") if (d / "out.stl").exists() else np.zeros((0, 3, 3))
                vol = abs(mesh_report(tri)[0]) if len(tri) else 0.0
                empty = "empty" in r.stderr.lower() or not (d / "out.stl").exists()
                bad = r.returncode != 0 and not empty
                return name, kind, bad, vol, (r.stderr[-300:] if bad else "")

            with concurrent.futures.ThreadPoolExecutor(max_workers=opts.jobs) as ex:
                for name, kind, bad, vol, err in ex.map(one, probes.items()):
                    if bad:
                        check(False, f"probe {name}: OpenSCAD error {err}")
                    elif kind == "present":
                        check(vol > 0.02, f"{name}: {vol:.2f} mm3 of plastic")
                    elif kind == "control":
                        check(vol > 1.0, f"control: probe machinery detects a known overlap ({vol:.1f} mm3)")
                    elif kind.startswith("thick:"):
                        want = float(kind[6:])
                        got = vol / 0.04 if vol else 0.0
                        check(abs(got - want) < 0.02, f"{name}: measured {got:.2f} mm (wanted {want})")
                    else:
                        check(vol < 1e-6, f"{name}: intersection {vol:.3f} mm3")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    print()
    for m in NOTES:
        print("NOTE  " + m)
    print(f"outer (computed) {out_l:.2f} x {out_w:.2f} x {z_top:.2f} mm; plunger recess {recess:.2f} mm; tube bottom {tube_bot:.2f} mm")
    print("RESULT " + ("FAILED: " + "; ".join(FAILS) if FAILS else "all checks that ran passed"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
