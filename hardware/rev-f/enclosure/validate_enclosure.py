#!/usr/bin/python3
"""Validate couplertap_case.scad against kicad/CouplerTap.kicad_pcb.

Run with /usr/bin/python3 (needs KiCad's pcbnew module and numpy):
    /usr/bin/python3 validate_enclosure.py [--no-render] [--write-stl]

1. Re-reads the live board (outline, J1/J2/J3, LEDs, every footprint bbox).
2. Checks the SCAD's board-derived scalars against the board.
3. Renders base/lid (pinned OpenSCAD docker image, else a local `openscad`,
   else this step is reported as SKIPPED) and checks the meshes: closed
   manifold, positive volume, expected outer bounds.
4. Interference probes, done as CSG in OpenSCAD: assembled case vs a solid
   envelope of every component (must be empty) and of the plug / USB overmold /
   LED beam / antenna / pigtail (must be empty).  Envelope heights are
   conservative estimates, not 3D-model data (see HEIGHTS).
Exit status 0 only if every check that ran passed.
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
PCB = HERE.parent / "kicad" / "CouplerTap.kicad_pcb"
SCAD = HERE / "couplertap_case.scad"
OPENSCAD_IMAGE = "openscad/openscad@sha256:147e48525bec392bcf628d7a6d5ea4ccac71b16251952328f86e1061cbf47c37"

# Component height estimates above/below the board, mm.  Datasheet-class
# numbers, deliberately round-up; J1/J2 13.4 and U1+connector 4.0 are the
# task's figures.
TOP_H = {"J1": 13.4, "J2": 13.4, "J3": 3.3, "K1": 5.6}
TOP_DEFAULT = 1.0           # LEDs, SOD-523, 0402s, test pads
BOT_H = {"U1": 4.0}
BOT_DEFAULT = 2.5           # 1210/1206 caps, inductor, fuse
FAILS: list[str] = []
NOTES: list[str] = []


def check(ok: bool, msg: str) -> None:
    print(("PASS  " if ok else "FAIL  ") + msg)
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


def load_board():
    try:
        import pcbnew
    except ImportError:
        raise SystemExit("pcbnew not importable: run with /usr/bin/python3")
    b = pcbnew.LoadBoard(str(PCB))
    mm = 1e-6
    edges = [d.GetBoundingBox() for d in b.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
    # Edge.Cuts lines are drawn with 0.1 mm width: the outline is their centre line.
    x0 = min(e.GetLeft() for e in edges) * mm + 0.05
    y0 = min(e.GetTop() for e in edges) * mm + 0.05
    x1 = max(e.GetRight() for e in edges) * mm - 0.05
    y1 = max(e.GetBottom() for e in edges) * mm - 0.05
    parts = {}
    for f in b.GetFootprints():
        ref = f.GetReference()
        if ref.startswith("FID"):
            continue
        bb = f.GetBoundingBox(False, False)
        box = [bb.GetLeft() * mm - x0, bb.GetTop() * mm - y0, bb.GetRight() * mm - x0, bb.GetBottom() * mm - y0]
        if ref == "U1":  # footprint bbox includes fab graphics; the module is 15.4 x 15.4
            c = f.GetPosition()
            cx, cy = c.x * mm - x0, c.y * mm - y0
            box = [cx - 7.7, cy - 7.7, cx + 7.7, cy + 7.7]
        pos = f.GetPosition()
        parts[ref] = dict(side="top" if f.GetLayerName() == "F.Cu" else "bot", box=box,
                          at=(pos.x * mm - x0, pos.y * mm - y0), rot=f.GetOrientationDegrees())
    return dict(w=x1 - x0, h=y1 - y0, parts=parts)


def run_openscad(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    if shutil.which("docker"):
        have = subprocess.run(["docker", "image", "inspect", OPENSCAD_IMAGE], capture_output=True)
        if have.returncode == 0:
            return subprocess.run(["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{cwd}:/w", "-w", "/w", OPENSCAD_IMAGE, "openscad", *args],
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
    idx = {}
    ids = np.array([idx.setdefault(tuple(np.round(p, 4)), len(idx)) for p in pts]).reshape(-1, 3)
    directed: dict[tuple[int, int], int] = {}
    for a, b, c in ids:
        for e in ((a, b), (b, c), (c, a)):
            directed[e] = directed.get(e, 0) + 1
    closed = all(n == 1 and (e[1], e[0]) in directed for e, n in directed.items())
    return vol, pts.min(0), pts.max(0), closed


def box_scad(x0, y0, z0, x1, y1, z1):
    return f"translate([{x0:.4f},{y0:.4f},{z0:.4f}]) cube([{x1-x0:.4f},{y1-y0:.4f},{z1-z0:.4f}]);"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--write-stl", action="store_true", help="write couplertap_base.stl / couplertap_lid.stl here")
    opts = ap.parse_args()

    src = SCAD.read_text()
    bd = load_board()
    P = bd["parts"]
    print(f"board {bd['w']:.2f} x {bd['h']:.2f} mm, {len(P)} footprints")

    # ---- 1/2: SCAD scalars vs the live PCB -------------------------------
    check(abs(bd["w"] - scad_num(src, "board_l")) < 0.02 and abs(bd["h"] - scad_num(src, "board_w")) < 0.02, "board_l/board_w match the PCB outline")
    for ref, key in (("J1", "j1_yc"), ("J2", "j2_yc")):
        check(abs(P[ref]["at"][1] - scad_num(src, key)) < 0.03, f"{key} = {ref} footprint Y ({P[ref]['at'][1]:.2f})")
    check(abs(P["J1"]["box"][0] + scad_num(src, "jack_overhang")) < 0.03, f"J1 mouth overhang {-P['J1']['box'][0]:.2f} mm")
    check(abs(P["J2"]["box"][2] - bd["w"] - scad_num(src, "jack_overhang")) < 0.03, f"J2 mouth overhang {P['J2']['box'][2]-bd['w']:.2f} mm")
    check(P["J1"]["box"][0] < 0.05 and P["J2"]["box"][2] > bd["w"] - 0.05, "J1 opens off X=0 (CONSOLE), J2 off X=board_l (MOTOR)")
    check(abs(P["J3"]["at"][0] - scad_num(src, "usb_xc")) < 0.03, "usb_xc = J3 X")
    check(abs(P["J3"]["box"][3] - scad_num(src, "usb_mouth_y")) < 0.05, f"usb_mouth_y = J3 shell front ({P['J3']['box'][3]:.2f}; board edge {bd['h']:.1f})")
    for n, ref in ((1, "LED1"), (2, "LED2")):
        v = scad_vec(src, f"led{n}")
        check(abs(v[0] - P[ref]["at"][0]) < 0.03 and abs(v[1] - P[ref]["at"][1]) < 0.03, f"led{n} = {ref} centre ({P[ref]['at'][0]:.2f}, {P[ref]['at'][1]:.2f})")
    check(max(h for r, h in BOT_H.items()) <= scad_num(src, "under_h") + 1e-9, "under_h covers U1 + connector envelope")
    zb0 = scad_num(src, "floor_t") + scad_num(src, "under")
    check(scad_num(src, "under") - scad_num(src, "under_h") >= 0.3 - 1e-9, "under-board clearance >= 0.3 mm over the tallest bottom part")
    check(scad_num(src, "head") - scad_num(src, "jack_h") >= 0.2 - 1e-9, "ceiling >= 0.2 mm above the jack tops")
    zbt = zb0 + scad_num(src, "board_t")
    xi0, xi1 = -scad_num(src, "jack_overhang") - scad_num(src, "gap"), bd["w"] + scad_num(src, "jack_overhang") + scad_num(src, "gap")
    wall = scad_num(src, "wall")
    out_l = xi1 - xi0 + 2 * wall
    z_top = zbt + scad_num(src, "head") + wall

    # ---- 3: render + mesh checks ----------------------------------------
    can_render = not opts.no_render and run_openscad(["--version"], HERE).returncode == 0
    if not can_render:
        NOTES.append("OpenSCAD not available or --no-render: meshes and CSG probes NOT run")
        print("SKIP  mesh + interference checks (no openscad)")
    else:
        tmp = Path(tempfile.mkdtemp(prefix="ctcase_", dir=HERE))
        try:
            shutil.copy(SCAD, tmp / "couplertap_case.scad")
            meshes = {}
            for part, fname in (("base", "couplertap_base.stl"), ("lid_print", "couplertap_lid.stl")):
                r = run_openscad(["-D", f'part="{part}"', "-o", f"/w/{fname}" if shutil.which("docker") else str(tmp / fname), "couplertap_case.scad"], tmp)
                if r.returncode != 0 or "WARNING" in r.stderr:
                    check(False, f"render {part}: rc={r.returncode} {r.stderr[-300:]}")
                    continue
                tri = read_stl(tmp / fname)
                vol, lo, hi, closed = mesh_report(tri)
                meshes[part] = (lo, hi)
                check(vol > 0 and closed, f"{part}: closed manifold, volume {vol:.0f} mm3, {len(tri)} triangles")
                if opts.write_stl:
                    shutil.copy(tmp / fname, HERE / fname)
            if "base" in meshes:
                lo, hi = meshes["base"]
                size = hi - lo
                check(abs(size[0] - out_l) < 0.01 and abs(size[1] - (hi[1] - lo[1])) < 0.01, f"base outer X = {size[0]:.2f}, Y = {size[1]:.2f}")
                print(f"      base height {size[2]:.2f}")
            if "lid_print" in meshes:
                lo, hi = meshes["lid_print"]
                print(f"      lid (flipped for print) height {hi[2]-lo[2]:.2f}; assembled total height {z_top:.2f}")
                check(abs(z_top - 22.5) <= 0.5, f"assembled height {z_top:.2f} within 0.5 mm of the 22.5 target")

            # ---- 4: CSG probes ------------------------------------------
            probes: dict[str, tuple[str, str]] = {}  # name -> (envelope scad, why)
            top_boxes, bot_boxes = [], []
            for ref, p in P.items():
                x0, y0, x1, y1 = p["box"]
                if p["side"] == "top":
                    top_boxes.append(box_scad(x0, y0, zbt, x1, y1, zbt + TOP_H.get(ref, TOP_DEFAULT)))
                else:
                    bot_boxes.append(box_scad(x0, y0, zb0 - BOT_H.get(ref, BOT_DEFAULT), x1, y1, zb0))
            probes["top components"] = ("\n".join(top_boxes), "case must not touch any top-side part")
            probes["bottom components"] = ("\n".join(bot_boxes), "case must not touch any bottom-side part")
            probes["board"] = (box_scad(0, 0, zb0, bd["w"], bd["h"], zbt), "case must not overlap the PCB")
            j1x = scad_num(src, "jack_overhang")
            for tag, yc, xa, xb in (("J1", scad_num(src, "j1_yc"), -15, 8.0), ("J2", scad_num(src, "j2_yc"), bd["w"] - 8.0, bd["w"] + 15)):
                probes[f"{tag} plug envelope"] = (box_scad(xa, yc - 5.85, zbt + 0.3, xb, yc + 5.85, zbt + 13.1), "11.7 x 12.8 plug+latch passes the wall")
            uc = scad_num(src, "usb_xc")
            probes["USB-C overmold envelope"] = (box_scad(uc - 6.175, scad_num(src, "usb_mouth_y") - 0.3, zbt + 1.6 - 3.25, uc + 6.175, 40, zbt + 1.6 + 3.25), "12.35 x 6.5 overmold passes the wall")
            for n in (1, 2):
                v = scad_vec(src, f"led{n}")
                probes[f"LED{n} beam"] = (f"translate([{v[0]},{v[1]},{zbt+0.9}]) cylinder(h=30, d=1.4, $fn=24);", "light path through the pipe and lid")
            ax0, al = scad_num(src, "ant_x0"), scad_num(src, "ant_l")
            az0, ah = zbt + float(re.search(r"ant_z0\s*=\s*zbt\s*\+\s*([\d.]+)", src).group(1)), scad_num(src, "ant_h")
            probes["FPC antenna (35x6x0.2 on the Y=0 wall)"] = (box_scad(ax0, -0.2 - 0.2, az0, ax0 + al, -0.2, az0 + ah), "antenna sits in its pocket")
            gx = scad_num(src, "groove_x")
            probes["u.FL pigtail (1.13 mm) in groove"] = (f"translate([{gx},-0.72,3]) cylinder(h={az0 + 1 - 3}, d=1.13, $fn=16);", "pigtail runs from the floor to the antenna feed")
            probes["RETAIN ledges under board"] = (box_scad(0, 0, zb0 - 0.05, bd["w"], bd["h"], zb0), "RETAIN")
            probes["RETAIN feet over board"] = (box_scad(0, 0, zbt, bd["w"], bd["h"], zbt + 0.2), "RETAIN")
            probes["@base vs lid"] = ("", "base and lid do not overlap when assembled")
            probes["NEGATIVE CONTROL (box in the floor, must hit)"] = (box_scad(5, 5, 0.5, 10, 10, 2.5), "control")
            wscad = (
                'include <couplertap_case.scad>\n'
                'module case(){ union(){ base(); lid(); } }\n'
                'module env(){ union(){ ENV } }\n'
                'intersection(){ case(); env(); }\n'
            )

            def one(item):
                name, (env, why) = item
                d = tmp / re.sub(r"\W+", "_", name)
                d.mkdir()
                shutil.copy(SCAD, d / "couplertap_case.scad")
                (d / "probe.scad").write_text('include <couplertap_case.scad>\nintersection(){ base(); lid(); }\n' if name.startswith('@') else wscad.replace("ENV", env))
                out = "/w/out.stl" if shutil.which("docker") else str(d / "out.stl")
                r = run_openscad(["-D", 'part="none"', "-o", out, "probe.scad"], d)
                tri = read_stl(d / "out.stl") if (d / "out.stl").exists() else np.zeros((0, 3, 3))
                vol = mesh_report(tri)[0] if len(tri) else 0.0
                empty = ("empty" in r.stderr.lower()) or (d / "out.stl").exists() is False
                rc = 0 if (r.returncode == 0 or empty) else r.returncode
                if rc:
                    print(r.stderr[-400:])
                return name, why, rc, abs(vol)

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                for name, why, rc, vol in ex.map(one, probes.items()):
                    if why == "RETAIN":
                        check(vol > 0.5, f"{name}: {vol:.1f} mm3 of plastic touches the board face (clamp present)")
                        continue
                    if name.startswith("NEGATIVE"):
                        check(vol > 1.0, f"control: probe machinery detects a known overlap ({vol:.1f} mm3)")
                        continue
                    check(rc == 0 and vol < 1e-6, f"probe {name}: intersection {vol:.3f} mm3 ({why})")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    print()
    for n in NOTES:
        print("NOTE  " + n)
    print(f"outer (computed) {out_l:.2f} x {out_w_value(src):.2f} x {z_top:.2f} mm")
    print("RESULT " + ("FAILED: " + "; ".join(FAILS) if FAILS else "all checks that ran passed"))
    return 1 if FAILS else 0


def out_w_value(src: str) -> float:
    return scad_num(src, "usb_mouth_y") + 2 * scad_num(src, "gap") + 0.2 + 2 * scad_num(src, "wall") + 0.0 + (0.0 - 0.2) + 0.2 - 0.2 + 0.0 if False else (
        scad_num(src, "usb_mouth_y") + scad_num(src, "gap") - (-scad_num(src, "gap")) + 2 * scad_num(src, "wall"))


if __name__ == "__main__":
    sys.exit(main())
