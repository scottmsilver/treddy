#!/usr/bin/env python3
"""Export the Treddy (Rev H) fabrication and assembly package into fab/.

    python3 tools/export_fab.py            # write fab/
    python3 tools/export_fab.py --check    # fail if fab/ is stale (renders excluded)

Writes
  fab/Treddy-gerbers.zip  Gerbers (6 copper, mask, paste, silk, outline) + Excellon drill
  fab/BOM.csv                 JLC BOM: Comment, Designator, Footprint, LCSC Part #, ...
  fab/CPL.csv                 JLC placement: Designator, ..., Mid X, Mid Y, Rotation, Layer
  fab/Treddy-top.png, fab/Treddy-bottom.png   3D renders

Refuses to export a board whose DRC is not clean.  Nothing here contacts JLC.
The board facts come from tools/inspect_pcb.py, which needs the KiCad python
(PCBNEW_PYTHON, default /usr/bin/python3); this script itself runs anywhere.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from gen_footprints import coupler_design  # noqa: E402

design = coupler_design()

NAME = "Treddy"
BOARD = ROOT / "kicad" / f"{NAME}.kicad_pcb"
FAB = ROOT / "fab"
ARCHIVE = FAB / f"{NAME}-gerbers.zip"
BOM = FAB / "BOM.csv"
CPL = FAB / "CPL.csv"
RENDERS = {"top": FAB / f"{NAME}-top.png", "bottom": FAB / f"{NAME}-bottom.png"}
PCBNEW_PYTHON = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")
KICAD_CLI = os.environ.get("KICAD_CLI", "kicad-cli")

LAYERS = (
    "F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu",
    "F.Mask", "B.Mask", "F.Paste", "B.Paste",
    "F.Silkscreen", "B.Silkscreen", "Edge.Cuts",
)  # fmt: skip
GERBER_SUFFIXES = (
    "F_Cu.gtl", "In1_Cu.g1", "In2_Cu.g2", "In3_Cu.g3", "In4_Cu.g4", "B_Cu.gbl",
    "F_Mask.gts", "B_Mask.gbs", "F_Paste.gtp", "B_Paste.gbp",
    "F_Silkscreen.gto", "B_Silkscreen.gbo", "Edge_Cuts.gm1",
)  # fmt: skip
EXPECTED_FILES = {f"{NAME}-{suffix}" for suffix in GERBER_SUFFIXES} | {f"{NAME}.drl"}
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
BOM_HEADER = [
    "Comment", "Designator", "Footprint", "LCSC Part #", "JLC class", "Qty",
    "Unit cost (USD)", "Ext cost (USD)", "Description",
]  # fmt: skip
CPL_HEADER = ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]

class FabError(RuntimeError):
    pass


def run(command: list[str], label: str) -> subprocess.CompletedProcess:
    done = subprocess.run(command, capture_output=True, text=True, timeout=600)
    if done.returncode != 0:
        raise FabError(f"{label} failed ({done.returncode}):\n{done.stdout}\n{done.stderr}")
    return done


def inspect(board: Path) -> dict:
    return json.loads(run([PCBNEW_PYTHON, str(HERE / "inspect_pcb.py"), str(board)], "board inspection").stdout)


def drc(board: Path) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "drc.json"
        run([KICAD_CLI, "pcb", "drc", "--format", "json", "--severity-all", "--output", str(report), str(board)], "DRC")
        return json.loads(report.read_text(encoding="utf-8"))


def populated(ref: str) -> bool:
    return ref not in design.DNP and design.COMPONENTS[ref][4] != "none"


def jlc_rotation(lcsc: str, rotation: float, side: str) -> float:
    """KiCad footprint angle -> JLC placement angle.

    The convention of kicad-jlcpcb-tools (fabrication.py
    `_rotation_for_match` / `rotate`, checked at commit c33806d): a bottom
    part's angle is first mirrored to how JLC sees it, from below
    (180 - angle), and the part's correction is then ADDED, on both sides.
    The correction is a property of JLC's part model, measured in the
    part's own frame, and a bottom part seen from below shows that frame the
    same way round as a top part seen from above, so it adds there too.
    Rev F's preview confirmed this on the bottom: U6's asymmetric 270 reads
    correct only if the offset adds as seen from below.
    """
    angle = rotation % 360 if side == "F" else (180 - rotation) % 360
    return (angle + design.JLC_ROTATION_OFFSET_DEG.get(lcsc, 0)) % 360


def jlc_placement(lcsc: str, x: float, y: float, rotation: float, side: str) -> tuple[float, float, float]:
    """KiCad footprint origin (mm, Y down) and angle -> JLC Mid X, Mid Y, Rotation.

    JLC overlays the placement file on the Gerbers, which use KiCad's
    absolute origin with Y up: (x, -y).  A per-LCSC centroid correction
    (design.JLC_POSITION_OFFSET_MM) is turned by the mirrored angle and
    mirrored in X on the bottom, as kicad-jlcpcb-tools' `reposition` does.
    """
    dx, dy = design.JLC_POSITION_OFFSET_MM.get(lcsc, (0.0, 0.0))
    if dx or dy:
        angle = math.radians(rotation % 360 if side == "F" else (180 - rotation) % 360)
        ox = dx * math.cos(angle) + dy * math.sin(angle)
        oy = -dx * math.sin(angle) + dy * math.cos(angle)
        x, y = x + (ox if side == "F" else -ox), y + oy
    return x, -y, jlc_rotation(lcsc, rotation, side)


def bom_csv(designators: list[tuple[str, str]]) -> str:
    """BOM CSV with one line per LCSC part, from (designator, design ref) pairs.

    JLC leaves lines that match the same part unticked ("Multiple lines in
    the BOM have been matched to the same part"), so refs sharing an LCSC
    number share a line.  Its comment is the longest of their values (C52923:
    "1uF/25V X5R 0402" over "1uF"); the design's values are unchanged.
    """
    groups: dict[str, list[tuple[str, str]]] = {}
    for name, ref in designators:
        groups.setdefault(design.COMPONENTS[ref][3], []).append((name, ref))
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(BOM_HEADER)
    for lcsc, members in groups.items():
        parts = [design.COMPONENTS[ref] for _name, ref in members]
        shared = {(part[2], part[4], part[5]) for part in parts}
        if len(shared) != 1:
            raise FabError(f"{lcsc}: footprint, class or unit cost differ across {[ref for _n, ref in members]}")
        ((footprint, jlc_class, cost),) = shared
        comment = max((part[0] for part in parts), key=lambda value: (len(value), value))
        descriptions: dict[str, list[str]] = {}
        for (_name, ref), part in zip(members, parts):
            descriptions.setdefault(part[6], [])
            if ref not in descriptions[part[6]]:
                descriptions[part[6]].append(ref)
        description = (
            next(iter(descriptions)) if len(descriptions) == 1
            else "; ".join(f"{','.join(refs)}: {text}" for text, refs in descriptions.items())
        )
        names = [name for name, _ref in members]
        writer.writerow(
            [comment, ",".join(names), footprint, lcsc, jlc_class, len(names), f"{cost:.4f}", f"{cost * len(names):.4f}", description]
        )
    return out.getvalue()


def render_bom() -> str:
    return bom_csv([(ref, ref) for ref in design.COMPONENTS if populated(ref)])


def render_cpl(facts: dict) -> str:
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CPL_HEADER)
    missing = [ref for ref in design.COMPONENTS if ref not in facts["footprints"]]
    if missing:
        raise FabError(f"board lacks footprints for {missing}")
    for ref in sorted(design.COMPONENTS):
        if not populated(ref):
            continue
        fp = facts["footprints"][ref]
        mid_x, mid_y, angle = jlc_placement(design.COMPONENTS[ref][3], fp["x"], fp["y"], fp["rotation"], fp["side"])
        writer.writerow(
            [
                ref,
                fp["value"],
                fp["footprint"],
                f"{mid_x:.3f}mm",
                f"{mid_y:.3f}mm",
                f"{angle:.0f}",
                "Top" if fp["side"] == "F" else "Bottom",
            ]
        )
    return out.getvalue()


def _normalize(directory: Path) -> None:
    """Strip creation dates so the same board always gives the same bytes."""
    for path in directory.iterdir():
        text = path.read_text(encoding="utf-8")
        text = re.sub(r"%TF\.CreationDate,[^*]*\*%", "%TF.CreationDate,1970-01-01T00:00:00+00:00*%", text)
        text = re.sub(r"(G04 #@! TF\.CreationDate,)[^*]*\*", r"\g<1>1970-01-01T00:00:00+00:00*", text)
        text = re.sub(r"(?m)^(G04 Created by KiCad .* date )[^\r\n*]+(\*)$", r"\g<1>1970-01-01 00:00:00\g<2>", text)
        text = re.sub(r"(?m)^(;\s*DRILL file KiCad .* date )[^\r\n]+$", r"\g<1>1970-01-01T00:00:00", text)
        text = re.sub(r"(?m)^(;\s*#@!\s*TF\.CreationDate,)[^\r\n]+$", r"\g<1>1970-01-01T00:00:00+00:00", text)
        path.write_text(text, encoding="utf-8")


def render_archive(board: Path, name: str = NAME) -> bytes:
    expected = {f"{name}-{suffix}" for suffix in GERBER_SUFFIXES} | {f"{name}.drl"}
    with tempfile.TemporaryDirectory() as directory:
        stage = Path(directory) / "gerbers"
        stage.mkdir()
        run(
            [KICAD_CLI, "pcb", "export", "gerbers", "--output", str(stage), "--layers", ",".join(LAYERS),
             "--precision", "6", "--no-x2", "--subtract-soldermask", "--check-zones", str(board)],
            "Gerber export",
        )
        run(
            [KICAD_CLI, "pcb", "export", "drill", "--output", str(stage), "--format", "excellon",
             "--drill-origin", "absolute", "--excellon-zeros-format", "decimal", "--excellon-oval-format", "route",
             "--excellon-units", "mm", str(board)],
            "drill export",
        )
        for path in list(stage.iterdir()):
            if path.suffix == ".gbrjob":
                path.unlink()
        found = {path.name for path in stage.iterdir()}
        if found != expected:
            raise FabError(f"unexpected fab files: missing={sorted(expected - found)} extra={sorted(found - expected)}")
        _normalize(stage)
        for layer in ("F_Cu.gtl", "In1_Cu.g1", "In2_Cu.g2", "In3_Cu.g3", "In4_Cu.g4", "B_Cu.gbl", "Edge_Cuts.gm1"):
            if (stage / f"{name}-{layer}").stat().st_size < 200:
                raise FabError(f"{layer} is empty")
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for member in sorted(expected):
                info = zipfile.ZipInfo(member, date_time=ZIP_TIMESTAMP)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, (stage / member).read_bytes(), zipfile.ZIP_DEFLATED, 9)
        return payload.getvalue()


def render_images(board: Path, renders: dict[str, Path] | None = None) -> None:
    for side, path in (RENDERS if renders is None else renders).items():
        run(
            [KICAD_CLI, "pcb", "render", "--side", side, "--width", "1920", "--height", "1300",
             "--background", "opaque", "--quality", "high", "--output", str(path), str(board)],
            f"{side} render",
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if fab/ does not match the board")
    parser.add_argument("--no-render", action="store_true", help="skip the 3D renders")
    parser.add_argument("--board", type=Path, default=BOARD, help="input .kicad_pcb (default kicad/Treddy.kicad_pcb)")
    parser.add_argument("--out", type=Path, default=FAB, help="output directory (default fab/)")
    args = parser.parse_args()
    board = args.board
    out_dir = args.out
    archive = out_dir / f"{NAME}-gerbers.zip"
    bom = out_dir / "BOM.csv"
    cpl = out_dir / "CPL.csv"
    renders = {"top": out_dir / f"{NAME}-top.png", "bottom": out_dir / f"{NAME}-bottom.png"}
    try:
        report = drc(board)
        if report["violations"] or report["unconnected_items"]:
            raise FabError(
                f"refusing to export: DRC has {len(report['violations'])} violations and "
                f"{len(report['unconnected_items'])} unconnected items"
            )
        outputs = {
            archive: render_archive(board),
            bom: render_bom().encode("utf-8"),
            cpl: render_cpl(inspect(board)).encode("utf-8"),
        }
        stale = [path for path, data in outputs.items() if not path.exists() or path.read_bytes() != data]
        if args.check:
            if stale:
                raise FabError("stale: " + ", ".join(str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p) for p in stale))
            return 0
        out_dir.mkdir(parents=True, exist_ok=True)
        for path in stale:
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_bytes(outputs[path])
            os.replace(temporary, path)
            label = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
            print(f"wrote {label}")
        if not args.no_render:
            render_images(board, renders)
            print("wrote " + ", ".join(str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p) for p in renders.values()))
    except FabError as error:
        print(f"export_fab: {error}", file=sys.stderr)
        return 1
    pending = sorted(design.JLC_PREVIEW_PENDING, key=lambda ref: (ref.rstrip("0123456789"), int(ref[len(ref.rstrip("0123456789")):] or 0)))
    if pending:
        print(
            f"CPL placement not yet seen correct on JLC's preview for {len(pending)} parts "
            f"(run tools/jlc_preview_check.py on a capture before ordering): {', '.join(pending)}"
        )
    else:
        print(f"CPL placement: all {len(design.JLC_PREVIEW_CHECKLIST)} checklist parts seen correct on JLC's preview")
    return 0


if __name__ == "__main__":
    sys.exit(main())
