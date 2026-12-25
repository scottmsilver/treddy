#!/usr/bin/python3
"""Validate sealed treddy_case.scad against ../board.kicad_pcb (pogo_g6k_prod, Option A).

Run with /usr/bin/python3:
    /usr/bin/python3 validate_enclosure.py [--board PATH] [--no-render] [--write-stl]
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
REPO = HERE.parents[4]
DEFAULT_PCB = HERE.parent / "board.kicad_pcb"
SCAD = HERE / "treddy_case.scad"
OPENSCAD_IMAGE = "openscad/openscad@sha256:147e48525bec392bcf628d7a6d5ea4ccac71b16251952328f86e1061cbf47c37"
LW = 0.05

# Exact datasheet heights above F.Cu (mm)
TOP_H = {
    "J1": 12.5,
    "J2": 12.5,
    "K1": 5.2,   # Omron G6K-2F-Y-TR DC5 height above PCB
    "C1": 1.8,   # 1206 22uF/25V
    "C6": 1.8,   # 1206 47uF/10V
    "F1": 1.6,   # 1206 PTC
    "U4": 1.45,  # TPS3700DDCR SOT-23-6
    "U5": 1.45,  # TPS70950DBVR SOT-23-5
    "D1": 1.35,  # SS34FA SOD-123FL
    "D3": 1.35,  # SMF10A SOD-123F
    "D4": 1.35,  # SD05C-01FTG SOD-323
    "Q1": 1.1,   # MMBT3904WT1G SOT-323
    "D8": 1.1,   # LBAT54SWT1G SOT-323
    "J4": 1.2,   # Johanson 2450AT18A0100001E (1.0 mm nominal; 1.2 mm envelope)
    "L1": 1.0,   # WPN201610H2R2MT 0806
    "U1": 1.0,   # ESP32-S3FN8 QFN-56
}
TOP_DEFAULT = 1.2
BOT_H: dict[str, float] = {}
BOT_DEFAULT = 0.2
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
    import pcbnew
    if not pcb.is_file():
        raise SystemExit(f"board file not found: {pcb}")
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


def strip_free(boxes, edge, a, b, bw, bl, depth, margin):
    for (x0, y0, x1, y1) in boxes:
        x0, y0, x1, y1 = x0 - margin, y0 - margin, x1 + margin, y1 + margin
        if edge == "y0" and x1 > a and x0 < b and y0 < depth and y1 > 0: return False
        if edge == "y1" and x1 > a and x0 < b and y1 > bw - depth and y0 < bw: return False
        if edge == "x0" and y1 > a and y0 < b and x0 < depth and x1 > 0: return False
        if edge == "x1" and y1 > a and y0 < b and x1 > bl - depth and x0 < bl: return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", "--pcb", dest="board", type=Path, default=DEFAULT_PCB)
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--write-stl", action="store_true")
    ap.add_argument("--jobs", type=int, default=8)
    opts = ap.parse_args()

    src = SCAD.read_text()
    bd = load_board(opts.board)
    P = bd["parts"]
    L, W = bd["w"], bd["h"]
    print(f"board {opts.board}\n      {L:.2f} x {W:.2f} mm, {bd['t']:.2f} thick, {len(P)} footprints")

    n = lambda k: scad_num(src, k)
    check(abs(L - n("board_l")) < 0.02 and abs(W - n("board_w")) < 0.02, f"board_l/board_w match outline ({L:.2f} x {W:.2f})")
    check(abs(bd["t"] - n("board_t")) < 0.05, f"board_t matches stackup ({bd['t']:.2f})")
    for ref, key in (("J1", "j1_yc"), ("J2", "j2_yc")):
        check(abs(P[ref]["at"][1] - n(key)) < 0.03, f"{key} = {ref} footprint Y ({P[ref]['at'][1]:.2f})")
    jf = n("jack_front")
    check(abs(P["J1"]["fpbox"][0] + LW - jf) < 0.03, f"J1 mouth {P['J1']['fpbox'][0] + LW:.2f} mm inside X=0 (jack_front {jf})")
    check(abs(L - (P["J2"]["fpbox"][2] - LW) - jf) < 0.03, f"J2 mouth {L - P['J2']['fpbox'][2] + LW:.2f} mm inside X=board_l (jack_front {jf})")

    l1, l2 = scad_vec(src, "led1"), scad_vec(src, "led2")
    for key, ref, v in (("led1", "LED1", l1), ("led2", "LED2", l2)):
        c = P[ref]["at"]
        check(abs(v[0] - c[0]) < 0.03 and abs(v[1] - c[1]) < 0.03, f"{key} = {ref} centre ({c[0]:.2f}, {c[1]:.2f})")
    check(abs(l1[1] - l2[1]) < 0.02, f"LED1 & LED2 horizontally aligned at Y={l1[1]:.2f}")

    bot_populated = [r for r, p in P.items() if p["side"] == "bot" and not r.startswith("TP") and r != "J_PROG"]
    check(len(bot_populated) == 0, f"single-sided F.Cu assembly (0 populated B.Cu parts; bare J_PROG only): got {bot_populated}")
    check(n("under") >= 0.40 - 1e-9, f"under clearance {n('under'):.2f} mm >= 0.40 mm")
    check("J_PROG" in P and P["J_PROG"]["side"] == "bot", "J_PROG TC2030-IDC-NL bare pads on B.Cu")
    check("usb_slot" not in src and "usb_lid_tab" not in src, "sealed shell: no USB-C cutout or lid tab")

    floor_t, under, board_t = n("floor_t"), n("under"), n("board_t")
    zb0, zbt = floor_t + under, floor_t + under + board_t
    zc, ceil_t = zbt + n("head"), n("ceil_t")
    z_top = zc + ceil_t
    gap = n("gap")
    lap_gap = n("lap_gap")
    wall_x, wall_y0, wall_y1 = n("wall_x"), n("wall_y0"), n("wall_y1")
    out_l = L + 2 * gap + 2 * wall_x
    out_w = W + 2 * gap + wall_y0 + wall_y1
    check(gap >= 0.35 - 1e-9, f"PCB-to-wall clearance {gap:.2f} mm/side (>= 0.35 mm clears +/-0.20 mm outline)")
    half_min = min((wall_x - lap_gap) / 2, (wall_y0 - lap_gap) / 2, (wall_y1 - lap_gap) / 2)
    check(half_min >= 1.00 - 1e-9, f"lap joint half-wall thickness >= 1.00 mm ({half_min:.2f})")
    snap_ovl = n("bump") - lap_gap
    check(snap_ovl >= 0.38 - 1e-9, f"snap engagement per side >= 0.38 mm ({snap_ovl:.2f} mm)")
    snaps = scad_vec(src, "snap_x")
    asym = abs((L - snaps[1]) - snaps[0])
    check(asym >= 3.0, f"asymmetric anti-reversal snap poka-yoke >= 3.0 mm ({asym:.1f} mm)")
    z1_off = float(re.search(r"z1\s*=\s*zbt\s*\+\s*([\d.]+)", src).group(1))
    thick_foot_clr = z1_off - 0.10 * board_t
    thick_jack_clr = n("head") - 12.50 - 0.10 * board_t
    check(thick_foot_clr >= 0.05 and thick_jack_clr >= 0.25,
          f"+10% thick-PCB (1.76 mm) tolerance clears lid feet (+{thick_foot_clr:.2f} mm) and RJ45 roof (+{thick_jack_clr:.2f} mm)")
    check((n("rj_w") - 15.20) * 0.5 >= gap - 1e-9,
          f"RJ45 mouth radial clearance ({(n('rj_w')-15.20)*0.5:.2f} mm) >= PCB cavity gap ({gap:.2f} mm)")
    check(ceil_t - n("lab_depth") >= 1.0 - 1e-9 and floor_t >= 1.0 - 1e-9,
          f"solid nylon behind engraved labels >= 1.0 mm (ceil {ceil_t - n('lab_depth'):.2f}, floor {floor_t:.2f})")
    lp_wall = (n("lp_od") - n("lp_id")) * 0.5
    check(lp_wall >= 1.0 - 1e-9, f"LED light-pipe radial wall >= 1.0 mm ({lp_wall:.2f} mm)")
    check("rotate([180, 0, 0]) lid()" in src and "mirror([0, 0, 1])" not in src,
          "lid_print uses 180 deg rotation (true chirality)")

    top_boxes = [p["box"] for r, p in P.items() if p["side"] == "top"]
    bot_boxes = [p["box"] for r, p in P.items() if p["side"] == "bot" and not r.startswith("TP")]
    ledges, feet = scad_spans(src, "ledges"), scad_spans(src, "feet")
    li, fi = n("ledge_in"), n("foot_in")
    bad = [s for s in ledges if not strip_free(bot_boxes, s[0], s[1], s[2], W, L, li, 0.15)]
    check(len(ledges) >= 3 and not bad, f"{len(ledges)} ledge spans (>= 3) clear of B.Cu pads/J_PROG" + (f"; bad {bad}" if bad else ""))
    bad = [s for s in feet if not strip_free(top_boxes, s[0], s[1], s[2], W, L, fi, 0.15)]
    check(len(feet) >= 2 and not bad, f"{len(feet)} foot spans (>= 2) clear of F.Cu parts" + (f"; bad {bad}" if bad else ""))

    can_render = not opts.no_render and run_openscad(["--version"], HERE).returncode == 0
    if not can_render:
        NOTES.append("OpenSCAD not available or --no-render")
        print("SKIP  mesh + interference checks")
    else:
        tmp = Path(tempfile.mkdtemp(prefix="ttg6k_", dir=HERE))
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
                    check(vol > 0 and closed, f"{part}: closed manifold, volume {vol:.0f} mm3, {len(tri)} triangles")
                    if opts.write_stl:
                        shutil.copy(tmp / fname, HERE / fname)

            if "base" in meshes:
                size = meshes["base"][1] - meshes["base"][0]
                check(abs(size[0] - out_l) < 0.01 and abs(size[1] - out_w) < 0.01, f"base outer {size[0]:.2f} x {size[1]:.2f} mm")

            probes: dict[str, tuple[str, str]] = {}
            tb = [box_scad(p["box"][0], p["box"][1], zbt, p["box"][2], p["box"][3], zbt + TOP_H.get(r, TOP_DEFAULT)) for r, p in P.items() if p["side"] == "top"]
            bb = [box_scad(p["box"][0], p["box"][1], zb0 - BOT_H.get(r, BOT_DEFAULT), p["box"][2], p["box"][3], zb0) for r, p in P.items() if p["side"] == "bot"]
            probes["top components (J1/2 12.5, K1 G6K 5.2, C1/6 1.8, D1 1.35, L1/U1 1.0)"] = ("\n".join(tb), "empty")
            probes["bottom B.Cu (bare J_PROG pads / TPs only)"] = ("\n".join(bb), "empty")
            probes[f"board ({L:.1f} x {W:.1f} x {board_t:.2f})"] = (box_scad(0, 0, zb0, L, W, zbt), "empty")

            for tag, yc, xs in (("J1", n("j1_yc"), -15.0), ("J2", n("j2_yc"), L + 15.0)):
                xa, xb = (xs, jf + 2) if tag == "J1" else (L - jf - 2, xs)
                plug = [box_scad(xa, yc - 5.85, zbt + 1.9, xb, yc + 5.85, zbt + 9.3),
                        box_scad(xa, yc - 2.3, zbt + 9.3, xb, yc + 2.3, zbt + 12.1)]
                probes[f"{tag} plug envelope"] = ("\n".join(plug), "empty")
                ap_ = [box_scad(xa, yc - hw, zbt + z0, xb, yc + hw, zbt + z1) for hw, z0, z1 in APERTURE]
                probes[f"{tag} mouth aperture clear of wall"] = ("\n".join(ap_), "empty")

            lp_bot = zbt + float(re.search(r"lp_bottom\s*=\s*zbt\s*\+\s*([\d.]+)", src).group(1))
            for k in (1, 2):
                v = scad_vec(src, f"led{k}")
                probes[f"LED{k} straight beam"] = (f"translate([{v[0]:.4f},{v[1]:.4f},{zbt + 0.9:.4f}]) cylinder(h={z_top + 6.0 - (zbt + 0.9):.4f}, d=1.10, $fn=20);", "empty")
                probes[f"LED{k} chimney present"] = (f"translate([{v[0]:.4f},{v[1]:.4f},{lp_bot + 0.5:.4f}]) cylinder(h={zc - lp_bot - 1.0:.4f}, d=3.10, $fn=24);", "present")

            probes["@base vs lid do not intersect"] = ("", "empty")
            probes["NEGATIVE CONTROL (floor box must hit)"] = (box_scad(5, 5, 0.2, 10, 10, 1.5), "control")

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
                empty = "current top level object is empty" in r.stderr.lower()
                bad = (r.returncode != 0 or not (d / "out.stl").exists()) and not empty
                return name, kind, bad, vol, (r.stderr[-300:] if bad else "")

            with concurrent.futures.ThreadPoolExecutor(max_workers=opts.jobs) as ex:
                for name, kind, bad, vol, err in ex.map(one, probes.items()):
                    if bad:
                        check(False, f"probe {name}: OpenSCAD error {err}")
                    elif kind == "present":
                        check(vol > 0.02, f"{name}: {vol:.2f} mm3")
                    elif kind == "control":
                        check(vol > 1.0, f"control overlap detected ({vol:.1f} mm3)")
                    else:
                        check(vol < 1e-6, f"{name}: intersection {vol:.3f} mm3")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nouter {out_l:.2f} x {out_w:.2f} x {z_top:.2f} mm (vol {out_l * out_w * z_top / 1000:.2f} cm3)")
    print("RESULT " + ("FAILED: " + "; ".join(FAILS) if FAILS else "all checks that ran passed"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
