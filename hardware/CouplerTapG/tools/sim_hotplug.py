#!/usr/bin/env python3
"""Rev G hot-plug ringing: Rev E's deck with Rev G's input capacitance and an SMF10A D3.

    python3 tools/sim_hotplug.py          # print the Rev G result; exit 1 on any failure
    python3 tools/sim_hotplug.py --json   # the same, as JSON

Rev E's ``sim/decks/hotplug_ringing.cir`` plugs a live 8 V / 9 V source through
cable inductance and resistance into F1, D1, D3 and the VIN capacitors, 44
branches.  Rev G keeps the deck's structure and every branch name (so Rev E's
``sim/assertions.json`` applies unchanged) and changes only element values:

* The VIN capacitance.  Branch names encode Rev E's value (``_c22``, ``_c26``,
  ``_c43p2``).  They keep their names and take Rev G's value, computed the same
  way (sim_buck.capacitance(): C1 + C2 + C15 at 7.5 V bias, +0.2 uF of C4/C17):
      _c22   -> Rev G worst derated      (DC bias at 7.5 V, minus tolerance)
      _c26   -> Rev G nominal derated    (DC bias at 7.5 V)
      _c43p2 -> Rev G nominal underated  (rated values, no bias, no tolerance)
* D3: Rev E's SMBJ10A models (``ESP_SMBJ10A`` 11.1 V, ``ESP_SMBJ10A_HIGH``
  12.3 V) become SMF10A models from its datasheet numbers: VBR 11.1 V min /
  12.3 V max at 1 mA, Vc 17.0 V at Ipp 11.8 A.  Rs of each corner is solved so
  the model clamps at 17.0 V at 11.8 A (checked by a DC run in this tool).
* D1 keeps ``ESP_SS34``.  DSK34 is the same 3 A / 40 V Schottky class; that is
  an ASSUMPTION, not a vendor model.

It then checks every measure against Rev E's band and against Rev G's tighter
limits (D3 peak current <= 11.8 A, D3 energy <= the 10/1000 us 200 W rating,
peak VIN <= 17 V and under every VIN-pin absolute maximum).  Three supplemental
branches, clones of the worst Rev E branches (named ``z1_``..``z3_``), probe two
things the deck's non-claims leave open: the low-VBR corner with the
high-VBR corner's low Rs (more current, conservative), and the VIN ceramic
capacitance at the 17 V clamp instead of 7.5 V.

Rev E's non-claims stand: ideal step source, assumed cable L / Rs, F1 held at
0.11 ohm, fixed capacitance, no buck start-up, no part-damage thresholds.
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
import sim_buck  # noqa: E402

DESIGN = sim_buck.DESIGN
REV_E_SIM = sim_buck.REV_E_SIM
REV_E_DECK = REV_E_SIM / "decks" / "hotplug_ringing.cir"
REV_E_ASSERTIONS = sim_buck.REV_E_ASSERTIONS
RUNNER = sim_buck.RUNNER
NGSPICE = sim_buck.NGSPICE

# SMF10A (C207254) datasheet numbers, as listed on the LCSC page: 10 V standoff,
# 11.8 A Ipp, 12.3 V (max) breakdown, 17 V Vc, 200 W at 10/1000 us.
VBR_MIN_V, VBR_MAX_V, IBV_A = 11.1, 12.3, 1e-3
VC_V, IPP_A = 17.0, 11.8
PPP_W = 200.0
PULSE_HALF_VALUE_S = 1000e-6                 # the "1000" of 10/1000 us
NBV = 1.0                                    # ngspice breakdown slope (default NBV)
VT_V = 0.025852
TPS62933_VIN_ABS_MAX_V, TPS3700_ABS_MAX_V, TPS70950_ABS_MAX_V, CAP_RATING_V = 32.0, 20.0, 30.0, 25.0
F1_MAX_V = 16.0
VIN_PIN_ABS_MAX_V = min(TPS62933_VIN_ABS_MAX_V, TPS3700_ABS_MAX_V, TPS70950_ABS_MAX_V, CAP_RATING_V)
D3_ENERGY_LIMIT_J = PPP_W * PULSE_HALF_VALUE_S / math.log(2)  # exponential 10/1000 us pulse: Ppp x tau
VIN_PEAK_LIMIT_V = 17.0

BRANCH = re.compile(r"^([hln])_v(\d)_l(\w+?)_r(\w+?)_c(22|26|43p2)$")
CAP_TAGS = {"22": "worst derated", "26": "nominal derated", "43p2": "nominal underated"}


def rs_for_corner(vbr: float) -> float:
    """Rs so that the breakdown diode clamps at VC_V at IPP_A (V = VBR + NBV*Vt*ln(I/Ibv) + I*Rs)."""
    return (VC_V - vbr - NBV * VT_V * math.log(IPP_A / IBV_A)) / IPP_A


def d3_models() -> dict[str, str]:
    rs_low, rs_high = rs_for_corner(VBR_MIN_V), rs_for_corner(VBR_MAX_V)
    base = "D(Is=1n N=1.1 Rs={rs:.4f} Cjo=1n Bv={bv} Ibv=1m Nbv=1)"
    return {
        # Rev E's two roles: low VBR bounds current/energy, high VBR bounds peak VIN.
        "COUP_SMF10A": ".model COUP_SMF10A " + base.format(rs=rs_low, bv=VBR_MIN_V),
        "COUP_SMF10A_HIGH": ".model COUP_SMF10A_HIGH " + base.format(rs=rs_high, bv=VBR_MAX_V),
        # Supplemental: low VBR with the lowest Rs of the two (the most current any corner can draw).
        "COUP_SMF10A_LOWRS": ".model COUP_SMF10A_LOWRS " + base.format(rs=rs_high, bv=VBR_MIN_V),
    }


def clamp_check() -> dict[str, float]:
    """DC run: each corner's model clamps VC_V at IPP_A (ngspice)."""
    models = d3_models()
    out = {}
    for name in models:
        deck = "\n".join([
            "D3 clamp calibration", models[name], f"I1 0 n DC {IPP_A}", f"D1 0 n {name}",
            ".control", "op", "print v(n)", ".endc", ".end",
        ])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clamp.cir"
            path.write_text(deck, encoding="utf-8")
            done = subprocess.run([NGSPICE, "-n", "-b", str(path)], capture_output=True, text=True, timeout=60)
        match = re.search(r"^n\s*=?\s*([-+0-9.eE]+)", done.stdout, re.M) or re.search(r"v\(n\)\s*=?\s*([-+0-9.eE]+)", done.stdout)
        if done.returncode != 0 or not match:
            raise RuntimeError(f"ngspice clamp calibration failed for {name}:\n{done.stdout[-1500:]}{done.stderr[-500:]}")
        out[name] = float(match.group(1))
    return out


