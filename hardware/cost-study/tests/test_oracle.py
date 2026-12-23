"""Automated verification suite for the Treddy Pareto oracle, cost model, and saved winners."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PARETO_DIR = Path(__file__).resolve().parents[1]
RESULTS_DIR = PARETO_DIR / "results"
SUMMARY_JSON = RESULTS_DIR / "sweep_summary.json"
LIVE_QUOTES_JSON = PARETO_DIR / "live_quotes.json"
PCBNEW_PY = "/usr/bin/python3"

if str(PARETO_DIR) not in sys.path:
    sys.path.insert(0, str(PARETO_DIR))


def _run_pcbnew(code: str) -> str:
    proc = subprocess.run(
        [PCBNEW_PY, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return proc.stdout


def test_all_variants_build_and_preserve_rj45s():
    """All 10 variants build valid netlists and preserve fixed J1/J2 RJ45 jacks."""
    out = _run_pcbnew(
        f"""
import json, sys
sys.path.insert(0, {str(PARETO_DIR)!r})
import variants
report = []
for vn in variants.VARIANTS:
    d = variants.build_variant(vn)
    assert "J1" in d.components and "J2" in d.components
    assert "MJ56881-B011" in d.components["J1"][2]
    assert "MJ56881-B011" in d.components["J2"][2]
    assert "GND" in d.nets and "+8V_RAW" in d.nets and "+3V3" in d.nets
    assert d.spec.copper_layers in (4, 6)
    report.append(vn)
print(json.dumps(report))
"""
    )
    names = json.loads(out.strip().splitlines()[-1])
    assert len(names) >= 10


def test_packer_fast_reject_and_feasible():
    """Packer fast-rejects impossible footprints in <1s and packs feasible targets cleanly."""
    out = _run_pcbnew(
        f"""
import json, sys, time
sys.path.insert(0, {str(PARETO_DIR)!r})
import packer, variants

t0 = time.monotonic()
r_fail1 = packer.pack_variant(variants.build_variant("qfn_s3_ssr_6l"), 36.0, 16.2)
r_fail2 = packer.pack_variant(variants.build_variant("rev_i_std"), 70.0, 16.2)
dt_fail = time.monotonic() - t0

r_ok1 = packer.pack_variant(variants.build_variant("qfn_s3_ssr_flush"), 66.0, 21.5)
r_ok2 = packer.pack_variant(variants.build_variant("qfn_s3_ssr_6l"), 42.0, 16.2)
assert not r_fail1.ok and r_fail1.fail_reason
assert not r_fail2.ok and r_fail2.fail_reason
assert dt_fail < 1.5
assert r_ok1.ok and 0.3 < r_ok1.utilization <= 1.0
assert r_ok2.ok and 0.3 < r_ok2.utilization <= 1.0
print(json.dumps({{"dt_fail": dt_fail, "u1": r_ok1.utilization, "u2": r_ok2.utilization}}))
"""
    )
    info = json.loads(out.strip().splitlines()[-1])
    assert info["dt_fail"] < 1.5


def test_cost_model_calibration():
    """Cost model reproduces all 7 live JLCPCB anchor quotes within +/- $2.00."""
    out = _run_pcbnew(
        f"""
import json, sys
sys.path.insert(0, {str(PARETO_DIR)!r})
import cost_model
checks = cost_model.verify_calibration()
assert len(checks) == 7
for chk in checks:
    assert abs(chk["residual_usd"]) <= 2.00, f"Calibration drift on {{chk}}"
