"""The generated CouplerTap board and its fabrication package.

Reads the checked-in kicad/CouplerTap.kicad_pcb and fab/ outputs.  Board facts
come from tools/inspect_pcb.py run under the KiCad python (PCBNEW_PYTHON,
default /usr/bin/python3) and DRC from kicad-cli; both must be installed.
"""

from __future__ import annotations

import csv
import io
import json
import math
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

design = export_fab.design
BOARD = ROOT / "kicad" / "CouplerTap.kicad_pcb"
PCBNEW_PYTHON = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")
POPULATED = {ref for ref in design.COMPONENTS if export_fab.populated(ref)}


@pytest.fixture(scope="module")
def board() -> dict:
    done = subprocess.run(
        [PCBNEW_PYTHON, str(TOOLS / "inspect_pcb.py"), str(BOARD)], capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout)


@pytest.fixture(scope="module")
def drc() -> dict:
    return export_fab.drc(BOARD)


def rect_circle_gap(rect, x, y, radius) -> float:
    dx = max(rect[0] - x, 0.0, x - rect[2])
    dy = max(rect[1] - y, 0.0, y - rect[3])
    return math.hypot(dx, dy) - radius


# --- DRC ---------------------------------------------------------------------
def test_drc_has_no_violations_of_any_severity(drc) -> None:
    assert [f"{v['type']}: {v['description']}" for v in drc["violations"]] == []


def test_every_connection_is_routed(drc) -> None:
    assert drc["unconnected_items"] == []


def test_only_the_documented_drc_checks_are_switched_off() -> None:
    project = json.loads((ROOT / "kicad" / "CouplerTap.kicad_pro").read_text())
    severities = project["board"]["design_settings"]["rule_severities"]
    assert severities == layout.RULE_SEVERITIES
    assert {name for name, level in severities.items() if level == "ignore"} == {
        "lib_footprint_mismatch",
        "lib_footprint_issues",
    }


def test_project_rules_are_no_looser_than_jlc(board) -> None:
    rules = json.loads((ROOT / "kicad" / "CouplerTap.kicad_pro").read_text())["board"]["design_settings"]["rules"]
    assert rules["min_track_width"] >= 0.09
    assert rules["min_clearance"] >= 0.09
    assert rules["min_through_hole_diameter"] >= 0.3
    assert rules["min_via_diameter"] >= 0.45
    assert rules["min_copper_edge_clearance"] >= 0.3
    assert board["min_track_width"] >= rules["min_track_width"] - 1e-9
    for via in board["vias"]:
        assert via["drill"] >= 0.3 - 1e-9 and via["diameter"] >= 0.45 - 1e-9, via


# --- Outline and stack ---------------------------------------------------------
def test_outline_is_the_coupler_size(board) -> None:
    assert board["outline"] == [0.0, 0.0, 38.4, 25.0]
    assert (layout.BOARD_W, layout.BOARD_H) == (38.4, 25.0)


def test_four_layers_with_planes_inside(board) -> None:
    assert board["copper_layers"] == 4
    assert board["tracks"]["In1.Cu"] == 0 and board["tracks"]["In2.Cu"] == 0
    assert board["tracks"]["F.Cu"] > 0 and board["tracks"]["B.Cu"] > 0
    planes = {(zone["net"], layer) for zone in board["zones"] for layer in zone["layers"] if zone["filled_area_mm2"] > 0}
    assert {("GND", "In1.Cu"), ("+3V3", "In2.Cu"), ("+8V_RAW", "In2.Cu"), ("GND", "F.Cu"), ("GND", "B.Cu")} <= planes
    gnd = next(z for z in board["zones"] if z["net"] == "GND" and z["layers"] == ["In1.Cu"])
    assert gnd["filled_area_mm2"] > 0.8 * 38.4 * 25.0  # a plane, not a few islands


# --- Placement -----------------------------------------------------------------
def test_every_design_part_is_placed_on_its_intended_side(board) -> None:
    assert set(layout.PLACE) == set(design.COMPONENTS)
    placed = board["footprints"]
    assert set(design.COMPONENTS) <= set(placed)
    for ref, (x, y, _orientation, side) in layout.PLACE.items():
        fp = placed[ref]
        assert fp["side"] == side, ref
        assert (fp["x"], fp["y"]) == pytest.approx((x, y), abs=1e-3), ref
        assert fp["footprint"] == design.COMPONENTS[ref][2], ref
        assert fp["lcsc"] == design.COMPONENTS[ref][3], ref
        assert fp["dnp"] == (ref in design.DNP), ref
    extra = set(placed) - set(design.COMPONENTS)
    assert extra == set(layout.FIDUCIALS)


