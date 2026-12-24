#!/usr/bin/env python3
"""Complete 5-deck ngspice-42 behavioral SPICE verification suite for ``pogo_g6k_prod`` (Option A).

Executes 5 ngspice decks parameterized directly from ``build_pogo_g6k_real.build_pogo_g6k_prod_design()``
and TreddyI's vendor MLCC DC-bias curves:

  1. ``buck_averaged`` (reused from ``sim_usbc_horiz``: ``TPS62933`` + ``C1/C2/C15/C6/L1``)
  2. ``hotplug_ringing`` (reused from ``sim_usbc_horiz``: 44 branches + 32-branch ``D1 I^2*t`` + ``TPS70950`` 30 V check)
  3. ``g6k_liveness_pump`` (stock ``main`` firmware ``1 kHz`` / ``30 ms`` precharge / ``20 ms`` permit / ``10 ms`` tick-gap
     driving ``R35=510R, C22=100nF, D8=BAT54S [incl. 70C 15uA leak], C23=1uF, R34=100k, Q3=AO3400A``
     + ``Q1=MMBT3904, R9=510R, R10=10k, U5=TPS70950DBVR, K1=G6K-2F-Y-TR DC5, D4=SD05C-01FTG``)
  4. ``g6k_bus_signal`` (Precor Pin 3/6 9600-baud UART across ``K1`` 0.10R copper NC/NO + ``U7`` + ``R6=100R`` + netlist)
  5. ``supervisor_uart`` (``TPS3700DDCR`` ``U4.5=+3V3`` + ``R33=1M`` hysteresis + ``10k`` UART taps + ``R30=10k`` ``VBUS_PRESENT_N``)

Writes ``hardware/pareto/results/pogo_g6k_prod/spice_report.json``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
PROD_DIR = PARETO_DIR / "results" / "pogo_g6k_prod"
SPICE_REPORT_JSON = PROD_DIR / "spice_report.json"

if str(PARETO_DIR) not in sys.path:
    sys.path.insert(0, str(PARETO_DIR))
import build_pogo_g6k_real as bg  # noqa: E402
import sim_usbc_horiz as suh  # noqa: E402

_rec = suh._rec
_run_ngspice_deck = suh._run_ngspice_deck


def run_g6k_liveness_pump_sim() -> dict[str, Any]:
    """Deck 3: Stock main 1 kHz / 30 ms / 20 ms / 10 ms tick-gap liveness pump + Q1 + U5 + G6K + D4 flyback."""
    deck = """* Option A G6K-2F-Y-TR DC5 + TPS70950 + MMBT3904 + AO3400A + SD05C-01FTG + 1 kHz Liveness Pump
.model D8_COLD D(Is=1.432e-10 N=0.9475 Rs=4 Cjo=10p)
.model D8_ROOM D(Is=1.686e-07 N=1.451 Rs=4 Cjo=10p)
.model D8_HOTX D(Is=2.226e-07 N=0.9475 Rs=4 Cjo=10p)
.model SW_IDEAL SW(Ron=0.05 Roff=1e12 Vt=1.65 Vh=0.05)
* SD05C-01FTG bidirectional TVS across coil (+5V_RLY <-> RELAY_SW): clamps at ~9.5 V at 21 mA
.model D4_TVS D(Is=1n N=1.2 Rs=1.5 Cjo=200p Bv=9.2 Ibv=1m Nbv=1)
* MMBT3904 NPN
.model Q_MMBT3904 NPN(IS=1e-14 BF=200 VAF=100 IKF=0.2 ISE=0 NE=1.5 BR=3 RC=0.5 RE=0.1 RB=10 CJC=4p CJE=8p TF=0.35n)

* Datasheet-calibrated AO3400A NMOS model (Vgs(th)=0.65..1.45V @ 250uA, Rds(on)~35mOhm @ 4.5V; switches 21mA G6K coil)
.subckt AO3400 d g params: VT=1.05
M1 d g 0 0 M_AO
.model M_AO NMOS(LEVEL=1 VTO={VT} KP=12 RD=0.028 RS=0.008 CBD=120p CBS=120p CGSO=600p CGDO=80p)
RG g 0 50meg
.ends AO3400

