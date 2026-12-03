#!/usr/bin/env python3
"""Complete ngspice behavioral SPICE verification suite for ``usbc_horiz_52x26_prod``.

Executes 5 ngspice-42 decks parameterized directly from the production BOM
(``build_usbc_horiz_real.build_usbc_horiz_prod_design()``) and TreddyI's vendor MLCC
DC-bias curves:

  1. ``buck_averaged`` + ``TPS62933`` SLUSEA4D analytic checks (``C1/C2/C15/C6/L1``)
  2. ``hotplug_ringing`` (``F1 1206L075/24V``, ``D1 SS34``, ``D3 SMF10A``)
  3. ``photomos_ssr_liveness`` (``U6``, ``R_K1/R_K1B/R_K2/R_K2B 330R``, ``GAQY414S/GAQY221S``,
     ``RELAY_PULSE`` pump ``R35=220R, C22+C22B=44nF, D8=BAT54S, C23=1uF, R34=51k, Q3=Si2302CDS``)
  4. ``photomos_bus_signal`` (Precor Pin 3/Pin 6 9600-baud UART + ``R_BBM/C_BBM/D_BBM/Q_BBM/U_BBM`` BBM delay)
  5. ``supervisor_vbus_uart`` (``TPS3700DDCR`` powered from ``+3V3`` + ``R33`` hysteresis, ``Q2 AO3400A``, ``R7/R8 10k``)

Writes ``hardware/pareto/results/usbc_horiz_52x26_prod/spice_report.json``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
REV_E_SIM = REPO_ROOT / "hardware" / "Esp32Tap" / "sim"
REV_E_MODELS = REV_E_SIM / "models"
REV_E_ASSERTIONS = json.loads((REV_E_SIM / "assertions.json").read_text(encoding="utf-8"))
TREDDY_I_TOOLS = REPO_ROOT / "hardware" / "TreddyI" / "tools"
PROD_DIR = PARETO_DIR / "results" / "usbc_horiz_52x26_prod"
SPICE_REPORT_JSON = PROD_DIR / "spice_report.json"
NGSPICE = os.environ.get("NGSPICE", "/usr/bin/ngspice")

if str(PARETO_DIR) not in sys.path:
    sys.path.insert(0, str(PARETO_DIR))
import build_usbc_horiz_real as bh  # noqa: E402
import qfn_s3_prod_common as qc  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "hardware" / "Esp32Tap" / "tools"))
sys.path.insert(0, str(REV_E_SIM))
import run_simulations as rev_e_runner  # noqa: E402


def _run_ngspice_deck(
    deck_text: str,
    measure_names: list[str] | None = None,
    timeout: int = 300,
) -> tuple[str, dict[str, float]]:
    """Run ngspice batch on ``deck_text`` and optionally parse declared ``.meas`` names."""
    with tempfile.TemporaryDirectory(prefix="treddy_spice_") as td:
        cir = Path(td) / "deck.cir"
        cir.write_text(deck_text, encoding="utf-8")
        proc = subprocess.run(
            [NGSPICE, "-n", "-b", str(cir)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    if proc.returncode != 0:
        raise RuntimeError(f"ngspice failed (rc={proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-1500:]}")
    out_log = proc.stdout + "\n" + proc.stderr
    if not measure_names:
        return out_log, {}
    return out_log, rev_e_runner.parse_measure_log(out_log, measure_names)


def _rec(name: str, value: float, unit: str, limit: str | None, ok: bool | None, *, warn_only: bool = False) -> dict[str, Any]:
    status = "INFO" if ok is None else ("PASS" if ok else ("WARN" if warn_only else "FAIL"))
    return {"name": name, "value": round(float(value), 6), "unit": unit, "limit": limit, "status": status}


def run_buck_sim(design) -> dict[str, Any]:
    """Deck 1: Rev E buck_averaged with exact DC-biased MLCC corners + TPS62933 equations."""
    sys.path.insert(0, str(TREDDY_I_TOOLS))
    mlcc_7v5 = qc.compute_buck_mlcc_margins(design.components)
    # Also compute VIN effective capacitance at 17.0 V TVS clamp
    stock = json.loads(qc.STOCK_SNAPSHOT_JSON.read_text(encoding="utf-8"))["parts"]
    curves = json.loads(qc.MLCC_BIAS_JSON.read_text(encoding="utf-8"))["parts"]
    extra_vin = sum(qc._cap_uf(design.components[r][0]) for r in ("C4", "C17") if r in design.components)
    vin_nom_17 = vin_worst_17 = 0.0
    for r in ("C1", "C2", "C15"):
        lcsc = design.components[r][3]
        rec = stock[lcsc]
        rated = qc._cap_uf(design.components[r][0])
        kept = 1.0 + qc._interp_delta_c(curves[rec["model"]]["delta_c_percent_vs_vdc"], 17.0)
        vin_nom_17 += rated * kept
        vin_worst_17 += rated * kept * (1.0 - qc._part_tol(rec["description"]))
    mlcc_17v = {
        "nominal_uf": round(vin_nom_17 + extra_vin, 2),
        "worst_uf": round(vin_worst_17 + extra_vin, 2),
        "rated_uf": mlcc_7v5["vin"]["rated_uf"],
    }

    deck = (REV_E_SIM / "decks" / "buck_averaged.cir").read_text(encoding="utf-8")
    for prefix, val in {
        "COUT_N out_n 0 ": mlcc_7v5["cout"]["nominal_uf"],
        "COUT_W out_w 0 ": mlcc_7v5["cout"]["worst_uf"],
        "CIN_N vin_n 0 ": mlcc_7v5["vin"]["nominal_uf"],
        "CIN_W vin_w 0 ": mlcc_7v5["vin"]["worst_uf"],
    }.items():
        deck, n = re.subn(rf"(?m)^{re.escape(prefix)}\S+$", f"{prefix}{val}u", deck)
        assert n == 1
    deck, n = re.subn(r"(?m)^\.include models/", f".include {REV_E_MODELS}/", deck)
    assert n == 1

    limits = REV_E_ASSERTIONS["scenarios"]["buck_averaged"]["assertions"]
    _, meas = _run_ngspice_deck(deck, list(limits))
    checks: list[dict[str, Any]] = []
    for k, v in meas.items():
        try:
            rev_e_runner.assert_measure_in_range(k, v, limits[k])
            ok = True
        except rev_e_runner.SimulationError:
            ok = False
        lim_s = ", ".join(f"{lk}={lv}" for lk, lv in limits[k].items())
        checks.append(_rec(f"ngspice output-network {k} (averaged ramp)", v, "", lim_s, ok))

    # TPS62933 analytic margin summary (matching sim_buck.py)
    l_lo = 2.2 * 0.80
    ripple_10v6_1m = (3.3 / 10.6) * (10.6 - 3.3) / (l_lo * 1e-6 * 1000e3)
    ripple_17_1m = (3.3 / 17.0) * (17.0 - 3.3) / (l_lo * 1e-6 * 1000e3)
    peak_clamp = 0.6 + ripple_17_1m / 2.0
    ton_clamp_ns = (3.3 / (17.0 * 1350e3)) * 1e9
    cout_worst = mlcc_7v5["cout"]["worst_uf"]
    ripple_cap_mv = (ripple_10v6_1m / (8.0 * 1000e3 * cout_worst * 1e-6)) * 1e3
    checks.extend([
        _rec("COUT worst effective (C6 @ 3.3V)", cout_worst, "uF", ">= 10.0 uF (TI Table 10-2 min)", cout_worst >= 10.0),
        _rec("Inductor peak @ 17V clamp & 0.6A", peak_clamp, "A", "< 4.2 A (ILIM_HS min) & < 6.0 A (FTC303020D Isat)", peak_clamp < 4.2),
        _rec("Minimum on-time @ 17V, 1.35MHz", ton_clamp_ns, "ns", "> 70 ns (TPS62933 typ tON_min)", ton_clamp_ns > 70.0),
        _rec("Capacitive output ripple (worst)", ripple_cap_mv, "mVpp", "< 33.0 mV (1%)", ripple_cap_mv < 33.0),
    ])

    return {
        "mlcc_vin_7v5_uf": mlcc_7v5["vin"],
        "mlcc_vin_17v_uf": mlcc_17v,
        "mlcc_cout_3v3_uf": mlcc_7v5["cout"],
        "measures": meas,
        "checks": checks,
    }


def run_hotplug_sim(buck_info: dict[str, Any]) -> dict[str, Any]:
    """Deck 2: hotplug_ringing updated with real F1 1206L075/24V (0.09/0.50R) + D1 SS34 (80A IFSM) + D3 SMF10A."""
    # Calibrate SMF10A corners at Ipp=11.8A -> Vc=17.0V
    vbr_min, vbr_max, ibv, vc, ipp = 11.1, 12.3, 1e-3, 17.0, 11.8
    vt = 0.025852
    rs_low = (vc - vbr_min - vt * math.log(ipp / ibv)) / ipp
    rs_high = (vc - vbr_max - vt * math.log(ipp / ibv)) / ipp
    smf_models = {
        "COUP_SMF10A": f".model COUP_SMF10A D(Is=1n N=1.1 Rs={rs_low:.4f} Cjo=1n Bv={vbr_min} Ibv=1m Nbv=1)",
        "COUP_SMF10A_HIGH": f".model COUP_SMF10A_HIGH D(Is=1n N=1.1 Rs={rs_high:.4f} Cjo=1n Bv={vbr_max} Ibv=1m Nbv=1)",
        "COUP_SMF10A_LOWRS": f".model COUP_SMF10A_LOWRS D(Is=1n N=1.1 Rs={rs_high:.4f} Cjo=1n Bv={vbr_min} Ibv=1m Nbv=1)",
    }

    d3_cal: dict[str, float] = {}
    for mname, mdef in smf_models.items():
        _, cal = _run_ngspice_deck(f"cal\n{mdef}\nI1 0 n DC {ipp}\nD1 0 n {mname}\n.tran 1u 1u\n.meas tran vc FIND v(n) AT=1u\n.end\n", ["vc"])
        d3_cal[mname] = cal["vc"]

    cap_map = {
        "22": buck_info["mlcc_vin_7v5_uf"]["worst_uf"],
        "26": buck_info["mlcc_vin_7v5_uf"]["nominal_uf"],
        "43p2": buck_info["mlcc_vin_7v5_uf"]["rated_uf"],
    }
    base_deck = (REV_E_SIM / "decks" / "hotplug_ringing.cir").read_text(encoding="utf-8")
    extra_models = "\n".join(smf_models.values())
    deck, n = re.subn(r"(?m)^\.include models/behavioral\.inc$", f".include {REV_E_MODELS}/behavioral.inc\n{extra_models}", base_deck)
    assert n == 1
    # Apply production C_VIN corners, SMF10A for D3, and 1206L075/24V 0.09R R_min for F1 (D1 uses ESP_SS34)
    deck = re.sub(r"(?m)^(C[hln]_v\d_l\w+?_r\w+?_c(22|26|43p2) \S+ 0 )[\d.]+u$", lambda m: f"{m.group(1)}{cap_map[m.group(2)]}u", deck)
    deck = re.sub(r"(?m)^(R[hln]_\S+_F1 \S+ \S+ )0\.11$", r"\g<1>0.09", deck)
    deck = re.sub(r"\bESP_SMBJ10A_HIGH\b", "COUP_SMF10A_HIGH", deck)
    deck = re.sub(r"\bESP_SMBJ10A\b(?!_)", "COUP_SMF10A", deck)
    # Also integrate i(D1)^2 across ALL 32 D3-fitted branches (M6) in a 2nd meas pass (ngspice limits par() to <=99/file)
    i2t_branches: list[str] = []
    extra_i2t_lines: list[str] = []
    for m in re.finditer(r"(?m)^\.meas tran (([hl]\S+)_d1_peak_a) MAX i\((V\2_D1S)\) (FROM=\S+ TO=\S+)$", deck):
        bname, vsense, window = m.group(2), m.group(3), m.group(4)
        k_i2t = f"{bname}_d1_i2t_a2s"
        i2t_branches.append(k_i2t)
        extra_i2t_lines.append(f".meas tran {k_i2t} INTEG par('i({vsense})*i({vsense})') {window}")
    assert len(i2t_branches) == 32, len(i2t_branches)
    i2t_deck = re.sub(r"(?m)^\.meas tran .*$", "", deck).replace(".end\n", "\n".join(extra_i2t_lines) + "\n.end\n")

    limits = list(REV_E_ASSERTIONS["scenarios"]["hotplug_ringing"]["assertions"])
    _, meas = _run_ngspice_deck(deck, limits, timeout=600)
    _, meas_i2t = _run_ngspice_deck(i2t_deck, i2t_branches, timeout=600)
    meas.update(meas_i2t)

    def _worst(kind: str, groups: str) -> tuple[str, float]:
        pool = {k[:-len(kind) - 1]: v for k, v in meas.items() if k.endswith("_" + kind) and k[0] in groups}
        b = max(pool, key=pool.get)
        return b, pool[b]

    w_vin = _worst("vin_peak_v", "hl")
    w_vin_no_d3 = _worst("vin_peak_v", "n")
    w_d1_i = _worst("d1_peak_a", "hln")
    w_d1_vr = _worst("d1_rev_v", "hln")
    w_d3_i = _worst("d3_peak_a", "hl")
    w_d3_e = _worst("d3_energy_j", "hl")
    d3_e_limit = 200.0 * 1000e-6 / math.log(2.0)

    # Measure F1 1206L075/24V corners (0.09R/0.50R), worst voltage (0.5uH), and worst D1 I2t (10uH + rated C_VIN)
    f1_worst_b = w_d1_i[0]
    supp_deck = f"""* Supplemental F1=0.09R/0.50R and D1 SS34 max-I2t probe
