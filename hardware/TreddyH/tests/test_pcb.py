"""The generated Treddy (Rev H, 6-layer POFV) board and its fabrication package.

Reads the checked-in kicad/Treddy.kicad_pcb and fab/ outputs.  Board facts
come from tools/inspect_pcb.py run under the KiCad python (PCBNEW_PYTHON,
default /usr/bin/python3) and DRC from kicad-cli; both must be installed.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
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
BOARD = ROOT / "kicad" / "Treddy.kicad_pcb"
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


def rect_circle_gap(rect, x, y, radius, corner_radius: float = 0.0) -> float:
    dx = max(rect[0] + corner_radius - x, 0.0, x - (rect[2] - corner_radius))
    dy = max(rect[1] + corner_radius - y, 0.0, y - (rect[3] - corner_radius))
    return math.hypot(dx, dy) - corner_radius - radius


# --- DRC ---------------------------------------------------------------------
def test_drc_has_no_violations_of_any_severity(drc) -> None:
    assert [f"{v['type']}: {v['description']}" for v in drc["violations"]] == []


def test_every_connection_is_routed(drc) -> None:
    assert drc["unconnected_items"] == []


def test_only_the_documented_drc_checks_are_switched_off() -> None:
    project = json.loads((ROOT / "kicad" / "Treddy.kicad_pro").read_text())
    severities = project["board"]["design_settings"]["rule_severities"]
    assert severities == layout.RULE_SEVERITIES
    assert {name for name, level in severities.items() if level == "ignore"} == {
        "lib_footprint_mismatch",  # footprint silkscreen is replaced by the board's labels
        "lib_footprint_issues",
        "npth_inside_courtyard",  # replaced by test_peg_holes_under_a_body_* below
        "text_thickness",  # replaced by test_silkscreen_meets_jlc_minimums below
    }
    # Every silkscreen check is on (Rev F had none to check).
    for check in ("silk_overlap", "silk_over_copper", "silk_edge_clearance", "text_height"):
        assert severities.get(check, "error") != "ignore", check


def test_project_rules_are_no_looser_than_jlc(board) -> None:
    project = json.loads((ROOT / "kicad" / "Treddy.kicad_pro").read_text())
    rules = project["board"]["design_settings"]["rules"]
    assert rules["min_track_width"] >= layout.JLC_MIN_TRACK - 1e-9
    assert rules["min_clearance"] >= layout.JLC_MIN_CLEARANCE - 1e-9
    assert rules["min_through_hole_diameter"] >= layout.JLC_MIN_VIA_DRILL - 1e-9
    assert rules["min_via_diameter"] >= layout.JLC_MIN_VIA_DIAMETER - 1e-9
    assert rules["min_via_annular_width"] >= layout.JLC_MIN_ANNULAR - 1e-9
    assert rules["min_hole_clearance"] >= layout.HOLE_CLEARANCE - 1e-9
    assert rules["min_copper_edge_clearance"] >= layout.EDGE_CLEARANCE - 1e-9
    assert (
        rules["min_silk_clearance"] >= layout.SILK_CLEARANCE
        and rules["min_text_height"] >= layout.JLC_MIN_SILK_HEIGHT
        and rules["min_text_thickness"] >= layout.JLC_MIN_SILK_LINE
    )
    classes = {c["name"]: c for c in project["net_settings"]["classes"]}
    assert set(layout.NETCLASSES) <= set(classes)
    for name, expected in layout.NETCLASSES.items():
        c = classes[name]
        assert (c["track_width"], c["clearance"], c["via_diameter"], c["via_drill"]) == pytest.approx(expected, abs=1e-4), name
    assert board["min_track_width"] >= rules["min_track_width"] - 1e-9
    for via in board["vias"]:
        assert via["drill"] >= layout.JLC_MIN_VIA_DRILL - 1e-9, via
        assert via["diameter"] >= layout.JLC_MIN_VIA_DIAMETER - 1e-9, via
        assert (via["diameter"] - via["drill"]) / 2 >= layout.JLC_MIN_ANNULAR - 1e-9, via


# --- Outline and stack ---------------------------------------------------------
L, W = layout.BOARD_L_FINAL, layout.BOARD_H


def test_outline_is_one_jack_wide(board) -> None:
    assert board["outline"] == [0.0, 0.0, L, W]
    assert W == 16.2 and layout.BOARD_W == L  # no TREDDY_BOARD_L override in a test run


def test_six_layers_with_planes_inside(board) -> None:
    assert board["copper_layers"] == layout.COPPER_LAYERS == 6
    assert set(board["tracks"]) == {"F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"}
    assert board["tracks"]["In1.Cu"] == 0 and board["tracks"]["In4.Cu"] == 0
    assert board["tracks"]["F.Cu"] > 0 and board["tracks"]["B.Cu"] > 0
    planes = {(zone["net"], layer) for zone in board["zones"] for layer in zone["layers"] if zone["filled_area_mm2"] > 0}
    expected_planes = set(layout.PLANE_NETS.items()) | {("GND", "F.Cu"), ("GND", "B.Cu")}
    assert expected_planes <= planes
    gnd = next(z for z in board["zones"] if z["net"] == "GND" and z["layers"] == [layout.PLANE_NETS["GND"]])
    assert gnd["filled_area_mm2"] > 0.8 * L * W  # solid In4.Cu GND plane, not a few islands
    source = BOARD.read_text(encoding="utf-8")
    assert f"(thickness {layout.BOARD_THICKNESS_MM:g})" in source
    assert '(copper_finish "ENIG")' in source
    for inner in ("In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu"):
        assert re.search(rf'\(layer "{inner}"\s*\(type "copper"\)\s*\(thickness {layout.INNER_COPPER_UM / 1000:g}\)', source), inner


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


def test_floorplan_is_in_line(board) -> None:
    placed = board["footprints"]
    top = {ref for ref, fp in placed.items() if fp["side"] == "F" and ref in design.COMPONENTS}
    assert {"J1", "J2", "K1", "LED1", "LED2"} <= top
    assert {placed[ref]["side"] for ref in ("U1", "J3", "SW1", "SW2")} == {"B"}
    # J1 (CONSOLE) opens off X=0 and J2 (MOTOR) off X=L, on one centre line, K1 between them.
    assert placed["J1"]["y"] == placed["J2"]["y"] == W / 2
    assert (placed["J1"]["rotation"], placed["J2"]["rotation"]) == (270.0, 90.0)
    assert placed["J1"]["x"] == pytest.approx(layout.JACK_X, abs=1e-3)
    assert placed["J2"]["x"] == pytest.approx(L - layout.JACK_X, abs=1e-3)
    assert placed["J1"]["courtyard"][0] == pytest.approx(-1.445, abs=0.01)  # flush jack: 1.40 mm overhang + line
    assert placed["J2"]["courtyard"][2] == pytest.approx(L + 1.445, abs=0.01)
    assert placed["J1"]["courtyard"][2] < placed["K1"]["courtyard"][0] < placed["K1"]["courtyard"][2] < placed["J2"]["courtyard"][0]
    # U1 under J1; J3 overhangs 1.40 mm off the Y=W long edge (flush with enclosure wall).
    u1, j1 = placed["U1"]["courtyard"], placed["J1"]["courtyard"]
    assert u1[0] < 0.3 and u1[2] < placed["K1"]["courtyard"][0] and u1[2] < j1[2] + 4.5
    assert placed["J3"]["y"] == pytest.approx(layout.J3_Y, abs=1e-3)
    rects = [pad["rect"] for pad in board["pads"] if pad["ref"] == "J3" and pad["smd"]]
    assert all(pad["layers"] == ["B.Cu"] for pad in board["pads"] if pad["ref"] == "J3" and pad["smd"])
    assert max(r[3] for r in rects) < W - 0.4  # flush USB-C: 1.40 mm overhang, front shell pads 0.45 mm inside Y=W


def test_no_plated_component_holes(board) -> None:
    """All-SMD: the only holes in parts are the unplated pegs of J1, J2 and J3."""
    holes = [pad for pad in board["pads"] if not pad["smd"]]
    assert sorted((pad["ref"], pad["drill"]) for pad in holes) == sorted(
        [("J1", 1.2)] * 2 + [("J2", 1.2)] * 2 + [("J3", 0.65)] * 2)
    assert all(pad["npth"] for pad in holes)


def _in(rect, x, y) -> bool:
    return rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]


def test_peg_holes_under_a_body_are_only_the_allowed_pairs(board) -> None:
    """KiCad's npth_inside_courtyard check is off (layout.RULE_SEVERITIES); this replaces it.
    A peg hole may lie inside a courtyard only on the far face, and only J1's pegs
    over U1 (the user's decision; J3's pegs clear K1 after moving flush)."""
    found = set()
    for pad in board["pads"]:
        if pad["smd"]:
            continue
        x, y = (pad["rect"][0] + pad["rect"][2]) / 2, (pad["rect"][1] + pad["rect"][3]) / 2
        owner_side = board["footprints"][pad["ref"]]["side"]
        for ref, fp in board["footprints"].items():
            if ref != pad["ref"] and _in(fp["courtyard"], x, y):
                assert fp["side"] != owner_side, f"{pad['ref']} peg hole inside {ref} on its own face"
                found.add((pad["ref"], ref))
    assert found <= layout.NPTH_UNDER_BODY, found
    assert ("J1", "U1") in found  # the case the user allowed is really there


def test_every_peg_hole_clears_all_pad_copper_by_a_quarter_millimetre(board) -> None:
    """Including U1's lands (its centre GND grid too) around J1's pegs, which are drilled through."""
    worst = {}
    for hole in (pad for pad in board["pads"] if not pad["smd"]):
        x, y = (hole["rect"][0] + hole["rect"][2]) / 2, (hole["rect"][1] + hole["rect"][3]) / 2
        gap, ref, number = min(
            (rect_circle_gap(pad["rect"], x, y, hole["drill"] / 2), pad["ref"], pad["number"])
            for pad in board["pads"] if pad["smd"] and not (pad["ref"] == hole["ref"] == "J3")
        )
        worst[(hole["ref"], round(x, 2), round(y, 2))] = (round(gap, 3), ref, number)
        assert gap >= layout.NPTH_COPPER_GAP, (hole["ref"], x, y, gap, ref, number)
    u1 = [v for k, v in worst.items() if k[0] == "J1"]
    assert all(ref == "U1" and gap >= 0.25 for gap, ref, _n in u1), u1
    # J3's own GND end pads are the footprint's: 0.20 mm (the board's hole rule), by construction.
    for hole in (pad for pad in board["pads"] if pad["ref"] == "J3" and not pad["smd"]):
        x, y = (hole["rect"][0] + hole["rect"][2]) / 2, (hole["rect"][1] + hole["rect"][3]) / 2
        own = min(rect_circle_gap(pad["rect"], x, y, hole["drill"] / 2) for pad in board["pads"] if pad["ref"] == "J3" and pad["smd"])
        assert own >= layout.HOLE_CLEARANCE, own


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
    edge = layout.EDGE_CLEARANCE
    for pad in board["pads"]:
        x0, y0, x1, y1 = pad["rect"]
        assert x0 >= edge - 1e-6 and y0 >= edge - 1e-6 and x1 <= L - edge + 1e-6 and y1 <= W - edge + 1e-6, pad


def test_fiducials_on_both_sides(board) -> None:
    sides = [fp["side"] for ref, fp in board["footprints"].items() if ref.startswith("FID")]
    assert sides.count("F") >= 2 and sides.count("B") >= 2
    for ref, fp in board["footprints"].items():
        if ref.startswith("FID"):
            assert fp["board_only"] and fp["excluded_from_bom"] and fp["excluded_from_pos"], ref


# --- Silkscreen ----------------------------------------------------------------
def test_silkscreen_is_quicksand_bold_embedded_in_the_board(board) -> None:
    assert board["silk_texts"], "no silkscreen text"
    for text in board["silk_texts"]:
        assert (text["font"], text["bold"]) == (layout.SILK_FONT, True), text
        assert text["mirrored"] == (text["side"] == "B"), text
    source = BOARD.read_text(encoding="utf-8")
    assert "(embedded_fonts yes)" in source and f'(name "{layout.SILK_FONT_FILE}")' in source
    assert (layout.FONT_DIR / layout.SILK_FONT_FILE).exists()


def test_silkscreen_meets_jlc_minimums(board) -> None:
    """JLC: line width >= 0.15 mm, character height >= 1.0 mm.  Measured on KiCad's own
    outline of a capital I in the board's font at the smallest size used (this replaces
    KiCad's text_thickness heuristic, see layout.RULE_SEVERITIES)."""
    smallest = min(text["size"] for text in board["silk_texts"])
    assert smallest == layout.SILK_SMALL == board["silk_stem"]["size"]
    assert board["silk_stem"]["stem_mm"] >= layout.JLC_MIN_SILK_LINE
    assert board["silk_stem"]["cap_height_mm"] >= layout.JLC_MIN_SILK_HEIGHT
    for dot in board["silk_dots"]:
        assert dot["box"][2] - dot["box"][0] >= 2 * layout.JLC_MIN_SILK_LINE, dot