def test_floorplan_sides(board) -> None:
    placed = board["footprints"]
    top = {ref for ref, fp in placed.items() if fp["side"] == "F" and ref in design.COMPONENTS}
    assert {"J1", "J2", "J3", "K1", "D5", "D6", "D7", "LED1", "LED2"} <= top
    assert placed["U1"]["side"] == "B"
    # J1 (CONSOLE) at X-min and J2 (MOTOR) at X-max, back to back on one line.
    assert placed["J1"]["x"] < 19.2 < placed["J2"]["x"]
    assert placed["J1"]["y"] == placed["J2"]["y"]
    # U1 under J1.
    assert abs(placed["U1"]["x"] - placed["J1"]["x"]) < 5 and abs(placed["U1"]["y"] - placed["J1"]["y"]) < 1


def test_pad_nets_match_the_design(board) -> None:
    expected = {endpoint: net for net, endpoints in design.NETS.items() for endpoint in endpoints}
    seen = set()
    for pad in board["pads"]:
        key = (pad["ref"], pad["number"])
        if key in expected:
            assert pad["net"] == expected[key], key
            seen.add(key)
    assert seen == set(expected)


def test_every_pad_is_inside_the_board(board) -> None:
    for pad in board["pads"]:
        x0, y0, x1, y1 = pad["rect"]
        assert x0 >= 0.3 - 1e-6 and y0 >= 0.3 - 1e-6 and x1 <= 38.1 + 1e-6 and y1 <= 24.7 + 1e-6, pad


def test_fiducials_on_both_sides(board) -> None:
    sides = [fp["side"] for ref, fp in board["footprints"].items() if ref.startswith("FID")]
    assert sides.count("F") >= 2 and sides.count("B") >= 2
    for ref, fp in board["footprints"].items():
        if ref.startswith("FID"):
            assert fp["board_only"] and fp["excluded_from_bom"] and fp["excluded_from_pos"], ref


# --- Vias ------------------------------------------------------------------------
def via_pad_gaps(board) -> list[tuple[float, str, float, float, str, str]]:
    """(gap, via net, x, y, pad ref, pad number) for the nearest SMD pad of every via."""
    out = []
    for via in board["vias"]:
        gaps = [
            (rect_circle_gap(pad["rect"], via["x"], via["y"], via["diameter"] / 2), pad["ref"], pad["number"])
            for pad in board["pads"]
            if pad["smd"] and {"F.Cu", "B.Cu"} & set(pad["layers"])
        ]
        gap, ref, number = min(gaps)
        out.append((round(gap, 4), via["net"], via["x"], via["y"], ref, number))
    return out


def test_every_via_keeps_a_mask_dam_from_every_smd_pad(board) -> None:
    """No via-in-pad, and no via close enough to merge its tent with a pad opening.

    Vias are tented and pad mask openings equal the pads, so the copper gap
    between a via and an SMD pad is the solder-mask dam between them.  The
    generator holds layout.VIA_PAD_GAP (0.15 mm), own net included; where no
    spot within 1 mm allows that, JLC's own minimum mask bridge
    (VIA_PAD_GAP_FLOOR, 0.10 mm) for at most MAX_FLOOR_VIAS vias.
    """
    assert layout.VIA_PAD_GAP >= 0.15 and layout.VIA_PAD_GAP_FLOOR >= 0.10
    gaps = via_pad_gaps(board)
    assert [g for g in gaps if g[0] < layout.VIA_PAD_GAP_FLOOR - 1e-4] == []
    floor = [g for g in gaps if g[0] < layout.VIA_PAD_GAP - 1e-4]
    assert len(floor) <= layout.MAX_FLOOR_VIAS, floor


def test_drc_enforces_the_mask_dam_for_every_net() -> None:
    rules = (ROOT / "kicad" / "CouplerTap.kicad_dru").read_text()
    assert "B.Pad_Type == 'SMD'" in rules
    assert f"(constraint physical_clearance (min {layout.VIA_PAD_GAP_FLOOR}mm))" in rules


