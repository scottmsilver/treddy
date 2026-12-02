"""Verification tests for the usbc_vert_40x26_prod snap-fit enclosure."""
from __future__ import annotations

import subprocess
from pathlib import Path

PARETO_DIR = Path(__file__).resolve().parents[1]
ENC_DIR = PARETO_DIR / "results" / "usbc_vert_40x26_prod" / "enclosure"
PCBNEW_PY = "/usr/bin/python3"


def test_enclosure_files_exist():
    """All parametric source, documentation, and STL deliverables exist and are non-empty."""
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
        path = ENC_DIR / name
        assert path.is_file(), f"Missing enclosure file: {path}"
        assert path.stat().st_size > 0, f"Empty enclosure file: {path}"


def test_enclosure_scad_synced_and_validates():
    """sync_scad.py --check and validate_enclosure.py --no-render pass 100% against board.kicad_pcb."""
    sync = subprocess.run(
        [PCBNEW_PY, str(ENC_DIR / "sync_scad.py"), "--check"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert sync.returncode == 0, f"sync_scad.py --check failed:\n{sync.stdout}\n{sync.stderr}"

    val = subprocess.run(
        [PCBNEW_PY, str(ENC_DIR / "validate_enclosure.py"), "--no-render"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert val.returncode == 0, f"validate_enclosure.py --no-render failed:\n{val.stdout}\n{val.stderr}"
    assert "RESULT all checks that ran passed" in val.stdout
    assert "54.80 x 28.80 x 17.10 mm" in val.stdout


def test_enclosure_stls_are_closed_manifolds_with_exact_envelope():
    """Exported base and lid STLs are closed manifolds with positive volume and exact outer bounds."""
    out = subprocess.check_output(
        [
            PCBNEW_PY,
            "-c",
            f"""
import json, sys
sys.path.insert(0, {str(ENC_DIR)!r})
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
    import json

    report = json.loads(out.strip())
    for name in ("treddy_base.stl", "treddy_lid.stl"):
        m = report[name]
        assert m["closed"] is True, f"{name} is not a closed manifold"
        assert m["vol"] > 2000.0, f"{name} volume unexpectedly low: {m['vol']}"
        assert abs((m["hi"][0] - m["lo"][0]) - 54.80) < 0.02
        assert abs((m["hi"][1] - m["lo"][1]) - 28.80) < 0.02
    # Print height of base = 7.30 mm, flipped lid = 13.80 mm (17.10 - 3.30)
    assert abs((report["treddy_base.stl"]["hi"][2] - report["treddy_base.stl"]["lo"][2]) - 7.30) < 0.02
    assert abs((report["treddy_lid.stl"]["hi"][2] - report["treddy_lid.stl"]["lo"][2]) - 13.80) < 0.02
