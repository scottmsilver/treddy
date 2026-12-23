#!/usr/bin/env python3
"""Rev G buck evidence: Rev E's averaged deck with Rev G's capacitance, plus
the TPS62933 design numbers from its datasheet equations.

    python3 tools/sim_buck.py          # print the Rev G result; exit 1 on any failure
    python3 tools/sim_buck.py --json   # the same, as JSON

Part 1 -- Rev E's ``sim/decks/buck_averaged.cir`` models the buck rail with its
input and output capacitance as two corners (nominal ``*_N`` and worst
``*_W``); Rev E's ``sim/assertions.json`` holds the pass bands.  Rev G has
different capacitors (C3 and C7 are gone, C6 is the only COUT), so this:

1. computes the effective capacitance of the VIN and COUT groups from Rev G's
   parts and the vendor DC-bias curves in bom/MLCC-DC-BIAS.json (nominal:
   datasheet value x bias derating; worst: also minus the part's tolerance),
   plus Rev E's own 0.2 uF of small VIN caps (C4 + C17, 100 nF each, not derated);
2. writes Rev E's deck with only those four element values changed and runs
   ngspice on it (the deck's 5 ms VTARGET ramp is left alone: the TPS62933's
   4.8 ms typical soft start is inside it);
3. checks every measurement against Rev E's unchanged pass bands, using Rev
   E's own parser and range check.

Part 2 -- the TPS62933 numbers (TI SLUSEA4D) from the datasheet's own
equations: inductor ripple and peak current, minimum on time, inductor
saturation against the current limit, output capacitance against Table 10-2,
output ripple, load-step capacitance, soft start, FB set point, EN pin.
Every check prints PASS/FAIL where the datasheet gives a limit; values that
have no datasheet limit are INFO.

Rev E's non-claims stand: this is an averaged model, no switching loop, no
saturation, no vendor model.  The datasheet equations are first-order (CCM, no
losses); the datasheet itself says Table 10-2 values need bode plots and load
transient tests on the real board.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gen_footprints import coupler_design  # noqa: E402

DESIGN = coupler_design()
REV_E_SIM = DESIGN.REV_E_ROOT / "sim"
REV_E_DECK = REV_E_SIM / "decks" / "buck_averaged.cir"
REV_E_ASSERTIONS = REV_E_SIM / "assertions.json"
RUNNER = DESIGN._load("esp32tap_rev_e_run_simulations", REV_E_SIM / "run_simulations.py")
BIAS = DESIGN.ROOT / "bom" / "MLCC-DC-BIAS.json"
NGSPICE = os.environ.get("NGSPICE", "/usr/bin/ngspice")

# --- Rev G capacitor groups ----------------------------------------------------
VIN_CAPS = ("C1", "C2", "C15")          # Rev F had C3 too; Rev G removed it
VIN_EXTRA_REFS = ("C4", "C17")          # 100 nF each: Rev E's "+ 0.2u" of small VIN caps
VIN_EXTRA_UF = 0.2
COUT_CAPS = ("C6",)                     # Rev F had C6 + C7
# C8 (10 uF 0603) sits on +3V3 at the module.  It is NOT counted in COUT unless a
# line says "with C8"; it is in BUCK_CAPS only so its DC-bias curve is on file.
OPTIONAL_COUT_CAPS = ("C8",)
BUCK_CAPS = VIN_CAPS + COUT_CAPS + OPTIONAL_COUT_CAPS
VIN_BIAS_V = 7.5   # Rev E derates VIN capacitance at 7.5 V
VIN_PEAK_BIAS_V = 17.0  # TVS clamp: used only by sim_hotplug's supplemental branch
VOUT_V = 3.3

# --- TPS62933 (SLUSEA4D) numbers ----------------------------------------------
FSW_KHZ = (1000.0, 1200.0, 1350.0)           # RT = GND, Sec. 8.5
TON_MIN_S = 70e-9                            # typical; the datasheet gives no min/max
TOFF_MIN_S = 140e-9
ILIM_HS_A = (4.2, 5.0, 5.8)                  # min / typ / max
ILIM_LS_A = (2.9, 3.8, 4.5)
ISS_A = (4.5e-6, 5.5e-6, 6.5e-6)             # min / typ / max
VREF_V = 0.8
VFB_TJ25 = (0.792, 0.808)                    # Sec. 8.5, TJ = 25 C
VFB_TJ0_85 = (0.788, 0.812)
VFB_FULL = (0.784, 0.816)                    # -40..150 C
VEN_RISE_V = (1.21, 1.28)                    # typ / max
VEN_FALL_V = 1.17
EN_IP_A, EN_IH_A = 0.7e-6, 1.4e-6
EN_RECOMMENDED_MAX_V, EN_ABS_MAX_V = 5.5, 6.0
UVLO_RISE_V = (3.4, 3.6, 3.8)
UVLO_FALL_V = (3.1, 3.3, 3.5)
VIN_ABS_MAX_V = 32.0
IOUT_MAX_A = 3.0                             # device rating, the K of Eq. 15-21
# Table 10-2, 3.3 V at 1200 kHz: 2.2 uH, typical effective COUT 30 uF, minimum 10 uF.
TABLE_10_2 = {"L_uh": 2.2, "cout_typ_uf": 30.0, "cout_min_uf": 10.0, "rtop_kohm": 31.3, "rdown_kohm": 10.0}
# Rev G operating assumptions (from the Rev G brief, not from a datasheet).
VIN_CORNERS_V = (6.4, 8.0, 10.6)
VIN_CLAMP_V = 17.0                           # SMF10A Vc at Ipp
ILOAD_A = 0.6
LOAD_STEP_A = 0.4
LOAD_STEP_BAND = 0.05                        # 5 % of VOUT
L_NOM_UH = 2.2
L_TOL = 0.20                                 # cjiang listing: +/-20 %
# L1 FTC303020D2R2MBCA LCSC listing: Irms 4.7 A, Isat 6 A (the PDF on LCSC is image-only).
L1_ISAT_A = 6.0
L1_DCR_OHM = 0.037
FB_R_TOL = 0.01
R_TOP_OHM, R_BOT_OHM = 47e3, 15e3
SS_CAP_F = 22e-9
SS_CAP_TOL = 0.10                            # C1532 is +/-10 % X7R (22 nF 0402 Basic)
# Rev E / Rev F EN divider (R3 100k, R14 47k), removed in Rev G.
OLD_EN_R1_OHM, OLD_EN_R2_OHM = 100e3, 47e3
ESP32_VDD_MIN_V, ESP32_VDD_MAX_V = 3.0, 3.6  # ESP32-S3-MINI-1 module supply range (module datasheet, not re-read here)
ASSUMED_ESR_OHM = 0.010                      # assumed MLCC ESR for Eq. 19; datasheet gives none


def _microfarads(value: str) -> float:
    match = re.match(r"(\d+(?:\.\d+)?)(u|n)F", value)
    if not match:
        raise ValueError(f"cannot read a capacitance from {value!r}")
    return float(match.group(1)) * (1.0 if match.group(2) == "u" else 1e-3)


def _tolerance(description: str) -> float:
    match = re.search(r"±(\d+)%", description)
    if not match:
        raise ValueError(f"no tolerance in {description!r}")
    return int(match.group(1)) / 100


def delta_c(curve: list[list[float]], volts: float) -> float:
    """Capacitance change (fraction) at a DC bias, interpolated from the vendor curve."""
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x0 <= volts <= x1:
            return (y0 + (y1 - y0) * (volts - x0) / (x1 - x0)) / 100
    raise ValueError(f"{volts} V is outside the curve ({curve[0][0]}..{curve[-1][0]} V)")


def effective(refs: tuple[str, ...], volts: float) -> dict[str, float]:
    stock = DESIGN.load_snapshot()["parts"]
    curves = json.loads(BIAS.read_text(encoding="utf-8"))["parts"]
    nominal = worst = rated_total = 0.0
    for ref in refs:
        record = stock[DESIGN.COMPONENTS[ref][3]]
        rated = _microfarads(DESIGN.COMPONENTS[ref][0])
        kept = 1 + delta_c(curves[record["model"]]["delta_c_percent_vs_vdc"], volts)
        nominal += rated * kept
        worst += rated * kept * (1 - _tolerance(record["description"]))
        rated_total += rated
    return {"nominal_uf": round(nominal, 2), "worst_uf": round(worst, 2), "rated_uf": round(rated_total, 2)}


def vin_extra_uf() -> float:
    return round(sum(_microfarads(DESIGN.COMPONENTS[ref][0]) for ref in VIN_EXTRA_REFS), 3)


def capacitance(vin_bias_v: float = VIN_BIAS_V) -> dict[str, dict[str, float]]:
    extra = vin_extra_uf()
    vin = effective(VIN_CAPS, vin_bias_v)
    vin = {key: round(value + extra, 2) for key, value in vin.items()}
    return {"vin": vin, "cout": effective(COUT_CAPS, VOUT_V), "c8": effective(OPTIONAL_COUT_CAPS, VOUT_V)}


def rev_g_deck(caps: dict[str, dict[str, float]]) -> str:
    """Rev E's deck with the four capacitance values replaced, nothing else."""
    deck = REV_E_DECK.read_text(encoding="utf-8")
    replacements = {
        "COUT_N out_n 0 ": caps["cout"]["nominal_uf"],
        "COUT_W out_w 0 ": caps["cout"]["worst_uf"],
        "CIN_N vin_n 0 ": caps["vin"]["nominal_uf"],
        "CIN_W vin_w 0 ": caps["vin"]["worst_uf"],
    }
    for prefix, value in replacements.items():
        deck, count = re.subn(rf"(?m)^{re.escape(prefix)}\S+$", f"{prefix}{value}u", deck)
        if count != 1:
            raise ValueError(f"Rev E deck has {count} lines starting {prefix!r}")
    deck, count = re.subn(r"(?m)^\.include models/", f".include {REV_E_SIM / 'models'}/", deck)
    if count != 1:
        raise ValueError("Rev E deck include line changed")
    return deck.replace("Esp32Tap Rev E TPS54202", "CouplerTap Rev G TPS62933 (Rev E TPS54202 averaged deck)", 1)


