#!/usr/bin/env python3
"""Re-run Rev E's averaged buck deck with Rev F's derated capacitance.

    python3 tools/sim_buck.py          # print the Rev F result; exit 1 on any failure
    python3 tools/sim_buck.py --json   # the same, as JSON

Rev E's ``sim/decks/buck_averaged.cir`` models the TPS54202 rail with its
input and output capacitance as two corners (nominal ``*_N`` and worst
``*_W``), and Rev E's ``sim/assertions.json`` holds the pass bands.  Rev F
changed those capacitors (smaller X5R parts, C6/C7 47 uF 1206), so this:

1. computes the effective capacitance of Rev E's VIN and COUT groups from
   Rev F's parts and the vendor DC-bias curves in bom/MLCC-DC-BIAS.json
   (nominal: datasheet value x bias derating; worst: also minus the part's
   tolerance), plus Rev E's own 0.2 uF of small VIN caps;
2. writes Rev E's deck with only those four element values changed and runs
   ngspice on it;
3. checks every measurement against Rev E's unchanged pass bands, using Rev
   E's own parser and range check;
4. checks TPS54202 Eq. 14 (SLVSD26C Sec. 7.2.3.5.2): crossover f_o = 3.95 /
   (VOUT x COUT) must stay under 40 kHz at both corners.

Rev E's non-claims stand: no switching loop, no saturation, no vendor model.
"""

from __future__ import annotations

import argparse
import json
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

# Rev E's capacitor groups, from the deck's own ASSUMPTIONS block.
VIN_CAPS = ("C1", "C2", "C3", "C15")
VIN_EXTRA_UF = 0.2  # Rev E: "+ 0.2u" of small caps on VIN
COUT_CAPS = ("C6", "C7")
BUCK_CAPS = VIN_CAPS + COUT_CAPS
VIN_BIAS_V = 7.5  # Rev E derates VIN capacitance at 7.5 V
VOUT_V = 3.3
CROSSOVER_LIMIT_HZ = 40e3  # TPS54202 SLVSD26C Eq. 14 guidance
# TPS54202 high-side current limit, min / typ / max (SLVSD26C Sec. 5.5).  A
# shorted output or a start-up into the caps drives the inductor here.
TPS54202_ILIM_HS_A = (2.5, 3.2, 3.9)
# L1 FTC303020D100MBCA: Isat (30 % L drop) 3.8 A typ, 3.3 A min, from the
# YJYCOIN YSMC0320H-100MB datasheet row the LCSC listing (C7423323: 3.8 A,
# 135 mOhm, 2.5 A) matches; the cjiang PDF on LCSC is image-only.
L1_ISAT_A = {"typ": 3.8, "min": 3.3}
CROSSOVER_K = 3.95  # f_o = 3.95 / (VOUT x COUT)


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
    nominal = worst = 0.0
    for ref in refs:
        record = stock[DESIGN.COMPONENTS[ref][3]]
        rated = _microfarads(DESIGN.COMPONENTS[ref][0])
        kept = 1 + delta_c(curves[record["model"]]["delta_c_percent_vs_vdc"], volts)
        nominal += rated * kept
        worst += rated * kept * (1 - _tolerance(record["description"]))
    return {"nominal_uf": round(nominal, 2), "worst_uf": round(worst, 2)}


def capacitance() -> dict[str, dict[str, float]]:
    vin = effective(VIN_CAPS, VIN_BIAS_V)
    vin = {key: round(value + VIN_EXTRA_UF, 2) for key, value in vin.items()}
    return {"vin": vin, "cout": effective(COUT_CAPS, VOUT_V)}


def crossover_hz(cout_uf: float) -> float:
    return CROSSOVER_K / (VOUT_V * cout_uf * 1e-6)


def rev_f_deck(caps: dict[str, dict[str, float]]) -> str:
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
    return deck.replace("Esp32Tap Rev E TPS54202", "CouplerTap Rev F TPS54202", 1)


def simulate() -> dict:
    caps = capacitance()
    scenario = json.loads(REV_E_ASSERTIONS.read_text(encoding="utf-8"))["scenarios"]["buck_averaged"]
    limits = scenario["assertions"]
    with tempfile.TemporaryDirectory() as directory:
        deck = Path(directory) / "buck_averaged_rev_f.cir"
        deck.write_text(rev_f_deck(caps), encoding="utf-8")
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
    crossover = {corner: round(crossover_hz(caps["cout"][f"{corner}_uf"])) for corner in ("nominal", "worst")}
    for corner, hz in crossover.items():
        if hz >= CROSSOVER_LIMIT_HZ:
            failures.append(f"TPS54202 crossover at {corner} COUT is {hz} Hz, not under {CROSSOVER_LIMIT_HZ:.0f} Hz")
    return {
        "capacitance": caps,
        "rev_e_deck_values": {"cout": {"nominal_uf": 50, "worst_uf": 40}, "vin": {"nominal_uf": 26, "worst_uf": 22}},
        "crossover_hz": crossover,
        "measures": {name: measures[name] for name in sorted(measures)},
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
        print(f"VIN  effective {caps['vin']['nominal_uf']} uF nominal / {caps['vin']['worst_uf']} uF worst (Rev E deck 26 / 22)")
        print(f"COUT effective {caps['cout']['nominal_uf']} uF nominal / {caps['cout']['worst_uf']} uF worst (Rev E deck 50 / 40)")
        print(f"TPS54202 crossover estimate {result['crossover_hz']['nominal']} Hz nominal / {result['crossover_hz']['worst']} Hz worst (limit 40 kHz)")
        for name, value in result["measures"].items():
            print(f"  {name:28} {value:.6g}")
        print("FAIL:\n  " + "\n  ".join(result["failures"]) if result["failures"] else "PASS: every Rev E buck_averaged band holds")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