def test_pass_through_has_a_large_via_at_every_power_jack_pin(board) -> None:
    for ref, via_x in (("J1", layout.J1_VIA_X), ("J2", layout.J2_VIA_X)):
        for number, net in layout.PASS_PINS.items():
            pad = next(p for p in board["pads"] if p["ref"] == ref and p["number"] == number)
            assert pad["net"] == net
            y = (pad["rect"][1] + pad["rect"][3]) / 2
            matches = [
                v for v in board["vias"]
                if v["net"] == net and abs(v["x"] - via_x) < 1e-3 and abs(v["y"] - y) < 1e-3
            ]
            assert len(matches) == 1 and matches[0]["drill"] >= layout.PASS_VIA[1], (ref, number)


# --- Fabrication package -------------------------------------------------------
def rows(path: Path) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))


def test_bom_rows_match_the_design() -> None:
    bom = rows(export_fab.BOM)
    assert list(bom[0]) == export_fab.BOM_HEADER
    assert list(bom[0])[:4] == ["Comment", "Designator", "Footprint", "LCSC Part #"]
    listed = [ref for row in bom for ref in row["Designator"].split(",")]
    assert sorted(listed) == sorted(POPULATED)
    for row in bom:
        refs = row["Designator"].split(",")
        assert int(row["Qty"]) == len(refs)
        assert row["LCSC Part #"].startswith("C")
        for ref in refs:
            value, _lib, footprint, lcsc = design.COMPONENTS[ref][:4]
            assert (row["Footprint"], row["LCSC Part #"]) == (footprint, lcsc), ref
        assert row["Comment"] in {design.COMPONENTS[ref][0] for ref in refs}, refs


def test_bom_has_one_line_per_lcsc_part() -> None:
    """JLC leaves same-part lines unticked ("Multiple lines in the BOM have been
    matched to the same part", seen on C10/C15/C23 = C52923 with comments "1uF"
    and "1uF/25V X5R 0402"), so each LCSC part is one line with one comment."""
    bom = rows(export_fab.BOM)
    assert len(bom) == len({row["LCSC Part #"] for row in bom}) == len(design.bom_lines())
    (line,) = [row for row in bom if row["LCSC Part #"] == "C52923"]
    assert sorted(line["Designator"].split(",")) == ["C10", "C15", "C23"]
    assert line["Comment"] == "1uF/25V X5R 0402"


def test_cpl_rows_match_the_board(board) -> None:
    cpl = rows(export_fab.CPL)
    assert list(cpl[0]) == export_fab.CPL_HEADER
    assert sorted(row["Designator"] for row in cpl) == sorted(POPULATED)
    for row in cpl:
        ref = row["Designator"]
        fp = board["footprints"][ref]
        assert row["Layer"] == {"F": "Top", "B": "Bottom"}[layout.PLACE[ref][3]], ref
        x, y, angle = export_fab.jlc_placement(design.COMPONENTS[ref][3], fp["x"], fp["y"], fp["rotation"], fp["side"])
        assert float(row["Mid X"].removesuffix("mm")) == pytest.approx(x, abs=1e-3), ref
        assert float(row["Mid Y"].removesuffix("mm")) == pytest.approx(y, abs=1e-3), ref
        assert float(row["Rotation"]) == angle, ref
    assert {row["Layer"] for row in cpl} == {"Top", "Bottom"}


def test_cpl_rotation_follows_kicad_jlcpcb_tools() -> None:
    """Bottom: mirror the KiCad angle (180 - a), then ADD the part's correction.

    kicad-jlcpcb-tools fabrication.py `_rotation_for_match` / `rotate`
    (commit c33806d): `rotation = (180 - rotation) % 360` for a bottom part,
    then `rotation = (rotation + correction % 360) % 360` on either side.
    """
    assert export_fab.jlc_rotation("none", 90, "F") == 90
    assert export_fab.jlc_rotation("none", 90, "B") == 90  # 180 - 90
    assert export_fab.jlc_rotation("none", 0, "B") == 180
    for lcsc, offset in design.JLC_ROTATION_OFFSET_DEG.items():
        for angle in (0, 90, 180, 270):
            assert export_fab.jlc_rotation(lcsc, angle, "F") == (angle + offset) % 360
            assert export_fab.jlc_rotation(lcsc, angle, "B") == ((180 - angle) % 360 + offset) % 360
    # The two bottom parts the reviewer worked through: U2 (KiCad 0) and U4 (KiCad 180).
    assert export_fab.jlc_rotation("C191884", 0, "B") == 90
    assert export_fab.jlc_rotation("C33002", 180, "B") == 270