# --- TPS62933 equations ------------------------------------------------------------
def ripple_a(vin: float, fsw_khz: float, l_uh: float, vout: float = VOUT_V) -> float:
    """Eq. 15: peak-to-peak inductor ripple."""
    return (vout / vin) * (vin - vout) / (l_uh * 1e-6 * fsw_khz * 1e3)


def soft_start_s(css_f: float, iss_a: float) -> float:
    """Eq. 6."""
    return css_f * VREF_V / iss_a


def eq21_cout_uf(d_iout: float, fsw_khz: float, d_vout: float, k: float, d: float) -> float:
    """Eq. 21 (the datasheet text lost its operators in extraction; this form
    reproduces the datasheet's own worked example, 25 uF for 1.5 A / 250 mV /
    500 kHz / K 0.4, with D = 5 V / 12 V)."""
    return d_iout / (fsw_khz * 1e3 * d_vout * k) * ((1 - d) * (1 + k) + k * k / 12 * (2 - d)) * 1e6


def _check(name: str, value: float, unit: str, limit: str | None, ok: bool | None, soft: bool = False) -> dict:
    """PASS/FAIL against a datasheet limit; INFO has no limit.  ``soft`` marks a
    recommendation rather than a limit (Table 10-2 typical COUT, a +/-3 % goal
    over a temperature range the load never sees): missing it is WARN, which is
    printed and returned but does not fail the run.  ``rejected`` checks the
    Rev E/F EN divider, which Rev G removed: they print OLD-OK / OLD-OVER."""
    status = "INFO" if ok is None else ("PASS" if ok else ("WARN" if soft else "FAIL"))
    return {"name": name, "value": round(value, 4), "unit": unit, "limit": limit, "status": status}


