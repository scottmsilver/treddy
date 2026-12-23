"""Automated tests and benchmark verification for hardware/cost-study/sa_placer.py."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

PARETO_DIR = Path(__file__).resolve().parents[1]
PCBNEW_PY = "/usr/bin/python3"


def _run_pcbnew(code: str, timeout: int = 180) -> str:
    proc = subprocess.run(
        [PCBNEW_PY, "-c", code],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"pcbnew subprocess exited {proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout


def test_sa_throughput_and_determinism():
    """Single SA run exceeds 2,000 moves/sec and is deterministically reproducible per seed."""
    out = _run_pcbnew(
        f"""
import json, sys
sys.path.insert(0, {str(PARETO_DIR)!r})
import sa_placer

pl1, m1 = sa_placer.run_sa_single("qfn_s3_ssr_flush", 66.0, 21.5, seed=7, steps=12000)
pl2, m2 = sa_placer.run_sa_single("qfn_s3_ssr_flush", 66.0, 21.5, seed=7, steps=12000)

assert pl1.ok and pl2.ok, (m1.fail_reason, m2.fail_reason)
assert pl1.place == pl2.place
assert pl1.fiducials == pl2.fiducials
assert m1.moves_per_sec >= 2000.0, f"Too slow: {{m1.moves_per_sec}}"
print(json.dumps({{"mps": m1.moves_per_sec, "elapsed": m1.elapsed_s, "hpwl": m1.hpwl}}))
"""
    )
    info = json.loads(out.strip().splitlines()[-1])
    assert info["mps"] >= 2000.0
    assert info["elapsed"] < 6.0


def test_sa_legality_and_json_roundtrip():
    """SA enforces strict zero-overlap / keepout / FID / TP legality on 4L 1-side and 6L 2-side."""
    with tempfile.TemporaryDirectory(prefix="test_sa_json_") as td:
        pjson = Path(td) / "placement.json"
        out = _run_pcbnew(
            f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(PARETO_DIR)!r})
import sa_placer, variants

for vn, L, W, imode in [("qfn_s3_ssr_flush", 62.0, 21.5, "random"), ("qfn_s3_ssr_6l", 42.0, 16.2, "warm")]:
    d = variants.build_variant(vn)
    pl, met = sa_placer.run_sa_single(vn, L, W, seed=1002, steps=15000, init_mode=imode)
    assert pl.ok, f"{{vn}} failed: {{met.fail_reason}}"
    errs = sa_placer.verify_placement_legal(d, pl, L, W, check_tp_fid=True)
    assert errs == [], f"{{vn}} legality errors: {{errs}}"

    # Also verify save/load roundtrip preserves exact tuples
    p = Path({str(pjson)!r})
    sa_placer.save_placement(pl, p)
    pl2 = sa_placer.load_placement(p)
    assert pl2.place == pl.place and pl2.fiducials == pl.fiducials
print(json.dumps({{"ok": True}}))
"""
        )
        assert json.loads(out.strip().splitlines()[-1])["ok"] is True


def test_sa_end_to_end_oracle_pass():
    """Two-tier SA funnel produces a placement that passes full Freerouting + KiCad DRC + thermal."""
    with tempfile.TemporaryDirectory(prefix="test_sa_oracle_") as td:
        out = _run_pcbnew(
            f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(PARETO_DIR)!r})
import sa_placer

out_dir = Path({str(td)!r})
res = sa_placer.search_length(
    "qfn_s3_ssr_flush",
    66.0,
    21.5,
    restarts=6,
    steps=15000,
    top_k=3,
    workers=6,
    out_dir=out_dir,
    fast_passes=12,
    fast_timeout=90,
    full_passes=20,
    full_timeout=140,
)
assert res["status"] == "PASS", f"Expected PASS, got {{res}}"
orc = res["oracle"]
assert orc["drc_violations"] == 0 and orc["drc_unconnected"] == 0
assert (out_dir / "board.kicad_pcb").is_file()
assert (out_dir / "placement.json").is_file()
print(json.dumps({{"status": res["status"], "raw_c": orc["thermal_raw_c"], "gnd_c": orc["thermal_gnd_c"], "total_time_s": res["total_time_s"]}}))
""",
            timeout=300,
        )
        info = json.loads(out.strip().splitlines()[-1])
        assert info["status"] == "PASS"