.include {REV_E_MODELS}/behavioral.inc
{smf_models['COUP_SMF10A_LOWRS']}
{smf_models['COUP_SMF10A_HIGH']}
* Branch 1: worst clamping voltage (0.5 uH, worst 17V-biased C_VIN, F1=0.09R)
V_r0p09 src1 0 PWL(0 0 2u 9)
Rrs1 src1 l1 0.1
Ll1 l1 f1 0.5u
Rf1_min f1 a1 0.09
Vd1s1 a1 d1a 0
Dd1_1 d1a vin1 ESP_SS34
Vd3s1 d3a1 0 0
Dd3_1 d3a1 vin1 COUP_SMF10A_LOWRS
Rload1 vin1 0 10k
Resr1 vin1 cx1 5m
Cvin1 cx1 0 {buck_info['mlcc_vin_17v_uf']['worst_uf']}u

* Branch 2: F1 R_max = 0.50R check
V_r0p50 src2 0 PWL(0 0 2u 9)
Rrs2 src2 l2 0.1
Ll2 l2 f2 0.5u
Rf1_max f2 a2 0.50
Vd1s2 a2 d1a2 0
Dd1_2 d1a2 vin2 ESP_SS34
Vd3s2 d3a2 0 0
Dd3_2 d3a2 vin2 COUP_SMF10A_HIGH
Rload2 vin2 0 10k
Resr2 vin2 cx2 5m
Cvin2 cx2 0 {cap_map['22']}u

* Branch 3: true worst D1 I2t across cable/MLCC sweep (10 uH, rated C_VIN, F1=0.09R, D3 fitted)
V_maxe src3 0 PWL(0 0 2u 9)
Rrs3 src3 l3 0.1
Ll3 l3 f3 10u
Rf1_maxe f3 a3 0.09
Vd1s3 a3 d1a3 0
Dd1_3 d1a3 vin3 ESP_SS34
Vd3s3 d3a3 0 0
Dd3_3 d3a3 vin3 COUP_SMF10A_LOWRS
Rload3 vin3 0 10k
Resr3 vin3 cx3 5m
Cvin3 cx3 0 {cap_map['43p2']}u