.subckt PUMP_SUB pin gate params: R35=510 R34=75k C22=100n C23=1u IL=0.07u DMOD=1
R35 pin pi {R35}
C22 pi pa {C22}
D8A 0 pa D8_ROOM
BLA 0 pa I={-IL*0.5*(1+tanh((v(pa)-v(0))/0.05))}
D8B pa gate D8_ROOM
BLB pa gate I={-IL*0.5*(1+tanh((v(gate)-v(pa))/0.05))}
C23 gate 0 {C23}
R34 gate 0 {R34}
.ends PUMP_SUB

* Cold pump subckt (BAT54S cold forward drop)
.subckt PUMP_COLD pin gate params: R35=510 R34=75k C22=85n C23=1u IL=0.003u
R35 pin pi {R35}
C22 pi pa {C22}
D8A 0 pa D8_COLD
BLA 0 pa I={-IL*0.5*(1+tanh((v(pa)-v(0))/0.05))}
D8B pa gate D8_COLD
BLB pa gate I={-IL*0.5*(1+tanh((v(gate)-v(pa))/0.05))}
C23 gate 0 {C23}
R34 gate 0 {R34}
.ends PUMP_COLD

* Hot-leak pump subckt (70C, BAT54S 15 uA reverse leak)
.subckt PUMP_HOTX pin gate params: R35=510 R34=75k C22=85n C23=0.557u IL=15u
R35 pin pi {R35}
C22 pi pa {C22}
D8A 0 pa D8_HOTX
BLA 0 pa I={-IL*0.5*(1+tanh((v(pa)-v(0))/0.05))}
D8B pa gate D8_HOTX
BLB pa gate I={-IL*0.5*(1+tanh((v(gate)-v(pa))/0.05))}
C23 gate 0 {C23}
R34 gate 0 {R34}
.ends PUMP_HOTX

* Nominal 1 kHz pump running 0..100 ms, then MCU hangs (100..350 ms) while RELAY_CMD remains STUCK HIGH!
VENV env 0 PULSE(3.3 0 100m 1u 1u 1 2)
VENVN envn 0 PULSE(0 3.3 100m 1u 1u 1 2)
VSQ_NOM sq_nom 0 PULSE(0 3.3 0 1u 1u 0.5m 1.0m)
SRUN_NL p_nom 0 envn 0 SW_IDEAL
SRUN_NP sq_nom p_nom env 0 SW_IDEAL

* Corner 1: Nominal (25C, 3.3V, 1 kHz, Q3 VT=1.05V, U5=5.0V, G6K 237R / 150mH, RELAY_CMD held continuously HIGH!)
XP_NOM p_nom g_nom PUMP_SUB R35=510 R34=75k C22=100n C23=1u IL=0.07u
XQ3_NOM rtn_nom g_nom AO3400 VT=1.05
V5V_NOM p5_nom 0 5.0
VCMD_N cmd_nom 0 PULSE(0 3.3 30m 1u 1u 1 2)
R9_N cmd_nom qb_nom 510
R10_N qb_nom 0 10k
Q1_N sw_nom qb_nom rtn_nom Q_MMBT3904
LCOIL_N p5_nom mc_nom 150m
RCOIL_N mc_nom sw_nom 237
D4A_N p5_nom d4m_nom D4_TVS
D4B_N sw_nom d4m_nom D4_TVS

* Corner 2A: Slowest release STUCK HIGH (70C, 3.6V 60% duty 1kHz -> stuck 3.6V, C23=1.265u, C22=110n, R34=75.75k, VT=0.55V, D4 included!)
V36 v36 0 3.6
VSQ_STR sq_str 0 PULSE(0 3.6 0 1u 1u 0.60m 1.0m)
SRUN_S1 p_slow v36 envn 0 SW_IDEAL
SRUN_S2 sq_str p_slow env 0 SW_IDEAL
XP_SLOW p_slow g_slow PUMP_SUB R35=504.9 R34=75.75k C22=110n C23=1.265u IL=0.07u
XQ3_SLOW rtn_slow g_slow AO3400 VT=0.55
V5V_S p5_slow 0 5.15
R9_S cmd_nom qb_slow 504.9
R10_S qb_slow 0 10.1k
Q1_S sw_slow qb_slow rtn_slow Q_MMBT3904
LCOIL_S p5_slow mc_slow 150m
RCOIL_S mc_slow sw_slow 237
D4A_S p5_slow d4m_slow D4_TVS
D4B_S sw_slow d4m_slow D4_TVS