def test_every_label_the_board_needs_is_there(board) -> None:
    by_side = {(text["text"], text["side"]) for text in board["silk_texts"]}
    for ref, label in layout.TP_LABEL.items():
        assert (label, board["footprints"][ref]["side"]) in by_side, ref
    for label, side in (("CONSOLE", "F"), ("MOTOR", "F"), ("USB", "B"), ("RST", "B"), ("BOOT", "B"),
                        ("STA", "F"), ("PWR", "F"), (layout.BOARD_NAME, "F"), (f"Rev {layout.REVISION}", "F")):
        assert (label, side) in by_side, label
    assert set(layout.TP_LABEL) == {ref for ref in design.COMPONENTS if ref.startswith("TP")}
    for ref, net in layout.TP_NET.items():
        assert (ref, "1") in design.NETS[net], ref


def _label(board, text):
    (found,) = [t for t in board["silk_texts"] if t["text"] == text]
    return found


def _gap(a, b) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def test_labels_sit_next_to_what_they_name(board) -> None:
    pads = {(p["ref"], p["number"]): p["rect"] for p in board["pads"]}
    for ref, label in layout.TP_LABEL.items():
        ink = _label(board, label)["ink"]
        assert _gap(ink, pads[(ref, "1")]) <= 0.6, (ref, label)
        side = board["footprints"][ref]["side"]
        others = [_gap(ink, pads[(other, "1")]) for other in layout.TP_LABEL
                  if other != ref and board["footprints"][other]["side"] == side] or [99.0]
        assert min(others) > _gap(ink, pads[(ref, "1")]), (ref, label)  # nearer its own pad than any other
    # An LED's label may stand at either end of its row: LED1 with R11, LED2 with R12.
    near = {"RST": ("SW1",), "BOOT": ("SW2",), "USB": ("J3",), "STA": ("LED1", "R11"), "PWR": ("LED2", "R12"),
            "CONSOLE": ("J1",), "MOTOR": ("J2",)}
    for label, refs in near.items():
        ink = _label(board, label)["ink"]
        rects = [p["rect"] for p in board["pads"] if p["ref"] in refs and p["smd"]]
        assert min(_gap(ink, r) for r in rects) <= 2.5, (label, refs)
    # RST is nearer SW1 than SW2, BOOT the other way round; likewise the LED labels.
    for a, b, ra, rb in (("RST", "BOOT", ("SW1",), ("SW2",)), ("STA", "PWR", ("LED1", "R11"), ("LED2", "R12"))):
        for label, own, other in ((a, ra, rb), (b, rb, ra)):
            ink = _label(board, label)["ink"]
            d_own = min(_gap(ink, p["rect"]) for p in board["pads"] if p["ref"] in own)
            d_other = min(_gap(ink, p["rect"]) for p in board["pads"] if p["ref"] in other)
            assert d_own < d_other, label