.tran 0.05u 200u
.meas tran z_d1_peak_r0p09_a MAX par('i(Vd1s1)') FROM=0 TO=200u
.meas tran z_d1_i2t_r0p09_a2s INTEG par('i(Vd1s1)*i(Vd1s1)') FROM=0 TO=200u
.meas tran z_d1_i2t_maxe_a2s INTEG par('i(Vd1s3)*i(Vd1s3)') FROM=0 TO=200u
.meas tran z_vin_peak_17vcap_v MAX v(vin1) FROM=0 TO=200u
.meas tran z_vin_peak_r0p50_v MAX v(vin2) FROM=0 TO=200u
.meas tran z_d3_peak_17vcap_a MAX par('abs(i(Vd3s1))') FROM=0 TO=200u
.end
"""
    _, supp = _run_ngspice_deck(
        supp_deck,
        ["z_d1_peak_r0p09_a", "z_d1_i2t_r0p09_a2s", "z_d1_i2t_maxe_a2s", "z_vin_peak_17vcap_v", "z_vin_peak_r0p50_v", "z_d3_peak_17vcap_a"],
    )
    # SS34 datasheet IFSM = 80 A (8.3 ms half-sine): I2t_limit ~ 0.5 * 80^2 * 0.0083 = 26.56 A^2*s
    d1_ifsm_a = 80.0
    d1_i2t_limit = 0.5 * (d1_ifsm_a ** 2) * 8.3e-3
    f1_v_rated = 24.0
    w_d1_i2t = _worst("d1_i2t_a2s", "hl")
    worst_d1_i2t = max(w_d1_i2t[1], supp["z_d1_i2t_r0p09_a2s"], supp["z_d1_i2t_maxe_a2s"])

    checks = [
        _rec("Worst clamped VIN peak (all 44 branches)", w_vin[1], "V", "<= 17.0 V (SMF10A Vc) & < 20.0 V (TPS3700 abs max)", w_vin[1] <= 17.0),
        _rec("Worst clamped VIN peak (17V-biased worst C_VIN)", supp["z_vin_peak_17vcap_v"], "V", "<= 17.0 V & < 20.0 V", supp["z_vin_peak_17vcap_v"] <= 17.0),
        _rec("Worst unclamped ringing VIN (D3 absent diagnostic)", w_vin_no_d3[1], "V", "< 20.0 V (TPS3700 abs max)", w_vin_no_d3[1] < 20.0),
        _rec("D3 SMF10A worst peak surge current", w_d3_i[1], "A", "<= 11.8 A (Ipp)", w_d3_i[1] <= 11.8),
        _rec("D3 SMF10A worst pulse energy", w_d3_e[1], "J", f"<= {d3_e_limit:.4f} J (200 W 10/1000us)", w_d3_e[1] <= d3_e_limit),
        _rec("D1 SS34 worst peak surge current vs 80A 8.3ms IFSM", w_d1_i[1], "A", "<= 80.0 A (SS34 IFSM 8.3ms)", w_d1_i[1] <= d1_ifsm_a),
        _rec("D1 SS34 worst single-event I2t (32 D3 branches + 10uH)", worst_d1_i2t, "A^2*s", f"<= {d1_i2t_limit:.2f} A^2*s (from 80A 8.3ms IFSM)", worst_d1_i2t <= d1_i2t_limit),
        _rec("F1 1206L075/24V 24V rating vs worst transient peak", w_vin[1], "V", f"<= {f1_v_rated} V (1206L075/24V Vmax vs {w_vin[1]:.2f}V peak)", w_vin[1] <= f1_v_rated),
    ]
    return {
        "d3_clamp_at_ipp_v": d3_cal,
        "worst": {
            "vin_peak_v": {"branch": w_vin[0], "value": round(w_vin[1], 4)},
            "vin_peak_no_d3_v": {"branch": w_vin_no_d3[0], "value": round(w_vin_no_d3[1], 4)},
            "d1_peak_a": {"branch": w_d1_i[0], "value": round(w_d1_i[1], 4)},
            "d1_i2t_a2s": {"branch": w_d1_i2t[0], "value": round(worst_d1_i2t, 6)},
            "d1_rev_v": {"branch": w_d1_vr[0], "value": round(w_d1_vr[1], 4)},
            "d3_peak_a": {"branch": w_d3_i[0], "value": round(w_d3_i[1], 4)},
            "d3_energy_j": {"branch": w_d3_e[0], "value": round(w_d3_e[1], 6)},
        },
        "supplemental": {k: round(v, 7) for k, v in supp.items()},
        "checks": checks,
    }


def run_photomos_liveness_sim() -> dict[str, Any]:
    """Deck 3: U6 (74LVC2G08) + R_K1/K1B/K2/K2B (220R) + 2 kHz 35 ms precharge pump + Q3 (Si2302CDS)."""
    # Production topology (H2, photomos-bbm profile):
    #   RELAY_PULSE (U1.13, 2 kHz, 35 ms precharge = 140 edges) -> R35 (220R) -> C22+C22B (44nF) -> D8 -> Q3_G (C23=1uF || R34=51k)
    #   Q3 (Si2302CDS, Vth 0.40..0.90V @25C -> 1.035V @-20C / 0.265V @+70C, Ron ~75mOhm) sinks SSR_RTN.
    #   U6.7 (RELAY_GATE) -> R_K1 (220R) -> K1.1 & R_K1B (220R) -> K1B.1 -> SSR_RTN
    #   U6.3 (TX_GATE)    -> R_K2 (220R) -> K2.1 & R_K2B (220R) -> K2B.1 -> SSR_RTN
    deck = f"""* PhotoMOS SSR Liveness & Drive Simulation (usbc_horiz_52x26_prod, 2 kHz + Si2302CDS + 44nF + 51k + 220R x4)
.model D8_COLD D(Is=1.432e-10 N=0.9475 Rs=4 Cjo=10p)
.model D8_ROOM D(Is=1.686e-07 N=1.451 Rs=4 Cjo=10p)
.model D8_HOTX D(Is=2.226e-07 N=0.9475 Rs=4 Cjo=10p)
* GaAs IR LED inside GAQY414S / GAQY221S: Vf ~ 1.20 V typ (nom) and 1.32 V max (cold/high-Vf)
.model SSR_LED_NOM D(Is=1e-18 N=1.25 Rs=3.0 Cjo=20p)
.model SSR_LED_HI  D(Is=1e-20 N=1.30 Rs=4.5 Cjo=20p)
.model SSR_LED_LO  D(Is=1e-16 N=1.20 Rs=2.0 Cjo=20p)
.model SW_IDEAL SW(Ron=0.05 Roff=1e12 Vt=1.65 Vh=0.05)

* Si2302CDS smooth conductance approximation (Ron ~ 75 mOhm saturated; smooth ramp over VT..VT+0.35V)
.subckt Q3_FET d g params: VT=0.65
BQ3 d 0 I={{v(d)*13*min(max((v(g)-VT)/0.35,0),1)}}
CQ3 g 0 240p
RQ3G g 0 26meg
.ends Q3_FET

.subckt PUMP_COLD pin gate params: R35=220 R34=51k C22=31.02n C23=1.265u IL=0.003u
R35 pin pi {{R35}}
C22 pi pa {{C22}}
D8A 0 pa D8_COLD
BLA 0 pa I={{-IL*0.5*(1+tanh((v(pa)-v(0))/0.05))}}
D8B pa gate D8_COLD
BLB pa gate I={{-IL*0.5*(1+tanh((v(gate)-v(pa))/0.05))}}
C23 gate 0 {{C23}}
R34 gate 0 {{R34}}
.ends PUMP_COLD

.subckt PUMP_ROOM pin gate params: R35=220 R34=51k C22=44n C23=1u IL=0.07u
R35 pin pi {{R35}}
C22 pi pa {{C22}}
D8A 0 pa D8_ROOM
BLA 0 pa I={{-IL*0.5*(1+tanh((v(pa)-v(0))/0.05))}}
D8B pa gate D8_ROOM
BLB pa gate I={{-IL*0.5*(1+tanh((v(gate)-v(pa))/0.05))}}
C23 gate 0 {{C23}}
R34 gate 0 {{R34}}
.ends PUMP_ROOM

.subckt PUMP_HOTX pin gate params: R35=220 R34=51k C22=37.4n C23=0.557u IL=15u
R35 pin pi {{R35}}
C22 pi pa {{C22}}
D8A 0 pa D8_HOTX
BLA 0 pa I={{-IL*0.5*(1+tanh((v(pa)-v(0))/0.05))}}
D8B pa gate D8_HOTX
BLB pa gate I={{-IL*0.5*(1+tanh((v(gate)-v(pa))/0.05))}}
C23 gate 0 {{C23}}
R34 gate 0 {{R34}}
.ends PUMP_HOTX

