#!/usr/bin/python3
"""Validate treddy_case.scad against ../board.kicad_pcb (usbc_vert_40x26_prod).

Run with /usr/bin/python3 (needs KiCad's pcbnew module and numpy):
    /usr/bin/python3 validate_enclosure.py [--pcb PATH | --board PATH] [--no-render] [--write-stl]

1. Re-reads the board (outline, J1/J2, vertical J3, LED1/LED2, every footprint bbox)
   and checks the SCAD's board-derived constants against it.
2. Renders base/lid with the pinned OpenSCAD docker image (else a local `openscad`,
   else the CSG steps are reported SKIPPED) and checks the meshes:
   closed manifold, positive volume, outer size.
3. Interference probes done as CSG: the assembled case against a solid envelope
   of every component, RJ45 plugs & apertures, vertical USB-C shell + full
   12.4 x 6.6 mm plug overmold down to J3's 10.50 mm rim, LED beams, plus positive
   probes (ledges, feet, light pipes, USB-C interior collar must exist) and all 6
   wall/floor/ceiling thickness columns.
One PASS/FAIL line per probe. Exit status 0 only if everything that ran passed.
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
REPO = HERE.parents[4]                      # mounted into container: font lives in kotlin/
DEFAULT_PCB = HERE.parent / "board.kicad_pcb"
SCAD = HERE / "treddy_case.scad"
OPENSCAD_IMAGE = "openscad/openscad@sha256:147e48525bec392bcf628d7a6d5ea4ccac71b16251952328f86e1061cbf47c37"
LW = 0.05                                    # half of the 0.1 mm Fab/Edge line width

# Heights above (top F.Cu) / below (bottom B.Cu) the board face, mm.
# usbc_vert_40x26_prod is single-sided F.Cu-only (B.Cu carries only bare unpopulated test pads).
TOP_H = {
    "J1": 12.5,
    "J2": 12.5,
    "J3": 10.50,
    "K1": 2.3,
    "K2": 2.3,
    "L1": 2.0,
    "C1": 1.8,
    "C6": 1.8,
    "J4": 1.2,
    "U1": 1.0,
}
TOP_DEFAULT = 1.2
BOT_H: dict[str, float] = {}
BOT_DEFAULT = 0.2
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
        p = dict(
            side="top" if f.GetLayerName() == "F.Cu" else "bot",
            box=rel(f.GetBoundingBox(False, False)),
            at=(pos.x * mm - x0, pos.y * mm - y0),
            rot=f.GetOrientationDegrees(),
        )
        fab = fab_shapes(f)
        if ref == "J3" and fab:
            u = [min(s[0] for s in fab) + LW, min(s[1] for s in fab) + LW, max(s[2] for s in fab) - LW, max(s[3] for s in fab) - LW]
            p["fpbox"] = p["box"]
            p["body"] = u
        if ref in ("J1", "J2"):
            c = crt_shapes(f)
            p["fpbox"] = p["box"]
            if c:
                p["box"] = [min(s[0] for s in c) + LW, min(s[1] for s in c) + LW, max(s[2] for s in c) - LW, max(s[3] for s in c) - LW]
        parts[ref] = p
    return dict(w=x1 - x0, h=y1 - y0, t=b.GetDesignSettings().GetBoardThickness() * mm, parts=parts)


def to_rel(p: Path) -> str:
    return str(p.resolve().relative_to(REPO))


def run_openscad(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    if shutil.which("docker"):
        have = subprocess.run(["docker", "image", "inspect", OPENSCAD_IMAGE], capture_output=True)
        if have.returncode == 0:
            return subprocess.run(
                [
                    "docker", "run", "--rm", "--init", "--user", f"{os.getuid()}:{os.getgid()}",
                    "-e", "HOME=/tmp", "-v", f"{REPO}:/w", "-w", f"/w/{to_rel(cwd)}",
                    OPENSCAD_IMAGE, "openscad", *args,
                ],
                capture_output=True, text=True,
            )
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


def pill_scad(cx, cy, w, d, r, z0, h):
    pts = " ".join(
        f"translate([{cx + sx * (w / 2 - r):.4f},{cy + sy * (d / 2 - r):.4f},{z0:.4f}]) cylinder(h={h:.4f}, r={r:.4f}, $fn=24);"
        for sx in (-1, 1) for sy in (-1, 1)
    )
    return f"hull(){{ {pts} }}"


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
    check(abs(L - n("board_l")) < 0.02 and abs(W - n("board_w")) < 0.02, f"board_l/board_w match outline ({L:.2f} x {W:.2f})")
    check(abs(bd["t"] - n("board_t")) < 0.05, f"board_t matches stackup ({bd['t']:.2f})")
    for ref, key in (("J1", "j1_yc"), ("J2", "j2_yc")):
        check(abs(P[ref]["at"][1] - n(key)) < 0.03, f"{key} = {ref} footprint Y ({P[ref]['at'][1]:.2f})")
    jf = n("jack_front")
    check(abs(P["J1"]["fpbox"][0] + LW - jf) < 0.03, f"J1 mouth {P['J1']['fpbox'][0] + LW:.2f} mm inside X=0 (jack_front {jf})")
    check(abs(L - (P["J2"]["fpbox"][2] - LW) - jf) < 0.03, f"J2 mouth {L - P['J2']['fpbox'][2] + LW:.2f} mm inside X=board_l (jack_front {jf})")
    check(P["J1"]["box"][0] < 0.3 and P["J2"]["box"][2] > L - 0.3, "J1 opens off X=0 (CONSOLE), J2 off X=board_l (MOTOR)")

    usb_v = scad_vec(src, "usb_xy")
    uc, uv = P["J3"]["at"]
    check(abs(usb_v[0] - uc) < 0.03 and abs(usb_v[1] - uv) < 0.03, f"usb_xy = J3 vertical USB-C centre ({uc:.2f}, {uv:.2f})")
    for key, ref in (("led1", "LED1"), ("led2", "LED2")):
        v = scad_vec(src, key)
        c = P[ref]["at"]
        check(abs(v[0] - c[0]) < 0.03 and abs(v[1] - c[1]) < 0.03, f"{key} = {ref} centre ({c[0]:.2f}, {c[1]:.2f})")

    bot_populated = [r for r, p in P.items() if p["side"] == "bot" and not r.startswith("TP")]
    check(len(bot_populated) == 0, f"single-sided F.Cu assembly: {len(bot_populated)} populated parts on B.Cu")
    check(abs(n("j3_h") - TOP_H["J3"]) < 1e-9 and abs(n("jack_h") - TOP_H["J1"]) < 1e-9,
          "scad j3_h / jack_h equal the heights the probes use")

    floor_t, under = n("floor_t"), n("under")
    zb0 = floor_t + under
    zbt = zb0 + n("board_t")
    zc = zbt + n("head")
    ceil_t = n("ceil_t")
    z_top = zc + ceil_t
    check(under >= 0.4 - 1e-9, f"under-board clearance {under:.2f} mm for bare B.Cu + pad/solder margin (>= 0.4)")
    check(n("head") - n("jack_h") >= 0.2 - 1e-9, f"ceiling {n('head') - n('jack_h'):.2f} mm above the jack tops (>= 0.2)")
    check(n("head") - n("j3_h") >= 2.0 - 1e-9, f"ceiling {n('head') - n('j3_h'):.2f} mm above vertical J3 top rim (>= 2.0)")

    gap = n("gap")
    wall_x, wall_y0, wall_y1 = n("wall_x"), n("wall_y0"), n("wall_y1")
    out_l = L + 2 * gap + 2 * wall_x
    out_w = W + 2 * gap + wall_y0 + wall_y1
    check(abs(wall_x - 1.2) < 1e-9 and abs(wall_y0 - 1.2) < 1e-9 and abs(wall_y1 - 1.2) < 1e-9,
          f"symmetric 1.20 mm perimeter walls ({wall_x:.2f} / {wall_y0:.2f} / {wall_y1:.2f})")
    check(abs(jf + gap + wall_x) < 0.02, f"RJ45 jack mouths flush with outer X end walls (jack_front {jf:.2f}, wall recess {gap+wall_x:.2f})")
    check(min((wall_x - gap) / 2, (wall_y0 - gap) / 2, (wall_y1 - gap) / 2) >= 0.5 - 1e-9,
          f"lap joint half-wall thickness >= 0.50 mm ({min((wall_x-gap)/2, (wall_y0-gap)/2, (wall_y1-gap)/2):.2f})")

    usb_w, usb_d, usb_r, usb_bevel, usb_ct = n("usb_w"), n("usb_d"), n("usb_r"), n("usb_bevel"), n("usb_collar_t")
    usb_cuff_w, usb_cuff_d, usb_cuff_r = n("usb_cuff_w"), n("usb_cuff_d"), n("usb_cuff_r")
    usb_floor_t = n("usb_floor_t")
    floor_z1 = zbt + n("j3_h") - 0.15
    floor_z0 = floor_z1 - usb_floor_t
    check(usb_w >= 12.75 and usb_d >= 6.95, f"USB-C stadium well {usb_w:.2f} x {usb_d:.2f} clears 12.4 x 6.6 mm plug overmold")
    check(usb_cuff_w >= 8.94 + 2 * 0.09 and usb_cuff_d >= 3.20 + 2 * 0.09 and usb_cuff_r >= 1.60 + 0.09,
          f"USB-C sealing cuff {usb_cuff_w:.2f} x {usb_cuff_d:.2f} (R{usb_cuff_r:.2f}) hugs J3 barrel with 0.10 mm radial slip-fit")
    check(0.10 <= (zbt + n("j3_h")) - floor_z1 <= 0.25,
          f"USB-C pocket floor z={floor_z1:.2f} sits just below J3 steel rim ({zbt + n('j3_h'):.2f})")
    check(usb_floor_t >= 1.9 and floor_z0 >= zbt + 5.0,
          f"USB-C shadow cuff {usb_floor_t:.2f} mm deep (z={floor_z0:.2f}..{floor_z1:.2f}), well clear of SMDs")
    check(uv + usb_d / 2 <= W + gap - 0.2, f"USB-C well stays inside unbroken South wall (Y_max={uv + usb_d/2:.2f} <= yi1 - 0.2={W + gap - 0.2:.2f})")
    check(uv + usb_d / 2 + usb_bevel <= W + gap + wall_y1 - n("edge_ch") - 0.1,
          f"USB-C top bevel clears outer chamfer (Y_bevel={uv + usb_d/2 + usb_bevel:.2f} <= {W + gap + wall_y1 - n('edge_ch'):.2f})")
    check(ceil_t - n("lab_depth") >= 0.8 - 1e-9 and floor_t >= 0.8 - 1e-9,
          f"solid plastic behind engraved labels >= 0.8 mm (ceil {ceil_t - n('lab_depth'):.2f}, floor {floor_t:.2f})")
    check("rotate([180, 0, 0]) lid()" in src and "mirror([0, 0, 1])" not in src,
          "lid_print uses 180 deg rotation (true chirality) rather than mirror([0, 0, 1])")

    top_boxes = [p["box"] for r, p in P.items() if p["side"] == "top"]
    bot_boxes = [p["box"] for r, p in P.items() if p["side"] == "bot" and not r.startswith("TP")]
    ledges, feet = scad_spans(src, "ledges"), scad_spans(src, "feet")
    li, fi = n("ledge_in"), n("foot_in")
    bad = [s for s in ledges if not strip_free(bot_boxes, s[0], s[1], s[2], W, L, li, 0.15)]
    check(len(ledges) >= 3 and not bad, f"{len(ledges)} ledge spans (>= 3) lie in edge strips free of bottom parts" + (f"; bad {bad}" if bad else ""))
    bad = [s for s in feet if not strip_free(top_boxes, s[0], s[1], s[2], W, L, fi, 0.15)]
    check(len(feet) >= 2 and not bad, f"{len(feet)} foot spans (>= 2) lie in edge strips free of top parts" + (f"; bad {bad}" if bad else ""))

    # ---- 2/3: render + mesh checks + CSG probes --------------------------
    can_render = not opts.no_render and run_openscad(["--version"], HERE).returncode == 0
    if not can_render:
        NOTES.append("OpenSCAD not available or --no-render: meshes and CSG probes NOT run")
        print("SKIP  mesh + interference checks (no openscad)")
    else:
        tmp = Path(tempfile.mkdtemp(prefix="ttcase_", dir=HERE))
        try:
            meshes = {}

            def render_part(item):
                part, fname = item
                r = run_openscad(["-D", f'part="{part}"', "-o", fname, "../treddy_case.scad"], tmp)
                return part, fname, r

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                for part, fname, r in ex.map(render_part, (("base", "treddy_base.stl"), ("lid_print", "treddy_lid.stl"))):
                    if r.returncode != 0 or "WARNING" in r.stderr or "ERROR" in r.stderr:
                        check(False, f"render {part}: rc={r.returncode} {r.stderr[-400:]}")
                        continue
                    tri = read_stl(tmp / fname)
                    vol, lo, hi, closed = mesh_report(tri)
                    meshes[part] = (lo, hi)
                    check(vol > 0 and closed, f"{part}: closed manifold, volume {vol:.0f} mm3, {len(tri)} triangles, no OpenSCAD warnings")
                    if opts.write_stl:
                        shutil.copy(tmp / fname, HERE / fname)

            if "base" in meshes:
                size = meshes["base"][1] - meshes["base"][0]
                check(abs(size[0] - out_l) < 0.01 and abs(size[1] - out_w) < 0.01, f"base outer X = {size[0]:.2f}, Y = {size[1]:.2f} (computed {out_l:.2f} x {out_w:.2f})")
            if "lid_print" in meshes:
                lo, hi = meshes["lid_print"]
                print(f"      lid (flipped for print) height {hi[2]-lo[2]:.2f}; assembled total height {z_top:.2f}")
                target_h = floor_t + under + bd["t"] + 12.7 + ceil_t
                check(abs(z_top - target_h) <= 0.1, f"assembled height {z_top:.2f} matches target {target_h:.2f}")

            probes: dict[str, tuple[str, str]] = {}
            tb, bb_ = [], []
            for ref, p in P.items():
                x0, y0, x1, y1 = p["box"]
                if p["side"] == "top":
                    if ref == "J3":
                        # Vertical barrel (8.94 x 3.20 x 10.50, R1.60) + soldered flange base (1.5 mm high)
                        tb.append(pill_scad(uc, uv, 8.94, 3.20, 1.60, zbt, TOP_H["J3"]))
                        tb.append(box_scad(x0, y0, zbt, x1, y1, zbt + 1.5))
                    else:
                        tb.append(box_scad(x0, y0, zbt, x1, y1, zbt + TOP_H.get(ref, TOP_DEFAULT)))
                else:
                    bb_.append(box_scad(x0, y0, zb0 - BOT_H.get(ref, BOT_DEFAULT), x1, y1, zb0))
            probes["top components (J1/2 12.5, J3 10.5, K1/2 2.3, L1 2.0, C1/6 1.8, J4/rest 1.2, U1 1.0)"] = ("\n".join(tb), "empty")
            probes["bottom B.Cu bare test pads (0.2 mm pad/solder margin)"] = ("\n".join(bb_), "empty")
            probes["board (52.0 x 26.0 x 1.60)"] = (box_scad(0, 0, zb0, L, W, zbt), "empty")

            for tag, yc, xs in (("J1", n("j1_yc"), -15.0), ("J2", n("j2_yc"), L + 15.0)):
                xa, xb = (xs, jf + 2) if tag == "J1" else (L - jf - 2, xs)
                plug = [box_scad(xa, yc - 5.85, zbt + 1.9, xb, yc + 5.85, zbt + 9.3),
                        box_scad(xa, yc - 2.3, zbt + 9.3, xb, yc + 2.3, zbt + 12.1)]
                probes[f"{tag} plug envelope (11.7 wide body + latch)"] = ("\n".join(plug), "empty")
                ap_ = [box_scad(xa, yc - hw, zbt + z0, xb, yc + hw, zbt + z1) for hw, z0, z1 in APERTURE]
                probes[f"{tag} jack mouth aperture (STL: 12.4 x 7.4 + latch slot) clear of wall"] = ("\n".join(ap_), "empty")

            # Vertical USB-C barrel up through flat deck + 12.4 x 6.6 mm plug overmold down to J3 rim (zbt + 10.50)
            probes["USB-C vertical shell (8.94 x 3.20, R1.60) -> top"] = (pill_scad(uc, uv, 8.94, 3.20, 1.60, zbt, 25.0), "empty")
            probes["USB-C plug overmold (12.4 x 6.6, R3.0) seated down to J3 rim"] = (pill_scad(uc, uv, 12.4, 6.6, 3.0, zbt + n("j3_h"), 20.0), "empty")
            # Positive dust-seal probes: flat deck closing the annular gap around J3 just below rim (z=12.05..13.45)
            probes["USB-C shallow dust-seal deck around J3 present"] = (
                f"difference(){{ {pill_scad(uc, uv, usb_w - 0.2, usb_d - 0.2, usb_r - 0.1, floor_z0 + 0.50, 1.40)} "
                f"{pill_scad(uc, uv, usb_cuff_w + 0.2, usb_cuff_d + 0.2, usb_cuff_r + 0.1, floor_z0 + 0.30, 1.80)} }}",
                "present",
            )
            deck_mid_z = floor_z0 + 0.65
            cardinals = {
                "West (-X)": (uc - usb_cuff_w / 2 - 1.50, uv - 0.25, deck_mid_z, uc - usb_cuff_w / 2 - 0.20, uv + 0.25, deck_mid_z + 0.70),
                "East (+X)": (uc + usb_cuff_w / 2 + 0.20, uv - 0.25, deck_mid_z, uc + usb_cuff_w / 2 + 1.50, uv + 0.25, deck_mid_z + 0.70),
                "North (-Y)": (uc - 0.25, uv - usb_cuff_d / 2 - 1.40, deck_mid_z, uc + 0.25, uv - usb_cuff_d / 2 - 0.20, deck_mid_z + 0.70),
                "South (+Y)": (uc - 0.25, uv + usb_cuff_d / 2 + 0.20, deck_mid_z, uc + 0.25, uv + usb_cuff_d / 2 + 1.40, deck_mid_z + 0.70),
            }
            for dir_label, coords in cardinals.items():
                probes[f"USB-C deck seal {dir_label} continuity present"] = (box_scad(*coords), "present")

            lp_bot = zbt + float(re.search(r"lp_bottom\s*=\s*zbt\s*\+\s*([\d.]+)", src).group(1))
            lp_top_x = (P["LED1"]["at"][0] + P["LED2"]["at"][0]) / 2.0
            for k in (1, 2):
                v = scad_vec(src, f"led{k}")
                slope = (lp_top_x - v[0]) / (z_top - lp_bot)
                xb = v[0] + slope * (zbt + 0.9 - lp_bot)
                xt = v[0] + slope * (z_top + 6.0 - lp_bot)
                probes[f"LED{k} coaxial beam (PCB -> aligned X={lp_top_x:.2f})"] = (
                    f"hull(){{ translate([{xb:.4f},{v[1]:.4f},{zbt+0.9:.4f}]) sphere(d=1.30,$fn=20); "
                    f"translate([{xt:.4f},{v[1]:.4f},{z_top+6.0:.4f}]) sphere(d=1.30,$fn=20); }}",
                    "empty",
                )
                xa = v[0] + slope * 0.6
                xc_ = v[0] + slope * (zc - lp_bot - 0.6)
                probes[f"LED{k} coaxial light pipe chimney present"] = (
                    f"hull(){{ translate([{xa:.4f},{v[1]:.4f},{lp_bot+0.6:.4f}]) cylinder(h=0.05,d=2.35,$fn=24); "
                    f"translate([{xc_:.4f},{v[1]:.4f},{zc-0.6:.4f}]) cylinder(h=0.05,d=2.35,$fn=24); }}",
                    "present",
                )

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

            px = L - 6.0
            cols = {
                "Y=0 wall": (box_scad(px, -4, 8.5, px + 0.2, 0, 8.7), wall_y0),
                "Y=board_w wall": (box_scad(8.0, W, 8.5, 8.2, W + 4, 8.7), wall_y1),
                "X=0 wall": (box_scad(-4, 2.0, 8.5, 0, 2.2, 8.7), wall_x),
                "X=board_l wall": (box_scad(L, 2.0, 8.5, L + 4, 2.2, 8.7), wall_x),
                "floor": (box_scad(px, 13.0, -1, px + 0.2, 13.2, 3.0), floor_t),
                "ceiling": (box_scad(px, 21.5, zc - 1.0, px + 0.2, 21.7, z_top + 2.0), ceil_t),
            }
            for k, (env, t) in cols.items():
                probes[f"wall thickness: {k}"] = (env, f"thick:{t}")
            probes["@base vs lid do not intersect"] = ("", "empty")
            probes["NEGATIVE CONTROL (box in the floor, must hit)"] = (box_scad(5, 5, 0.2, 10, 10, 1.5), "control")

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
    print(f"outer (computed) {out_l:.2f} x {out_w:.2f} x {z_top:.2f} mm (vol {out_l * out_w * z_top / 1000:.2f} cm3)")
    print("RESULT " + ("FAILED: " + "; ".join(FAILS) if FAILS else "all checks that ran passed"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