print(json.dumps(checks))
"""
    )
    checks = json.loads(out.strip().splitlines()[-1])
    assert len(checks) == 7


def test_sweep_summary_and_pareto_non_dominance():
    """sweep_summary.json has valid schema, non-dominated frontiers, and saved artifacts."""
    assert SUMMARY_JSON.is_file()
    summary = json.loads(SUMMARY_JSON.read_text(encoding="utf-8"))
    assert summary["count_total"] == 39
    assert summary["count_pass"] == 35
    assert len(summary["results"]) == 39

    pass_rows = [r for r in summary["results"] if r["status"] == "PASS"]
    assert len(pass_rows) == 35
    for row in pass_rows:
        res_dir = RESULTS_DIR / row["id"]
        assert (res_dir / "board.kicad_pcb").is_file()
        assert (res_dir / "result.json").is_file()
        assert row["drc_violations"] == 0
        assert row["drc_unconnected"] == 0
        assert row["thermal_raw_c"] <= 10.0
        assert row["thermal_gnd_c"] <= 10.0
        assert row["thermal_via_1a_c"] <= 10.0
        assert row["thermal_via_2a_c"] <= 20.0
        assert row["cliff"]["status"] in ("FAIL_PLACE", "FAIL_ROUTE", "FAIL_DRC", "FAIL_THERMAL")

    for qty_key in ("qty_5", "qty_20"):
        front = summary["pareto"][qty_key]
        assert len(front) >= 2
        for a, b in zip(front, front[1:]):
            assert a["length"] < b["length"]
            assert a["total_usd"] > b["total_usd"]


def test_live_quotes_safety_and_accuracy():
    """Live JLCPCB qty=5 quotes ran strictly read-only with cart=0 and 0 blocked requests."""
    assert LIVE_QUOTES_JSON.is_file()
    lq = json.loads(LIVE_QUOTES_JSON.read_text(encoding="utf-8"))
    assert lq["qty"] == 5
    assert lq["safety"]["cart_always_zero"] is True
    assert lq["safety"]["blocked_requests_total"] == 0
    assert len(lq["quotes"]) == 2
    for q in lq["quotes"].values():
        assert q["parts_detected"] == q["parts_confirmed"] == 43
        assert q["live_total_usd"] > 0.0


def test_pareto_winners_real_kicad_drc_and_thermal():
    """Every qty=5 Pareto winner passes fresh kicad-cli DRC and IPC-2221B thermal limits."""
    summary = json.loads(SUMMARY_JSON.read_text(encoding="utf-8"))
    check_ids = {p["id"] for p in summary["pareto"]["qty_5"]} | {
        "qfn_s3_ssr_flush_W16.2_L80.0",
        "qfn_s3_ssr_flush_W21.5_L62.0",
        "qfn_s3_ssr_usbc_ultra_4l_W21.0_L54.0",
        "qfn_s3_ssr_usbc_vert_4l_W26.0_L40.0",
        "qfn_s3_ssr_usbc_vert_4l_W24.0_L44.0",
        "qfn_s3_ssr_usbc_vert_4l_W21.5_L50.0",
        "qfn_s3_ssr_compact_W24.0_L50.0",
        "qfn_s3_ssr_4l_2side_W21.5_L50.0",
        "qfn_s3_ssr_pogo_4l_W21.5_L46.0",
        "qfn_s3_ssr_pogo_4l_2side_W21.5_L44.0",
        "qfn_s3_ssr_pogo_6l_W16.2_L40.0",
        "qfn_s3_ssr_W18.2_L84.0",
        "qfn_s3_ssr_6l_W18.2_L52.0",
    }
    row_by_id = {r["id"]: r for r in summary["results"] if r.get("status") == "PASS"}
    with tempfile.TemporaryDirectory(prefix="pytest_drc_") as td:
        for wid in sorted(check_ids):
            pcb = RESULTS_DIR / wid / "board.kicad_pcb"
            rep_path = Path(td) / f"{wid}_drc.json"
            proc = subprocess.run(
                [
                    "kicad-cli",
                    "pcb",
                    "drc",
                    "--format",
                    "json",
                    "--severity-all",
                    "--output",
                    str(rep_path),
                    str(pcb),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert proc.returncode == 0, f"kicad-cli failed on {wid}: {proc.stderr}"
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
            assert len(rep.get("violations", [])) == 0, f"DRC violations on {wid}"
            assert len(rep.get("unconnected_items", [])) == 0, f"DRC unconnected on {wid}"
            r = row_by_id[wid]
            pl_file = RESULTS_DIR / wid / "placement.json"
            out = _run_pcbnew(
                f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(PARETO_DIR)!r})
import pcbnew, oracle, packer, sa_placer, variants
design = variants.build_variant({r['variant']!r})
pl_path = Path({str(pl_file)!r})
pl = sa_placer.load_placement(pl_path) if pl_path.is_file() else packer.pack_variant(design, {r['min_pass_length']}, {r['width']})
ob = oracle.OracleBoard(design, pl, Path({td!r}))
b = pcbnew.LoadBoard({str(pcb)!r})
for tr in b.GetTracks():
    if tr.GetClass() == "PCB_VIA":
        pos = tr.GetPosition()
        ob.vias.append((tr.GetNetname(), oracle.ToMM(pos.x), oracle.ToMM(pos.y), oracle.ToMM(tr.GetWidth(oracle.F)), oracle.ToMM(tr.GetDrillValue())))
th_ok, *_vals = ob.thermal_check()
assert th_ok, f"Thermal check failed on {wid}: {{_vals}}"
print(json.dumps({{"ok": th_ok}}))
"""
            )
            assert json.loads(out.strip().splitlines()[-1])["ok"] is True