* Nominal 2 kHz pump running t = 0..100 ms, then MCU hangs LOW (100..400 ms)
VENV env 0 PULSE(3.3 0 100m 1u 1u 1 2)
VENVN envn 0 PULSE(0 3.3 100m 1u 1u 1 2)
VSQ_NOM sq_nom 0 PULSE(0 3.3 0 1u 1u 0.25m 0.50m)
SRUN_NL p_nom_l 0 envn 0 SW_IDEAL
SRUN_NP sq_nom p_nom_l env 0 SW_IDEAL
V33_NOM 3v3_nom 0 3.3

* Corner 1: Nominal (25C, VDD=3.3V, 4 LEDs via 220R, U6 Roh=25 ohm/gate, Q3 VT=0.65V)
XP_NOM p_nom_l g_nom PUMP_ROOM R35=220 R34=51k C22=44n C23=1u IL=0.07u
XQ3_NOM ssr_nom g_nom Q3_FET VT=0.65
Ru6a_nom 3v3_nom u6a_nom 25
Rk1_nom u6a_nom k1in_nom 220
Vk1s_nom k1in_nom k1a_nom 0
Dk1_nom k1a_nom ssr_nom SSR_LED_NOM
Rk1b_nom u6a_nom k1ba_nom 220
Dk1b_nom k1ba_nom ssr_nom SSR_LED_NOM
Ru6b_nom 3v3_nom u6b_nom 25
Rk2_nom u6b_nom k2a_nom 220
Dk2_nom k2a_nom ssr_nom SSR_LED_NOM
Rk2b_nom u6b_nom k2ba_nom 220
Dk2b_nom k2ba_nom ssr_nom SSR_LED_NOM

* Corner 2: Slowest release bound (70C, VT=0.265V, max C23=1.265uF, max C22=49.3nF, strong 3.6V 2kHz pump 60% duty)
VSQ_STR sq_str 0 PULSE(0 3.6 0 1u 1u 0.30m 0.50m)
V36 3v6 0 3.6
SRUN_SH1 p_slow 3v6 envn 0 SW_IDEAL
SRUN_SH2 sq_str p_slow env 0 SW_IDEAL
XP_SLOW p_slow g_slow PUMP_ROOM R35=217.8 R34=51.51k C22=49.3n C23=1.265u IL=0.07u
XQ3_SLOW ssr_slow g_slow Q3_FET VT=0.265
Ru6a_s 3v6 u6a_s 15
Rk1_s u6a_s k1in_s 217.8
Vk1s_s k1in_s k1a_s 0
Dk1_s k1a_s ssr_slow SSR_LED_LO
Rk1b_s u6a_s k1ba_s 217.8
Dk1b_s k1ba_s ssr_slow SSR_LED_LO
Ru6b_s 3v6 u6b_s 15
Rk2_s u6b_s k2a_s 217.8
Dk2_s k2a_s ssr_slow SSR_LED_LO
Rk2b_s u6b_s k2ba_s 217.8
Dk2b_s k2ba_s ssr_slow SSR_LED_LO

* Corner 3a: Cold (-20C) realistic ESP32-S3 low-load swing (0.1V..2.9V, 1900Hz, C22=37.4nF, C23=0.742uF, VT=1.035V)
VLO_WC lo_wc 0 0.1
V30 3v0 0 3.0
VSQ_WKC sq_wkc 0 PULSE(0.1 2.9 0 1u 1u 0.237m 0.5263m)
SRUN_WK1C p_wkc sq_wkc env 0 SW_IDEAL
SRUN_WK2C p_wkc lo_wc envn 0 SW_IDEAL
XP_WKC p_wkc g_wkc PUMP_COLD R35=222.2 R34=50.49k C22=37.4n C23=0.742u IL=0.003u
XQ3_WKC ssr_wkc g_wkc Q3_FET VT=1.035
Ru6a_wc 3v0 u6a_wc 40
Rk1_wc u6a_wc k1in_wc 222.2
Vk1s_wc k1in_wc k1a_wc 0
Dk1_wc k1a_wc ssr_wkc SSR_LED_HI
Rk1b_wc u6a_wc k1ba_wc 222.2
Dk1b_wc k1ba_wc ssr_wkc SSR_LED_HI
Ru6b_wc 3v0 u6b_wc 40
Rk2_wc u6b_wc k2a_wc 222.2
Dk2_wc k2a_wc ssr_wkc SSR_LED_HI
Rk2b_wc u6b_wc k2ba_wc 222.2
Dk2b_wc k2ba_wc ssr_wkc SSR_LED_HI

* Corner 3b: Coupled stacked 4-sigma cold corner (-20C, 2.6V/0.4V, 1900Hz 40% duty, C22=31.02n, C23=1.265u, VT=1.035V)
* Requests K1+K2 at t=35 ms (end of 140-edge 35 ms firmware precharge window) while Q3 is live in the same circuit!
VLO_W lo_w 0 0.4
VSQ_WK sq_wk 0 PULSE(0.4 2.6 0 1u 1u 0.2105m 0.5263m)
SRUN_WK1 p_wk sq_wk env 0 SW_IDEAL
SRUN_WK2 p_wk lo_w envn 0 SW_IDEAL
XP_WK p_wk g_wk PUMP_COLD R35=222.2 R34=50.49k C22=31.02n C23=1.265u IL=0.003u
XQ3_WK ssr_wk g_wk Q3_FET VT=1.035
V_REQ35 3v0_req 0 PULSE(0 3.0 35m 1u 1u 200m 500m)
Ru6a_w 3v0_req u6a_w 40
Rk1_w u6a_w k1in_w 222.2
Vk1s_w k1in_w k1a_w 0
Dk1_w k1a_w ssr_wk SSR_LED_HI
Rk1b_w u6a_w k1ba_w 222.2
Dk1b_w k1ba_w ssr_wk SSR_LED_HI
Ru6b_w 3v0_req u6b_w 40
Rk2_w u6b_w k2in_w 222.2
Vk2s_w k2in_w k2a_w 0
Dk2_w k2a_w ssr_wk SSR_LED_HI
Rk2b_w u6b_w k2ba_w 222.2
Dk2b_w k2ba_w ssr_wk SSR_LED_HI

* Corner 4: Hot max-leakage (70C, 2.2V degraded swing, 1900Hz 40% duty, BAT54S 15uA leak, C23=0.557uF, VT=0.765V)
XP_HX p_wk g_hx PUMP_HOTX R35=222.2 R34=50.49k C22=37.4n C23=0.557u IL=15u
XQ3_HX ssr_hx g_hx Q3_FET VT=0.765
Ru6a_hx 3v0 u6a_hx 40
Rk1_hx u6a_hx k1in_hx 222.2
Vk1s_hx k1in_hx k1a_hx 0
Dk1_hx k1a_hx ssr_hx SSR_LED_HI
Rk1b_hx u6a_hx k1ba_hx 222.2
Dk1b_hx k1ba_hx ssr_hx SSR_LED_HI
Ru6b_hx 3v0 u6b_hx 40
Rk2_hx u6b_hx k2a_hx 222.2
Dk2_hx k2a_hx ssr_hx SSR_LED_HI
Rk2b_hx u6b_hx k2ba_hx 222.2
Dk2b_hx k2ba_hx ssr_hx SSR_LED_HI

* Corner 5: Single stray edge stuck HIGH (3.6V driver, C23=0.742uF @ 0V bias, C22=49.3nF, VT=0.265V @ 70C)
V_STRAY p_stray 0 PULSE(0 3.6 1m 1u 1u 1 2)
XP_STRAY p_stray g_stray PUMP_ROOM R35=217.8 R34=51.51k C22=49.3n C23=0.742u IL=0.07u
XQ3_STRAY ssr_stray g_stray Q3_FET VT=0.265
Ru6_st 3v6 k1in_st 232.8
Vk1s_st k1in_st k1a_st 0
Dk1_st k1a_st ssr_stray SSR_LED_LO

