#!/usr/bin/python3
"""Check Treddy (Rev I) placements against a capture of JLC's placement preview.

    /usr/bin/python3 tools/jlc_preview_check.py DIR

Rev E's ``tools/jlc_rotation_check.py`` does the image work: it reads the
magenta pin-1 dots and cathode minus signs JLC draws on its preview tiles,
converts them to board millimetres with each tile's calibration (taken from
the viewer's own cursor read-out, so a mirrored bottom view calibrates
itself), and decides per part whether the mark lies toward pad 1.  This
reuses those functions unchanged and adds what this board needs:

- the Treddy board, with top/bottom-side courtyards;
- two sides: top-view tiles in DIR/top/tile*.png (or DIR/tile*.png), bottom-view
  tiles in DIR/bottom/tile*.png; a mark is only matched to a part on its own side;
- empty-side skip via fab/CPL.csv: a side with 0 placed components in CPL.csv
  does not require tiles, while any side with placed components fails loudly
  if tiles or footprints are missing;
- the parts that must be marked: every ref in design.JLC_PREVIEW_CHECKLIST
  that JLC draws a mark for (a recapture re-checks them all; the ones still
  in design.JLC_PREVIEW_PENDING are tagged *pending).

Exit status 0 only if every checklist part JLC marks is OK.  Needs pcbnew,
Pillow and numpy.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gen_footprints import coupler_design  # noqa: E402

DESIGN = coupler_design()
_saved_path = list(sys.path)  # Rev E's module puts its own tools/ first on sys.path
REV_E_CHECK = DESIGN._load("esp32tap_rev_e_rotation_check", DESIGN.REV_E_ROOT / "tools" / "jlc_rotation_check.py")
sys.path[:] = _saved_path
BOARD = DESIGN.ROOT / "kicad" / "Treddy.kicad_pcb"
CPL = DESIGN.ROOT / "fab" / "CPL.csv"
# JLC draws no pin-1 mark on these (Rev E: the USB-C connector, and LEDs whose
# marks are too small to read).  Check them by eye, and
# measure the J1/J2/J3 centroids against their pads.
UNMARKED = frozenset({"J3", "LED1", "LED2"})


def board_parts() -> dict[str, dict]:
    try:
        import pcbnew
    except ModuleNotFoundError:
        import json
        import os
        import subprocess

        python = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")
        script = (
            f"import json, sys; sys.path.insert(0, {str(HERE)!r}); "
            "import jlc_preview_check as m; print(json.dumps(m.board_parts()))"
        )
        done = subprocess.run([python, "-c", script], capture_output=True, text=True, check=True)
        raw = json.loads(done.stdout.splitlines()[-1])
        return {
            ref: {
                "side": p["side"],
                "centre": tuple(p["centre"]),
                "pads": {k: [tuple(pt) for pt in pts] for k, pts in p["pads"].items()},
                "box": tuple(p["box"]),
            }
            for ref, p in raw.items()
        }

    board = pcbnew.LoadBoard(str(BOARD))
    parts = {}
    for footprint in board.GetFootprints():
        pads: dict[str, list[tuple[float, float]]] = {}
        for pad in footprint.Pads():
            position = pad.GetPosition()
            pads.setdefault(pad.GetNumber(), []).append((pcbnew.ToMM(position.x), pcbnew.ToMM(position.y)))
        flipped = footprint.IsFlipped()
        box = footprint.GetCourtyard(pcbnew.B_CrtYd if flipped else pcbnew.F_CrtYd).BBox()
        if box.GetWidth() <= 0:
            box = footprint.GetBoundingBox(False)
        centre = footprint.GetPosition()
        parts[footprint.GetReference()] = {
            "side": "bottom" if flipped else "top",
            "centre": (pcbnew.ToMM(centre.x), pcbnew.ToMM(centre.y)),
            "pads": pads,
            "box": tuple(pcbnew.ToMM(v) for v in (box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom())),
        }
    return parts


def cpl_placed_by_side(cpl_path: Path = CPL) -> dict[str, set[str]]:
    """Return placed designators per side ('top', 'bottom') from fab/CPL.csv."""
    if not cpl_path.is_file():
        raise FileNotFoundError(f"missing CPL file: {cpl_path}")
    sides: dict[str, set[str]] = {"top": set(), "bottom": set()}
    with cpl_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            ref = (row.get("Designator") or "").strip()
            layer = (row.get("Layer") or "").strip().lower()
            if not ref or layer not in sides:
                raise ValueError(f"invalid CPL row in {cpl_path}: {row!r}")
            sides[layer].add(ref)
    return sides


def side_marks(directory: Path, side: str) -> list[dict] | None:
    candidates = (directory / "top", directory) if side == "top" else (directory / "bottom",)
    for folder in candidates:
        if sorted(folder.glob("tile*.png")):
            return REV_E_CHECK.marks(folder)
    return None


def check(directory: Path, cpl_path: Path = CPL) -> int:
    parts = board_parts()
    placed = cpl_placed_by_side(cpl_path)
    expected = sorted(DESIGN.JLC_PREVIEW_CHECKLIST - UNMARKED)
    all_populated = sorted(
        ref for ref, part in DESIGN.COMPONENTS.items()
        if ref not in DESIGN.DNP and part[4] != "none"
    )
    bad = 0
    for ref in sorted(set(all_populated) | placed["top"] | placed["bottom"] | set(DESIGN.JLC_PREVIEW_CHECKLIST)):
        if ref not in parts:
            print(f"{ref:5} MISSING FOOTPRINT  not present in {BOARD.name}")
            bad += 1
    if bad:
        print(f"FAIL: {bad} missing footprint(s)")
        return 1

    for side in ("top", "bottom"):
        cpl_refs = placed[side]
        refs = [ref for ref in sorted(DESIGN.JLC_PREVIEW_CHECKLIST) if parts[ref]["side"] == side]
        populated = [ref for ref in all_populated if parts[ref]["side"] == side]
        wrong_side = sorted(ref for ref in cpl_refs if parts[ref]["side"] != side)
        if wrong_side:
            print(f"{side:5} SIDE MISMATCH  CPL has {', '.join(wrong_side)} on {side}, PCB disagrees")
            bad += len(wrong_side)
        if not cpl_refs:
            if populated or refs:
                print(f"{side:5} CPL MISMATCH  0 in {cpl_path.name}, but PCB has {', '.join(populated or refs)}")
                bad += max(1, len(populated))
            else:
                print(f"{side:5} SKIPPED   0 placed components in {cpl_path.name}")
            continue
        found = side_marks(directory, side)
        if found is None:
            for ref in refs:
                print(f"{ref:5} {side:6} NOT CAPTURED  no {side} preview tiles in {directory}")
            if not refs:
                print(f"{side:5} NOT CAPTURED  no {side} preview tiles in {directory} ({len(cpl_refs)} placed)")
            bad += max(1, len([ref for ref in refs if ref in expected]))
            continue
        # Every populated part on the side competes for the marks, so a
        # neighbour's mark cannot vouch for a checklist part.
        result = REV_E_CHECK.verdicts(parts, found, populated)
        for ref in refs:
            state, detail = result[ref]
            if state == "UNCHECKED" and ref in expected:
                state, detail = "MISSING", "no JLC mark found for a part JLC marks"
            tag = "  *pending" if ref in DESIGN.JLC_PREVIEW_PENDING else ""
            print(f"{ref:5} {side:6} {state:9} {detail}{tag}")
            bad += state not in ("OK", "UNCHECKED")
    print(f"check by eye (JLC draws no readable mark): {' '.join(sorted(UNMARKED))}; "
          "measure J1, J2 and J3 against their pads")
    print(f"*pending: {' '.join(sorted(DESIGN.JLC_PREVIEW_PENDING)) or 'none'}")
    print(f"{'FAIL' if bad else 'PASS'}: {bad} checklist parts not OK")
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    raise SystemExit(check(Path(sys.argv[1])))