def vin_caps() -> dict[str, float]:
    caps = sim_buck.capacitance()["vin"]
    return {"22": caps["worst_uf"], "26": caps["nominal_uf"], "43p2": caps["rated_uf"]}


def branch_names() -> list[str]:
    return re.findall(r"(?m)^\* ([hln]_v\d_\S+?):", REV_E_DECK.read_text(encoding="utf-8"))


def _clone(deck: str, original: str, tag: str, cap_uf: float | None, d3_model: str | None) -> tuple[str, str]:
    """Copy one branch's elements and .meas lines under a new name; returns (elements, measures)."""
    new = f"{tag}_{original}"
    elements = [line for line in deck.splitlines() if line[:1].isalpha() and original in line.split()[0]]
    measures = [line for line in deck.splitlines() if line.startswith(".meas") and f"tran {original}_" in line]
    if not elements or len(measures) < 3:
        raise ValueError(f"cannot find branch {original} to clone")
    elements = [line.replace(original, new) for line in elements]
    measures = [line.replace(original, new) for line in measures]
    if cap_uf is not None:
        elements = [re.sub(rf"^(C\S+ \S+ 0 )\S+$", rf"\g<1>{cap_uf}u", line) if line.startswith("C") else line for line in elements]
    if d3_model is not None:
        elements = [re.sub(r"COUP_SMF10A(_HIGH)?$", d3_model, line) for line in elements]
    comment = f"* {new}: supplemental clone of {original} (cap {cap_uf} uF, D3 {d3_model})"
    return "\n".join([comment] + elements) + "\n", "\n".join(measures) + "\n"


