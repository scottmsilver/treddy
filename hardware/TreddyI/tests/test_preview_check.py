"""tools/jlc_preview_check.py on synthetic JLC preview captures.

The real capture comes from JLC's quote page (Rev E's jlc_quote.py).  These
tests draw JLC-style magenta marks into fake tiles with known calibrations and
check that the Rev I Treddy checker passes a single-sided top-only capture
without bottom tiles, names a reversed part, and fails if top tiles are
missing or empty.  Needs pcbnew, Pillow and numpy in this python.
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")
import jlc_preview_check as check  # noqa: E402

SCALE = 10.0  # px per mm: 1000 px tile holds the full 90.0 mm Rev I board (x in 0..90 -> u in 40..940)
TRANSFORMS = {
    # marks() reads x_mm = (px - ox) / sx and KiCad y = -(py - oy) / sy.
    "top": {"sx": SCALE, "sy": -SCALE, "ox": 40.0, "oy": 300.0},
    "bottom": {"sx": -SCALE, "sy": -SCALE, "ox": 960.0, "oy": 300.0},  # seen from below: X mirrored
}


@pytest.fixture(scope="module")
def parts() -> dict:
    return check.board_parts()


def draw(
    tmp: Path,
    parts: dict,
    reverse: set[str] = frozenset(),
    sides: tuple[str, ...] = ("top",),
    top_subdir: bool = True,
) -> Path:
    expected = check.DESIGN.JLC_PREVIEW_CHECKLIST - check.UNMARKED
    for side in sides:
        folder = (tmp / "top" if top_subdir else tmp) if side == "top" else tmp / "bottom"
        folder.mkdir(parents=True, exist_ok=True)
        t = TRANSFORMS[side]
        image = np.full((1000, 1000, 3), 255, dtype=np.uint8)
        for ref in expected:
            part = parts[ref]
            if part["side"] != side:
                continue
            (cx, cy), (px1, py1) = part["centre"], part["pads"]["1"][0]
            k = -0.8 if ref in reverse else 0.8
            x, y = cx + k * (px1 - cx), cy + k * (py1 - cy)
            u, v = round(t["ox"] + t["sx"] * x), round(t["oy"] - t["sy"] * y)
            two_pad = len({n for n in part["pads"] if n}) == 2
            w, h = (7, 2) if two_pad else (3, 3)  # a minus for diodes, a dot otherwise
            image[v - h : v + h, u - w : u + w] = (255, 0, 255)
        Image.fromarray(image).save(folder / "tile0.png")
        (folder / "tile0.json").write_text(json.dumps(t))
    return tmp


def test_correct_board_passes(tmp_path, parts, capsys) -> None:
    """Single-sided Rev I capture (top/ tiles only, no bottom/ directory) passes."""
    assert check.check(draw(tmp_path, parts, sides=("top",), top_subdir=True)) == 0
    assert not (tmp_path / "bottom").exists()
    out = capsys.readouterr().out
    assert "bottom SKIPPED   0 placed components in CPL.csv" in out
    for ref in ("U1", "U2", "U4", "U6", "Q1", "D1", "J1", "J2"):
        assert f"{ref:5}" in out and "OK" in out.split(f"{ref:5}", 1)[1].splitlines()[0], ref


def test_single_sided_capture_with_empty_bottom_cpl_passes(tmp_path, parts, capsys) -> None:
    """Explicit single-sided CPL (all Top, empty Bottom) passes without bottom/ tiles."""
    cpl_path = tmp_path / "CPL-single.csv"
    with check.CPL.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows and all(row["Layer"] == "Top" for row in rows)
    cpl_path.write_text(check.CPL.read_text(encoding="utf-8"), encoding="utf-8")
    capture_dir = tmp_path / "capture"
    assert check.check(draw(capture_dir, parts, sides=("top",), top_subdir=False), cpl_path=cpl_path) == 0
    assert "bottom SKIPPED   0 placed components" in capsys.readouterr().out


@pytest.mark.parametrize("ref", ["U2", "U4", "D1", "J2"])
def test_reversed_part_is_named(tmp_path, parts, capsys, ref) -> None:
    assert check.check(draw(tmp_path, parts, reverse={ref}, sides=("top",))) == 1
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith(f"{ref:5}"))
    assert "WRONG" in line, line


@pytest.mark.parametrize("setup_mode", ["missing", "empty_top_dir", "bottom_only"])
def test_missing_top_capture_fails(tmp_path, parts, capsys, setup_mode) -> None:
    if setup_mode == "empty_top_dir":
        (tmp_path / "top").mkdir()
        capture = tmp_path
    elif setup_mode == "bottom_only":
        capture = draw(tmp_path, parts, sides=("bottom",))
    else:
        capture = tmp_path
    assert check.check(capture) == 1
    assert "top    NOT CAPTURED" in capsys.readouterr().out