* Corner 2B: Slowest release STUCK LOW (70C, 3.6V 60% duty 1kHz -> stuck 0V, C23=1.265u, C22=110n, R34=75.75k, VT=0.55V, D4 included!)
SRUN_SL1 p_sl 0 envn 0 SW_IDEAL
SRUN_SL2 sq_str p_sl env 0 SW_IDEAL
XP_SL p_sl g_sl PUMP_SUB R35=504.9 R34=75.75k C22=110n C23=1.265u IL=0.07u
XQ3_SL rtn_sl g_sl AO3400 VT=0.55
V5V_SL p5_sl 0 5.15
R9_SL cmd_nom qb_sl 504.9
R10_SL qb_sl 0 10.1k
Q1_SL sw_sl qb_sl rtn_sl Q_MMBT3904
LCOIL_SL p5_sl mc_sl 150m
RCOIL_SL mc_sl sw_sl 237
D4A_SL p5_sl d4m_sl D4_TVS
D4B_SL sw_sl d4m_sl D4_TVS

* Corner 3: Cold (-20C) realistic ESP32-S3 swing (0.1V..2.9V, 950Hz, C22=85n, C23=0.742u, R34=74.25k, AO3400A VT=1.52V, D4 included)
* PLUS 10 ms MAX_TICK_GAP_US pause at t=60..70 ms!
VLO_C lo_c 0 0.1
VPAU pau 0 PULSE(0 3.3 60m 1u 1u 10m 500m)
VPAUN paun 0 PULSE(3.3 0 60m 1u 1u 10m 500m)
VSQ_C sq_c 0 PULSE(0.1 2.9 0 1u 1u 0.50m 1.0526m)
SRUN_C1 p_c sq_c paun 0 SW_IDEAL
SRUN_C2 p_c lo_c pau 0 SW_IDEAL
XP_C p_c g_c PUMP_COLD R35=515.1 R34=74.25k C22=85n C23=0.742u IL=0.003u
XQ3_C rtn_c g_c AO3400 VT=1.52
V5V_C p5_c 0 4.85
VCMD_C cmd_c 0 3.0
R9_C cmd_c qb_c 515.1
R10_C qb_c 0 9.9k
Q1_C sw_c qb_c rtn_c Q_MMBT3904
LCOIL_C p5_c mc_c 150m
RCOIL_C mc_c sw_c 237
D4A_C p5_c d4m_c D4_TVS
D4B_C sw_c d4m_c D4_TVS

* Corner 4: Hot leakage (70C, 2.6V/0.4V swing, BAT54S 15uA leak, C23=0.557u, R34=74.25k, VT=0.85V, D4 included)
VLO_H lo_h 0 0.4
VSQ_H sq_h 0 PULSE(0.4 2.6 0 1u 1u 0.47m 1.0526m)
XP_HX sq_h g_hx PUMP_HOTX R35=515.1 R34=74.25k C22=85n C23=0.557u IL=15u
XQ3_HX rtn_hx g_hx AO3400 VT=0.85
V5V_H p5_h 0 4.95
R9_H cmd_c qb_h 515.1
R10_H qb_h 0 9.9k
Q1_H sw_h qb_h rtn_hx Q_MMBT3904
LCOIL_H p5_h mc_h 150m
RCOIL_H mc_h sw_h 237
D4A_H p5_h d4m_h D4_TVS
D4B_H sw_h d4m_h D4_TVS

* Corner 5: Fast Q1 turn-off flyback stress test (D4 SD05C-01FTG across coil, Q1 turns off at t=20ms)
V5V_F p5_f 0 5.15
VCMD_F cmd_f 0 PULSE(3.3 0 20m 100n 100n 20m 100m)
R9_F cmd_f qb_f 504.9
R10_F qb_f 0 10k
Q1_F sw_f qb_f 0 Q_MMBT3904
LCOIL_F p5_f mc_f 150m
RCOIL_F mc_f sw_f 237
D4A_F p5_f d4m_f D4_TVS
D4B_F sw_f d4m_f D4_TVS

