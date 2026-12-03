"""Verification tests for the usbc_vert_40x26_prod and usbc_horiz_52x26_prod snap-fit enclosures."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

PARETO_DIR = Path(__file__).resolve().parents[1]
PCBNEW_PY = "/usr/bin/python3"
EXPECTED_OUTER_L = {
    "usbc_vert_40x26_prod": 54.80,
    "usbc_horiz_52x26_prod": 58.80,
}


@pytest.mark.parametrize("board_dir_name", ["usbc_vert_40x26_prod", "usbc_horiz_52x26_prod"])
def test_enclosure_files_exist(board_dir_name: str):
    """All parametric source, documentation, and STL deliverables exist and are non-empty."""
    enc_dir = PARETO_DIR / "results" / board_dir_name / "enclosure"
    required = (
        "treddy_case.scad",
        "treddy_render.scad",
        "sync_scad.py",
        "validate_enclosure.py",
        "DIMENSIONS.md",
        "mj56881.stl",
        "treddy_base.stl",
        "treddy_lid.stl",
    )
    for name in required:
        path = enc_dir / name
        assert path.is_file(), f"Missing enclosure file: {path}"
        assert path.stat().st_size > 0, f"Empty enclosure file: {path}"
    scad_txt = (enc_dir / "treddy_case.scad").read_text(encoding="utf-8")
    assert 'text("USB-C"' not in scad_txt, f'Unexpected "USB-C" lid engraving in {board_dir_name}'


@pytest.mark.parametrize("board_dir_name", ["usbc_vert_40x26_prod", "usbc_horiz_52x26_prod"])
def test_enclosure_scad_synced_and_validates(board_dir_name: str):
    """sync_scad.py --check and validate_enclosure.py --no-render pass 100% against board.kicad_pcb."""
    enc_dir = PARETO_DIR / "results" / board_dir_name / "enclosure"
    sync = subprocess.run(
        [PCBNEW_PY, str(enc_dir / "sync_scad.py"), "--check"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert sync.returncode == 0, f"sync_scad.py --check failed:\n{sync.stdout}\n{sync.stderr}"

    val = subprocess.run(
        [PCBNEW_PY, str(enc_dir / "validate_enclosure.py"), "--no-render"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert val.returncode == 0, f"validate_enclosure.py --no-render failed:\n{val.stdout}\n{val.stderr}"
    assert "RESULT all checks that ran passed" in val.stdout
    expected_l = EXPECTED_OUTER_L[board_dir_name]
    assert f"{expected_l:.2f} x 28.80 x 17.10 mm" in val.stdout


@pytest.mark.parametrize("board_dir_name", ["usbc_vert_40x26_prod", "usbc_horiz_52x26_prod"])
def test_enclosure_stls_are_closed_manifolds_with_exact_envelope(board_dir_name: str):
    """Exported base and lid STLs are closed manifolds with positive volume and exact outer bounds."""
    enc_dir = PARETO_DIR / "results" / board_dir_name / "enclosure"
    out = subprocess.check_output(
        [
            PCBNEW_PY,
            "-c",
            f"""
import json, sys
sys.path.insert(0, {str(enc_dir)!r})
import validate_enclosure as V
res = {{}}
for name in ("treddy_base.stl", "treddy_lid.stl"):
    tri = V.read_stl(V.HERE / name)
    vol, lo, hi, closed = V.mesh_report(tri)
    res[name] = dict(vol=float(vol), lo=lo.tolist(), hi=hi.tolist(), closed=bool(closed), tris=int(len(tri)))
print(json.dumps(res))
""",
        ],
        text=True,
        timeout=60,
    )

    report = json.loads(out.strip())
    expected_l = EXPECTED_OUTER_L[board_dir_name]
    for name in ("treddy_base.stl", "treddy_lid.stl"):
        m = report[name]
        assert m["closed"] is True, f"{name} is not a closed manifold"
        assert m["vol"] > 2000.0, f"{name} volume unexpectedly low: {m['vol']}"
        assert abs((m["hi"][0] - m["lo"][0]) - expected_l) < 0.02
        assert abs((m["hi"][1] - m["lo"][1]) - 28.80) < 0.02
    assert abs((report["treddy_base.stl"]["hi"][2] - report["treddy_base.stl"]["lo"][2]) - 7.30) < 0.02
    assert abs((report["treddy_lid.stl"]["hi"][2] - report["treddy_lid.stl"]["lo"][2]) - 13.80) < 0.02