def test_cpl_position_correction_follows_kicad_jlcpcb_tools(monkeypatch) -> None:
    """A centroid correction turns with the placement and mirrors in X on the bottom."""
    monkeypatch.setattr(design, "JLC_POSITION_OFFSET_MM", {"Ctest": (0.0, 1.0)})
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 0, "F") == pytest.approx((10.0, -6.0, 0))
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 90, "F")[:2] == pytest.approx((11.0, -5.0))
    # Bottom at KiCad 0: JLC angle 180, offset (0, 1) turns to (0, -1); X mirror leaves it.
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 0, "B") == pytest.approx((10.0, -4.0, 180))
    # Bottom at KiCad 90: JLC angle 90, offset turns to (1, 0), mirrored to (-1, 0).
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 90, "B")[:2] == pytest.approx((9.0, -5.0))
    assert export_fab.jlc_placement("none", 10.0, 5.0, 0, "B") == (10.0, -5.0, 180)


def test_rotation_corrections_are_rev_e_measurements_or_rev_f_preview_entries() -> None:
    rev_e_parts = {part[3] for part in design.REV_E.COMPONENTS.values()}
    for lcsc, offset in design.REV_E_ROTATION_OFFSET_DEG.items():
        assert design.REV_E.JLC_ROTATION_OFFSET_DEG[lcsc] == offset
    for lcsc in design.REV_F_ROTATION_OFFSET_DEG:
        assert lcsc not in rev_e_parts, lcsc  # only new parts get Rev F corrections
        refs = [ref for ref, part in design.COMPONENTS.items() if part[3] == lcsc]
        assert refs and all(ref in design.JLC_PREVIEW_CHECKLIST for ref in refs), lcsc


def test_preview_corrections_are_exported(board) -> None:
    """Rev F's JLC preview (fab/quote-final/QUOTE.md, "Placement preview") showed
    Q2 and U3, both on the bottom, turned 90 degrees: Q2 needs +90 and U3 -90 as
    seen from below.  The CPL must carry the corrected angles."""
    cpl = {row["Designator"]: row for row in rows(export_fab.CPL)}
    assert (board["footprints"]["Q2"]["side"], board["footprints"]["Q2"]["rotation"]) == ("B", 0.0)
    assert (board["footprints"]["U3"]["side"], board["footprints"]["U3"]["rotation"]) == ("B", 90.0)
    assert design.JLC_ROTATION_OFFSET_DEG["C190607"] == 270
    assert design.JLC_ROTATION_OFFSET_DEG["C15999"] == 180
    assert cpl["Q2"]["Rotation"] == "90"  # was 0
    assert cpl["U3"]["Rotation"] == "270"  # was 0


def test_j3_centroid_is_its_pad_box_centre(board) -> None:
    """JLC centres its USB-C model on the pad bounding box; the preview drew J3
    1.47 mm toward the board edge when the CPL gave the KiCad origin."""
    fp = board["footprints"]["J3"]
    assert (fp["side"], fp["rotation"]) == ("F", 0.0)
    rects = [pad["rect"] for pad in board["pads"] if pad["ref"] == "J3"]
    cx = (min(r[0] for r in rects) + max(r[2] for r in rects)) / 2
    cy = (min(r[1] for r in rects) + max(r[3] for r in rects)) / 2
    assert fp["y"] - cy == pytest.approx(1.46, abs=0.01)  # origin is 1.46 mm toward the edge (KiCad +Y)
    (row,) = [row for row in rows(export_fab.CPL) if row["Designator"] == "J3"]
    assert float(row["Mid X"].removesuffix("mm")) == pytest.approx(cx, abs=0.01)
    assert float(row["Mid Y"].removesuffix("mm")) == pytest.approx(-cy, abs=0.01)


