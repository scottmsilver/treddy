"""The generated assembly panel (kicad/CouplerTap-panel.kicad_pcb, fab/panel/).

Reads the checked-in panel with the KiCad python (PCBNEW_PYTHON); KiKit is
only needed for the regeneration check, which is skipped without it.
"""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
import export_fab  # noqa: E402
import layout  # noqa: E402
import panel  # noqa: E402

design = export_fab.design
PCBNEW_PYTHON = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")
POPULATED = {ref for ref in design.COMPONENTS if export_fab.populated(ref)}
BOARDS = panel.COLS * panel.ROWS


@pytest.fixture(scope="module")
def facts() -> dict:
    done = subprocess.run([PCBNEW_PYTHON, str(TOOLS / "inspect_pcb.py"), str(panel.PANEL)],
                          capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


@pytest.fixture(scope="module")
def boxes() -> dict:
    script = f"import sys, json; sys.path.insert(0, {str(TOOLS)!r}); import panel; print(json.dumps(panel.courtyards()))"
    done = subprocess.run([PCBNEW_PYTHON, "-c", script], capture_output=True, text=True, check=True)
    return {ref: (lib, tuple(box)) for ref, (lib, box) in json.loads(done.stdout.splitlines()[-1]).items()}


def board_origins(facts: dict) -> list[tuple[float, float]]:
    """Top-left corner of each board copy, from where its U1 landed."""
    x, y, _o, _side = layout.PLACE["U1"]
    return sorted((round(fp["x"] - x, 3), round(fp["y"] - y, 3))
                  for name, fp in facts["footprints"].items() if name.rpartition("_")[0] == "U1")


# --- Shape -------------------------------------------------------------------------
def test_panel_meets_jlc_assembly_minimum(facts) -> None:
    x0, y0, x1, y1 = facts["outline"]
    width, height = x1 - x0, y1 - y0
    assert width >= 70 and height >= 70
    gap, bone, frame = panel.GAP_MM, panel.BACKBONE_MM, panel.FRAME_MM
    assert width == pytest.approx(2 * (frame + gap) + panel.COLS * layout.BOARD_W + (panel.COLS - 1) * (2 * gap + bone), abs=0.05)
    assert height == pytest.approx(2 * (frame + gap) + panel.ROWS * layout.BOARD_H + (panel.ROWS - 1) * (2 * gap + bone), abs=0.05)
    assert facts["copper_layers"] == 4


def test_panel_holds_six_complete_boards(facts) -> None:
    assert len(board_origins(facts)) == BOARDS
    for ref in POPULATED:
        copies = [name for name in facts["footprints"] if name.rpartition("_")[0] == ref]
        assert len(copies) == BOARDS, ref


# --- Tabs --------------------------------------------------------------------------
def test_tab_rules_hold_for_every_computed_tab(boxes) -> None:
    tabs = panel.tab_positions(boxes)
    assert set(tabs) == {"y_max", "x_max"}  # never X=0 or Y=0
    assert sum(len(v) for v in tabs.values()) >= 3
    half = panel.TAB_WIDTH_MM / 2
    for edge, centres in tabs.items():
        for c in centres:
            lo, hi = c - half, c + half
            for ref, (lib, (x0, y0, x1, y1)) in boxes.items():
                near, along = (layout.BOARD_H - y1, (x0, x1)) if edge == "y_max" else (layout.BOARD_W - x1, (y0, y1))
                overlap = along[0] < hi and along[1] > lo
                assert not (overlap and near < panel.TAB_KEEP_CLEAR_MM), (edge, c, ref)
                if lib == "Capacitor_SMD" and near < panel.MLCC_CLEAR_MM:
                    assert along[1] + panel.MLCC_CLEAR_MM <= lo or along[0] - panel.MLCC_CLEAR_MM >= hi, (edge, c, ref)


def test_mouse_bites_sit_at_the_tabs_and_outside_every_board(facts, boxes) -> None:
    tabs = panel.tab_positions(boxes)
    holes = [p for p in facts["pads"] if p["ref"].startswith("KiKit_MB")]
    assert holes and all(not p["smd"] and not p["net"] for p in holes)
    origins = board_origins(facts)
    half = panel.TAB_WIDTH_MM / 2
    for hole in holes:
        x0, y0, x1, y1 = hole["rect"]
        cx, cy, r = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2
        for ox, oy in origins:
            # Never inside a board, and so never through its copper.
            inside_x = ox + 1e-3 < cx - r and cx + r < ox + layout.BOARD_W - 1e-3
            inside_y = oy + 1e-3 < cy - r and cy + r < oy + layout.BOARD_H - 1e-3
            assert not (inside_x and inside_y), hole
    # Every tab has its row of bites, just outside the board edge.
    for ox, oy in origins:
        for edge, centres in tabs.items():
            for c in centres:
                if edge == "y_max":
                    near = [h for h in holes if abs((h["rect"][1] + h["rect"][3]) / 2 - (oy + layout.BOARD_H + 0.25)) < 0.05
                            and ox + c - half - 0.6 <= (h["rect"][0] + h["rect"][2]) / 2 <= ox + c + half + 0.6]
                else:
                    near = [h for h in holes if abs((h["rect"][0] + h["rect"][2]) / 2 - (ox + layout.BOARD_W + 0.25)) < 0.05
                            and oy + c - half - 0.6 <= (h["rect"][1] + h["rect"][3]) / 2 <= oy + c + half + 0.6]
                assert len(near) >= 2, (ox, oy, edge, c)


def test_panel_drc_has_no_copper_or_hole_violations() -> None:
    report = export_fab.drc(panel.PANEL)
    serious = [v for v in report["violations"] if v["severity"] == "error"]
    assert [f"{v['type']}: {v['description']}" for v in serious] == []
    assert report["unconnected_items"] == []


# --- Panel fab package ------------------------------------------------------------
def rows(path: Path) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))


