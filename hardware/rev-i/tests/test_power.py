"""Rev G power-stage evidence: TPS62933 buck numbers and hot-plug protection.

Offline except the ``buck`` and ``hotplug`` fixtures, which run ngspice
(NGSPICE, default /usr/bin/ngspice) on Rev E's decks with Rev G's capacitance
and its SMF10A D3.  The 2 A pass-through tests are not here: they need the
routed board and live in the pass-through test file.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
import sim_buck  # noqa: E402
import sim_hotplug  # noqa: E402

design = sim_buck.DESIGN


def _stock(ref: str) -> dict:
    return design.load_snapshot()["parts"][design.COMPONENTS[ref][3]]


def _check(checks: list[dict], fragment: str) -> dict:
    found = [c for c in checks if fragment in c["name"]]
    assert len(found) == 1, (fragment, [c["name"] for c in found])
    return found[0]


# --- Rev G/I buck parts -------------------------------------------------------------
def test_buck_parts_are_the_rev_g_parts() -> None:
    for ref in ("C3", "C7", "C12", "R3", "R14"):
        assert ref not in design.COMPONENTS, ref
    assert design.COMPONENTS["U2"][3] == "C3200405" and design.COMPONENTS["U2"][0] == "TPS62933DRLR"
    assert design.COMPONENTS["L1"][3] == "C7423318"
    assert design.COMPONENTS["L1"][0].startswith("2.2uH")
    assert (design.COMPONENTS["R1"][0], design.COMPONENTS["R2"][0]) == ("47k", "15k")
    assert design.COMPONENTS["C24"][3] == "C1532" and design.COMPONENTS["C24"][0].startswith("22nF")
    assert design.COMPONENTS["C6"][3] == "C96123"
    # RT (pin 1) to GND = 1.2 MHz; EN (pin 2) floats: enabled by the internal pull-up.
    assert ("U2", "1") in design.NETS["GND"]
    assert ("U2", "2") in design.NC
    assert sim_buck.vin_extra_uf() == pytest.approx(sim_buck.VIN_EXTRA_UF)


def test_l1_saturation_clears_the_tps62933_high_side_current_limit() -> None:
    record = _stock("L1")
    assert "2.2uH" in record["description"] and "6A" in record["description"] and "4.7A" in record["description"]
    assert "37mΩ" in record["description"]
    assert sim_buck.L1_ISAT_A == 6.0 and sim_buck.L1_DCR_OHM == 0.037
    # Datasheet Sec. 10.2.2.7: Isat at least IHS_LIMIT; min / typ / max = 4.2 / 5.0 / 5.8 A.
    assert sim_buck.ILIM_HS_A == (4.2, 5.0, 5.8)
    for limit in sim_buck.ILIM_HS_A:
        assert sim_buck.L1_ISAT_A >= limit


def test_inductor_ripple_and_peak_current() -> None:
    low = sim_buck.L_NOM_UH * (1 - sim_buck.L_TOL)
    # Eq. 15 spot check: 10.6 V in, 3.3 V out, 1.76 uH, 1.0 MHz.
    assert sim_buck.ripple_a(10.6, 1000.0, low) == pytest.approx(1.2913, abs=1e-3)
    worst = sim_buck.ripple_a(max(sim_buck.VIN_CORNERS_V), min(sim_buck.FSW_KHZ), low)
    assert sim_buck.ILOAD_A + worst / 2 < sim_buck.ILIM_HS_A[0]
    # Even at the 17 V TVS clamp the 0.6 A load peak stays under the minimum limit.
    assert sim_buck.ILOAD_A + sim_buck.ripple_a(17.0, 1000.0, low) / 2 < sim_buck.ILIM_HS_A[0]
    # Peak-current mode wants ripple >= ~10 % of 3 A at the best case.
    high = sim_buck.L_NOM_UH * (1 + sim_buck.L_TOL)
    assert sim_buck.ripple_a(6.4, 1350.0, high) >= 0.1 * sim_buck.IOUT_MAX_A


def test_minimum_on_time_holds_at_the_tvs_clamp() -> None:
    ton = sim_buck.VOUT_V / (17.0 * 1350e3)
    assert ton > sim_buck.TON_MIN_S  # 144 ns against 70 ns typical
    assert sim_buck.VOUT_V / (1350e3 * sim_buck.TON_MIN_S) >= 17.0  # Eq. 9


# --- Buck capacitance ----------------------------------------------------------------
def test_dc_bias_snapshot_covers_every_buck_cap() -> None:
    curves = json.loads(sim_buck.BIAS.read_text(encoding="utf-8"))["parts"]
    for ref in sim_buck.BUCK_CAPS:
        model = _stock(ref)["model"]
        points = curves[model]["delta_c_percent_vs_vdc"]
        assert points[0] == [0.0, 0.0], model
        # Every cap is evaluated at its own bias, and the VIN caps also at the 17 V clamp.
        needed = sim_buck.VIN_PEAK_BIAS_V if ref in sim_buck.VIN_CAPS else sim_buck.VOUT_V
        assert points[-1][0] >= needed, model
    assert set(curves) == {_stock(ref)["model"] for ref in sim_buck.BUCK_CAPS}


def test_cout_is_c6_alone_and_clears_table_10_2_minimum() -> None:
    assert sim_buck.COUT_CAPS == ("C6",)
    caps = sim_buck.capacitance()
    assert caps["cout"]["worst_uf"] >= sim_buck.TABLE_10_2["cout_min_uf"]
    assert caps["cout"]["nominal_uf"] >= caps["cout"]["worst_uf"]
    # Rev G's own record: C6 alone is below the 30 uF typical (about 27 uF); C8 on +3V3 closes it,
    # but only when C8 is counted explicitly.
    assert caps["cout"]["nominal_uf"] < sim_buck.TABLE_10_2["cout_typ_uf"]
    assert caps["cout"]["nominal_uf"] + caps["c8"]["nominal_uf"] >= sim_buck.TABLE_10_2["cout_typ_uf"]
    assert caps["cout"]["nominal_uf"] == pytest.approx(26.96, abs=0.5)


def test_vin_capacitance_is_c1_c2_c15_plus_two_small_caps() -> None:
    assert sim_buck.VIN_CAPS == ("C1", "C2", "C15")
    caps = sim_buck.capacitance()["vin"]
    assert caps["rated_uf"] == pytest.approx(22 + 10 + 1 + 0.2)
    assert caps["worst_uf"] < caps["nominal_uf"] < caps["rated_uf"]
    assert caps["nominal_uf"] == pytest.approx(13.32, abs=0.3)


def test_rev_g_deck_changes_only_the_four_capacitances() -> None:
    caps = sim_buck.capacitance()
    rev_e = sim_buck.REV_E_DECK.read_text(encoding="utf-8").splitlines()
    rev_g = sim_buck.rev_g_deck(caps).splitlines()
    changed = [(a, b) for a, b in zip(rev_e, rev_g) if a != b]
    assert len(rev_e) == len(rev_g)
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
    # The deck's 5 ms VTARGET ramp is Rev E's; the TPS62933's 4.8 ms typical soft start is inside it.
    assert 4e-3 <= buck["measures"]["startup_90pct_s"] <= 5.5e-3


def test_only_the_known_recommendations_are_missed(buck) -> None:
    missed = [w["name"] for w in buck["warnings"]]
    assert len(missed) == 3, missed
    assert any("COUT nominal effective (C6" in name for name in missed)
    assert sum("VOUT range" in name for name in missed) == 2  # TJ 0-85 C and -40..150 C only


def test_load_step_cout_requirement_is_met(buck) -> None:
    checks = buck["tps62933"]["checks"]
    need = _check(checks, "COUT needed for a 0.4 A step")
    assert need["status"] == "PASS" and need["value"] < sim_buck.capacitance()["cout"]["worst_uf"]
    # Eq. 21 as coded reproduces the datasheet's own worked example.
    assert sim_buck.eq21_cout_uf(1.5, 500, 0.25, 0.4, 5 / 12) == pytest.approx(25.0, abs=0.5)


def test_output_ripple_is_small(buck) -> None:
    ripple = _check(buck["tps62933"]["checks"], "output ripple, capacitive part")
    assert ripple["status"] == "PASS" and ripple["value"] < 33.0


# --- FB divider, soft start, EN -----------------------------------------------------
def test_fb_set_point_is_3v3_within_3_percent_at_25c() -> None:
    nominal = sim_buck.VREF_V * (1 + sim_buck.R_TOP_OHM / sim_buck.R_BOT_OHM)
    assert nominal == pytest.approx(3.3067, abs=1e-4)
    assert abs(nominal / 3.3 - 1) <= 0.03
    for ref in ("R1", "R2"):
        assert "±1%" in _stock(ref)["description"]
    low = sim_buck.VFB_TJ25[0] * (1 + 47e3 * 0.99 / (15e3 * 1.01))
    high = sim_buck.VFB_TJ25[1] * (1 + 47e3 * 1.01 / (15e3 * 0.99))
    assert 3.3 * 0.97 <= low and high <= 3.3 * 1.03
    # Over -40..150 C the same 1 % divider spans 3.19..3.42 V: outside +/-3 % but inside the
    # module's 3.0..3.6 V supply range (the module range is from its datasheet, not re-read here).
    full_low = sim_buck.VFB_FULL[0] * (1 + 47e3 * 0.99 / (15e3 * 1.01))
    full_high = sim_buck.VFB_FULL[1] * (1 + 47e3 * 1.01 / (15e3 * 0.99))
    assert not (3.3 * 0.97 <= full_low and full_high <= 3.3 * 1.03)
    assert sim_buck.ESP32_VDD_MIN_V <= full_low and full_high <= sim_buck.ESP32_VDD_MAX_V
    # Table 10-2's 3.3 V divider is 31.3k / 10k = 3.13; ours is 47k / 15k = 3.133.
    assert 47 / 15 == pytest.approx(31.3 / 10.0, rel=0.02)


def test_soft_start_time_and_inrush() -> None:
    assert sim_buck.SS_CAP_F == 22e-9
    assert sim_buck.soft_start_s(sim_buck.SS_CAP_F, 5.5e-6) == pytest.approx(3.2e-3, rel=1e-3)
    t_max = sim_buck.soft_start_s(sim_buck.SS_CAP_F, 4.5e-6)
    t_min = sim_buck.soft_start_s(sim_buck.SS_CAP_F, 6.5e-6)
    assert t_min == pytest.approx(2.708e-3, rel=2e-3) and t_max == pytest.approx(3.911e-3, rel=2e-3)
    assert sim_buck.SS_CAP_F * (1 - sim_buck.SS_CAP_TOL) >= 6.8e-9  # SS pin must not float: 6.8 nF minimum
    assert "±10%" in _stock("C24")["description"]


def test_en_divider_is_not_needed(buck) -> None:
    checks = buck["tps62933"]["checks"]
    plain = _check(checks, "EN at 17 V, resistive only")
    assert plain["value"] == pytest.approx(17 * 47 / 147, abs=1e-3)  # 5.435 V
    with_pullup = _check(checks, "EN at 17 V with Ip+Ih pull-up")
    assert with_pullup["value"] > sim_buck.EN_RECOMMENDED_MAX_V  # the old divider sits over the 5.5 V recommended limit
    assert with_pullup["value"] < sim_buck.EN_ABS_MAX_V
    # With the internal UVLO already at 3.6 V (max 3.8 V) the old divider's start threshold
    # (3.7..3.9 V) adds no lockout: the lowest 8 V-rail source is 6.4 V.
    assert min(sim_buck.VIN_CORNERS_V) > sim_buck.UVLO_RISE_V[2]
    assert _check(checks, "start threshold, typ")["value"] == pytest.approx(3.71, abs=0.02)


# --- Hot-plug --------------------------------------------------------------------------
def test_smf10a_is_the_catalogue_part_with_the_assumed_numbers() -> None:
    record = _stock("D3")
    assert record["model"] == "SMF10A"
    assert "200W@10/1000us" in record["description"] and "11.8A" in record["description"]
    assert "12.3V" in record["description"] and "17V" in record["description"]
    assert _stock("D1")["model"] == "SS34" and "3A" in _stock("D1")["description"] and "40V" in _stock("D1")["description"]
    assert sim_hotplug.D3_ENERGY_LIMIT_J == pytest.approx(0.2885, abs=1e-3)


def test_vin_capacitance_mapping_to_rev_e_branch_names() -> None:
    caps = sim_hotplug.vin_caps()
    assert caps["22"] == sim_buck.capacitance()["vin"]["worst_uf"]
    assert caps["26"] == sim_buck.capacitance()["vin"]["nominal_uf"]
    assert caps["43p2"] == pytest.approx(33.2)
    assert caps["22"] < caps["26"] < caps["43p2"]


def test_rev_g_hotplug_deck_changes_only_caps_and_d3_models() -> None:
    rev_e = sim_hotplug.REV_E_DECK.read_text(encoding="utf-8").splitlines()
    rev_g = sim_hotplug.rev_g_deck().splitlines()
    models = [line for line in rev_g if line.startswith(".model COUP_SMF10A")]
    assert len(models) == 3
    rev_g = [line for line in rev_g if line not in models]
    assert len(rev_e) == len(rev_g)
    caps = sim_hotplug.vin_caps()
    for a, b in zip(rev_e, rev_g):
        if a == b:
            continue
        if a.startswith("C") and b.startswith("C"):
            ta, tb = a.split(), b.split()
            assert ta[:3] == tb[:3] and tb[3] == f"{caps[re.search(r'_c(22|26|43p2) ', a).group(1)]}u", (a, b)
        elif a.startswith("D") and "ESP_SMBJ10A" in a:
            assert b == a.replace("ESP_SMBJ10A", "COUP_SMF10A"), (a, b)
        else:
            assert a.startswith(("*", ".include", "Esp32Tap")) or a.startswith("Esp32Tap Rev E"), (a, b)
    assert "ESP_SMBJ10A" not in "\n".join(line for line in rev_g if not line.startswith("*"))


def test_d3_models_clamp_17v_at_11_8a() -> None:
    clamp = sim_hotplug.clamp_check()
    assert clamp["COUP_SMF10A"] == pytest.approx(17.0, abs=0.05)
    assert clamp["COUP_SMF10A_HIGH"] == pytest.approx(17.0, abs=0.05)
    assert clamp["COUP_SMF10A_LOWRS"] < 17.0  # the conservative low-VBR / low-Rs corner clamps lower, so it draws more


@pytest.fixture(scope="module")
def hotplug() -> dict:
    return sim_hotplug.simulate()


def test_hotplug_sim_passes_every_rev_e_band_and_rev_g_limit(hotplug) -> None:
    assert hotplug["failures"] == []
    assert hotplug["branch_count"] == 44 and hotplug["measure_count"] == 196


def test_hotplug_sim_measured_every_rev_e_assertion() -> None:
    scenario = json.loads(sim_hotplug.REV_E_ASSERTIONS.read_text(encoding="utf-8"))["scenarios"]["hotplug_ringing"]
    measures = sim_hotplug._run(sim_hotplug.rev_g_deck(), list(scenario["assertions"]))
    assert set(measures) == set(scenario["assertions"])


def test_hotplug_peak_vin_is_under_the_clamp_and_every_pin_rating(hotplug) -> None:
    worst = hotplug["worst"]
    assert worst["vin_peak_v"]["value"] <= 17.0
    assert worst["vin_peak_v"]["value"] < sim_hotplug.VIN_PIN_ABS_MAX_V == 20.0  # TPS3700 is the lowest
    assert worst["vin_peak_v_no_d3"]["value"] < sim_hotplug.VIN_PIN_ABS_MAX_V  # even without D3


def test_hotplug_d3_current_and_energy_are_inside_the_smf10a_rating(hotplug) -> None:
    worst = hotplug["worst"]
    assert worst["d3_peak_a"]["value"] <= 11.8
    assert worst["d3_energy_j"]["value"] <= sim_hotplug.D3_ENERGY_LIMIT_J
    for tag, row in hotplug["supplemental"].items():
        assert row["d3_peak_a"] <= 11.8, tag
        assert row["d3_energy_j"] <= sim_hotplug.D3_ENERGY_LIMIT_J, tag
        assert row["vin_peak_v"] <= 17.0, tag


def test_hotplug_d1_current_and_reverse_voltage(hotplug) -> None:
    assert hotplug["worst"]["d1_peak_a"]["value"] <= 80.0   # SS34/DSK34 IFSM 80 A (Rev E's band)
    assert hotplug["worst"]["d1_rev_v"]["value"] <= 32.0    # Rev E's band; DSK34 is 40 V
