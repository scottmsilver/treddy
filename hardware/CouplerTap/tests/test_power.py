"""Rev F power-path re-checks: buck inductor, buck capacitance, 2 A pass-through.

Offline except test_buck_sim_*, which runs ngspice (NGSPICE, default
/usr/bin/ngspice) on Rev E's deck with Rev F's derated capacitance.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
import pass_through  # noqa: E402
import sim_buck  # noqa: E402

design = sim_buck.DESIGN
PCBNEW_PYTHON = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")


# --- L1 -------------------------------------------------------------------------
def test_l1_saturation_is_at_or_above_the_tps54202_typical_current_limit() -> None:
    _min, typical, _max = sim_buck.TPS54202_ILIM_HS_A
    assert sim_buck.L1_ISAT_A["min"] >= typical
    value, lib, footprint, lcsc = design.COMPONENTS["L1"][:4]
    assert (lcsc, lib, footprint) == ("C7423323", "Inductor_SMD", "L_Changjiang_FTC303020D")
    assert value.startswith("10uH")  # Rev E's value: the loop is unchanged
    record = design.load_snapshot()["parts"][lcsc]
    assert "10uH" in record["description"] and "3.8A" in record["description"], record["description"]


# --- Buck capacitance -------------------------------------------------------------
def test_dc_bias_snapshot_covers_every_buck_cap() -> None:
    curves = json.loads(sim_buck.BIAS.read_text(encoding="utf-8"))["parts"]
    stock = design.load_snapshot()["parts"]
    for ref in sim_buck.BUCK_CAPS:
        model = stock[design.COMPONENTS[ref][3]]["model"]
        points = curves[model]["delta_c_percent_vs_vdc"]
        assert points[0] == [0.0, 0.0] and points[-1][0] >= sim_buck.VIN_BIAS_V, model


def test_derated_cout_meets_the_tps54202_crossover_and_rev_e_worst_corner() -> None:
    caps = sim_buck.capacitance()
    assert caps["cout"]["worst_uf"] >= 40.0  # Rev E deck COUT_W
    assert caps["cout"]["nominal_uf"] >= caps["cout"]["worst_uf"]
    for corner in ("nominal", "worst"):
        assert sim_buck.crossover_hz(caps["cout"][f"{corner}_uf"]) < sim_buck.CROSSOVER_LIMIT_HZ


def test_rev_f_deck_changes_only_the_four_capacitances() -> None:
    caps = sim_buck.capacitance()
    rev_e = sim_buck.REV_E_DECK.read_text(encoding="utf-8").splitlines()
    rev_f = sim_buck.rev_f_deck(caps).splitlines()
    changed = [(a, b) for a, b in zip(rev_e, rev_f) if a != b]
    assert len(rev_e) == len(rev_f)
    names = sorted(b.split()[0] for a, b in changed if not b.startswith((".include", "CouplerTap")))
    assert names == ["CIN_N", "CIN_W", "COUT_N", "COUT_W"]


@pytest.fixture(scope="module")
def buck() -> dict:
    return sim_buck.simulate()


def test_buck_sim_passes_every_rev_e_band(buck) -> None:
    assert buck["failures"] == []


def test_buck_sim_measured_every_rev_e_assertion(buck) -> None:
    scenario = json.loads(sim_buck.REV_E_ASSERTIONS.read_text(encoding="utf-8"))["scenarios"]["buck_averaged"]
    assert set(buck["measures"]) == set(scenario["assertions"])


# --- Pass-through -----------------------------------------------------------------
def test_pass_through_copper_rise_is_within_limits() -> None:
    assert pass_through.failures() == []
    table = pass_through.table()
    assert table["shared"]["via_rise_c"] <= pass_through.SHARED_LIMIT_C
    assert table["one_contact"]["via_rise_c"] <= pass_through.ONE_CONTACT_LIMIT_C


def test_pass_through_rise_formula_matches_ipc_2221() -> None:
    # Units check: the formula's own k, exponents and mil^2 give a 12 mil x
    # 1 oz (1.378 mil) external track 1.0 A at a 10 C rise.
    assert pass_through.rise_c(1.0, 0.3048 * 0.035) == pytest.approx(10, rel=0.05)


def test_pass_through_stub_is_as_wide_as_the_contact_pad() -> None:
    done = subprocess.run(
        [PCBNEW_PYTHON, str(TOOLS / "inspect_pcb.py"), str(ROOT / "kicad" / "CouplerTap.kicad_pcb")],
        capture_output=True, text=True, check=True,
    )
    board = json.loads(done.stdout)
    pads = [p for p in board["pads"] if p["ref"] in ("J1", "J2") and p["number"] in pass_through.layout.PASS_PINS]
    assert len(pads) == 8
    for pad in pads:
        x0, y0, x1, y1 = pad["rect"]
        assert min(x1 - x0, y1 - y0) == pytest.approx(pass_through.STUB_WIDTH_MM, abs=1e-3), pad
        y = (y0 + y1) / 2
        stubs = [s for s in board["segments"] if s[0] == pad["net"] and s[1] == "F.Cu"
                 and abs(s[4] - y) < 1e-3 and abs(s[6] - y) < 1e-3
                 and min(s[3], s[5]) < x1 and max(s[3], s[5]) > x0]
        assert stubs and all(s[2] >= pass_through.STUB_WIDTH_MM - 1e-3 for s in stubs), (pad, stubs)