def test_labels_are_clear_of_pads_holes_courtyards_and_the_edge(board) -> None:
    edge = layout.EDGE_CLEARANCE
    for text in board["silk_texts"]:
        ink = text["ink"]
        assert ink[0] >= edge and ink[1] >= edge and ink[2] <= L - edge and ink[3] <= W - edge, text
        layer = "F.Cu" if text["side"] == "F" else "B.Cu"
        for pad in board["pads"]:
            if layer in pad["layers"] or not pad["smd"]:
                assert _gap(ink, pad["rect"]) >= layout.SILK_CLEARANCE - 0.02, (text["text"], pad["ref"], pad["number"])
        own = {ref for ref, label in layout.TP_LABEL.items() if label == text["text"]}
        for ref, fp in board["footprints"].items():
            # Never under a part.  A test pad's label may stand inside that bare pad's own courtyard margin.
            if fp["side"] == text["side"] and ref not in own:
                assert _gap(ink, fp["courtyard"]) > 0, (text["text"], ref)


def test_pin_one_dots(board) -> None:
    """A dot beside pad 1 of every part in layout.PIN1_DOTS that is not listed optional."""
    pads = {(p["ref"], p["number"]): p for p in board["pads"]}
    have = set()
    for ref in layout.PIN1_DOTS:
        pad = pads[(ref, "1")]
        side = board["footprints"][ref]["side"]
        if any(d["side"] == side and _gap(d["box"], pad["rect"]) <= 2.4 for d in board["silk_dots"]):
            have.add(ref)
    assert set(layout.PIN1_DOTS) - have <= set(layout.PIN1_DOTS_OPTIONAL), set(layout.PIN1_DOTS) - have
    assert len(board["silk_dots"]) == len(have)