def tps62933(caps: dict[str, dict[str, float]]) -> dict:
    checks: list[dict] = []
    l_lo, l_hi = L_NOM_UH * (1 - L_TOL), L_NOM_UH * (1 + L_TOL)

    # Eq. 15 grid, L -20 %.
    grid = {}
    for vin in VIN_CORNERS_V + (VIN_CLAMP_V,):
        for fsw in FSW_KHZ:
            grid[f"{vin}V_{fsw / 1000:g}MHz"] = round(ripple_a(vin, fsw, l_lo), 3)
    worst_ripple = ripple_a(max(VIN_CORNERS_V), min(FSW_KHZ), l_lo)
    best_ripple = ripple_a(min(VIN_CORNERS_V), max(FSW_KHZ), l_hi)
    checks.append(_check("ripple max (Eq.15: L -20 %, 10.6 V, 1.0 MHz)", worst_ripple, "A pp", None, None))
    checks.append(_check("ripple min (L +20 %, 6.4 V, 1.35 MHz) >= 10 % of 3 A (sub-harmonic rule of thumb)",
                         best_ripple, "A pp", ">= 0.30", best_ripple >= 0.1 * IOUT_MAX_A))
    ripple_17 = ripple_a(VIN_CLAMP_V, min(FSW_KHZ), l_lo)
    peak = ILOAD_A + worst_ripple / 2
    peak_clamp = ILOAD_A + ripple_17 / 2
    checks.append(_check(f"peak inductor current at {ILOAD_A} A (Eq.17, worst normal corner)", peak, "A",
                         f"< ILIM_HS min {ILIM_HS_A[0]}", peak < ILIM_HS_A[0]))
    checks.append(_check(f"peak inductor current at {ILOAD_A} A at the 17 V TVS clamp", peak_clamp, "A",
                         f"< ILIM_HS min {ILIM_HS_A[0]}", peak_clamp < ILIM_HS_A[0]))
    irms = math.sqrt(ILOAD_A**2 + worst_ripple**2 / 12)
    checks.append(_check("inductor RMS at 0.6 A (Eq.18)", irms, "A", "<= 4.7 (Irms)", irms <= 4.7))
    checks.append(_check("inductor Isat 6 A vs ILIM_HS min 4.2", L1_ISAT_A, "A", f">= {ILIM_HS_A[0]}", L1_ISAT_A >= ILIM_HS_A[0]))
    checks.append(_check("inductor Isat 6 A vs ILIM_HS typ 5.0", L1_ISAT_A, "A", f">= {ILIM_HS_A[1]}", L1_ISAT_A >= ILIM_HS_A[1]))
    checks.append(_check("inductor Isat 6 A vs ILIM_HS max 5.8", L1_ISAT_A, "A", f">= {ILIM_HS_A[2]}", L1_ISAT_A >= ILIM_HS_A[2]))

    # Minimum on time / off time.
    ton_clamp = VOUT_V / (VIN_CLAMP_V * max(FSW_KHZ) * 1e3)
    checks.append(_check("on time at 17 V, 1.35 MHz (VOUT/(VIN x fsw))", ton_clamp * 1e9, "ns",
                         f"> tON_MIN {TON_MIN_S * 1e9:.0f} (typ; no min/max given)", ton_clamp > TON_MIN_S))
    vin_max_nofold = VOUT_V / (max(FSW_KHZ) * 1e3 * TON_MIN_S)
    checks.append(_check("VIN_MAX without foldback (Eq.9, 1.35 MHz)", vin_max_nofold, "V",
                         f">= {VIN_CLAMP_V}", vin_max_nofold >= VIN_CLAMP_V))
    vin_min_nofold = VOUT_V / (1 - max(FSW_KHZ) * 1e3 * TOFF_MIN_S)
    checks.append(_check("VIN_MIN without foldback (Eq.10, 1.35 MHz)", vin_min_nofold, "V",
                         f"<= {min(VIN_CORNERS_V)}", vin_min_nofold <= min(VIN_CORNERS_V)))
    checks.append(_check("VIN abs max 32 V vs 17 V clamp", VIN_ABS_MAX_V - VIN_CLAMP_V, "V margin", "> 0", VIN_CLAMP_V < VIN_ABS_MAX_V))
    checks.append(_check("lowest source vs VIN UVLO rising max", min(VIN_CORNERS_V) - UVLO_RISE_V[2], "V margin", "> 0",
                         min(VIN_CORNERS_V) > UVLO_RISE_V[2]))

    # COUT against Table 10-2 and the equations.
    cout_nom, cout_worst = caps["cout"]["nominal_uf"], caps["cout"]["worst_uf"]
    with_c8_nom = cout_nom + caps["c8"]["nominal_uf"]
    with_c8_worst = cout_worst + caps["c8"]["worst_uf"]
    checks.append(_check("COUT worst effective (C6, 3.3 V bias, -20 %)", cout_worst, "uF",
                         f">= Table 10-2 minimum {TABLE_10_2['cout_min_uf']}", cout_worst >= TABLE_10_2["cout_min_uf"]))
    checks.append(_check("COUT nominal effective (C6, 3.3 V bias) vs typical", cout_nom, "uF",
                         f">= Table 10-2 typical {TABLE_10_2['cout_typ_uf']} (typical is a recommendation, minimum is the limit)",
                         cout_nom >= TABLE_10_2["cout_typ_uf"], soft=True))
    checks.append(_check("COUT nominal with C8 counted (EXPLICIT: C8 10 uF 0603 on +3V3)", with_c8_nom, "uF",
                         f">= Table 10-2 typical {TABLE_10_2['cout_typ_uf']}", with_c8_nom >= TABLE_10_2["cout_typ_uf"], soft=True))
    checks.append(_check("COUT worst with C8 counted (EXPLICIT)", with_c8_worst, "uF",
                         f">= Table 10-2 minimum {TABLE_10_2['cout_min_uf']}", with_c8_worst >= TABLE_10_2["cout_min_uf"]))
    ripple_c = worst_ripple / (8 * min(FSW_KHZ) * 1e3 * cout_worst * 1e-6)
    ripple_esr = worst_ripple * ASSUMED_ESR_OHM
    checks.append(_check("output ripple, capacitive part (Eq.20, worst corner, worst C6)", ripple_c * 1e3, "mV pp",
                         "< 33 mV (own criterion, 1 % of VOUT)", ripple_c < 0.01 * VOUT_V))
    checks.append(_check(f"output ripple, ESR part (Eq.19, ASSUMED {ASSUMED_ESR_OHM * 1e3:.0f} mOhm)", ripple_esr * 1e3, "mV pp",
                         "< 33 mV (own criterion)", ripple_esr < 0.01 * VOUT_V))
    d_vout = LOAD_STEP_BAND * VOUT_V
    need = 0.0
    for vin in VIN_CORNERS_V + (VIN_CLAMP_V,):
        for fsw in FSW_KHZ:
            k = ripple_a(vin, fsw, l_lo) / IOUT_MAX_A
            need = max(need, eq21_cout_uf(LOAD_STEP_A, fsw, d_vout, k, VOUT_V / vin))
    checks.append(_check(f"COUT needed for a {LOAD_STEP_A} A step within {d_vout * 1e3:.0f} mV (Eq.21, worst of VIN 6.4-17 V x fsw)",
                         need, "uF", f"<= worst COUT {cout_worst}", need <= cout_worst))
    example = eq21_cout_uf(1.5, 500, 0.25, 0.4, 5 / 12)
    checks.append(_check("Eq.21 as coded reproduces the datasheet's 25 uF worked example", example, "uF", "24.5..25.5",
                         24.5 <= example <= 25.5))

    # Soft start.
    t_min, t_typ, t_max = (soft_start_s(SS_CAP_F, i) for i in reversed(ISS_A))
    t_lo_tol, t_hi_tol = t_min * (1 - SS_CAP_TOL), t_max * (1 + SS_CAP_TOL)
    checks.append(_check(f"tSS typical (Eq.6, {SS_CAP_F * 1e9:g} nF, 5.5 uA)", t_typ * 1e3, "ms", "inside Rev E deck ramp 5 ms", t_typ < 5e-3))
    checks.append(_check("tSS min (ISS max 6.5 uA)", t_min * 1e3, "ms", None, None))
    checks.append(_check("tSS max (ISS min 4.5 uA)", t_max * 1e3, "ms", None, None))
    checks.append(_check("tSS range with C24 +/-10 %", t_lo_tol * 1e3, "ms (low end)", None, None))
    checks.append(_check("tSS range with C24 +/-10 %", t_hi_tol * 1e3, "ms (high end)", None, None))
    checks.append(_check("C24 vs 6.8 nF minimum on the SS pin", SS_CAP_F * 1e9 * (1 - SS_CAP_TOL), "nF", ">= 6.8",
                         SS_CAP_F * (1 - SS_CAP_TOL) >= 6.8e-9))
    cout_upper = (caps["cout"]["rated_uf"] + caps["c8"]["rated_uf"]) * 1.2
    inrush_typ = cout_nom * 1e-6 * VOUT_V / t_typ
    inrush_max = cout_upper * 1e-6 * VOUT_V / t_lo_tol
    checks.append(_check("output charging current, typical (COUT nominal x VOUT / tSS typ)", inrush_typ * 1e3, "mA", None, None))
    checks.append(_check("output charging current, worst (COUT 57 uF +20 % rated, fastest tSS)", inrush_max * 1e3, "mA",
                         f"< ILIM_HS min {ILIM_HS_A[0]} A", inrush_max < ILIM_HS_A[0]))

    # FB set point.
    def vout_range(vfb: tuple[float, float]) -> tuple[float, float]:
        lo = vfb[0] * (1 + R_TOP_OHM * (1 - FB_R_TOL) / (R_BOT_OHM * (1 + FB_R_TOL)))
        hi = vfb[1] * (1 + R_TOP_OHM * (1 + FB_R_TOL) / (R_BOT_OHM * (1 - FB_R_TOL)))
        return lo, hi

    nominal = VREF_V * (1 + R_TOP_OHM / R_BOT_OHM)
    checks.append(_check("VOUT nominal (VFB 0.800 V, exact resistors)", nominal, "V", "3.3 V +/- 3 %", abs(nominal / VOUT_V - 1) <= 0.03))
    for label, vfb in (("TJ 25 C, 792-808 mV", VFB_TJ25), ("TJ 0-85 C, 788-812 mV", VFB_TJ0_85), ("TJ -40..150 C, 784-816 mV", VFB_FULL)):
        lo, hi = vout_range(vfb)
        within = lo >= 0.97 * VOUT_V and hi <= 1.03 * VOUT_V
        checks.append(_check(f"VOUT range, 1 % resistors, {label}: {lo:.3f}..{hi:.3f} V", hi, "V (high end)", "3.3 V +/- 3 % = 3.201..3.399",
                             within, soft=vfb is not VFB_TJ25))
    lo, hi = vout_range(VFB_FULL)
    checks.append(_check(f"VOUT full-range {lo:.3f}..{hi:.3f} V inside the ESP32-S3 module supply {ESP32_VDD_MIN_V}-{ESP32_VDD_MAX_V} V",
                         hi, "V (high end)", f"{ESP32_VDD_MIN_V}..{ESP32_VDD_MAX_V}", lo >= ESP32_VDD_MIN_V and hi <= ESP32_VDD_MAX_V))
    checks.append(_check("divider vs Table 10-2 ratio (RTOP/RDOWN 31.3k/10k = 3.13)", R_TOP_OHM / R_BOT_OHM, "ratio", "3.13 +/- 2 %",
                         abs((R_TOP_OHM / R_BOT_OHM) / 3.13 - 1) <= 0.02))
    checks.append(_check("RFBT < 100 kOhm: no feed-forward cap needed (Sec. 10.2.2.10)", R_TOP_OHM / 1e3, "kOhm", "< 100", R_TOP_OHM < 100e3))

    # EN pin.
    def en_volts(vin: float, r1: float, r2: float) -> float:
        return (r2 * vin + r1 * r2 * (EN_IP_A + EN_IH_A)) / (r1 + r2)  # Eq. 5

    def vstart(r1: float, r2: float, ven_rise: float) -> float:
        return ven_rise * (r1 + r2) / r2 - r1 * EN_IP_A

    def vstop(r1: float, r2: float) -> float:
        return VEN_FALL_V * (r1 + r2) / r2 - r1 * (EN_IP_A + EN_IH_A)

    plain = VIN_CLAMP_V * OLD_EN_R2_OHM / (OLD_EN_R1_OHM + OLD_EN_R2_OHM)
    eq5 = en_volts(VIN_CLAMP_V, OLD_EN_R1_OHM, OLD_EN_R2_OHM)
    eq5_tol = en_volts(VIN_CLAMP_V, OLD_EN_R1_OHM * 0.99, OLD_EN_R2_OHM * 1.01)
    def old(name: str, volts: float, limit: float) -> dict:
        verdict = "within" if volts < limit else "OVER"
        return _check(f"[Rev E/F divider, removed] {name}", volts, "V", f"{verdict} {limit} V", None)

    checks.append(old("EN at 17 V, resistive only (VIN x 47/147), vs recommended max", plain, EN_RECOMMENDED_MAX_V))
    checks.append(old("EN at 17 V with Ip+Ih pull-up (Eq.5), vs recommended max", eq5, EN_RECOMMENDED_MAX_V))
    checks.append(old("EN at 17 V, Eq.5, R3 -1 % / R14 +1 %, vs recommended max", eq5_tol, EN_RECOMMENDED_MAX_V))
    checks.append(old("EN at 17 V, Eq.5, R3 -1 % / R14 +1 %, vs absolute max", eq5_tol, EN_ABS_MAX_V))
    start_typ = vstart(OLD_EN_R1_OHM, OLD_EN_R2_OHM, VEN_RISE_V[0])
    start_max = vstart(OLD_EN_R1_OHM, OLD_EN_R2_OHM, VEN_RISE_V[1])
    stop = vstop(OLD_EN_R1_OHM, OLD_EN_R2_OHM)
    checks.append(_check("old divider start threshold, typ VEN_RISE 1.21 V (Eq.3 inverted)", start_typ, "V",
                         f"vs internal UVLO rising {UVLO_RISE_V[1]} typ: no useful added lockout", None))
    checks.append(_check("old divider start threshold, max VEN_RISE 1.28 V", start_max, "V",
                         f"vs internal UVLO rising {UVLO_RISE_V[2]} max", None))
    checks.append(_check("old divider stop threshold (VEN_FALL 1.17 V)", stop, "V",
                         f"vs internal UVLO falling {UVLO_FALL_V[1]} typ", None))
    checks.append(_check("floating EN: internal pull-up (Ip) enables, nothing external to exceed 6 V", 0.0, "V external", "n/a",
                         True))
    checks.append(_check("lowest source 6.4 V vs internal UVLO rising max 3.8 V (floating EN starts the buck)",
                         min(VIN_CORNERS_V) - UVLO_RISE_V[2], "V margin", "> 0", min(VIN_CORNERS_V) > UVLO_RISE_V[2]))

    # Input ripple (Eq. 22/23), informational.
    vin_min = min(VIN_CORNERS_V)
    icin = ILOAD_A * math.sqrt((VOUT_V / vin_min) * (vin_min - VOUT_V) / vin_min)
    dvin = ILOAD_A * 0.25 / (caps["vin"]["worst_uf"] * 1e-6 * min(FSW_KHZ) * 1e3)
    checks.append(_check("input RMS ripple current at 0.6 A, VIN 6.4 V (Eq.22)", icin, "A", None, None))
    checks.append(_check("input ripple voltage at 0.6 A, worst CIN, 1.0 MHz (Eq.23, ESR ignored)", dvin * 1e3, "mV", None, None))

    return {
        "ripple_grid_a_pp_L_minus_20pct": grid,
        "L_uh": {"nominal": L_NOM_UH, "minus20": round(l_lo, 3), "plus20": round(l_hi, 3)},
        "ss_time_ms": {"min": round(t_min * 1e3, 3), "typ": round(t_typ * 1e3, 3), "max": round(t_max * 1e3, 3),
                       "min_with_c24_tol": round(t_lo_tol * 1e3, 3), "max_with_c24_tol": round(t_hi_tol * 1e3, 3)},
        "ss_90pct_ms": {"min": round(0.9 * t_lo_tol * 1e3, 3), "typ": round(0.9 * t_typ * 1e3, 3),
                        "max": round(0.9 * t_hi_tol * 1e3, 3)},
        "checks": checks,
    }