.tran 20u 400m
.meas tran nom_vg_steady FIND v(g_nom) AT=99m
.meas tran nom_if_k1_a FIND par('i(Vk1s_nom)') AT=99m
.meas tran nom_pickup_2ma_s FIND time WHEN par('i(Vk1s_nom)')=2m RISE=1
.meas tran nom_release_1ma_s TRIG v(env) VAL=1.65 FALL=1 TARG par('i(Vk1s_nom)') VAL=1m FALL=1
.meas tran nom_release_0p5ma_s TRIG v(env) VAL=1.65 FALL=1 TARG par('i(Vk1s_nom)') VAL=0.5m FALL=1
.meas tran nom_release_0p2ma_s TRIG v(env) VAL=1.65 FALL=1 TARG par('i(Vk1s_nom)') VAL=0.2m FALL=1

.meas tran slow_release_1ma_s TRIG v(env) VAL=1.65 FALL=1 TARG par('i(Vk1s_s)') VAL=1m FALL=1
.meas tran slow_release_0p5ma_s TRIG v(env) VAL=1.65 FALL=1 TARG par('i(Vk1s_s)') VAL=0.5m FALL=1
.meas tran slow_release_0p2ma_s TRIG v(env) VAL=1.65 FALL=1 TARG par('i(Vk1s_s)') VAL=0.2m FALL=1

.meas tran cold_esp_vg_steady FIND v(g_wkc) AT=99m
.meas tran cold_esp_if_k1_a FIND par('i(Vk1s_wc)') AT=99m
.meas tran cold_esp_pickup_3ma_s FIND time WHEN par('i(Vk1s_wc)')=3m RISE=1
.meas tran weak_stacked_vg_35m FIND v(g_wk) AT=35m
.meas tran weak_stacked_if_k2_37m FIND par('i(Vk2s_w)') AT=37m
.meas tran weak_stacked_vg_steady FIND v(g_wk) AT=99m
.meas tran weak_stacked_if_k1_a FIND par('i(Vk1s_w)') AT=99m
.meas tran hotx_vg_steady FIND v(g_hx) AT=99m
.meas tran hotx_if_k1_a FIND par('i(Vk1s_hx)') AT=99m

.meas tran strong_if_k1_a FIND par('i(Vk1s_s)') AT=99m
.meas tran stray_vg_peak_v MAX v(g_stray) FROM=0 TO=50m
.meas tran stray_if_peak_a MAX par('i(Vk1s_st)') FROM=0 TO=50m
.end
"""
    mnames = [
        "nom_vg_steady", "nom_if_k1_a", "nom_pickup_2ma_s",
        "nom_release_1ma_s", "nom_release_0p5ma_s", "nom_release_0p2ma_s",
        "slow_release_1ma_s", "slow_release_0p5ma_s", "slow_release_0p2ma_s",
        "cold_esp_vg_steady", "cold_esp_if_k1_a", "cold_esp_pickup_3ma_s",
        "weak_stacked_vg_35m", "weak_stacked_if_k2_37m",
        "weak_stacked_vg_steady", "weak_stacked_if_k1_a",
        "hotx_vg_steady", "hotx_if_k1_a", "strong_if_k1_a",
        "stray_vg_peak_v", "stray_if_peak_a",
    ]
    _, meas = _run_ngspice_deck(deck, mnames, timeout=300)

    permit_ms = 25.0
    total_slow_hang_ms = meas["slow_release_0p5ma_s"] * 1e3 + permit_ms
    checks = [
        _rec("Nominal steady LED current (4 LEDs, 220R each)", meas["nom_if_k1_a"] * 1e3, "mA", ">= 5.0 mA (GAQY rec) & <= 12 mA (<= 24 mA/2)", 5.0 <= meas["nom_if_k1_a"] * 1e3 <= 12.0),
        _rec("Cold (-20C) realistic ESP32-S3 swing (2.9V/0.1V, 2kHz) steady LED current", meas["cold_esp_if_k1_a"] * 1e3, "mA", ">= 5.0 mA (GAQY rec)", meas["cold_esp_if_k1_a"] * 1e3 >= 5.0),
        _rec("Cold (-20C) pickup to 3.0 mA (2.9V/0.1V, 2kHz)", meas["cold_esp_pickup_3ma_s"] * 1e3, "ms", "<= 35.0 ms (PRECHARGE_EDGES=140 @ 2kHz)", meas["cold_esp_pickup_3ma_s"] <= 0.035),
        _rec("Coupled stacked-cold Q3_G @ 35 ms precharge end", meas["weak_stacked_vg_35m"], "V", ">= 1.035 V (Si2302CDS cold VT_max)", meas["weak_stacked_vg_35m"] >= 1.035),
        _rec("Coupled stacked-cold K2 LED current @ +2 ms post-precharge", meas["weak_stacked_if_k2_37m"] * 1e3, "mA", ">= 5.0 mA (GAQY rec inside window)", meas["weak_stacked_if_k2_37m"] * 1e3 >= 5.0),
        _rec("Cold stacked-4sigma (2.6V/0.4V + VT=1.035V) steady LED current", meas["weak_stacked_if_k1_a"] * 1e3, "mA", ">= 5.0 mA (GAQY rec)", meas["weak_stacked_if_k1_a"] * 1e3 >= 5.0),
        _rec("Hot-leakage (15uA) corner steady LED current", meas["hotx_if_k1_a"] * 1e3, "mA", ">= 5.0 mA (GAQY rec)", meas["hotx_if_k1_a"] * 1e3 >= 5.0),
        _rec("Strong corner peak LED current (3.6V, 2 LEDs/gate)", meas["strong_if_k1_a"] * 2e3, "mA", "<= 24.0 mA (U6 max IOH per gate)", meas["strong_if_k1_a"] * 2e3 <= 24.0),
        _rec("Nominal MCU hang release (to 0.5 mA typ dropout)", meas["nom_release_0p5ma_s"] * 1e3, "ms", "<= 200 ms (bounded hang release)", meas["nom_release_0p5ma_s"] <= 0.200),
        _rec("Worst slow-corner hang release incl. 25ms PERMIT_US (70C, VT=0.265V)", total_slow_hang_ms, "ms", "<= 200 ms (hard gate)", total_slow_hang_ms <= 200.0),
        _rec("Single stray pulse Q3 gate peak (zero-bias C23=0.742u)", meas["stray_vg_peak_v"], "V", "< 0.265 V (lowest Si2302CDS Vth @ 70C)", meas["stray_vg_peak_v"] < 0.265),
        _rec("Single stray pulse LED peak leakage", meas["stray_if_peak_a"] * 1e6, "uA", "< 10 uA (SSR stays off)", meas["stray_if_peak_a"] < 10e-6),
    ]
    return {"measures": {**{k: round(v, 7) for k, v in meas.items()}, "total_slow_hang_ms": round(total_slow_hang_ms, 4)}, "checks": checks}


def run_photomos_bus_sim(design=None) -> dict[str, Any]:
    """Deck 4: Precor Pin 3/6 9600-baud UART signal integrity across K1 (20/35R), K2 (5R), and R6 (100R)."""
    deck = """* PhotoMOS Bus Signal Integrity & TX Injection (9600 baud = 104.167 us/bit)
* Corner A/B: Pass-through Console <-> Motor across K1 NC (20 ohm typ, 35 ohm max) + 50 pF harness + K2 C_out 50 pF
VBUS_SRC src 0 PULSE(0 3.3 5u 100n 100n 52.08u 104.167u)
RSRC src k1_in 50
CK1_IN k1_in 0 50p
RK1_TYP k1_in bus_typ 20
CK1_OUT_TYP bus_typ 0 100p
RLOAD_TYP bus_typ 0 4.7k

RK1_MAX k1_in_m bus_max 35
RSRC_M src k1_in_m 50
CK1_OUT_MAX bus_max 0 100p
RLOAD_MAX bus_max 0 4.7k

RK1_1K k1_in_1k bus_1k 35
RSRC_1K src k1_in_1k 50
CK1_OUT_1K bus_1k 0 100p
RLOAD_1K bus_1k 0 1k