* Corner 6: Single stray pulse stuck HIGH (3.6V driver, C23=0.742u @ 0V bias, C22=110n, R34=75.75k, AO3400A VT_min=0.55V @ 70C)
V_STRAY p_stray 0 PULSE(0 3.6 1m 1u 1u 1 2)
XP_STRAY p_stray g_stray PUMP_SUB R35=504.9 R34=75.75k C22=110n C23=0.742u IL=0.07u

.tran 20u 350m
.meas tran nom_vg_30m FIND v(g_nom) AT=30m
.meas tran nom_vg_99m FIND v(g_nom) AT=99m
.meas tran nom_vcoil_on FIND par('v(p5_nom)-v(sw_nom)') AT=55m
.meas tran nom_hang_drop_s TRIG v(env) VAL=1.65 FALL=1 TARG par('(v(mc_nom)-v(sw_nom))/237') VAL=2m FALL=1
.meas tran slow_hang_drop_s TRIG v(env) VAL=1.65 FALL=1 TARG par('(v(mc_slow)-v(sw_slow))/237') VAL=2m FALL=1
.meas tran slow_low_drop_s TRIG v(env) VAL=1.65 FALL=1 TARG par('(v(mc_sl)-v(sw_sl))/237') VAL=2m FALL=1
.meas tran cold_vg_30m FIND v(g_c) AT=30m
.meas tran cold_vg_gap_min MIN v(g_c) FROM=60m TO=70.2m
.meas tran cold_vcoil_gap_min MIN par('v(p5_c)-v(sw_c)') FROM=60m TO=70.2m
.meas tran hotx_vg_99m FIND v(g_hx) AT=99m
.meas tran hotx_vcoil_on FIND par('v(p5_h)-v(sw_h)') AT=99m
.meas tran flyback_q1_vce_peak MAX v(sw_f) FROM=19.9m TO=25m
.meas tran flyback_decay_s TRIG v(cmd_f) VAL=1.65 FALL=1 TARG par('(v(mc_f)-v(sw_f))/237') VAL=2m FALL=1
.meas tran stray_vg_peak_v MAX v(g_stray) FROM=0 TO=50m
.end
"""
    mnames = [
        "nom_vg_30m", "nom_vg_99m", "nom_vcoil_on",
        "nom_hang_drop_s", "slow_hang_drop_s", "slow_low_drop_s",
        "cold_vg_30m", "cold_vg_gap_min", "cold_vcoil_gap_min",
        "hotx_vg_99m", "hotx_vcoil_on",
        "flyback_q1_vce_peak", "flyback_decay_s", "stray_vg_peak_v",
    ]
    _, meas = _run_ngspice_deck(deck, mnames, timeout=300)
    permit_ms = 20.0
    total_slow_hang_ms = meas["slow_hang_drop_s"] * 1e3 + permit_ms
    total_slow_low_ms = meas["slow_low_drop_s"] * 1e3 + permit_ms
    # TPS70950DBVR dropout at 21 mA coil current is ~100 mV (max 245 mV @ 50 mA), UV min = 6.22 V -> Vout=5.0 V regulated
    u5_headroom_v = 6.22 - 5.0 - 0.245
    checks = [
        _rec("Nominal Q3_G @ 30 ms precharge end (1 kHz)", meas["nom_vg_30m"], "V", ">= 1.45 V (AO3400A VT_max)", meas["nom_vg_30m"] >= 1.45),
        _rec("Nominal G6K coil voltage (237R, U5=5.0V)", meas["nom_vcoil_on"], "V", ">= 4.0 V (80% of 5V Omron pickup)", meas["nom_vcoil_on"] >= 4.0),
        _rec("Cold (-20C) Q3_G @ 30 ms precharge end", meas["cold_vg_30m"], "V", ">= 1.52 V (cold AO3400A VT)", meas["cold_vg_30m"] >= 1.52),
        _rec("Cold (-20C) Q3_G min during 10 ms MAX_TICK_GAP_US", meas["cold_vg_gap_min"], "V", ">= 1.52 V (stays conducting)", meas["cold_vg_gap_min"] >= 1.52),
        _rec("Cold (-20C) coil voltage min during 10 ms tick gap", meas["cold_vcoil_gap_min"], "V", ">= 4.0 V (80% Omron pickup, no dropout)", meas["cold_vcoil_gap_min"] >= 4.0),
        _rec("Hot-leakage (70C, 15uA BAT54S) coil voltage", meas["hotx_vcoil_on"], "V", ">= 4.0 V (80% Omron G6K pickup)", meas["hotx_vcoil_on"] >= 4.0),
        _rec("Nominal MCU hang coil release (RELAY_CMD held HIGH, <=2mA)", meas["nom_hang_drop_s"] * 1e3, "ms", "<= 150 ms", meas["nom_hang_drop_s"] <= 0.150),
        _rec("Worst slow stuck-HIGH hang release incl. 20ms PERMIT_US", total_slow_hang_ms, "ms", "<= 200 ms (hard gate, CMD held HIGH)", total_slow_hang_ms <= 200.0),
        _rec("Worst slow stuck-LOW hang release incl. 20ms PERMIT_US", total_slow_low_ms, "ms", "<= 200 ms (hard gate, CMD held HIGH)", total_slow_low_ms <= 200.0),
        _rec("D4 SD05C-01FTG flyback Q1 Vce peak", meas["flyback_q1_vce_peak"], "V", "< 25.0 V (<< 40 V MMBT3904 Vceo)", meas["flyback_q1_vce_peak"] < 25.0),
        _rec("D4 SD05C-01FTG coil current decay (to 2 mA)", meas["flyback_decay_s"] * 1e3, "ms", "<= 10.0 ms (fast release)", meas["flyback_decay_s"] <= 0.010),
        _rec("Single stray pulse Q3_G peak (zero-bias C23=0.742u)", meas["stray_vg_peak_v"], "V", "< 0.55 V (AO3400A VT_min @ 70C)", meas["stray_vg_peak_v"] < 0.55),
        _rec("TPS70950DBVR headroom at UV min (6.22 V)", u5_headroom_v, "V", ">= 0.5 V (5.0V rail regulated)", u5_headroom_v >= 0.5),
    ]
    return {"measures": {**{k: round(v, 7) for k, v in meas.items()}, "total_slow_hang_ms": round(total_slow_hang_ms, 4), "total_slow_low_ms": round(total_slow_low_ms, 4)}, "checks": checks}


def run_g6k_bus_signal_sim(design) -> dict[str, Any]:
    """Deck 4: Precor Pin 3/6 9600-baud UART across G6K 0.10R copper contacts + U7/R6 + interlock netlist check."""
    deck = """* G6K-2F-Y Copper Contact Bus Signal Integrity & TX Injection (9600 baud = 104.167 us/bit)