def rev_g_deck(extra: list[tuple[str, str, float | None, str | None]] = ()) -> str:
    """Rev E's deck with VIN capacitance and the D3 models replaced; ``extra`` adds clones."""
    deck = REV_E_DECK.read_text(encoding="utf-8")
    deck, count = re.subn(r"(?m)^\.include models/behavioral\.inc$", f".include {REV_E_SIM / 'models'}/behavioral.inc\n" + "\n".join(d3_models().values()), deck)
    if count != 1:
        raise ValueError("Rev E deck include line changed")
    caps = vin_caps()

    deck = re.sub(r"(?m)^(C[hln]_v\d_l\w+?_r\w+?_c(22|26|43p2) \S+ 0 )[\d.]+u$", lambda m: f"{m.group(1)}{caps[m.group(2)]}u", deck)
    names = branch_names()
    deck_caps = len(re.findall(r"(?m)^C[hln]_v\d_l\w+? \S+ 0 ", deck))
    if deck_caps != len(names):
        raise ValueError(f"{deck_caps} capacitor lines for {len(names)} branches")
    deck = re.sub(r"\bESP_SMBJ10A_HIGH\b", "COUP_SMF10A_HIGH", deck)
    deck = re.sub(r"\bESP_SMBJ10A\b(?!_)", "COUP_SMF10A", deck)
    if "SMBJ" in re.sub(r"(?m)^\*.*$", "", deck):
        raise ValueError("an SMBJ10A reference is left in the deck")
    elements, measures = "", ""
    for tag, original, cap_uf, d3_model in extra:
        element, measure = _clone(deck, original, tag, cap_uf, d3_model)
        elements += element + "\n"
        measures += measure
    if elements:
        deck, count = re.subn(r"(?m)^\.tran ", lambda m: elements + ".tran ", deck, count=1)
        deck, count = re.subn(r"(?m)^\.end$", lambda m: measures + "\n.end", deck, count=1)
    return deck.replace("Esp32Tap Rev E hot-plug ringing", "CouplerTap Rev G hot-plug ringing (Rev E deck)", 1)


def _run(deck_text: str, names: list[str]) -> dict[str, float]:
    with tempfile.TemporaryDirectory() as directory:
        deck = Path(directory) / "hotplug_ringing_rev_g.cir"
        deck.write_text(deck_text, encoding="utf-8")
        done = subprocess.run([NGSPICE, "-n", "-b", str(deck)], capture_output=True, text=True, timeout=900)
    if done.returncode != 0:
        raise RuntimeError(f"ngspice failed ({done.returncode}):\n{done.stdout[-2000:]}\n{done.stderr[-2000:]}")
    return RUNNER.parse_measure_log(done.stdout + done.stderr, names)


def _kind(measure: str) -> str:
    for kind in ("vin_peak_v", "d1_peak_a", "d1_rev_v", "d3_peak_a", "d3_energy_j"):
        if measure.endswith("_" + kind):
            return kind
    raise ValueError(measure)


def _worst(measures: dict[str, float], kind: str, groups: str) -> tuple[str, float]:
    pool = {name[:-len(kind) - 1]: value for name, value in measures.items()
            if name.endswith("_" + kind) and name[0] in groups and not name.startswith("z")}
    name = max(pool, key=pool.get)
    return name, pool[name]