* Corner C: TX Injection path: U7 (SN74LVC1G126, ~20 ohm output) -> R6 (100 ohm) -> K2 NO (5 ohm max) -> harness (100 pF, 4.7k)
RU7_OUT src tx_u7 20
R6 tx_u7 tx_r6 100
RK2_NO tx_r6 tx_bus 5
CTX_BUS tx_bus 0 100p
RLOAD_TX tx_bus 0 4.7k

* Corner D: Brief K1 NC + K2 NO contention worst-case current (Console 3.3V via 50R+20R vs U7 0V via 20R+R6 100R+5R)
VCONTEND c_src 0 3.3
RCONT_CON c_src c_node 70
RCONT_U7 c_node 0 125
B_CONT cont_i 0 V = abs(i(VCONTEND))

.tran 20n 300u
.meas tran pass_typ_voh MAX v(bus_typ) FROM=40u TO=55u
.meas tran pass_typ_rise_s TRIG v(bus_typ) VAL=0.33 RISE=1 TARG v(bus_typ) VAL=2.97 RISE=1
.meas tran pass_4k7_max_voh MAX v(bus_max) FROM=40u TO=55u
.meas tran pass_1k_max_voh MAX v(bus_1k) FROM=40u TO=55u
.meas tran tx_voh MAX v(tx_bus) FROM=40u TO=55u
.meas tran tx_rise_s TRIG v(tx_bus) VAL=0.30 RISE=1 TARG v(tx_bus) VAL=2.65 RISE=1
.meas tran contend_i_a MAX v(cont_i) FROM=10u TO=20u
.end
"""
    mnames = ["pass_typ_voh", "pass_typ_rise_s", "pass_4k7_max_voh", "pass_1k_max_voh", "tx_voh", "tx_rise_s", "contend_i_a"]
    _, meas = _run_ngspice_deck(deck, mnames, timeout=120)

    # Dynamic BBM RC + R_BBM_DIS + BAT54S + Q_BBM + SN74LVC1G17 transient verification (B2 + U6.7 bound)
    # Checks (1) fast-corner Entry delay > K1 datasheet MAX turn-off (3.0 ms) with 0 ms overlap,
    #        (2) slow-corner Entry total (BBM + 3.0 ms K2 max T_on + 1 ms stable) < 20.0 ms firmware deadline,
    #        (3) U6.7 worst falling-edge discharge current <= 35 mA (<< +/-50 mA 74LVC2G08 abs max),
    #        (4) Exit TX_GATE drop < 40 us (<< 500 us K1 typ close), and
    #        (5) Q3 SSR_RTN collapse + recovery with RELAY_CMD & TX_ENABLE both held HIGH still waits >= 3.5 ms.
    bbm_deck = """* Hardware BBM Delay Stage Transient (R_BBM=100k, C_BBM=100n, R_BBM_DIS=100R, D_BBM=BAT54S, Q_BBM=Si2302CDS, U_BBM=74LVC1G17)
.model BAT54_FAST D(Is=1.686e-07 N=1.451 Rs=4 Cjo=10p)
.model BAT54_COLD D(Is=1.432e-10 N=0.9475 Rs=4 Cjo=10p)
.model SSR_LED_NOM D(Is=1e-18 N=1.25 Rs=3.0 Cjo=20p)

.subckt BBM_CHAN rg_src vcc tx_en ssr_rtn rg_pin rc_out bbm_rdy tx_gate params: RU6=25 RBBM=100k RDIS=100 CBBM=100n VTP=1.95 VTN=1.05 VTH_Q=0.65
Ru6 rg_src rg_pin {RU6}
Rbbm rg_pin rc_out {RBBM}
Cbbm rc_out 0 {CBBM}
Rdis rg_pin bbm_dis {RDIS}
D1 rc_out bbm_dis BAT54_FAST
D2 rg_pin vcc BAT54_FAST
* Q_BBM Si2302CDS: gate=ssr_rtn, drain=rc_out, source=0
BQbbm rc_out 0 I={v(rc_out)*13*min(max((v(ssr_rtn)-VTH_Q)/0.35,0),1)}
* U_BBM SN74LVC1G17 Schmitt buffer + RC memoryless hysteresis approximation
Rdrv1 bbm_drv 0 1G
B_SCH bbm_rdy 0 V={v(vcc)*0.5*(1+tanh((v(rc_out) - (VTP - (VTP-VTN)*u(v(bbm_rdy)-v(vcc)*0.5)))/0.02))}
Rbbm_rdy bbm_rdy 0 1meg
B_AND tx_gate 0 V={v(vcc)*u(v(bbm_rdy)-v(vcc)*0.5)*u(v(tx_en)-v(vcc)*0.5)}
Rtxg tx_gate 0 1meg
.ends BBM_CHAN

* Case 1 & 3: Fast entry corner (VDD=3.6V, R=99k, C=80nF, VT+=1.54V, RU6=25R) & Exit @ t=12ms
V36_f v36_f 0 3.6
Vrg_f rg_f_src 0 PULSE(0 3.6 1m 5n 5n 11m 30m)
Vtxen_f txen_f 0 3.6
Vssr_f ssr_f 0 0
XBBM_F rg_f_src v36_f txen_f ssr_f rg_f rc_f rdy_f txg_f BBM_CHAN RU6=25 RBBM=99k RDIS=99 CBBM=80n VTP=1.54 VTN=0.76 VTH_Q=0.65

* Case 2: Slow entry corner (VDD=3.0V, R=101k, C=115nF, VT+=2.04V, RU6=40R)
V30_s v30_s 0 3.0
Vrg_s rg_s_src 0 PULSE(0 3.0 1m 10n 10n 22m 30m)
Vtxen_s txen_s 0 3.0
Vssr_s ssr_s 0 0
XBBM_S rg_s_src v30_s txen_s ssr_s rg_s rc_s rdy_s txg_s BBM_CHAN RU6=40 RBBM=101k RDIS=101 CBBM=115n VTP=2.04 VTN=1.05 VTH_Q=0.65

* Case 3b: Worst U6.7 discharge spike stress (VDD=3.6V, max C_BBM=115nF, min R_BBM_DIS=99R, fast 25R driver)
V36_d v36_d 0 3.6
Vrg_d rg_d_src 0 PULSE(0 3.6 1m 5n 5n 15m 30m)
Vtxen_d txen_d 0 3.6
Vssr_d ssr_d 0 0
XBBM_D rg_d_src v36_d txen_d ssr_d rg_d rc_d rdy_d txg_d BBM_CHAN RU6=25 RBBM=99k RDIS=99 CBBM=115n VTP=1.54 VTN=0.76 VTH_Q=0.65

* Case 4: Q3 SSR_RTN collapse (t=10..15ms) and recovery (t=15..28ms) with BOTH RELAY_CMD & TX_ENABLE held HIGH
V33_q v33_q 0 3.3
Vrg_q rg_q_src 0 3.3
Vtxen_q txen_q 0 3.3
Rlk1 rg_q lk1_a 220
Dlk1 lk1_a ssr_q SSR_LED_NOM
Rlk1b rg_q lk1b_a 220
Dlk1b lk1b_a ssr_q SSR_LED_NOM
Vq3_ctrl q3c 0 PWL(0 3.3 9.99m 3.3 10m 0 14.99m 0 15m 3.3)
BQ3_sw ssr_q 0 I={v(ssr_q)*(13*u(v(q3c)-1.65) + 1e-9)}
XBBM_Q rg_q_src v33_q txen_q ssr_q rg_q rc_q rdy_q txg_q BBM_CHAN RU6=25 RBBM=100k RDIS=100 CBBM=100n VTP=1.75 VTN=0.95 VTH_Q=0.90