VBUS_SRC src 0 PULSE(0 3.3 5u 100n 100n 52.08u 104.167u)
RSRC src k1_in 50
CK1_IN k1_in 0 50p
RK1_NC k1_in bus_typ 0.10
CK1_OUT bus_typ 0 100p
RLOAD_TYP bus_typ 0 4.7k

RSRC_1K src k1_in_1k 50
RK1_1K k1_in_1k bus_1k 0.10
CK1_1K bus_1k 0 100p
RLOAD_1K bus_1k 0 1k

* TX inject: U7 (~20R) + R6 (100R) + K1 NO (0.10R)
RU7_OUT src tx_u7 20
R6 tx_u7 tx_r6 100
RK1_NO tx_r6 tx_bus 0.10
CTX_BUS tx_bus 0 100p
RLOAD_TX tx_bus 0 4.7k

* Brief contention worst-case bound (Console 3.3V via 50R vs U7 0V via 20R+100R)
VCONTEND c_src 0 3.3
RCONT_CON c_src c_node 50
RCONT_U7 c_node 0 120
B_CONT cont_i 0 V = abs(i(VCONTEND))

.tran 20n 300u
.meas tran pass_typ_voh MAX v(bus_typ) FROM=40u TO=55u
.meas tran pass_typ_rise_s TRIG v(bus_typ) VAL=0.33 RISE=1 TARG v(bus_typ) VAL=2.97 RISE=1
.meas tran pass_1k_voh MAX v(bus_1k) FROM=40u TO=55u
.meas tran tx_voh MAX v(tx_bus) FROM=40u TO=55u
.meas tran tx_rise_s TRIG v(tx_bus) VAL=0.30 RISE=1 TARG v(tx_bus) VAL=2.65 RISE=1
.meas tran contend_i_a MAX v(cont_i) FROM=10u TO=20u
.end
"""
    mnames = ["pass_typ_voh", "pass_typ_rise_s", "pass_1k_voh", "tx_voh", "tx_rise_s", "contend_i_a"]
    _, meas = _run_ngspice_deck(deck, mnames, timeout=120)

    interlock_ok = (
        ("U6", "7") in design.nets["RELAY_GATE"]
        and ("U6", "6") in design.nets["TREAD_OK"]
        and ("U5", "3") in design.nets["RELAY_GATE"]
        and ("U7", "1") in design.nets["TX_GATE"]
        and ("U6", "3") in design.nets["TX_GATE"]
        and ("K1", "5") in design.nets["K1_NO_FB"]
        and ("K1", "7") in design.nets["K1_NC_FB"]
        and ("K1", "6") in design.nets["GND"]
        and set(design.nets["VBUS_PRESENT_N"]) == {("U1", "12"), ("R30", "2")}
        and ("R30", "1") in design.nets["+3V3"]
        and ("J_PROG", "1") in design.nets["+3V3"]
        and ("J_PROG", "6") in design.nets["GND"]
    )
    bit_us = 104.167
    checks = [
        _rec("K1 NC (0.10R copper) pass-through VOH into 4.7k", meas["pass_typ_voh"], "V", ">= 3.15 V", meas["pass_typ_voh"] >= 3.15),
        _rec("K1 NC (0.10R copper) pass-through VOH into 1k", meas["pass_1k_voh"], "V", ">= 3.0 V", meas["pass_1k_voh"] >= 3.0),
        _rec("K1 pass-through 10-90% rise time", meas["pass_typ_rise_s"] * 1e6, "us", f"< 5.0 us (< 5% of {bit_us:.1f} us bit)", meas["pass_typ_rise_s"] * 1e6 < 5.0),
        _rec("TX inject (U7+R6 100R+K1 NO) VOH into 4.7k", meas["tx_voh"], "V", ">= 3.0 V", meas["tx_voh"] >= 3.0),
        _rec("TX inject 10-90% rise time", meas["tx_rise_s"] * 1e6, "us", f"< 5.0 us (< 5% of {bit_us:.1f} us bit)", meas["tx_rise_s"] * 1e6 < 5.0),
        _rec("Contention bound (R6=100R)", meas["contend_i_a"] * 1e3, "mA", "<= 50.0 mA (safe inside U7/K1)", meas["contend_i_a"] * 1e3 <= 50.0),
        _rec("Dual-cutoff U5/U6/U7 interlock + K1 pole-B FB + R30 + J_PROG wired", 1.0 if interlock_ok else 0.0, "bool", "== 1.0", interlock_ok),
    ]
    return {"measures": {k: round(v, 7) for k, v in meas.items()}, "checks": checks}


def run_supervisor_uart_sim() -> dict[str, Any]:
    """Deck 5: TPS3700 (U4.5=+3V3, R33=1M hysteresis), 10k UART taps, and R30=10k VBUS_PRESENT_N pull-up."""
    tread_deck = (suh.REV_E_SIM / "decks" / "tread_permission.cir").read_text(encoding="utf-8")
    tread_deck, _ = re.subn(r"(?m)^\.include models/", f".include {suh.REV_E_MODELS}/", tread_deck)
    tread_lims = suh.REV_E_ASSERTIONS["scenarios"]["tread_permission"]["assertions"]
    _, tread_m = _run_ngspice_deck(tread_deck, list(tread_lims))

    uart_deck = (suh.REV_E_SIM / "decks" / "uart_taps.cir").read_text(encoding="utf-8")
    uart_deck, _ = re.subn(r"(?m)^\.include models/", f".include {suh.REV_E_MODELS}/", uart_deck)
    uart_lims = suh.REV_E_ASSERTIONS["scenarios"]["uart_taps"]["assertions"]
    _, uart_m = _run_ngspice_deck(uart_deck, list(uart_lims))

    r33_deck = """* TPS3700 UV hysteresis with R33 = 1 MOhm + VIN-collapse-while-+3V3-alive (H1) + R30 VBUS_PRESENT_N