def test_silkscreen_gerbers_carry_outlines_not_strokes(board) -> None:
    """The text is plotted as filled regions (G36), at least one per glyph; KiCad's
    stroke font would be drawn as segments with no region at all."""
    with zipfile.ZipFile(export_fab.ARCHIVE) as archive:
        for name, side in (("Treddy-F_Silkscreen.gto", "F"), ("Treddy-B_Silkscreen.gbo", "B")):
            gerber = archive.read(name).decode()
            glyphs = sum(len(t["text"].replace(" ", "")) for t in board["silk_texts"] if t["side"] == side)
            assert glyphs >= 10 and gerber.count("G36*") >= glyphs, (name, glyphs, gerber.count("G36*"))


# --- Vias (6-layer POFV) ---------------------------------------------------------
def test_pofv_vias_are_filled_and_capped(board) -> None:
    """Rev H uses JLCPCB free POFV (epoxy-filled, copper-capped via-in-pad).

    Replaces the 4-layer open-via mask-dam tests (VIA_PAD_GAP / VIA_PAD_GAP_FLOOR):
    with POFV, same-net via-in-pad is permitted and every via is filled and capped.
    """
    assert layout.POFV is True
    assert board["vias"]
    for via in board["vias"]:
        assert via["filled"] and via["capped"], via
    tie_d, tie_h = layout.GND_TIE_VIA
    assert any(
        via["net"] == "GND" and abs(via["diameter"] - tie_d) < 1e-4 and abs(via["drill"] - tie_h) < 1e-4
        for via in board["vias"]
    )
    in_pad = [
        via for via in board["vias"]
        if any(
            pad["smd"] and pad["net"] == via["net"]
            and rect_circle_gap(pad["rect"], via["x"], via["y"], 0.0) <= 0.0
            for pad in board["pads"]
        )
    ]
    assert in_pad, "expected POFV via-in-pad fan-out vias"