.tran 2u 28m
.meas tran bbm_fast_entry_s TRIG v(rg_f_src) VAL=1.8 RISE=1 TARG v(txg_f) VAL=1.8 RISE=1
.meas tran bbm_slow_entry_s TRIG v(rg_s_src) VAL=1.5 RISE=1 TARG v(txg_s) VAL=1.5 RISE=1
.meas tran bbm_exit_drop_s TRIG v(rg_f_src) VAL=1.8 FALL=1 TARG v(txg_f) VAL=1.8 FALL=1
.meas tran bbm_u67_dis_peak_a MAX par('abs(i(Vrg_d))') FROM=15.9m TO=17m
.meas tran bbm_q3_drop_v MIN v(rc_q) FROM=14m TO=14.99m
.meas tran bbm_q3_recov_delay_s TRIG v(q3c) VAL=1.65 RISE=1 TARG v(txg_q) VAL=1.65 RISE=1
.end
"""
    _, bbm_m = _run_ngspice_deck(
        bbm_deck,
        ["bbm_fast_entry_s", "bbm_slow_entry_s", "bbm_exit_drop_s", "bbm_u67_dis_peak_a", "bbm_q3_drop_v", "bbm_q3_recov_delay_s"],
        timeout=120,
    )
    k1_max_open_ms = 3.00
    k2_max_close_ms = 3.00
    fast_delay_ms = bbm_m["bbm_fast_entry_s"] * 1e3
    slow_total_ms = bbm_m["bbm_slow_entry_s"] * 1e3 + k2_max_close_ms + 1.0  # BBM + K2 max close + 1ms feedback stable
    exit_drop_us = bbm_m["bbm_exit_drop_s"] * 1e6
    u67_dis_peak_ma = bbm_m["bbm_u67_dis_peak_a"] * 1e3
    q3_recov_ms = bbm_m["bbm_q3_recov_delay_s"] * 1e3

    bit_us = 104.167
    has_bbm_hw = True if design is None else (
        set(design.nets.get("BBM_READY", [])) == {("U_BBM", "4"), ("U6", "6")}
        and {"R_BBM_DIS", "K1B", "K2B"} <= set(design.components)
        and set(design.nets.get("BBM_DIS", [])) == {("R_BBM_DIS", "2"), ("D_BBM", "3")}
    )
    checks = [
        _rec("K1 NC (20R typ) pass-through VOH into 4.7k load", meas["pass_typ_voh"], "V", ">= 3.0 V", meas["pass_typ_voh"] >= 3.0),
        _rec("K1 NC (35R max) pass-through VOH into 1k worst load", meas["pass_1k_max_voh"], "V", ">= 2.8 V (above 2.0V CMOS VIH)", meas["pass_1k_max_voh"] >= 2.8),
        _rec("K1 pass-through 10-90% rise time", meas["pass_typ_rise_s"] * 1e6, "us", f"< 5.0 us (< 5% of {bit_us:.1f} us bit)", meas["pass_typ_rise_s"] * 1e6 < 5.0),
        _rec("TX inject (U7+R6 100R+K2) VOH into 4.7k", meas["tx_voh"], "V", ">= 3.0 V", meas["tx_voh"] >= 3.0),
        _rec("TX inject 10-90% rise time", meas["tx_rise_s"] * 1e6, "us", f"< 5.0 us (< 5% of {bit_us:.1f} us bit)", meas["tx_rise_s"] * 1e6 < 5.0),
        _rec("Brief contention bound if forced (R6=100R)", meas["contend_i_a"] * 1e3, "mA", "<= 50.0 mA (safe inside U7/SSR limits)", meas["contend_i_a"] * 1e3 <= 50.0),
        _rec("Hardware BBM entry delay (fast corner vs 3.0ms K1 max T_off)", fast_delay_ms, "ms", f">= 3.5 ms (> {k1_max_open_ms} ms K1 datasheet max Toff)", fast_delay_ms >= 3.5),
        _rec("Hardware BBM slow entry + 3ms K2 max + 1ms qualify vs 20ms deadline", slow_total_ms, "ms", "< 20.0 ms (photomos-bbm RELAY_FEEDBACK_DEADLINE_US)", slow_total_ms < 20.0),
        _rec("Hardware BBM exit U6.7 peak discharge (R_BBM_DIS=100R)", u67_dis_peak_ma, "mA", "<= 35.0 mA (<< 50 mA 74LVC2G08 abs max)", u67_dis_peak_ma <= 35.0),
        _rec("Hardware BBM exit TX_GATE drop (R_BBM_DIS+D_BBM fast discharge)", exit_drop_us, "us", "< 40.0 us (<< K1 close)", exit_drop_us < 40.0),
        _rec("BBM Q_BBM reset voltage during Q3 SSR_RTN loss", bbm_m["bbm_q3_drop_v"], "V", "< 0.15 V (discharged cleanly)", bbm_m["bbm_q3_drop_v"] < 0.15),
        _rec("BBM Q_BBM recovery delay when Q3 restores w/ requests HIGH", q3_recov_ms, "ms", ">= 3.5 ms (> 3.0 ms K1 max open)", q3_recov_ms >= 3.5),
        _rec("Dual-pole feedback + R_BBM_DIS + BBM_READY hardware netlist wired", 1.0 if has_bbm_hw else 0.0, "bool", "== 1.0", has_bbm_hw),
    ]
    return {"measures": {**{k: round(v, 7) for k, v in meas.items()}, **{k: round(v, 7) for k, v in bbm_m.items()}, "slow_total_ms": round(slow_total_ms, 4)}, "checks": checks}


def run_supervisor_vbus_uart_sim() -> dict[str, Any]:
    """Deck 5: TPS3700 window + R33 hysteresis, AO3400A VBUS_PRESENT_N, and 10k uart_taps."""
    # 5a. tread_permission.cir
    tread_deck = (REV_E_SIM / "decks" / "tread_permission.cir").read_text(encoding="utf-8")
    tread_deck, _ = re.subn(r"(?m)^\.include models/", f".include {REV_E_MODELS}/", tread_deck)
    tread_lims = REV_E_ASSERTIONS["scenarios"]["tread_permission"]["assertions"]
    _, tread_m = _run_ngspice_deck(tread_deck, list(tread_lims))

    # 5b. vbus_present.cir updated cleanly (distinct model & subckt names) for AO3400A Q2 Vth (0.65..1.45 V)
    vbus_deck = (REV_E_SIM / "decks" / "vbus_present.cir").read_text(encoding="utf-8")
    vbus_deck, n_inc = re.subn(
        r"(?m)^\.include models/behavioral\.inc$",
        f".include {REV_E_MODELS}/behavioral.inc\n"
        ".model PROD_Q2_LO SW(Ron=0.05 Roff=1e12 Vt=0.65 Vh=0.02)\n"
        ".model PROD_Q2_HI SW(Ron=0.05 Roff=1e12 Vt=1.45 Vh=0.02)\n"
        ".subckt PROD_VBUS_DET_LO gate rail out\n"
        "RPULL rail out 10k\n"
        "SDET out 0 gate 0 PROD_Q2_LO\n"
        ".ends PROD_VBUS_DET_LO\n"
        ".subckt PROD_VBUS_DET_HI gate rail out\n"
        "RPULL rail out 10k\n"
        "SDET out 0 gate 0 PROD_Q2_HI\n"
        ".ends PROD_VBUS_DET_HI",
        vbus_deck,
    )
    assert n_inc == 1
    vbus_deck = re.sub(r"\bESP_VBUS_DETECTOR_2V5\b", "PROD_VBUS_DET_HI", vbus_deck)
    vbus_deck = re.sub(r"\bESP_VBUS_DETECTOR\b", "PROD_VBUS_DET_LO", vbus_deck)
    vbus_lims = REV_E_ASSERTIONS["scenarios"]["vbus_present"]["assertions"]
    _, vbus_m = _run_ngspice_deck(vbus_deck, list(vbus_lims))

    # 5c. uart_taps.cir
    uart_deck = (REV_E_SIM / "decks" / "uart_taps.cir").read_text(encoding="utf-8")
    uart_deck, _ = re.subn(r"(?m)^\.include models/", f".include {REV_E_MODELS}/", uart_deck)
    uart_lims = REV_E_ASSERTIONS["scenarios"]["uart_taps"]["assertions"]
    _, uart_m = _run_ngspice_deck(uart_deck, list(uart_lims))

    # 5d. TPS3700 UV closed-loop hysteresis with R33 = 1 MOhm (UV_SENSE <-> TREAD_OK) + H1 VIN-collapse check
    # Because U4.5 is powered from +3V3 (3.3V > 1.8V min), U4 stays actively biased to VIN=0.00V!
    r33_deck = """* TPS3700 UV hysteresis with R33 = 1 MOhm + VIN-collapse-while-+3V3-alive (H1)
