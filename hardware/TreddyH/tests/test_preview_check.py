"""tools/jlc_preview_check.py on synthetic JLC preview captures.

The real capture comes from JLC's quote page (Rev E's jlc_quote.py).  These
tests draw JLC-style magenta marks into fake top and bottom tiles with known
calibrations, the bottom one mirrored as a view from below would be, and
check that the Treddy checker passes a correct board, names a reversed
part, and refuses to pass without a bottom capture.  Needs pcbnew, Pillow
and numpy in this python.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")
import jlc_preview_check as check  # noqa: E402

SCALE = 14.0  # px per mm: the 1000 px tile holds a board up to 62 mm long
TRANSFORMS = {
    # marks() reads x_mm = (px - ox) / sx and KiCad y = -(py - oy) / sy.
    "top": {"sx": SCALE, "sy": -SCALE, "ox": 60.0, "oy": 300.0},
    "bottom": {"sx": -SCALE, "sy": -SCALE, "ox": 940.0, "oy": 300.0},  # seen from below: X mirrored
}


@pytest.fixture(scope="module")
def parts() -> dict:
    return check.board_parts()


def draw(tmp: Path, parts: dict, reverse: set[str] = frozenset(), sides=("top", "bottom")) -> Path:
    expected = check.DESIGN.JLC_PREVIEW_CHECKLIST - check.UNMARKED
    for side in sides:
        folder = tmp if side == "top" else tmp / "bottom"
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
    assert check.check(draw(tmp_path, parts)) == 0
    out = capsys.readouterr().out
    for ref in ("U1", "U2", "U4", "U6", "Q1", "D1", "J1", "J2"):
        assert f"{ref:5}" in out and "OK" in out.split(f"{ref:5}", 1)[1].splitlines()[0], ref


@pytest.mark.parametrize("ref", ["U2", "U4", "D1", "J2"])
def test_reversed_part_is_named(tmp_path, parts, capsys, ref) -> None:
    assert check.check(draw(tmp_path, parts, reverse={ref})) == 1
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith(f"{ref:5}"))
    assert "WRONG" in line, line


def test_missing_bottom_capture_fails(tmp_path, parts, capsys) -> None:
    assert check.check(draw(tmp_path, parts, sides=("top",))) == 1
    assert "U2    bottom NOT CAPTURED" in capsys.readouterr().out