def test_different_net_via_to_pad_and_hole_clearances(board) -> None:
    """Every via keeps netclass copper clearance and HOLE_CLEARANCE from foreign pads and NPTH holes."""
    smd_pads = [pad for pad in board["pads"] if pad["smd"] and not pad["ref"].startswith("FID")]
    npth_holes = [pad for pad in board["pads"] if not pad["smd"]]
    for via in board["vias"]:
        via_clr = layout.NETCLASSES[layout.net_class(via["net"])][1]
        for pad in smd_pads:
            if pad["net"] == via["net"]:
                continue
            need_cu = max(via_clr, layout.NETCLASSES[layout.net_class(pad["net"])][1])
            rc = pad.get("corner_radius", 0.0)
            cu_gap = rect_circle_gap(pad["rect"], via["x"], via["y"], via["diameter"] / 2, rc)
            assert cu_gap >= need_cu - 1e-4, (via, pad["ref"], pad["number"], cu_gap, need_cu)
            hole_gap = rect_circle_gap(pad["rect"], via["x"], via["y"], via["drill"] / 2, rc)
            assert hole_gap >= layout.HOLE_CLEARANCE - 1e-4, (via, pad["ref"], pad["number"], hole_gap)
        for hole in npth_holes:
            hx = (hole["rect"][0] + hole["rect"][2]) / 2
            hy = (hole["rect"][1] + hole["rect"][3]) / 2
            edge_gap = math.hypot(via["x"] - hx, via["y"] - hy) - hole["drill"] / 2 - via["diameter"] / 2
            assert edge_gap >= layout.HOLE_CLEARANCE - 1e-4, (via, hole["ref"], edge_gap)