def test_parts_on_the_preview_checklist_are_pinned() -> None:
    """Every orientable bottom part, every new orientable part, and the three
    off-centre connectors are on the preview checklist."""
    assert sorted(design.JLC_PREVIEW_CHECKLIST) == sorted(
        "D1 D3 D8 J1 J2 J3 LED1 LED2 Q1 Q2 Q3 U1 U2 U3 U4 U5 U6 U7".split()
    )
    for ref in design.JLC_PREVIEW_CHECKLIST:
        assert ref in POPULATED, ref
    bottom_orientable = {
        ref for ref in POPULATED
        if layout.PLACE[ref][3] == "B" and (len(design.COMPONENTS[ref][7]) >= 3 or ref.startswith(("D", "LED")))
        and "bidirectional" not in design.COMPONENTS[ref][6].lower()
    }
    assert bottom_orientable <= design.JLC_PREVIEW_CHECKLIST


def test_preview_verdicts_match_the_current_corrections() -> None:
    """A part leaves JLC_PREVIEW_PENDING only with the corrections JLC's preview
    showed it correct with.  The 2026-11-29 preview passed 15 of the 18; Q2, U3
    and J3 needed corrections and passed on a recheck of the corrected CPL."""
    assert set(design.JLC_PREVIEW_VERIFIED) <= design.JLC_PREVIEW_CHECKLIST
    for ref, (rotation, offset) in design.JLC_PREVIEW_VERIFIED.items():
        lcsc = design.COMPONENTS[ref][3]
        current = (design.JLC_ROTATION_OFFSET_DEG.get(lcsc, 0), tuple(design.JLC_POSITION_OFFSET_MM.get(lcsc, (0.0, 0.0))))
        assert (ref in design.JLC_PREVIEW_PENDING) == ((rotation, tuple(offset)) != current), ref
    assert design.JLC_PREVIEW_CHECKLIST - set(design.JLC_PREVIEW_VERIFIED) <= design.JLC_PREVIEW_PENDING
    assert design.JLC_PREVIEW_VERIFIED["Q2"][0] == 270 and design.JLC_PREVIEW_VERIFIED["U3"][0] == 180
    assert design.JLC_PREVIEW_VERIFIED["J3"][1] == (0.0, -1.46)
    assert design.JLC_PREVIEW_PENDING == frozenset()


def test_changing_a_verified_correction_puts_the_part_back_on_the_list(monkeypatch) -> None:
    lcsc = design.COMPONENTS["U6"][3]
    monkeypatch.setattr(design, "JLC_ROTATION_OFFSET_DEG", {**design.JLC_ROTATION_OFFSET_DEG, lcsc: 90})
    assert "U6" in design.preview_pending()


def test_changing_a_verified_centroid_puts_the_part_back_on_the_list(monkeypatch) -> None:
    assert "J3" not in design.preview_pending()
    monkeypatch.setattr(design, "JLC_POSITION_OFFSET_MM", {"C165948": (0.0, -1.0)})
    assert "J3" in design.preview_pending()
    monkeypatch.setattr(design, "JLC_POSITION_OFFSET_MM", {})
    assert "J3" in design.preview_pending()


def test_gerber_archive_is_complete() -> None:
    with zipfile.ZipFile(export_fab.ARCHIVE) as archive:
        assert set(archive.namelist()) == export_fab.EXPECTED_FILES
        drill = archive.read("CouplerTap.drl").decode()
        assert "T1" in drill and "M30" in drill
        for name in archive.namelist():
            assert len(archive.read(name)) > 100, name
        edge = archive.read("CouplerTap-Edge_Cuts.gm1").decode()
    assert "X38400000" in edge and "Y-25000000" in edge


def test_fab_package_matches_the_board() -> None:
    done = subprocess.run([sys.executable, str(TOOLS / "export_fab.py"), "--check"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_renders_exist() -> None:
    for path in export_fab.RENDERS.values():
        assert path.stat().st_size > 20_000, path


# --- Reproducibility -----------------------------------------------------------
def test_board_regenerates_byte_for_byte(tmp_path) -> None:
    """design.py + layout.py + the pinned router result give exactly this board."""
    out = tmp_path / "CouplerTap.kicad_pcb"
    done = subprocess.run(
        [PCBNEW_PYTHON, str(TOOLS / "gen_pcb.py"), "--output", str(out), "--work", str(tmp_path / "route")],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    assert "using the pinned route" in done.stdout  # the router did not run
    assert out.read_bytes() == BOARD.read_bytes()
    for suffix in (".kicad_pro", ".kicad_dru"):
        assert out.with_suffix(suffix).read_bytes() == BOARD.with_suffix(suffix).read_bytes()