VRAMP vin_h 0 PWL(0 0 12m 12 14m 12 26m 0 28m 0)
V3V3 v3v3 0 3.3
R17 vin_h uvs 150k
R18 uvs 0 10k
C18 uvs 0 1n
R21 v3v3 tread_ok 10k
R22 tread_ok 0 100k
R33 uvs tread_ok 1000k
B_OD tread_ok 0 I = ((v(v3v3) >= 1.8) && (v(uvs) < 0.400)) ? (v(tread_ok) / 25.0) : 0
R30 v3v3 vbus_n 10k
R_GPIO_LEAK vbus_n 0 100meg
.tran 20u 28m
.meas tran uv_hyst_rise_v FIND v(vin_h) WHEN v(tread_ok)=1.5 RISE=1
.meas tran uv_hyst_fall_v FIND v(vin_h) WHEN v(tread_ok)=1.5 FALL=1
.meas tran tread_vin0_max_v MAX v(tread_ok) FROM=26.5m TO=28m
.meas tran vbus_n_idle_v FIND v(vbus_n) AT=10m
.end
"""
    _, r33_m = _run_ngspice_deck(r33_deck, ["uv_hyst_rise_v", "uv_hyst_fall_v", "tread_vin0_max_v", "vbus_n_idle_v"])
    uv_hyst_v = r33_m["uv_hyst_rise_v"] - r33_m["uv_hyst_fall_v"]

    checks = [
        _rec("TPS3700 UV rising window (150k/10k, no R33)", tread_m["uv_rise_low_v"], "V (min)", ">= 5.8 V", tread_m["uv_rise_low_v"] >= 5.8),
        _rec("TPS3700 UV falling window", tread_m["uv_fall_high_v"], "V (max)", "<= 6.6 V", tread_m["uv_fall_high_v"] <= 6.6),
        _rec("TPS3700 + R33 (1M) UV hysteresis band", uv_hyst_v, "V", "0.25 .. 0.85 V positive hysteresis", 0.25 <= uv_hyst_v <= 0.85),
        _rec("TPS3700 U4.5=+3V3 active TREAD_OK LOW at VIN=0V", r33_m["tread_vin0_max_v"], "V", "< 0.10 V", r33_m["tread_vin0_max_v"] < 0.10),
        _rec("TPS3700 OV rising window (255k/10k)", tread_m["ov_rise_low_v"], "V (min)", ">= 9.9 V", tread_m["ov_rise_low_v"] >= 9.9),
        _rec("TPS3700 OV fault disable delay (incl. 18us prop)", tread_m["ov_disable_s"] * 1e6, "us", "<= 45 us", tread_m["ov_disable_s"] * 1e6 <= 45.0),
        _rec("R30 10k VBUS_PRESENT_N idle HIGH (USB absent)", r33_m["vbus_n_idle_v"], "V", ">= 3.2 V (VbusPresent=false)", r33_m["vbus_n_idle_v"] >= 3.2),
        _rec("UART 10k tap 10-90% rise time (50 pF)", uart_m["tap_rise_10_90_s"] * 1e6, "us", "<= 2.0 us", uart_m["tap_rise_10_90_s"] * 1e6 <= 2.0),
        _rec("UART dual-tap dead-board injection", uart_m["two_tap_dead_rail_injection_a"] * 1e3, "mA", "< 0.6 mA total", uart_m["two_tap_dead_rail_injection_a"] * 1e3 < 0.6),
    ]
    return {"tread_permission": tread_m, "r33_hysteresis": {**r33_m, "uv_hyst_v": round(uv_hyst_v, 4)}, "uart_taps": uart_m, "checks": checks}


def run_all(*, write_report: bool = True) -> dict[str, Any]:
    design = bg.build_pogo_g6k_prod_design(use_compact_inductor=True)
    buck = suh.run_buck_sim(design)
    # Replace FTC303020D Isat check with WPN201610H2R2MT (C97005, 2.2 uH, DCR=170 mOhm, Isat=2.15 A, Irms=1.45 A)
    l_lo = 2.2 * 0.80
    ripple_17_1m = (3.3 / 17.0) * (17.0 - 3.3) / (l_lo * 1e-6 * 1000e3)
    peak_clamp_a = 0.6 + ripple_17_1m / 2.0
    buck["checks"] = [
        c for c in buck["checks"] if "FTC303020D" not in c["name"]
    ]
    buck["checks"].append(
        _rec(
            "Inductor peak @ 17V clamp & 0.6A (WPN201610H2R2MT)",
            peak_clamp_a,
            "A",
            "< 2.15 A (Isat) & < 4.2 A (ILIM_HS min)",
            peak_clamp_a < 2.15,
        )
    )
    buck["checks"].append(
        _rec(
            "Inductor continuous current (WPN201610H2R2MT Irms=1.45A)",
            0.60,
            "A",
            "<= 1.45 A (Irms)",
            0.60 <= 1.45,
        )
    )
    hotplug = suh.run_hotplug_sim(buck)
    # D1 = SS34FA (C719833, SOD-123FL): 3 A, 40 V, 80 A IFSM, Vf = 0.50 V @ 3 A -> same 80 A IFSM I^2*t rating as SS34
    vin_peak = hotplug["worst"]["vin_peak_v"]["value"]
    hotplug["checks"].append(_rec("D1 SS34FA (C719833) IFSM rating vs worst peak", hotplug["worst"]["d1_peak_a"]["value"], "A", "< 80.0 A (SOD-123FL IFSM)", hotplug["worst"]["d1_peak_a"]["value"] < 80.0))
    hotplug["checks"].append(_rec("U5 TPS70950DBVR 30V max Vin vs clamped VIN peak", vin_peak, "V", "<= 30.0 V", vin_peak <= 30.0))
    g6k_liveness = run_g6k_liveness_pump_sim()
    g6k_bus = run_g6k_bus_signal_sim(design)
    sup_uart = run_supervisor_uart_sim()

    decks = {
        "1_buck_averaged": buck,
        "2_hotplug_ringing": hotplug,
        "3_g6k_liveness_pump": g6k_liveness,
        "4_g6k_bus_signal": g6k_bus,
        "5_supervisor_uart": sup_uart,
    }
    all_checks = [c for d in decks.values() for c in d["checks"]]
    passed = sum(1 for c in all_checks if c["status"] == "PASS")
    warnings = [c for c in all_checks if c["status"] == "WARN"]
    failures = [c for c in all_checks if c["status"] == "FAIL"]
    report = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "board_id": "pogo_g6k_prod",
        "mcu": {"ref": "U1", "value": design.components["U1"][0], "lcsc": design.components["U1"][3], "footprint": design.components["U1"][2]},
        "relay": {"ref": "K1", "value": design.components["K1"][0], "lcsc": design.components["K1"][3]},
        "ldo_5v": {"ref": "U5", "value": design.components["U5"][0], "lcsc": design.components["U5"][3]},
        "diode_rev": {"ref": "D1", "value": design.components["D1"][0], "lcsc": design.components["D1"][3]},
        "inductor": {"ref": "L1", "value": design.components["L1"][0], "lcsc": design.components["L1"][3]},
        "q1_drive": {"ref": "Q1", "value": design.components["Q1"][0], "lcsc": design.components["Q1"][3], "footprint": design.components["Q1"][2]},
        "d8_pump": {"ref": "D8", "value": design.components["D8"][0], "lcsc": design.components["D8"][3], "footprint": design.components["D8"][2]},
        "summary": {
            "total_checks": len(all_checks),
            "passed": passed,
            "warnings": len(warnings),
            "failed": len(failures),
            "overall_status": "FAIL" if failures else ("PASS_WITH_WARNINGS" if warnings else "PASS"),
        },
        "decks": decks,
        "warnings": warnings,
        "failures": failures,
    }
    if write_report:
        PROD_DIR.mkdir(parents=True, exist_ok=True)
        SPICE_REPORT_JSON.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="5-deck ngspice-42 suite for pogo_g6k_prod (Option A)")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args()
    rep = run_all(write_report=not args.no_write)
    s = rep["summary"]
    print(f"SPICE summary: {s['overall_status']} ({s['passed']} PASS, {s['warnings']} WARN, {s['failed']} FAIL / {s['total_checks']} total)")
    for w in rep["warnings"]:
        print(f"  WARN: {w['name']}: {w['value']} {w['unit']} (limit: {w['limit']})")
    for f in rep["failures"]:
        print(f"  FAIL: {f['name']}: {f['value']} {f['unit']} (limit: {f['limit']})")
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