def test_drc_enforces_jlc_pofv_rules() -> None:
    """Replaces the 4-layer mask-dam DRU check with JLCPCB 6-layer POFV DRU assertions."""
    rules = (ROOT / "kicad" / "Treddy.kicad_dru").read_text()
    assert "B.Pad_Type == 'SMD'" not in rules
    assert f"(constraint track_width (min {layout.JLC_MIN_TRACK:g}mm))" in rules
    assert f"(constraint hole_size (min {layout.JLC_MIN_VIA_DRILL:g}mm))" in rules
    assert f"(constraint via_diameter (min {layout.JLC_MIN_VIA_DIAMETER:g}mm))" in rules
    assert f"(constraint annular_width (min {layout.JLC_MIN_ANNULAR:g}mm))" in rules
    assert f"(constraint hole_clearance (min {layout.JLC_PTH_CLEARANCE:g}mm))" in rules
    assert f"(constraint hole_size (min {layout.PASS_VIA[1]:g}mm))" in rules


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


def test_cpl_position_correction_follows_kicad_jlcpcb_tools(monkeypatch) -> None:
    """A centroid correction turns with the placement and mirrors in X on the bottom."""
    monkeypatch.setattr(design, "JLC_POSITION_OFFSET_MM", {"Ctest": (0.0, 1.0)})
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 0, "F") == pytest.approx((10.0, -6.0, 0))
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 90, "F")[:2] == pytest.approx((11.0, -5.0))
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 0, "B") == pytest.approx((10.0, -4.0, 180))
    assert export_fab.jlc_placement("Ctest", 10.0, 5.0, 90, "B")[:2] == pytest.approx((9.0, -5.0))
    assert export_fab.jlc_placement("none", 10.0, 5.0, 0, "B") == (10.0, -5.0, 180)


def test_rotation_corrections_are_measured_or_derived_from_lcsc_footprints() -> None:
    """Unchanged parts keep Rev E's and Rev F's preview-measured corrections.  For each
    part new in Rev G the correction is the angle from pad 1 in LCSC's own footprint
    (design.LCSC_FOOTPRINT_PAD1) to pad 1 in the KiCad footprint the board uses."""
    rev_f = design.REV_F.JLC_ROTATION_OFFSET_DEG
    for lcsc, offset in design.JLC_ROTATION_OFFSET_DEG.items():
        if lcsc not in design.REV_G_ROTATION_OFFSET_DEG:
            assert rev_f[lcsc] == offset, lcsc
    assert set(design.LCSC_FOOTPRINT_PAD1) == {"C501473", "C530612", "C3200405", "C231329", "C7423318"}
    for lcsc, (pad, (ex, ey)) in design.LCSC_FOOTPRINT_PAD1.items():
        ref = next(r for r, part in design.COMPONENTS.items() if part[3] == lcsc)
        lib, name = design.COMPONENTS[ref][1:3]
        text = design.footprint_file(lib, name).read_text(encoding="utf-8")
        import re
        m = re.search(rf'\(pad "?{pad}"? smd \w+\s*\(at ([-\d.]+) ([-\d.]+)', text)
        kx, ky = float(m[1]), float(m[2])
        # KiCad angles are counter-clockwise on a Y-down screen: rotating by a maps (x, y) to
        # (x cos a + y sin a, -x sin a + y cos a).  Find the quarter turn that takes LCSC's pad 1 to KiCad's.
        found = [a for a in (0, 90, 180, 270)
                 if (round(ex * math.cos(math.radians(a)) + ey * math.sin(math.radians(a))) > 0) == (round(kx, 1) > 0)
                 and (round(-ex * math.sin(math.radians(a)) + ey * math.cos(math.radians(a))) > 0) == (round(ky, 1) > 0)
                 and math.hypot(ex * math.cos(math.radians(a)) + ey * math.sin(math.radians(a)) - kx,
                                -ex * math.sin(math.radians(a)) + ey * math.cos(math.radians(a)) - ky) < 1.6]
        assert found, (lcsc, ref)
        # The correction undoes that turn: JLC's 0 is LCSC's drawing, KiCad's 0 is KiCad's.
        assert (360 - found[0]) % 360 == design.JLC_ROTATION_OFFSET_DEG.get(lcsc, 0) or len(design.COMPONENTS[ref][7]) == 2, (lcsc, found)