def test_panel_cpl_places_every_part_of_every_board(facts) -> None:
    cpl = rows(panel.CPL)
    assert len(cpl) == BOARDS * len(POPULATED)
    for row in cpl:
        name = row["Designator"]
        ref = name.rpartition("_")[0]
        fp = facts["footprints"][name]
        x, y, angle = export_fab.jlc_placement(design.COMPONENTS[ref][3], fp["x"], fp["y"], fp["rotation"], fp["side"])
        assert (float(row["Mid X"][:-2]), float(row["Mid Y"][:-2])) == pytest.approx((x, y), abs=1e-3), name
        assert float(row["Rotation"]) == angle, name
        assert row["Layer"] == {"F": "Top", "B": "Bottom"}[layout.PLACE[ref][3]], name


def test_panel_bom_matches_the_cpl() -> None:
    bom, cpl = rows(panel.BOM), rows(panel.CPL)
    listed = sorted(ref for row in bom for ref in row["Designator"].split(","))
    assert listed == sorted(row["Designator"] for row in cpl)
    for row in bom:
        refs = row["Designator"].split(",")
        assert int(row["Qty"]) == len(refs)
        assert {design.COMPONENTS[r.rpartition("_")[0]][3] for r in refs} == {row["LCSC Part #"]}


def test_panel_gerbers_are_complete() -> None:
    with zipfile.ZipFile(panel.ARCHIVE) as archive:
        names = set(archive.namelist())
        assert f"{panel.PANEL_NAME}-Edge_Cuts.gm1" in names and f"{panel.PANEL_NAME}.drl" in names
        assert len(names) == len(export_fab.GERBER_SUFFIXES) + 1


def test_panel_regenerates_unchanged() -> None:
    kikit = os.environ.get("KIKIT_PATH")
    if not kikit:
        pytest.skip("KIKIT_PATH not set: KiKit is needed to regenerate the panel (see tools/panel.py)")
    done = subprocess.run([PCBNEW_PYTHON, str(TOOLS / "panel.py"), "--check"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-2000:]