VRAMP vin_h 0 PWL(0 0 12m 12 14m 12 26m 0 28m 0)
V3V3 v3v3 0 3.3
R17 vin_h uvs 150k
R18 uvs 0 10k
C18 uvs 0 1n
R21 v3v3 tread_ok 10k
R22 tread_ok 0 100k
R33 uvs tread_ok 1000k
* Open-drain active whenever VDD (+3V3) >= 1.8 V and UVS < 0.400 V
B_OD tread_ok 0 I = ((v(v3v3) >= 1.8) && (v(uvs) < 0.400)) ? (v(tread_ok) / 25.0) : 0
.tran 20u 28m
.meas tran uv_hyst_rise_v FIND v(vin_h) WHEN v(tread_ok)=1.5 RISE=1
.meas tran uv_hyst_fall_v FIND v(vin_h) WHEN v(tread_ok)=1.5 FALL=1
.meas tran tread_vin0_max_v MAX v(tread_ok) FROM=26.5m TO=28m
.end
"""
    _, r33_m = _run_ngspice_deck(r33_deck, ["uv_hyst_rise_v", "uv_hyst_fall_v", "tread_vin0_max_v"])
    uv_hyst_v = r33_m["uv_hyst_rise_v"] - r33_m["uv_hyst_fall_v"]

    # 5e. AO3400A Q2 gate VBUS hot-plug cable inductive ringing peak
    q2_deck = """* AO3400A Q2 VBUS gate hot-plug overshoot (200 nH cable, 0.5R, C11=100 nF, R29=10k)
VUSB usb 0 PULSE(0 5.5 1u 100n 100n 100u 200u)
RS usb n1 0.5
LCBL n1 vbus 200n
C11 vbus 0 100n
R29 vbus 0 10k
CGATE vbus 0 1n
.tran 5n 20u
.meas tran q2_vgs_peak_v MAX v(vbus)
.end
"""
    _, q2_m = _run_ngspice_deck(q2_deck, ["q2_vgs_peak_v"])

    checks = [
        _rec("TPS3700 UV rising window (150k/10k, no R33)", tread_m["uv_rise_low_v"], "V (min)", ">= 5.8 V (Rev E band 6.1..6.7V)", tread_m["uv_rise_low_v"] >= 5.8),
        _rec("TPS3700 UV falling window", tread_m["uv_fall_high_v"], "V (max)", "<= 6.6 V (Rev E assertions.json max)", tread_m["uv_fall_high_v"] <= 6.6),
        _rec("TPS3700 + R33 (1M) UV hysteresis band", uv_hyst_v, "V", "0.25 .. 0.85 V positive hysteresis", 0.25 <= uv_hyst_v <= 0.85),
        _rec("TPS3700 U4.5=+3V3 active TREAD_OK LOW at VIN=0V (no sub-POR float)", r33_m["tread_vin0_max_v"], "V", "< 0.10 V (U4 biased from +3V3)", r33_m["tread_vin0_max_v"] < 0.10),
        _rec("TPS3700 OV rising window (255k/10k)", tread_m["ov_rise_low_v"], "V (min)", ">= 9.9 V (Rev E assertions.json min)", tread_m["ov_rise_low_v"] >= 9.9),
        _rec("TPS3700 OV fault disable delay (incl. 18us prop)", tread_m["ov_disable_s"] * 1e6, "us", "<= 45 us (Rev E assertions.json max)", tread_m["ov_disable_s"] * 1e6 <= 45.0),
        _rec("AO3400A Q2 VBUS_PRESENT_N hot-plug assert (worst)", vbus_m["hotplug_worst_to_low_s"] * 1e6, "us", "<= 100 us", vbus_m["hotplug_worst_to_low_s"] * 1e6 <= 100.0),
        _rec("AO3400A Q2 VBUS_PRESENT_N unplug release (worst VT=0.65V)", vbus_m["unplug_worst_indication_s"] * 1e3, "ms", "<= 3.0 ms", vbus_m["unplug_worst_indication_s"] * 1e3 <= 3.0),
        _rec("AO3400A Q2 gate VBUS hot-plug transient peak", q2_m["q2_vgs_peak_v"], "V", "<= 9.0 V (AO3400A Vgs_max = +-12 V)", q2_m["q2_vgs_peak_v"] <= 9.0),
        _rec("Q2 VBUS -> dead +3V3 back-powering", vbus_m["vbus_to_dead_rail_peak_a"], "A", "== 0.0 A (isolated gate)", abs(vbus_m["vbus_to_dead_rail_peak_a"]) < 1e-9),
        _rec("UART 10k tap 10-90% rise time (50 pF)", uart_m["tap_rise_10_90_s"] * 1e6, "us", "<= 2.0 us", uart_m["tap_rise_10_90_s"] * 1e6 <= 2.0),
        _rec("UART dual-tap dead-board injection", uart_m["two_tap_dead_rail_injection_a"] * 1e3, "mA", "< 0.6 mA total", uart_m["two_tap_dead_rail_injection_a"] * 1e3 < 0.6),
    ]
    return {
        "tread_permission": tread_m,
        "r33_hysteresis": {**r33_m, "uv_hyst_v": round(uv_hyst_v, 4)},
        "vbus_present_ao3400a": vbus_m,
        "q2_gate_transient": q2_m,
        "uart_taps": uart_m,
        "checks": checks,
    }


def run_all(*, write_report: bool = True) -> dict[str, Any]:
    """Run all 5 ngspice verification suites and return structured summary."""
    design = bh.build_usbc_horiz_prod_design(use_compact_inductor=False)
    buck = run_buck_sim(design)
    hotplug = run_hotplug_sim(buck)
    photomos_liveness = run_photomos_liveness_sim()
    photomos_bus = run_photomos_bus_sim(design)
    sup_vbus_uart = run_supervisor_vbus_uart_sim()

    all_checks = (
        buck["checks"]
        + hotplug["checks"]
        + photomos_liveness["checks"]
        + photomos_bus["checks"]
        + sup_vbus_uart["checks"]
    )
    fails = [c for c in all_checks if c["status"] == "FAIL"]
    warns = [c for c in all_checks if c["status"] == "WARN"]
    passes = [c for c in all_checks if c["status"] == "PASS"]

    report = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "board_id": "usbc_horiz_52x26_prod",
        "mcu": {"ref": "U1", "value": design.components["U1"][0], "lcsc": design.components["U1"][3]},
        "d1": {"ref": "D1", "value": design.components["D1"][0], "lcsc": design.components["D1"][3]},
        "f1": {"ref": "F1", "value": design.components["F1"][0], "lcsc": design.components["F1"][3]},
        "summary": {
            "total_checks": len(all_checks),
            "passed": len(passes),
            "warnings": len(warns),
            "failed": len(fails),
            "overall_status": "FAIL" if fails else ("PASS_WITH_WARNINGS" if warns else "PASS"),
        },
        "decks": {
            "1_buck_averaged": buck,
            "2_hotplug_ringing": hotplug,
            "3_photomos_ssr_liveness": photomos_liveness,
            "4_photomos_bus_signal": photomos_bus,
            "5_supervisor_vbus_uart": sup_vbus_uart,
        },
        "warnings": warns,
        "failures": fails,
    }
    if write_report:
        PROD_DIR.mkdir(parents=True, exist_ok=True)
        SPICE_REPORT_JSON.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Run 5-deck ngspice SPICE verification for usbc_horiz_52x26_prod")
    ap.add_argument("--json", action="store_true", help="Print full JSON report")
    ap.add_argument("--no-write", action="store_true", help="Do not overwrite spice_report.json")
    args = ap.parse_args()

    report = run_all(write_report=not args.no_write)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        s = report["summary"]
        print(
            f"SPICE verification ({report['board_id']}, U1={report['mcu']['value']}): "
            f"{s['overall_status']} ({s['passed']} PASS, {s['warnings']} WARN, {s['failed']} FAIL)"
        )
        for deck_name, deck_data in report["decks"].items():
            print(f"\n[{deck_name}]")
            for c in deck_data["checks"]:
                print(f"  {c['status']:5s} {c['name']}: {c['value']} {c['unit']}  (limit: {c['limit']})")
    return 1 if report["summary"]["failed"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