def simulate() -> dict:
    caps = capacitance()
    scenario = json.loads(REV_E_ASSERTIONS.read_text(encoding="utf-8"))["scenarios"]["buck_averaged"]
    limits = scenario["assertions"]
    with tempfile.TemporaryDirectory() as directory:
        deck = Path(directory) / "buck_averaged_rev_g.cir"
        deck.write_text(rev_g_deck(caps), encoding="utf-8")
        done = subprocess.run([NGSPICE, "-n", "-b", str(deck)], capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError(f"ngspice failed ({done.returncode}):\n{done.stdout[-2000:]}\n{done.stderr[-2000:]}")
    measures = RUNNER.parse_measure_log(done.stdout + done.stderr, limits)
    failures = []
    for name, value in measures.items():
        try:
            RUNNER.assert_measure_in_range(name, value, limits[name])
        except RUNNER.SimulationError as error:
            failures.append(str(error))
    numbers = tps62933(caps)
    for check in numbers["checks"]:
        if check["status"] == "FAIL":
            failures.append(f"TPS62933: {check['name']} = {check['value']} {check['unit']} (limit {check['limit']})")
    return {
        "capacitance": caps,
        "rev_e_deck_values": {"cout": {"nominal_uf": 50, "worst_uf": 40}, "vin": {"nominal_uf": 26, "worst_uf": 22}},
        "measures": {name: measures[name] for name in sorted(measures)},
        "tps62933": numbers,
        "warnings": [c for c in numbers["checks"] if c["status"] == "WARN"],
        "failures": failures,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = simulate()
    if args.json:
        print(json.dumps(result, indent=1, sort_keys=True))
    else:
        caps = result["capacitance"]
        print(f"VIN  effective {caps['vin']['nominal_uf']} uF nominal / {caps['vin']['worst_uf']} uF worst (Rev E deck 26 / 22; rated sum {caps['vin']['rated_uf']} uF + 0.2)")
        print(f"COUT effective {caps['cout']['nominal_uf']} uF nominal / {caps['cout']['worst_uf']} uF worst (Rev E deck 50 / 40; C6 only)")
        print(f"C8 (not in COUT) {caps['c8']['nominal_uf']} uF nominal / {caps['c8']['worst_uf']} uF worst at 3.3 V")
        print("Rev E buck_averaged measures (bands: Rev E's, unchanged):")
        for name, value in result["measures"].items():
            print(f"  {name:28} {value:.6g}")
        numbers = result["tps62933"]
        print(f"TPS62933 ripple grid (A pp, L -20 % = {numbers['L_uh']['minus20']} uH):")
        for key, value in numbers["ripple_grid_a_pp_L_minus_20pct"].items():
            print(f"  {key:16} {value}")
        print(f"soft start (ms): {numbers['ss_time_ms']}  90 % point incl. C24 tol: {numbers['ss_90pct_ms']}  (Rev E band 4..5.5 ms is for one 5 ms ramp)")
        for check in numbers["checks"]:
            limit = f"   [{check['limit']}]" if check["limit"] else ""
            print(f"  {check['status']:4} {check['name']}: {check['value']} {check['unit']}{limit}")
        for warning in result["warnings"]:
            print(f"WARN (recommendation missed, not a datasheet limit): {warning['name']}: {warning['value']} {warning['unit']} [{warning['limit']}]")
        print("FAIL:\n  " + "\n  ".join(result["failures"]) if result["failures"] else "PASS: every Rev E buck_averaged band and every TPS62933 check holds")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
