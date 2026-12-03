"""Verification tests for the ESP32-S3FH4R2 upgrade and 5-deck ngspice SPICE suite."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

PARETO_DIR = Path(__file__).resolve().parents[1]
HORIZ_DIR = PARETO_DIR / "results" / "usbc_horiz_52x26_prod"
PCBNEW_PY = "/usr/bin/python3"


def test_usbc_horiz_uses_2mb_psram_esp32_s3fh4r2():
    """usbc_horiz_52x26_prod specifies ESP32-S3FH4R2 (C3013940, 2MB PSRAM) with >=100 stock."""
    bom_audit = json.loads((HORIZ_DIR / "bom_audit.json").read_text(encoding="utf-8"))
    u1_rows = [p for p in bom_audit["parts"] if "U1" in p["refs"]]
    assert len(u1_rows) == 1
    assert u1_rows[0]["lcsc"] == "C3013940"
    assert "FH4R2" in u1_rows[0]["value"]
    assert u1_rows[0]["stock"] >= 100


def test_usbc_horiz_spice_suite_passes_all_five_decks():
    """sim_usbc_horiz.py executes all 5 ngspice decks cleanly with 0 FAIL and matches saved report."""
    proc = subprocess.run(
        [PCBNEW_PY, str(PARETO_DIR / "sim_usbc_horiz.py"), "--no-write", "--json"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, f"sim_usbc_horiz.py failed:\n{proc.stdout}\n{proc.stderr}"
    live = json.loads(proc.stdout)
    saved = json.loads((HORIZ_DIR / "spice_report.json").read_text(encoding="utf-8"))

    assert live["mcu"]["lcsc"] == "C3013940"
    assert live["summary"]["failed"] == 0
    assert saved["summary"]["failed"] == 0
    assert live["summary"]["total_checks"] == saved["summary"]["total_checks"] >= 45
    assert set(live["decks"].keys()) == {
        "1_buck_averaged",
        "2_hotplug_ringing",
        "3_photomos_ssr_liveness",
        "4_photomos_bus_signal",
        "5_supervisor_vbus_uart",
    }
    # Spot-check key physical invariants across the 5 decks
    assert live["decks"]["1_buck_averaged"]["mlcc_cout_3v3_uf"]["worst_uf"] >= 20.0
    assert live["decks"]["2_hotplug_ringing"]["worst"]["vin_peak_v"]["value"] <= 17.0
    assert live["decks"]["3_photomos_ssr_liveness"]["measures"]["nom_if_k1_a"] >= 0.005
    assert live["decks"]["3_photomos_ssr_liveness"]["measures"]["nom_release_0p5ma_s"] <= 0.200
    assert live["decks"]["4_photomos_bus_signal"]["measures"]["pass_typ_voh"] >= 3.0
    assert abs(live["decks"]["5_supervisor_vbus_uart"]["vbus_present_ao3400a"]["vbus_to_dead_rail_peak_a"]) < 1e-9