def simulate() -> dict:
    limits = json.loads(REV_E_ASSERTIONS.read_text(encoding="utf-8"))["scenarios"]["hotplug_ringing"]["assertions"]
    clamp = clamp_check()
    failures: list[str] = []
    for name, volts in clamp.items():
        if abs(volts - VC_V) > 0.05 and name != "COUP_SMF10A_LOWRS":
            failures.append(f"{name} clamps {volts:.3f} V at {IPP_A} A, not {VC_V} V")

    measures = _run(rev_g_deck(), list(limits))
    # Rev E bands, with Rev E's own range check.
    for name, value in measures.items():
        try:
            RUNNER.assert_measure_in_range(name, value, limits[name])
        except RUNNER.SimulationError as error:
            failures.append(f"Rev E band: {error}")

    worst = {}
    for kind, groups in (("vin_peak_v", "hl"), ("d1_peak_a", "hln"), ("d1_rev_v", "hln"), ("d3_peak_a", "hl"), ("d3_energy_j", "hl")):
        name, value = _worst(measures, kind, groups)
        worst[kind] = {"branch": name, "value": value}
    n_name, n_value = _worst(measures, "vin_peak_v", "n")
    worst["vin_peak_v_no_d3"] = {"branch": n_name, "value": n_value}
    per_cap = {}
    for tag in CAP_TAGS:
        sel = {n: v for n, v in measures.items() if n.endswith(f"_c{tag}_vin_peak_v") and n[0] in "hl"}
        sel3 = {n: v for n, v in measures.items() if n.endswith(f"_c{tag}_d3_peak_a") and n[0] in "hl"}
        if sel:
            per_cap[tag] = {"vin_peak_v": max(sel.values()), "d3_peak_a": max(sel3.values()) if sel3 else None}

    # Rev G's tighter limits.
    def need(ok: bool, text: str) -> None:
        if not ok:
            failures.append(text)

    need(worst["vin_peak_v"]["value"] <= VIN_PEAK_LIMIT_V,
         f"peak VIN {worst['vin_peak_v']['value']:.3f} V ({worst['vin_peak_v']['branch']}) > {VIN_PEAK_LIMIT_V} V")
    need(worst["vin_peak_v"]["value"] < VIN_PIN_ABS_MAX_V,
         f"peak VIN {worst['vin_peak_v']['value']:.3f} V is not below the VIN-pin abs max {VIN_PIN_ABS_MAX_V} V")
    need(worst["vin_peak_v_no_d3"]["value"] < VIN_PIN_ABS_MAX_V,
         f"peak VIN without D3 {worst['vin_peak_v_no_d3']['value']:.3f} V is not below {VIN_PIN_ABS_MAX_V} V")
    need(worst["d3_peak_a"]["value"] <= IPP_A,
         f"D3 peak {worst['d3_peak_a']['value']:.3f} A ({worst['d3_peak_a']['branch']}) > SMF10A Ipp {IPP_A} A")
    need(worst["d3_energy_j"]["value"] <= D3_ENERGY_LIMIT_J,
         f"D3 energy {worst['d3_energy_j']['value']:.3e} J ({worst['d3_energy_j']['branch']}) > {D3_ENERGY_LIMIT_J:.4f} J")

    # Supplemental clones of the worst branches.
    d3_branch = worst["d3_peak_a"]["branch"]
    vin_branch = worst["vin_peak_v"]["branch"]
    caps17 = sim_buck.capacitance(sim_buck.VIN_PEAK_BIAS_V)["vin"]["worst_uf"]
    extra = [
        ("z1", d3_branch, None, "COUP_SMF10A_LOWRS"),
        ("z2", vin_branch, caps17, None),
        ("z3", d3_branch, caps17, "COUP_SMF10A_LOWRS"),
    ]
    names = [f"{t}_{o}_{k}" for t, o, _c, _m in extra for k in ("vin_peak_v", "d1_peak_a", "d1_rev_v")]
    # D3 clones measure d3 too when the original is an h/l branch.
    names += [f"{t}_{o}_{k}" for t, o, _c, _m in extra for k in ("d3_peak_a", "d3_energy_j")]
    supplemental_raw = _run(rev_g_deck(extra), list(limits) + names)
    supplemental = {}
    for tag, original, cap, model in extra:
        row = {k: supplemental_raw[f"{tag}_{original}_{k}"] for k in ("vin_peak_v", "d1_peak_a", "d1_rev_v", "d3_peak_a", "d3_energy_j")}
        row.update({"clone_of": original, "vin_cap_uf": cap if cap is not None else vin_caps()[BRANCH.match(original).group(5)], "d3_model": model or "as original"})
        supplemental[tag] = row
        # The main branches must be unchanged by appending clones.
    # The clones share one deck, so they change ngspice's shared adaptive timestep: the same
    # branch measures a slightly different peak.  Report how much, per kind, so the supplemental
    # numbers are read at that resolution (the main numbers come from the clone-free deck).
    noise = {}
    for n in limits:
        kind = _kind(n)
        rel = abs(supplemental_raw[n] - measures[n]) / max(abs(measures[n]), 1e-9)
        noise[kind] = max(noise.get(kind, 0.0), rel)
    z = supplemental
    need(z["z1"]["d3_peak_a"] <= IPP_A, f"supplemental z1 (low VBR, lowest Rs) D3 peak {z['z1']['d3_peak_a']:.3f} A > {IPP_A} A")
    need(z["z3"]["d3_peak_a"] <= IPP_A, f"supplemental z3 D3 peak {z['z3']['d3_peak_a']:.3f} A > {IPP_A} A")
    need(z["z2"]["vin_peak_v"] <= VIN_PEAK_LIMIT_V, f"supplemental z2 (caps at 17 V bias) peak VIN {z['z2']['vin_peak_v']:.3f} V > {VIN_PEAK_LIMIT_V} V")
    need(z["z1"]["d3_energy_j"] <= D3_ENERGY_LIMIT_J and z["z3"]["d3_energy_j"] <= D3_ENERGY_LIMIT_J, "supplemental D3 energy over limit")

    return {
        "cap_mapping_uf": {f"_c{tag}": {"rev_e_uf": {"22": 22, "26": 26, "43p2": 43.2}[tag], "rev_g_uf": vin_caps()[tag], "meaning": CAP_TAGS[tag]}
                           for tag in CAP_TAGS},
        "d3_models": d3_models(),
        "d3_clamp_at_ipp_v": clamp,
        "limits": {"d3_peak_a": IPP_A, "d3_energy_j": D3_ENERGY_LIMIT_J, "vin_peak_v": VIN_PEAK_LIMIT_V,
                   "vin_pin_abs_max_v": VIN_PIN_ABS_MAX_V, "f1_max_v": F1_MAX_V},
        "worst": worst,
        "worst_by_cap": per_cap,
        "supplemental": supplemental,
        "supplemental_timestep_noise_rel": {k: round(v, 5) for k, v in noise.items()},
        "branch_count": len(branch_names()),
        "measure_count": len(measures),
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
        print("VIN capacitance (Rev E branch name -> Rev G value):")
        for tag, row in result["cap_mapping_uf"].items():
            print(f"  {tag:7} Rev E {row['rev_e_uf']:5} uF -> Rev G {row['rev_g_uf']:6} uF  ({row['meaning']})")
        print("D3 SMF10A models (Vc 17.0 V at 11.8 A):")
        for name, model in result["d3_models"].items():
            print(f"  {model}   -> {result['d3_clamp_at_ipp_v'][name]:.3f} V at 11.8 A")
        print(f"{result['branch_count']} branches, {result['measure_count']} Rev E measures checked against Rev E's bands")
        lim = result["limits"]
        for kind, row in result["worst"].items():
            print(f"  worst {kind:18} {row['value']:.6g}  ({row['branch']})")
        for tag, row in result["worst_by_cap"].items():
            print(f"  cap corner _c{tag:5} peak VIN {row['vin_peak_v']:.3f} V, D3 peak {row['d3_peak_a']:.3f} A")
        print(f"  Rev G limits: D3 peak <= {lim['d3_peak_a']} A, D3 energy <= {lim['d3_energy_j']:.4f} J (200 W x 1000 us/ln2), "
              f"VIN <= {lim['vin_peak_v']} V, VIN-pin abs max {lim['vin_pin_abs_max_v']} V (F1 16 V is a source-side rating: the source is at most 10.6 V)")
        for tag, row in result["supplemental"].items():
            print(f"  supplemental {tag}: clone of {row['clone_of']}, VIN cap {row['vin_cap_uf']} uF, D3 {row['d3_model']}: "
                  f"VIN peak {row['vin_peak_v']:.3f} V, D3 peak {row['d3_peak_a']:.3f} A, D3 energy {row['d3_energy_j']:.3e} J, D1 peak {row['d1_peak_a']:.2f} A")
        print(f"  (supplemental decks: same branch re-measured with clones appended differs by up to {result['supplemental_timestep_noise_rel']} (relative, ngspice shared timestep))")
        print("FAIL:\n  " + "\n  ".join(result["failures"]) if result["failures"] else "PASS: every Rev E hot-plug band and every Rev G limit holds")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