def test_j3_centroid_is_its_pad_box_centre(board) -> None:
    """C530612 uses the pad-box centre offset (-1.215 mm), confirmed on the
    2026-11-30 live JLC placement preview."""
    fp = board["footprints"]["J3"]
    assert (fp["side"], fp["rotation"]) == ("B", 180.0)
    rects = [pad["rect"] for pad in board["pads"] if pad["ref"] == "J3" and pad["smd"]]
    cx = (min(r[0] for r in rects) + max(r[2] for r in rects)) / 2
    cy = (min(r[1] for r in rects) + max(r[3] for r in rects)) / 2
    (row,) = [row for row in rows(export_fab.CPL) if row["Designator"] == "J3"]
    assert row["Layer"] == "Bottom"
    assert float(row["Mid X"].removesuffix("mm")) == pytest.approx(cx, abs=0.02)
    assert float(row["Mid Y"].removesuffix("mm")) == pytest.approx(-cy, abs=0.02)
    assert "J3" not in design.JLC_PREVIEW_PENDING


NEW_OR_MOVED = "J1 J2 J3 SW1 SW2 U2".split()  # new LCSC parts that can be placed turned round


def test_preview_checklist_and_what_is_still_unseen() -> None:
    """Every orientable bottom part, every orientable part new since Rev E and the
    connectors are on the checklist.  All checklist parts are verified by either
    Rev F's carried-over preview or Rev H's 2026-11-30 live capture."""
    checklist = design.JLC_PREVIEW_CHECKLIST
    for ref in checklist:
        assert ref in POPULATED, ref
    bottom_orientable = {
        ref for ref in POPULATED
        if layout.PLACE[ref][3] == "B" and (len(design.COMPONENTS[ref][7]) >= 3 or ref.startswith(("D", "LED")))
        and "bidirectional" not in design.COMPONENTS[ref][6].lower()
    }
    assert bottom_orientable <= checklist
    assert {"J1", "J2", "J3", "U2"} <= checklist
    for ref, seen in design.JLC_PREVIEW_VERIFIED.items():
        if ref in design.REV_H_PREVIEW_VERIFIED:
            assert seen == design.REV_H_PREVIEW_VERIFIED[ref], ref
        else:
            assert design.COMPONENTS[ref][3] == design.REV_F.COMPONENTS[ref][3], ref
            assert layout.PLACE[ref][3] == design.REV_F._layout().PLACE[ref][3], ref
            assert seen == design.REV_F.JLC_PREVIEW_VERIFIED[ref], ref
    assert design.JLC_PREVIEW_PENDING == frozenset()


def test_changing_a_verified_correction_puts_the_part_back_on_the_list(monkeypatch) -> None:
    ref = sorted(design.JLC_PREVIEW_VERIFIED)[0]
    lcsc = design.COMPONENTS[ref][3]
    wrong = (design.JLC_ROTATION_OFFSET_DEG.get(lcsc, 0) + 90) % 360
    monkeypatch.setattr(design, "JLC_ROTATION_OFFSET_DEG", {**design.JLC_ROTATION_OFFSET_DEG, lcsc: wrong})
    assert ref in design.preview_pending()


def test_gerber_archive_is_complete() -> None:
    with zipfile.ZipFile(export_fab.ARCHIVE) as archive:
        assert set(archive.namelist()) == export_fab.EXPECTED_FILES
        drill = archive.read("Treddy.drl").decode()
        assert "T1" in drill and "M30" in drill
        assert f"C{layout.JLC_MIN_VIA_DRILL:.3f}" in drill
        for name in archive.namelist():
            assert len(archive.read(name)) > 100, name
        edge = archive.read("Treddy-Edge_Cuts.gm1").decode()
    assert f"X{round(L * 1e6)}" in edge and f"Y-{round(W * 1e6)}" in edge


def test_fab_package_matches_the_board() -> None:
    done = subprocess.run([sys.executable, str(TOOLS / "export_fab.py"), "--check"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_renders_exist() -> None:
    for path in export_fab.RENDERS.values():
        assert path.stat().st_size > 20_000, path


# --- Reproducibility -----------------------------------------------------------
def test_board_regenerates_byte_for_byte(tmp_path) -> None:
    """design.py + layout.py + the pinned router result give exactly this board."""
    out = tmp_path / "Treddy.kicad_pcb"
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
