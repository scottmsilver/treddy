#!/usr/bin/env python3
"""Production-audited build, fab export, read-only JLCPCB quote, and 3D render
for buttonless horizontal side-entry USB-C (``hardware/cost-study/results/usbc_horiz_52x26_prod/``).

Features `60.0 x 26.0 x 1.60 mm` 4L PCB, ``LED1`` and ``LED2`` pinned horizontally aligned on the
top face (``Y=5.20 mm``, symmetric ``X=28.00 / 32.00 mm``), flush ``MJ56881`` RJ45 jacks, and
flush side-entry ``TYPE-C-31-M-12`` (``C165948``) USB-C on the South edge.

Does NOT modify ``variants.py``, ``sweep_summary.json``, or ``live_quotes.json``.

Usage:
  /usr/bin/python3 hardware/cost-study/build_usbc_horiz_real.py --verify-bom
  /usr/bin/python3 hardware/cost-study/build_usbc_horiz_real.py --build --render --scale-only
  /home/ssilver/development/camoufox-play/.venv/bin/python hardware/cost-study/build_usbc_horiz_real.py --quote
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
from dataclasses import asdict
from datetime import datetime, timezone
import io
import json
import math
import multiprocessing as mp
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
PROD_DIR = PARETO_DIR / "results" / "usbc_horiz_52x26_prod"
FAB_DIR = PROD_DIR / "fab"
RENDERS_DIR = PROD_DIR / "renders"
ARTIFACT_DIR = Path(
    "/home/ssilver/.gemini/antigravity-cli/brain/e8aac1f0-f419-4954-b676-eb08bfe51c56"
)
TREDDY_I_STEP = REPO_ROOT / "hardware" / "rev-i" / "kicad" / "3d" / "MJ56881-B011.step"
LIVE_QUOTE_JSON = PROD_DIR / "live_quote.json"
BOM_AUDIT_JSON = PROD_DIR / "bom_audit.json"
ELECTRICAL_AUDIT_JSON = PROD_DIR / "electrical_audit.json"

ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
BOM_HEADER = ["Comment", "Designator", "Footprint", "LCSC Part #", "JLC class", "Qty"]
CPL_HEADER = ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]

# Horizontally aligned top status/power LEDs + complete 60x26 RF/XTAL/Buck/U1 macro-island
PINNED_LEDS: dict[str, tuple[float, float, float, str]] = {
    "LED1": (28.00, 5.20, 90.0, "F"),
    "LED2": (32.00, 5.20, 90.0, "F"),
}
PINNED_PARTS: dict[str, tuple[float, float, float, str]] = {
    **PINNED_LEDS,
    "J1": (8.02, 13.00, 270.0, "F"),
    "J2": (51.98, 13.00, 90.0, "F"),
    "J3": (20.50, 23.725, 0.0, "F"),
    "U3": (22.50, 16.05, 90.0, "F"),
    "R16": (20.00, 16.80, 270.0, "F"),
    "R15": (25.10, 16.80, 270.0, "F"),
    "U1": (38.60, 13.10, 180.0, "F"),
    # U1 decoupling caps within <= 2.3 mm of exact QFN pins
    "C_VDD_RF": (44.00, 14.95, 0.0, "F"),
    "C10": (44.00, 13.70, 0.0, "F"),
    "C_VDD_RTC": (40.80, 8.10, 0.0, "F"),
    "C_VDDSPI1": (33.00, 10.50, 180.0, "F"),
    "C_VDDSPI2": (33.00, 11.90, 180.0, "F"),
    "C_VDD_CPU": (36.35, 18.35, 270.0, "F"),
    "C_VDDA": (41.35, 17.90, 0.0, "F"),
    # 40 MHz XTAL island directly South of U1.53/54 (0 vias, clearing U1.49/50 U0TXD/U0RXD)
    "X1": (39.30, 19.95, 180.0, "F"),
    "C30": (41.50, 19.60, 270.0, "F"),
    "C31": (39.08, 21.93, 0.0, "F"),
    # Straight F.Cu 50-ohm RF Pi-match -> SE-corner J4 (<= 11.5 mm, 0 vias)
    "C_RF1": (44.10, 17.50, 0.0, "F"),
    "L2": (44.60, 19.30, 270.0, "F"),
    "C_RF2": (45.60, 21.85, 180.0, "F"),
    "J4": (51.30, 24.35, 0.0, "F"),
    # Buck hot-loop + FB divider island strictly East of J1 SMD pads and West of U1
    "U2": (20.05, 12.20, 270.0, "F"),
    "L1": (16.40, 13.80, 270.0, "F"),
    "C5": (19.65, 14.25, 180.0, "F"),
    "C17": (19.65, 10.15, 180.0, "F"),
    "C2": (21.55, 9.05, 90.0, "F"),
    "C1": (23.80, 8.80, 90.0, "F"),
    "C6": (16.90, 16.95, 0.0, "F"),
    "R2": (22.75, 12.00, 0.0, "F"),
    "R1": (22.75, 13.20, 180.0, "F"),
}
RF_KEEPOUT_RECTS: list[tuple[float, float, float, float]] = [(49.00, 21.40, 60.00, 26.00)]
SA_EXTRA_KEEPOUTS: list[tuple[float, float, float, float]] = RF_KEEPOUT_RECTS + [
    (46.75, 21.40, 49.10, 26.00),
    (42.80, 16.50, 46.80, 22.50),
    # Keep movable parts out of the J3 -> U3/R15/R16 USB-C/VBUS preroute escape corridor
    (17.60, 17.75, 24.45, 19.15),
]
RF_FCU_NOTRACK_RECTS: list[tuple[float, float, float, float]] = [(50.60, 21.40, 60.00, 26.00)]
RF_MATCH_FCU_KO: list[tuple[float, float, float, float]] = [
    # Pin-free F.Cu keepout strips around C_RF1 / L2 / C_RF2 (Freerouting cancels keepouts enclosing SMD pin centers)
    (42.95, 19.15, 46.75, 19.45),
    (43.00, 17.95, 46.70, 18.45),
    (43.00, 20.15, 46.70, 21.45),
    (42.85, 17.90, 43.20, 22.50),
    (46.45, 16.20, 46.80, 22.50),
    (43.00, 22.25, 50.80, 22.65),
    (45.00, 16.20, 46.75, 17.15),
]
TP_KEEPOUTS: list[tuple[float, float, float, float]] = [(34.00, 8.50, 43.20, 17.70)]

PAIR_ATTRACTIONS: list[tuple[str, str, str, str, float]] = [
    ("U1", "4", "R13", "2", 8.0),
    ("U1", "20", "C8", "1", 6.0),
    ("D1", "1", "D3", "1", 12.0),
    ("U4", "5", "C_U4", "1", 12.0),
    ("U6", "8", "C20", "1", 16.0),
    ("U7", "5", "C21", "1", 10.0),
    ("U_BBM", "5", "C_BBM_VDD", "1", 16.0),
    ("U_BBM", "2", "C_BBM", "1", 12.0),
    ("U_BBM", "2", "R_BBM", "2", 8.0),
    ("U_BBM", "2", "D_BBM", "1", 8.0),
    ("D_BBM", "3", "R_BBM_DIS", "2", 14.0),
    ("D_BBM", "1", "C_BBM", "1", 10.0),
    ("U_BBM", "2", "Q_BBM", "3", 8.0),
    ("U6", "6", "U_BBM", "4", 10.0),
    ("U6", "7", "R_K1", "1", 5.0),
    ("U6", "7", "R_K1B", "1", 5.0),
    ("U6", "3", "R_K2", "1", 5.0),
    ("U6", "3", "R_K2B", "1", 5.0),
    ("U6", "3", "U7", "1", 5.0),
    ("C22", "1", "C22B", "1", 8.0),
]

PROD_ROTATION_OFFSET_DEG: dict[str, float] = {
    "C19188667": 90.0,   # GAQY414S SOP-4
    "C7435105": 270.0,   # GAQY221S SOP-4
    "C20917": 180.0,     # Q2 AO3400A SOT-23
    "C10488": 180.0,     # Q3 & Q_BBM Si2302CDS SOT-23 (verified on live JLC 2D preview)
    "C10425": 180.0,     # U_BBM SN74LVC1G17DCKR SC-70-5 (verified on live JLC 2D preview: matches C88039)
    "C47546": 180.0,     # D8 & D_BBM BAT54S SOT-23
    "C3013940": 270.0,   # ESP32-S3FH4R2 QFN-56 (EasyEDA 0 deg is +90 deg CCW ahead of C2913196)
    "C8678": 0.0,        # SS34 SMA Basic reverse-polarity Schottky (matches KiCad D_SMA)
    "C726899": 0.0,      # SMF10A SOD-123F
    "C49318369": 0.0,    # 1206L075/24V 24V 750mA 1206 PTC
    "C2290": 0.0,        # KT-0603W
    "C2286": 0.0,        # KT-0603R
    "C7420784": 0.0,     # S201640M9PF10PPM 2016-4P ±10 ppm 9 pF (verify on live JLC 2D preview)
    "C1547": 0.0,        # 12pF 0402 C0G Basic
    "C25079": 0.0,       # 120R 0402 Basic
    "C127629": 0.0,      # RFANT3216120A5T 1206
    "C85364": 180.0,     # SRV05-4-P-T7 SOT-23-6
    "C165948": 0.0,      # TYPE-C-31-M-12 horizontal USB-C (verified on live JLC 2D preview)
}
PROD_POSITION_OFFSET_MM: dict[str, tuple[float, float]] = {
    "C165948": (0.0, -1.46),  # JLC centers TYPE-C-31-M-12 on its pad bbox midpoint (-1.46 mm vs KiCad origin)
}


def _patch_variants_build(use_compact_inductor: bool) -> None:
    """Install the audited production builder inside the current Python process."""
    if str(PARETO_DIR) not in sys.path:
        sys.path.insert(0, str(PARETO_DIR))
    import variants

    if getattr(variants, "_orig_build_variant", None) is None:
        variants._orig_build_variant = variants.build_variant

    def _patched(name: str):
        if name == "qfn_s3_ssr_usbc_horiz_4l_prod":
            return build_usbc_horiz_prod_design(
                use_compact_inductor=use_compact_inductor,
                _raw_builder=variants._orig_build_variant,
            )
        return variants._orig_build_variant(name)

    variants.build_variant = _patched


def build_usbc_horiz_prod_design(
    use_compact_inductor: bool = False,
    _raw_builder=None,
):
    """Build DesignData for ``qfn_s3_ssr_usbc_ultra_4l`` with all BOM & electrical fixes."""
    if str(PARETO_DIR) not in sys.path:
        sys.path.insert(0, str(PARETO_DIR))
    import variants

    base_fn = _raw_builder or getattr(variants, "_orig_build_variant", None) or variants.build_variant
    base = base_fn("qfn_s3_ssr_usbc_ultra_4l")
    comps = {k: tuple(v) for k, v in base.components.items()}
    nets = {k: list(v) for k, v in base.nets.items()}
    nc = list(base.nc)
    dnp = set(base.dnp)

    def _swap(ref: str, value: str, lib: str, fp_name: str, lcsc: str, jlc_class: str, desc: str | None = None):
        old = comps[ref]
        pins = variants._pin_set(lib, fp_name)
        comps[ref] = (
            value,
            lib,
            fp_name,
            lcsc,
            jlc_class,
            old[5],
            desc if desc is not None else old[6],
            pins,
        )

    # 1-2. Real Form-B / Form-A SOP-4 PhotoMOS relays
    _swap("K1", "GAQY414S", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C19188667", "Extended", "Form-B NC PhotoMOS")
    _swap("K2", "GAQY221S", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C7435105", "Extended", "Form-A NO PhotoMOS")
    # Pin-compatible QFN-56 upgrade to ESP32-S3FH4R2 (4MB Quad Flash + 2MB Quad PSRAM)
    _swap("U1", "ESP32-S3FH4R2", "Package_DFN_QFN", "QFN-56-1EP_7x7mm_P0.4mm_EP5.6x5.6mm", "C3013940", "Extended", "ESP32-S3FH4R2 QFN-56 4MB Flash 2MB PSRAM")

    # 3. Restore U6 74LVC2G08 hardware safety interlock + add 220R Basic 0402 LED limiting resistors
    pins_0402 = variants._pin_set("Resistor_SMD", "R_0402_1005Metric")
    pins_c0402 = variants._pin_set("Capacitor_SMD", "C_0402_1005Metric")
    pins_sop4 = variants._pin_set("Package_SO", "SOP-4_3.8x4.1mm_P2.54mm")
    pins_sot23 = variants._pin_set("Package_TO_SOT_SMD", "SOT-23")
    pins_sc70_5 = variants._pin_set("Package_TO_SOT_SMD", "SOT-353_SC-70-5")
    comps["R_K1"] = ("220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", 0.002, "K1 LED limit (>=5mA stacked cold)", pins_0402)
    comps["R_K2"] = ("220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", 0.002, "K2 LED limit (>=5mA stacked cold)", pins_0402)

    nets["RELAY_CMD"] = [m for m in nets["RELAY_CMD"] if m != ("K1", "1")]
    nets.setdefault("RELAY_GATE", [])
    nets["RELAY_GATE"].append(("R_K1", "1"))
    nets["K1_LED_A"] = [("R_K1", "2"), ("K1", "1")]

    nets["TX_ENABLE"] = [m for m in nets["TX_ENABLE"] if m != ("K2", "1")]
    nets.setdefault("TX_GATE", [])
    nets["TX_GATE"].append(("R_K2", "1"))
    nets["K2_LED_A"] = [("R_K2", "2"), ("K2", "1")]

    # 4-13. Production verified packages & values + hot-plug/RF upgrades (SS34 SMA Basic, 24V 1206 PTC, floating J4.2)
    _swap("U4", "TPS3700DDCR", "Package_TO_SOT_SMD", "SOT-23-6", "C33002", "Extended", "Window supervisor")
    _swap("D1", "SS34", "Diode_SMD", "D_SMA", "C8678", "Basic", "3A 40V 80A IFSM reverse polarity Schottky")
    _swap("D3", "SMF10A", "Diode_SMD", "D_SOD-123F", "C726899", "Extended", "10V TVS clamp")
    _swap("F1", "1206L075/24V", "Fuse", "Fuse_1206_3216Metric", "C49318369", "Extended", "24V 750mA 1206 PTC")
    if not use_compact_inductor:
        _swap("L1", "2.2uH FTC303020D", "Inductor_SMD", "L_Changjiang_FTC303020D", "C7423318", "Extended", "2.2uH 6A Isat buck")
    else:
        _swap("L1", "WPN201610H2R2MT", "Inductor_SMD", "L_0805_2012Metric", "C97005", "Extended", "2.2uH 2.15A Isat buck")
    _swap("X1", "S201640M9PF10PPM", "Crystal", "Crystal_SMD_2016-4Pin_2.0x1.6mm", "C7420784", "Extended", "40MHz 9pF +-10ppm 2016 XTAL")
    _swap("R11", "120R", "Resistor_SMD", "R_0402_1005Metric", "C25079", "Basic", "Status LED resistor 120R ~3.75mA white LED1")
    _swap("J4", "RFANT3216120A5T", "RF_Antenna", "Johanson_2450AT18x100", "C127629", "Extended", "2.4GHz ceramic chip antenna")
    # Monopole chip antenna Pad 2 is a mechanical anchor in the copper-free corner (not shorted to GND)
    nets["GND"] = [m for m in nets["GND"] if m != ("J4", "2")]
    if ("J4", "2") not in nc:
        nc.append(("J4", "2"))
    _swap("L2", "2.7nH SDCL1005", "Inductor_SMD", "L_0402_1005Metric", "C27123", "Extended", "2.7nH 0402 RF match")
    _swap("LED1", "KT-0603W", "LED_SMD", "LED_0603_1608Metric", "C2290", "Basic", "Status LED white 0603")
    _swap("LED2", "KT-0603R", "LED_SMD", "LED_0603_1608Metric", "C2286", "Basic", "Power LED red 0603")
    _swap("R17", "150k", "Resistor_SMD", "R_0402_1005Metric", "C25755", "Preferred", "UV_SENSE divider top")
    _swap("R19", "255k", "Resistor_SMD", "R_0402_1005Metric", "C270623", "Extended", "OV_SENSE divider top")

    # 14. J3 Horizontal side-entry USB-C (TYPE-C-31-M-12, C165948) with shield pin normalized
    _swap("J3", "TYPE-C-31-M-12", "Connector_USB", "USB_C_Receptacle_HRO_TYPE-C-31-M-12", "C165948", "Extended", "Horizontal side-entry USB-C")
    j3_pins = comps["J3"][7]
    sh_pin = "S1" if "S1" in j3_pins else "SH"
    for nname, members in nets.items():
        nets[nname] = [("J3", sh_pin) if m in (("J3", "SH"), ("J3", "S1")) else m for m in members]

    # 15-16. USB ESD & Dual AND interlock
    _swap("U3", "SRV05-4-P-T7", "Package_TO_SOT_SMD", "SOT-23-6", "C85364", "Preferred", "USB ESD array Pref")
    _swap("U6", "74LVC2G08DC,125", "Package_SO", "VSSOP-8_2.3x2mm_P0.5mm", "C456135", "Extended", "Hardware interlock Dual AND")

    assert ("U6", "7") in nets["RELAY_GATE"] and ("R_K1", "1") in nets["RELAY_GATE"]
    assert ("R_K1", "2") in nets["K1_LED_A"] and ("K1", "1") in nets["K1_LED_A"]
    assert ("U6", "3") in nets["TX_GATE"] and ("R_K2", "1") in nets["TX_GATE"]
    assert ("R_K2", "2") in nets["K2_LED_A"] and ("K2", "1") in nets["K2_LED_A"]

    clusters = {k: list(v) for k, v in base.clusters.items()}
    clusters.setdefault("W-RLY", [])
    for ref in ("R_K1", "R_K2"):
        if ref not in clusters["W-RLY"]:
            clusters["W-RLY"].append(ref)

    import qfn_s3_prod_common as qc

    qc.apply_qfn_s3_electrical_fixes(comps, nets, nc, dnp, clusters, has_usbc=True)

    # Match S201640M9PF10PPM 9pF XTAL (CL = (12//12 + ~3pF stray) = 9pF)
    _swap("C30", "12pF C0G", "Capacitor_SMD", "C_0402_1005Metric", "C1547", "Basic", "XTAL load cap 12pF C0G")
    _swap("C31", "12pF C0G", "Capacitor_SMD", "C_0402_1005Metric", "C1547", "Basic", "XTAL load cap 12pF C0G")

    # B1: True dual-pole dry-contact relay feedback via auxiliary K1B (GAQY414S) & K2B (GAQY221S) -> GPIO4/GPIO5
    comps["K1B"] = ("GAQY414S", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C19188667", "Extended", 0.55, "Form-B NC PhotoMOS feedback", pins_sop4)
    comps["K2B"] = ("GAQY221S", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C7435105", "Extended", 0.45, "Form-A NO PhotoMOS feedback", pins_sop4)
    comps["R_K1B"] = ("220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", 0.002, "K1B feedback LED limit", pins_0402)
    comps["R_K2B"] = ("220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", 0.002, "K2B feedback LED limit", pins_0402)
    comps["R25"] = ("10k", "Resistor_SMD", "R_0402_1005Metric", "C25744", "Basic", 0.002, "K1_NC_FB pull-up", pins_0402)
    comps["R26"] = ("10k", "Resistor_SMD", "R_0402_1005Metric", "C25744", "Basic", 0.002, "K1_NO_FB pull-up", pins_0402)

    nets["RELAY_GATE"].append(("R_K1B", "1"))
    nets["K1B_LED_A"] = [("R_K1B", "2"), ("K1B", "1")]
    nets["TX_GATE"].append(("R_K2B", "1"))
    nets["K2B_LED_A"] = [("R_K2B", "2"), ("K2B", "1")]
    nc[:] = [m for m in nc if m not in {("U1", "9"), ("U1", "10")}]
    nets["K1_NC_FB"] = [("U1", "9"), ("R25", "2"), ("K1B", "3")]
    nets["K1_NO_FB"] = [("U1", "10"), ("R26", "2"), ("K2B", "3")]
    for m in (("R25", "1"), ("R26", "1")):
        nets["+3V3"].append(m)
    for m in (("K1B", "4"), ("K2B", "4")):
        nets["GND"].append(m)

    # B2: True hardware break-before-make delay stage (~4.7 ms fast > 3.0 ms K1 T_off max, < 20 ms slow, < 30 mA U6.7 discharge)
    comps["R_BBM"] = ("100k", "Resistor_SMD", "R_0402_1005Metric", "C25741", "Basic", 0.002, "BBM delay resistor (fast > 3.0 ms K1 Toff)", pins_0402)
    comps["C_BBM"] = ("100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", 0.01, "BBM delay capacitor", pins_c0402)
    comps["D_BBM"] = ("BAT54S,215", "Package_TO_SOT_SMD", "SOT-23", "C47546", "Extended", 0.02, "BBM fast-discharge Schottky", pins_sot23)
    comps["R_BBM_DIS"] = ("100R", "Resistor_SMD", "R_0402_1005Metric", "C25076", "Basic", 0.002, "BBM D_BBM discharge current limit (<30 mA at U6.7)", pins_0402)
    comps["Q_BBM"] = ("Si2302CDS", "Package_TO_SOT_SMD", "SOT-23", "C10488", "Extended", 0.09, "BBM SSR_RTN collapse reset NFET", pins_sot23)
    comps["U_BBM"] = ("SN74LVC1G17DCKR", "Package_TO_SOT_SMD", "SOT-353_SC-70-5", "C10425", "Extended", 0.11, "BBM Schmitt-trigger buffer", pins_sc70_5)
    comps["C_BBM_VDD"] = ("100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", 0.01, "U_BBM local decoupling", pins_c0402)

    nets["TREAD_OK"] = [m for m in nets["TREAD_OK"] if m != ("U6", "6")]
    nets["RELAY_GATE"] = [m for m in nets["RELAY_GATE"] if m != ("U6", "6")]
    nets["RELAY_GATE"].extend([("R_BBM", "1"), ("R_BBM_DIS", "1")])
    nets["BBM_DIS"] = [("R_BBM_DIS", "2"), ("D_BBM", "3")]
    nets["BBM_RC"] = [("R_BBM", "2"), ("D_BBM", "1"), ("C_BBM", "1"), ("Q_BBM", "3"), ("U_BBM", "2")]
    nets["BBM_READY"] = [("U_BBM", "4"), ("U6", "6")]
    nets["+3V3"].extend([("D_BBM", "2"), ("U_BBM", "5"), ("C_BBM_VDD", "1")])
    nets["GND"].extend([("Q_BBM", "2"), ("C_BBM", "2"), ("U_BBM", "3"), ("C_BBM_VDD", "2")])
    nc.append(("U_BBM", "1"))
    nets["SSR_RTN"] = [("Q3", "3"), ("K1", "2"), ("K1B", "2"), ("K2", "2"), ("K2B", "2"), ("Q_BBM", "1")]

    # H1: Power U4 (TPS3700DDCR) from +3V3 with local C_U4 instead of VIN (eliminates sub-POR TREAD_OK float)
    nets["VIN"] = [m for m in nets["VIN"] if m != ("U4", "5")]
    comps["C_U4"] = ("100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", 0.01, "U4 +3V3 local decoupling", pins_c0402)
    nets["+3V3"].extend([("U4", "5"), ("C_U4", "1")])
    nets["GND"].append(("C_U4", "2"))

    # H2: Zero-WARN liveness charge pump margin (Si2302CDS Q3 + 220R R35 + 2x22nF C22/C22B + 51k R34)
    _swap("Q3", "Si2302CDS", "Package_TO_SOT_SMD", "SOT-23", "C10488", "Extended", "Relay liveness low-Vth NFET switch")
    _swap("R35", "220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", "Relay liveness charge-pump limit")
    _swap("R34", "51k", "Resistor_SMD", "R_0402_1005Metric", "C25794", "Basic", "Q3 gate bleed resistor")
    _swap("C22", "22nF", "Capacitor_SMD", "C_0402_1005Metric", "C1532", "Basic", "Relay liveness pump coupling A")
    comps["C22B"] = ("22nF", "Capacitor_SMD", "C_0402_1005Metric", "C1532", "Basic", 0.005, "Relay liveness pump coupling B", pins_c0402)
    nets["PUMP_IN"].append(("C22B", "1"))
    nets["PUMP_AC"].append(("C22B", "2"))

    for ref in ("K1B", "K2B", "R_K1B", "R_K2B", "R25", "R26", "R_BBM", "R_BBM_DIS", "C_BBM", "D_BBM", "Q_BBM", "U_BBM", "C_BBM_VDD", "C22B"):
        if ref not in clusters["W-RLY"]:
            clusters["W-RLY"].append(ref)
    clusters.setdefault("EAST", [])
    if "C_U4" not in clusters["EAST"]:
        clusters["EAST"].append("C_U4")

    # Recovery test pads EN (TP14) and IO0 BOOT (TP15) on B.Cu outside U1 shadow
    tp_fp = comps["TP1"][2]
    comps["TP14"] = ("TP", "TestPoint", tp_fp, "", "none", 0, "Recovery TP EN (B.Cu)", {"1": "1"})
    comps["TP15"] = ("TP", "TestPoint", tp_fp, "", "none", 0, "Recovery TP IO0 BOOT (B.Cu)", {"1": "1"})
    nets.setdefault("EN", [])
    if ("TP14", "1") not in nets["EN"]:
        nets["EN"].append(("TP14", "1"))
    nets.setdefault("IO0", [])
    if ("TP15", "1") not in nets["IO0"]:
        nets["IO0"].append(("TP15", "1"))
    tp_refs = list(base.tp_refs) + ["TP14", "TP15"]

    design = variants.DesignData(
        spec=base.spec,
        components=comps,
        nets=nets,
        nc=nc,
        dnp=dnp,
        tp_refs=tp_refs,
        clusters=clusters,
    )
    qc.verify_qfn_s3_electrical_audit(design, has_usbc=True, strict_all_fw_keys=True)
    return design


def verify_bom_live(use_compact_inductor: bool = False) -> dict:
    """Query JLCPCB catalog API for every LCSC part in the production BOM and assert stock >= 100."""
    sys.path.insert(0, str(PARETO_DIR))
    import catalog_probe as cp
    import qfn_s3_prod_common as qc

    design = build_usbc_horiz_prod_design(use_compact_inductor=use_compact_inductor)
    elec_audit = qc.verify_qfn_s3_electrical_audit(design, has_usbc=True, strict_all_fw_keys=True)
    PROD_DIR.mkdir(parents=True, exist_ok=True)
    ELECTRICAL_AUDIT_JSON.write_text(json.dumps(elec_audit, indent=2) + "\n", encoding="utf-8")
    print(
        f"Electrical audit PASS: VDD_SPI isolated, {len(elec_audit['firmware_gpio_matches'])} GPIOs matched pins.rs, "
        f"CIN={elec_audit['buck_mlcc_bias']['vin']['nominal_uf']}uF, COUT={elec_audit['buck_mlcc_bias']['cout']['nominal_uf']}uF "
        f"(worst {elec_audit['buck_mlcc_bias']['cout']['worst_uf']}uF)"
    )
    groups: dict[str, dict] = {}
    for ref, comp in sorted(design.components.items()):
        lcsc = comp[3]
        if ref in design.dnp or not lcsc or comp[4] == "none":
            continue
        g = groups.setdefault(
            lcsc,
            {
                "lcsc": lcsc,
                "refs": [],
                "value": comp[0],
                "footprint": comp[2],
                "declared_class": comp[4],
            },
        )
        g["refs"].append(ref)

    rows_out: list[dict] = []
    errors: list[str] = []
    for lcsc, g in sorted(groups.items()):
        hits = cp.query(lcsc, 5)
        match = next((h for h in hits if h.get("componentCode") == lcsc), None)
        if match is None:
            errors.append(f"{lcsc} ({','.join(g['refs'])}) NOT FOUND on JLCPCB")
            continue
        s = cp.summarize(match)
        if s["stock"] < 100:
            errors.append(f"{lcsc} ({','.join(g['refs'])}) low stock={s['stock']} < 100")
        rows_out.append({**g, **s})

    summary = {
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_components": len(design.components),
        "dnp_refs": sorted(design.dnp),
        "assembled_parts": sum(len(g["refs"]) for g in groups.values()),
        "unique_bom_lines": len(groups),
        "extended_lines": sum(1 for r in rows_out if r["feeder_class"] == "Extended"),
        "preferred_lines": sum(1 for r in rows_out if r["feeder_class"] == "Preferred"),
        "basic_lines": sum(1 for r in rows_out if r["feeder_class"] == "Basic"),
        "errors": errors,
        "parts": rows_out,
    }
    PROD_DIR.mkdir(parents=True, exist_ok=True)
    BOM_AUDIT_JSON.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    for r in rows_out:
        print(
            f"  {r['lcsc']:10s} {r['feeder_class']:9s} stk={r['stock']:8d} "
            f"${r['unit_price_q5'] or 0:6.4f} pkg={r['package']:16s} | "
            f"fp={r['footprint']:36s} | {','.join(r['refs'])}"
        )
    print(
        f"BOM audit summary: assembled={summary['assembled_parts']}, unique={summary['unique_bom_lines']}, "
        f"ext={summary['extended_lines']}, pref={summary['preferred_lines']}, basic={summary['basic_lines']}, "
        f"dnp={summary['dnp_refs']}, errors={len(errors)}"
    )
    if errors:
        raise RuntimeError("BOM audit failed: " + "; ".join(errors))
    return summary


def _sa_worker_prod(args):
    args_core, use_compact = args
    _patch_variants_build(use_compact)
    import sa_placer

    return sa_placer.run_sa_single(
        *args_core,
        pinned_parts=PINNED_PARTS,
        extra_keepouts=SA_EXTRA_KEEPOUTS,
        tp_keepouts=TP_KEEPOUTS,
        pair_attractions=PAIR_ATTRACTIONS,
    )


def _oracle_worker_prod(args):
    args_core, use_compact = args
    _patch_variants_build(use_compact)
    import oracle

    vname, board_l, board_w, passes, timeout, threads, pl, cand_idx, cand_out, max_att = args_core
    res = oracle.evaluate(
        vname,
        board_l,
        board_w,
        out_dir=cand_out,
        passes=passes,
        timeout=timeout,
        threads=threads,
        place_res=pl,
        max_attempts=max_att,
        rf_keepout_rects=RF_KEEPOUT_RECTS,
        rf_fcu_notrack_rects=RF_FCU_NOTRACK_RECTS,
        rf_match_fcu_ko=RF_MATCH_FCU_KO,
        ep_via_array=True,
        multi_pass_vias=True,
        define_jlc_stackup=True,
        critical_preroutes=True,
    )
    return cand_idx, asdict(res)


def _search_prod_board(
    board_l: float,
    board_w: float,
    use_compact_inductor: bool,
    out_dir: Path,
    restarts: int = 48,
    steps: int = 24000,
    top_k: int = 12,
    workers: int = 12,
) -> dict:
    """Run two-tier SA (with pinned aligned LEDs) + parallel Oracle funnel."""
    _patch_variants_build(use_compact_inductor)
    import oracle
    import sa_placer

    t_all = time.monotonic()
    mode_cycle = ("warm", "cluster", "random")
    param_cycle = ((1.0, 1.0), (1.0, 0.8), (1.5, 1.15))
    sa_tasks = [
        (
            (
                "qfn_s3_ssr_usbc_horiz_4l_prod",
                board_l,
                board_w,
                3000 + r,
                steps,
                *param_cycle[(r // 3) % len(param_cycle)],
                mode_cycle[r % len(mode_cycle)],
            ),
            use_compact_inductor,
        )
        for r in range(restarts)
    ]

    ctx = mp.get_context("spawn")
    sa_results = []
    with ProcessPoolExecutor(max_workers=min(workers, max(1, restarts)), mp_context=ctx) as pool:
        for res in pool.map(_sa_worker_prod, sa_tasks):
            sa_results.append(res)

    t_sa = round(time.monotonic() - t_all, 2)
    legal = [r for r in sa_results if r[0].ok]
    print(
        f"[SA usbc_horiz L={board_l:.1f} W={board_w:.1f} compact_L1={use_compact_inductor} pinned={list(PINNED_PARTS)}] "
        f"legal={len(legal)}/{restarts} in {t_sa}s",
        flush=True,
    )
    if not legal:
        return {"status": "FAIL_PLACE", "board_l": board_l, "board_w": board_w, "legal": 0}

    diverse = sa_placer._select_diverse(legal, top_k=top_k)
    screen_workers = min(4, len(diverse), max(1, workers))
    screen_outs = []

    with tempfile.TemporaryDirectory(prefix="usbc_horiz_prod_screen_") as td:
        screen_tmp = Path(td)
        screen_tasks = [
            (
                ("qfn_s3_ssr_usbc_horiz_4l_prod", board_l, board_w, 12, 150, 2, pl, idx, screen_tmp / f"cand_{idx}", 1),
                use_compact_inductor,
            )
            for idx, (pl, _met) in enumerate(diverse)
        ]
        with ProcessPoolExecutor(max_workers=screen_workers, mp_context=ctx) as pool:
            futs = [pool.submit(_oracle_worker_prod, t) for t in screen_tasks]
            for fut in as_completed(futs):
                cand_res = fut.result()
                screen_outs.append(cand_res)
                print(
                    f"  screen cand {cand_res[0]}: {cand_res[1]['status']} "
                    f"unr={cand_res[1]['unrouted_nets'][:3]} drc={cand_res[1]['drc_violations']} "
                    f"unconn={cand_res[1]['drc_unconnected']}",
                    flush=True,
                )
                if cand_res[1]["status"] == "PASS":
                    for f in futs:
                        f.cancel()
                    break

        def _rank(item):
            ci, r = item
            st = r["status"]
            if st == "PASS":
                return (0, 0, diverse[ci][1].energy)
            if st == "FAIL_DRC":
                return (1, int(r["drc_violations"]) + int(r["drc_unconnected"]), diverse[ci][1].energy)
            if st == "FAIL_ROUTE":
                unr = r["unrouted_nets"]
                has_no_out = any(str(u).startswith("autorouter_no_output") for u in unr)
                return (3 if has_no_out else 2, len(unr), diverse[ci][1].energy)
            return (4, 999, diverse[ci][1].energy)

        screen_outs.sort(key=_rank)
        top_ci, top_sr = screen_outs[0]
        if top_sr["status"] == "PASS":
            final_res = dict(top_sr)
            pl, _ = diverse[top_ci]
            enc_bak = None
            enc_dir = out_dir / "enclosure"
            if enc_dir.exists():
                enc_bak = screen_tmp / "_enclosure_preserve"
                shutil.copytree(enc_dir, enc_bak)
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            shutil.copytree(screen_tmp / f"cand_{top_ci}", out_dir)
            if enc_bak is not None and not (out_dir / "enclosure").exists():
                shutil.copytree(enc_bak, out_dir / "enclosure")
            final_res["board_path"] = str(out_dir / "board.kicad_pcb")
            final_res["use_compact_inductor"] = use_compact_inductor
            (out_dir / "result.json").write_text(json.dumps(final_res, indent=2) + "\n", encoding="utf-8")
            sa_placer.save_placement(pl, out_dir / "placement.json")
            return final_res

        # Stage-2 polish with passes=35, timeout=360, threads=4, max_attempts=2 on top 4 ranked candidates
        for ci, _sr in screen_outs[: min(4, len(screen_outs))]:
            pl, _ = diverse[ci]
            print(f"  [Stage-2 polish] trying cand {ci}...", flush=True)
            r = asdict(
                oracle.evaluate(
                    "qfn_s3_ssr_usbc_horiz_4l_prod",
                    board_l,
                    board_w,
                    out_dir=out_dir,
                    passes=35,
                    timeout=360,
                    threads=4,
                    place_res=pl,
                    max_attempts=2,
                    rf_keepout_rects=RF_KEEPOUT_RECTS,
                    rf_fcu_notrack_rects=RF_FCU_NOTRACK_RECTS,
                    rf_match_fcu_ko=RF_MATCH_FCU_KO,
                    ep_via_array=True,
                    multi_pass_vias=True,
                    define_jlc_stackup=True,
                    critical_preroutes=True,
                )
            )
            print(
                f"  [Stage-2 polish] cand {ci}: {r['status']} drc={r['drc_violations']} "
                f"unconn={r['drc_unconnected']} unr={r['unrouted_nets'][:3]}",
                flush=True,
            )
            if r["status"] == "PASS":
                r["use_compact_inductor"] = use_compact_inductor
                (out_dir / "result.json").write_text(json.dumps(r, indent=2) + "\n", encoding="utf-8")
                sa_placer.save_placement(pl, out_dir / "placement.json")
                return r
        return screen_outs[0][1]


def build_and_verify() -> dict:
    """Place, route, DRC-verify, thermal-verify, and export fab for 60.0 x 26.0 mm production board."""
    res = _search_prod_board(60.0, 26.0, False, PROD_DIR, restarts=36, steps=32000, top_k=10)
    if res.get("status") != "PASS":
        raise RuntimeError(f"60.0 x 26.0 mm placement/routing failed: {res.get('status')}")
    _finalize_winner_board(res)
    return res


def _finalize_winner_board(winner: dict | None = None) -> dict:
    """Attach J1/J2/J3 3D models cleanly, verify fresh DRC, audit, and export fab."""
    if winner is None:
        winner = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
        if winner.get("status") != "PASS":
            raise RuntimeError(f"Cannot finalize non-PASS result.json: {winner.get('status')}")

    import qfn_s3_prod_common as qc

    use_compact = bool(winner.get("use_compact_inductor", False))
    design = build_usbc_horiz_prod_design(use_compact_inductor=use_compact)
    elec_audit = qc.verify_qfn_s3_electrical_audit(design, has_usbc=True, strict_all_fw_keys=True)
    ELECTRICAL_AUDIT_JSON.write_text(json.dumps(elec_audit, indent=2) + "\n", encoding="utf-8")

    board_path = PROD_DIR / "board.kicad_pcb"
    _patch_variants_build(use_compact)
    import oracle
    import sa_placer

    pl = sa_placer.load_placement(PROD_DIR / "placement.json")
    for ref, exp in PINNED_PARTS.items():
        got = pl.place[ref]
        if abs(got[0] - exp[0]) > 0.02 or abs(got[1] - exp[1]) > 0.02 or got[3] != exp[3]:
            raise RuntimeError(f"Pinned {ref} drifted from {exp}: got {got}")

    rb = oracle.OracleBoard(
        design,
        pl,
        PROD_DIR,
        rf_keepout_rects=RF_KEEPOUT_RECTS,
        rf_fcu_notrack_rects=RF_FCU_NOTRACK_RECTS,
        rf_match_fcu_ko=RF_MATCH_FCU_KO,
        ep_via_array=True,
        multi_pass_vias=True,
        define_jlc_stackup=True,
        critical_preroutes=True,
    )
    rb.write_project(board_path.with_suffix(".kicad_pro"), margin=0.0)
    rb.write_rules(board_path.with_suffix(".kicad_dru"))

    step_dst_dir = PROD_DIR / "3d"
    step_dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TREDDY_I_STEP, step_dst_dir / "MJ56881-B011.step")
    _sync_board_properties(board_path, design)
    _attach_j3_wrl(board_path)

    FAB_DIR.mkdir(parents=True, exist_ok=True)
    drc_json = FAB_DIR / "drc.json"
    subprocess.run(
        [
            "kicad-cli", "pcb", "drc", "--refill-zones", "--format", "json",
            "--severity-all", "--output", str(drc_json), str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=120,
    )
    drc_rep = json.loads(drc_json.read_text(encoding="utf-8"))
    n_viol = len(drc_rep.get("violations", []))
    n_unconn = len(drc_rep.get("unconnected_items", []))
    if n_viol != 0 or n_unconn != 0:
        raise RuntimeError(f"Fresh DRC failed: violations={n_viol}, unconnected={n_unconn}")
    print("Fresh kicad-cli DRC (--refill-zones --severity-all): 0 violations, 0 unconnected")

    export_prod_fab(use_compact_inductor=use_compact)
    return winner


def export_prod_fab(use_compact_inductor: bool = False) -> dict:
    """Export Gerbers zip, BOM.csv, and CPL.csv under PROD_DIR/fab/."""
    import pcbnew
    from pcbnew import ToMM

    sys.path.insert(0, str(PARETO_DIR))
    import live_quote as lq

    sys.path.insert(0, str(REPO_ROOT / "hardware" / "rev-i" / "tools"))
    import design as tre_i_design  # noqa: E402

    design = build_usbc_horiz_prod_design(use_compact_inductor=use_compact_inductor)
    spec = design.spec
    board_path = PROD_DIR / "board.kicad_pcb"
    FAB_DIR.mkdir(parents=True, exist_ok=True)
    stage = FAB_DIR / "_gerbers_stage"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)

    layers = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu", "F.Mask", "B.Mask", "F.Paste", "B.Paste", "F.Silkscreen", "B.Silkscreen", "Edge.Cuts"]
    subprocess.run(
        [
            "kicad-cli", "pcb", "export", "gerbers", "--output", str(stage),
            "--layers", ",".join(layers), "--precision", "6", "--no-x2",
            "--subtract-soldermask", "--check-zones", str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=180,
    )
    subprocess.run(
        [
            "kicad-cli", "pcb", "export", "drill", "--output", str(stage),
            "--format", "excellon", "--drill-origin", "absolute",
            "--excellon-zeros-format", "decimal", "--excellon-oval-format", "route",
            "--excellon-units", "mm", str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=180,
    )
    for gjob in stage.glob("*.gbrjob"):
        gjob.unlink()
    lq._normalize_gerbers(stage)

    gerbers_zip = FAB_DIR / "usbc_horiz_52x26_prod-gerbers.zip"
    with zipfile.ZipFile(gerbers_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for member in sorted(stage.iterdir()):
            if not member.is_file():
                continue
            info = zipfile.ZipInfo(member.name, date_time=ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zf.writestr(info, member.read_bytes(), zipfile.ZIP_DEFLATED, 9)
    shutil.rmtree(stage, ignore_errors=True)

    groups: dict[str, list[tuple[str, tuple]]] = {}
    bom_refs: set[str] = set()
    for ref, comp in sorted(design.components.items()):
        if ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        groups.setdefault(comp[3], []).append((ref, comp))
        bom_refs.add(ref)

    bom_buf = io.StringIO(newline="")
    bw = csv.writer(bom_buf, lineterminator="\n")
    bw.writerow(BOM_HEADER)
    for lcsc, members in groups.items():
        first = members[0][1]
        comment = max((m[1][0] for m in members), key=lambda v: (len(v), v))
        refs = [m[0] for m in members]
        bw.writerow([comment, ",".join(refs), first[2], lcsc, first[4], len(refs)])
    bom_csv = FAB_DIR / "BOM.csv"
    bom_csv.write_text(bom_buf.getvalue(), encoding="utf-8")

    rot_offsets = {**dict(tre_i_design.JLC_ROTATION_OFFSET_DEG), **PROD_ROTATION_OFFSET_DEG}
    pos_offsets = {**dict(tre_i_design.JLC_POSITION_OFFSET_MM), **PROD_POSITION_OFFSET_MM}
    board = pcbnew.LoadBoard(str(board_path))
    cpl_rows = []
    cpl_refs: set[str] = set()
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        comp = design.components.get(ref)
        if comp is None or ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        lcsc = comp[3]
        x = ToMM(fp.GetPosition().x)
        y = ToMM(fp.GetPosition().y)
        rot = fp.GetOrientationDegrees()
        side = "B" if fp.GetLayer() == pcbnew.B_Cu else "F"
        dx, dy = pos_offsets.get(lcsc, (0.0, 0.0))
        if dx or dy:
            ang_r = math.radians(rot % 360 if side == "F" else (180 - rot) % 360)
            ox = dx * math.cos(ang_r) + dy * math.sin(ang_r)
            oy = -dx * math.sin(ang_r) + dy * math.cos(ang_r)
            x += ox if side == "F" else -ox
            y += oy
        angle = ((rot % 360 if side == "F" else (180 - rot) % 360) + rot_offsets.get(lcsc, 0)) % 360
        cpl_rows.append((ref, comp[0], comp[2], f"{x:.3f}mm", f"{-y:.3f}mm", f"{angle:.0f}", "Top" if side == "F" else "Bottom"))
        cpl_refs.add(ref)

    if bom_refs != cpl_refs:
        raise RuntimeError(f"BOM/CPL ref mismatch: bom-cpl={bom_refs - cpl_refs}, cpl-bom={cpl_refs - bom_refs}")

    cpl_rows.sort(key=lambda r: r[0])
    cpl_buf = io.StringIO(newline="")
    cw = csv.writer(cpl_buf, lineterminator="\n")
    cw.writerow(CPL_HEADER)
    cw.writerows(cpl_rows)
    cpl_csv = FAB_DIR / "CPL.csv"
    cpl_csv.write_text(cpl_buf.getvalue(), encoding="utf-8")

    print(f"Exported fab package: {gerbers_zip.name}, BOM.csv ({len(groups)} lines), CPL.csv ({len(cpl_rows)} parts)")
    return {
        "gerbers_zip": str(gerbers_zip),
        "bom_csv": str(bom_csv),
        "cpl_csv": str(cpl_csv),
        "layers": spec.copper_layers,
        "thickness_mm": spec.thickness_mm,
        "finish": "LeadFree HASL",
        "pcb_color": spec.pcb_color,
        "pofv": spec.pofv,
        "sides": spec.sides,
        "bom_lines": len(groups),
        "cpl_parts": len(cpl_rows),
    }


def _write_type_c_31_m_12_wrl(wrl_path: Path) -> None:
    """Write a horizontal TYPE-C-31-M-12 VRML 2.0 3D model (1 VRML unit = 2.54 mm).

    In KiCad's F.Cu 3D frame (+X right, +Y North = -Y_pcb, +Z up), the front mouth at
    Y_pcb = +3.65 mm sits at y_wrl = -3.65 mm and the rear body at Y_pcb = -3.70 mm
    sits at y_wrl = +3.70 mm.
    """
    U = 1.0 / 2.54

    def _stadium_ring_xz(rx_s: float, rz_r: float, cz: float, n_arc: int = 14) -> list[tuple[float, float]]:
        pts: list[tuple[float, float]] = []
        for i in range(n_arc + 1):
            a = -math.pi / 2 + math.pi * i / n_arc
            pts.append((rx_s + rz_r * math.cos(a), cz + rz_r * math.sin(a)))
        for i in range(n_arc + 1):
            a = math.pi / 2 + math.pi * i / n_arc
            pts.append((-rx_s + rz_r * math.cos(a), cz + rz_r * math.sin(a)))
        return pts

    def _extrude_hollow_stadium_y(
        w_x: float, h_z: float, r: float, wall: float, cz: float, y0: float, y1: float,
        color: tuple[float, float, float], shin: float = 0.72,
    ) -> str:
        outer = _stadium_ring_xz(w_x / 2.0 - r, r, cz, 14)
        inner = _stadium_ring_xz(w_x / 2.0 - r, max(0.25, r - wall), cz, 14)
        n = len(outer)
        coords: list[tuple[float, float, float]] = []
        for y in (y0, y1):
            for x, z in outer:
                coords.append((x * U, y * U, z * U))
        for y in (y0, y1):
            for x, z in inner:
                coords.append((x * U, y * U, z * U))
        faces: list[tuple[int, ...]] = []
        for i in range(n):
            j = (i + 1) % n
            faces.append((i, j, n + j, n + i))
            faces.append((2 * n + j, 2 * n + i, 3 * n + i, 3 * n + j))
            faces.append((n + i, n + j, 3 * n + j, 3 * n + i))
            faces.append((j, i, 2 * n + i, 2 * n + j))
        c_str = ", ".join(f"{x:.4f} {y:.4f} {z:.4f}" for x, y, z in coords)
        f_str = ", ".join(f"{a}, {b}, {c}, {d}, -1" for a, b, c, d in faces)
        return (
            "Shape {\n"
            f"  appearance Appearance {{ material Material {{ diffuseColor {color[0]:.2f} {color[1]:.2f} {color[2]:.2f} specularColor 0.65 0.65 0.65 shininess {shin:.2f} }} }}\n"
            "  geometry IndexedFaceSet {\n"
            "    solid FALSE\n"
            f"    coord Coordinate {{ point [ {c_str} ] }}\n"
            f"    coordIndex [ {f_str} ]\n"
            "  }\n"
            "}\n"
        )

    def _box(cx: float, cy: float, cz: float, sx: float, sy: float, sz: float, color: tuple[float, float, float], shin: float = 0.25) -> str:
        return (
            "Transform {\n"
            f"  translation {cx * U:.4f} {cy * U:.4f} {cz * U:.4f}\n"
            "  children [ Shape {\n"
            f"    appearance Appearance {{ material Material {{ diffuseColor {color[0]:.2f} {color[1]:.2f} {color[2]:.2f} specularColor 0.45 0.45 0.45 shininess {shin:.2f} }} }}\n"
            f"    geometry Box {{ size {sx * U:.4f} {sy * U:.4f} {sz * U:.4f} }}\n"
            "  } ]\n"
            "}\n"
        )

    parts = [
        "#VRML V2.0 utf8\n",
        # Brushed stainless steel horizontal stadium shell: 8.94 x 3.26 mm, R1.25, mouth at y_wrl=-3.65 to rear +3.60
        _extrude_hollow_stadium_y(8.94, 3.26, 1.25, 0.35, 1.63, -3.65, 3.60, (0.74, 0.76, 0.79), 0.78),
        # Rear dark LCP back-wall insert sealing back of cavity (y_wrl = +2.0..+3.70)
        _box(0.0, 2.85, 1.63, 8.20, 1.70, 2.50, (0.10, 0.10, 0.12), 0.18),
        # Inner central USB-C mating tongue (5.80 x 0.68 mm, y_wrl = -3.05..+2.05)
        _box(0.0, -0.50, 1.63, 5.80, 5.10, 0.68, (0.14, 0.14, 0.16), 0.20),
    ]
    # Gold mating contact strips on both faces of the tongue
    for k in range(8):
        px = -2.10 + k * 0.60
        parts.append(_box(px, -0.80, 1.99, 0.26, 4.10, 0.06, (0.88, 0.72, 0.25), 0.8))
        parts.append(_box(px, -0.80, 1.27, 0.26, 4.10, 0.06, (0.88, 0.72, 0.25), 0.8))
    # 4 through-hole shield solder legs at (+/-4.32, y_pcb=-3.13/+1.05 -> y_wrl=+3.13/-1.05)
    for sx in (-4.32, 4.32):
        parts.append(_box(sx, 3.13, -0.25, 0.35, 1.25, 1.90, (0.72, 0.74, 0.77), 0.7))
        parts.append(_box(sx, -1.05, -0.25, 0.35, 0.90, 1.90, (0.72, 0.74, 0.77), 0.7))

    wrl_path.parent.mkdir(parents=True, exist_ok=True)
    wrl_path.write_text("".join(parts), encoding="utf-8")


def _sync_board_properties(board_path: Path, design) -> None:
    """Sync footprint Value and LCSC fields in ``board.kicad_pcb`` with ``design``."""
    import pcbnew

    board = pcbnew.LoadBoard(str(board_path))
    changed = False
    for fp in board.GetFootprints():
        comp = design.components.get(fp.GetReference())
        if comp is None:
            continue
        if fp.GetValue() != comp[0]:
            fp.SetValue(comp[0])
            changed = True
        for fld in fp.GetFields():
            if fld.GetName() == "LCSC" and fld.GetText() != comp[3]:
                fld.SetText(comp[3])
                changed = True
    if changed:
        pro_p = board_path.with_suffix(".kicad_pro")
        dru_p = board_path.with_suffix(".kicad_dru")
        pro_bak = pro_p.read_bytes() if pro_p.is_file() else None
        dru_bak = dru_p.read_bytes() if dru_p.is_file() else None
        pcbnew.SaveBoard(str(board_path), board)
        if pro_bak is not None:
            pro_p.write_bytes(pro_bak)
        if dru_bak is not None:
            dru_p.write_bytes(dru_bak)


def _attach_j3_wrl(board_path: Path) -> None:
    """Attach local TYPE-C-31-M-12.wrl to J3 so KiCad 10 renders the horizontal USB-C body."""
    import pcbnew

    wrl_path = PROD_DIR / "3d" / "TYPE-C-31-M-12.wrl"
    _write_type_c_31_m_12_wrl(wrl_path)
    board = pcbnew.LoadBoard(str(board_path))
    changed = False
    for fp in board.GetFootprints():
        if fp.GetReference() == "J3":
            models = fp.Models()
            target_uri = "${KIPRJMOD}/3d/TYPE-C-31-M-12.wrl"
            if len(models) == 0:
                m = pcbnew.FP_3DMODEL()
                m.m_Filename = target_uri
                models.append(m)
                changed = True
            elif models[0].m_Filename != target_uri:
                models[0].m_Filename = target_uri
                changed = True
    if changed:
        pro_p = board_path.with_suffix(".kicad_pro")
        dru_p = board_path.with_suffix(".kicad_dru")
        pro_bak = pro_p.read_bytes() if pro_p.is_file() else None
        dru_bak = dru_p.read_bytes() if dru_p.is_file() else None
        pcbnew.SaveBoard(str(board_path), board)
        if pro_bak is not None:
            pro_p.write_bytes(pro_bak)
        if dru_bak is not None:
            dru_p.write_bytes(dru_bak)


def render_3d_views() -> dict[str, str]:
    """Render high-res KiCad 10 3D views for usbc_horiz_52x26_prod."""
    board_path = PROD_DIR / "board.kicad_pcb"
    _attach_j3_wrl(board_path)
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

    views = [
        ("usbc_horiz_52x26_top.png", ["--side", "top", "--zoom", "1.02", "--light-top", "0.88", "--light-side", "0.45", "--light-camera", "0.35"]),
        ("usbc_horiz_52x26_bottom.png", ["--side", "bottom", "--zoom", "1.02", "--light-bottom", "0.88", "--light-side", "0.45", "--light-camera", "0.35"]),
        ("usbc_horiz_52x26_iso_front.png", ["--side", "top", "--perspective", "--floor", "--rotate", "-48,0,32", "--zoom", "0.86", "--light-top", "0.82", "--light-side", "0.52", "--light-camera", "0.38"]),
        ("usbc_horiz_52x26_iso_back.png", ["--side", "top", "--perspective", "--floor", "--rotate", "-48,0,-148", "--zoom", "0.86", "--light-top", "0.82", "--light-side", "0.52", "--light-camera", "0.38"]),
        ("usbc_horiz_52x26_side.png", ["--side", "front", "--perspective", "--floor", "--rotate", "22,0,18", "--zoom", "0.84", "--light-top", "0.85", "--light-side", "0.58", "--light-camera", "0.42"]),
    ]

    rendered: dict[str, str] = {}
    for fname, extra_args in views:
        out_r = RENDERS_DIR / fname
        cmd = [
            "kicad-cli", "pcb", "render",
            "--quality", "high",
            "--use-board-stackup-colors",
            "--background", "opaque",
            "--width", "1600",
            "--height", "1100",
            *extra_args,
            "--output", str(out_r),
            str(board_path),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
        art_dst = ARTIFACT_DIR / fname
        shutil.copy2(out_r, art_dst)
        rendered[fname] = str(art_dst)
        print(f"Rendered {fname} -> {art_dst}")
    return rendered


def _render_scale_comparison(bl: float, bw: float) -> Path:
    """Create crisp 1:1 physical scale comparison PNG comparing TreddyI, pogo_38x26_prod, usbc_horiz, and US Quarter."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    board_path = PROD_DIR / "board.kicad_pcb"
    with tempfile.TemporaryDirectory(prefix="usbc_horiz_alpha_top_") as td:
        alpha_png = Path(td) / "top_alpha.png"
        subprocess.run(
            [
                "kicad-cli", "pcb", "render",
                "--quality", "high",
                "--use-board-stackup-colors",
                "--background", "transparent",
                "--width", "1800",
                "--height", "1200",
                "--side", "top",
                "--zoom", "1.0",
                "--light-top", "0.88",
                "--light-side", "0.45",
                "--light-camera", "0.35",
                "--output", str(alpha_png),
                str(board_path),
            ],
            check=True, capture_output=True, text=True, timeout=180,
        )
        im = Image.open(alpha_png).convert("RGBA")
    arr = np.asarray(im)
    ys, xs = np.where(arr[:, :, 3] > 200)
    crop = im.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))

    px_per_mm = 16.0
    margin_l, margin_t = 120, 95
    w_px = int(124 * px_per_mm)
    h_px = int(66 * px_per_mm)
    canvas = Image.new("RGB", (w_px, h_px), (15, 23, 42))
    draw = ImageDraw.Draw(canvas)

    f_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    f_bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 21)
    f_reg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 18)

    def px(xmm: float, ymm: float) -> tuple[int, int]:
        return (int(round(margin_l + xmm * px_per_mm)), int(round(margin_t + ymm * px_per_mm)))

    draw.text(
        (w_px // 2, 34),
        "True 1:1 Physical Scale Comparison — Inline RJ45s + Flush Side USB-C",
        fill=(248, 250, 252), font=f_title, anchor="mm",
    )

    ti_x0, ti_y0, ti_l, ti_w = 2.0, 2.0, 75.0, 22.0
    for jx0 in (ti_x0 - 1.4, ti_x0 + ti_l - 13.3 + 1.4):
        draw.rectangle([px(jx0, ti_y0 + 3.3), px(jx0 + 13.3, ti_y0 + 3.3 + 15.4)], fill=(51, 65, 85), outline=(148, 163, 184), width=2)
    draw.rectangle([px(ti_x0, ti_y0), px(ti_x0 + ti_l, ti_y0 + ti_w)], fill=(20, 83, 45), outline=(74, 222, 128), width=3)
    draw.multiline_text(
        px(ti_x0 + ti_l / 2.0, ti_y0 + ti_w / 2.0),
        "TreddyI Baseline (Rev I): 75.0 x 22.0 mm (1,650 mm^2)\nESP32-S3-MINI-1U + Mechanical Relay + Horizontal USB-C",
        fill=(248, 250, 252), font=f_bold, anchor="mm", align="center", spacing=8,
    )

    uv_x0, uv_y0 = 2.0, 29.0
    full_l = bl + 2.8
    crop_resized = crop.resize((int(round(full_l * px_per_mm)), int(round(bw * px_per_mm))), Image.Resampling.LANCZOS)
    canvas.paste(crop_resized, px(uv_x0 - 1.4, uv_y0), mask=crop_resized)
    draw.rectangle([px(uv_x0, uv_y0), px(uv_x0 + bl, uv_y0 + bw)], outline=(56, 189, 248), width=3)
    pogo_res_path = PARETO_DIR / "results" / "pogo_38x26_prod" / "result.json"
    pogo_l = float(json.loads(pogo_res_path.read_text(encoding="utf-8")).get("board_l", 40.0)) if pogo_res_path.is_file() else 40.0
    x_pogo = uv_x0 + pogo_l
    delta_pogo = bl - pogo_l
    draw.line([px(x_pogo, uv_y0), px(x_pogo, uv_y0 + bw)], fill=(251, 191, 36), width=3)
    draw.text((px(x_pogo, uv_y0)[0], px(x_pogo, uv_y0)[1] - 10), f"Pogo {pogo_l:.1f}mm (+{delta_pogo:.1f}mm for USB-C)", fill=(251, 191, 36), font=f_reg, anchor="mb")

    draw.multiline_text(
        px(uv_x0 + full_l + 3.0, uv_y0 + bw * 0.48),
        f"usbc_horiz_52x26_prod (4L Economic Top-Only)\n"
        f"PCB: {bl:.1f} x {bw:.1f} mm ({bl * bw:.0f} mm^2) — same footprint as Vert USB-C\n"
        f"{75.0 - bl:.1f} mm shorter ({100.0 * (1.0 - bl / 75.0):.1f}% vs TreddyI) | +{delta_pogo:.1f} mm vs Pogo\n"
        f"{1650.0 - bl * bw:.0f} mm^2 smaller ({100.0 * (1.0 - bl * bw / 1650.0):.1f}% area reduction)",
        fill=(224, 242, 254), font=f_bold, anchor="lm", spacing=10,
    )

    q_cx, q_cy, q_r = 96.0, 13.0, 24.26 / 2.0
    draw.ellipse([px(q_cx - q_r, q_cy - q_r), px(q_cx + q_r, q_cy + q_r)], fill=(71, 85, 105), outline=(203, 213, 225), width=3)
    draw.multiline_text(
        px(q_cx, q_cy),
        "US Quarter\n24.26 mm dia\n(1:1 scale)",
        fill=(248, 250, 252), font=f_reg, anchor="mm", align="center", spacing=6,
    )

    sb0 = px(2.0, 57.5)
    sb1 = px(12.0, 57.5)
    draw.line([sb0, sb1], fill=(250, 204, 21), width=5)
    draw.text((sb1[0] + 12, sb1[1]), "10.0 mm (1:1 scale)", fill=(250, 204, 21), font=f_reg, anchor="lm")

    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    out_local = RENDERS_DIR / "usbc_horiz_52x26_scale_compare.png"
    out_art = ARTIFACT_DIR / "usbc_horiz_52x26_scale_compare.png"
    canvas.save(out_local)
    shutil.copy2(out_local, out_art)
    return out_art


async def _run_live_quote_async() -> dict:
    sys.path.insert(0, str(PARETO_DIR))
    sys.path.insert(0, str(REPO_ROOT / "hardware" / "rev-e" / "tools"))
    import econ_probe as ep
    import jlc_quote as jq

    res_meta = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
    gerbers_zip = FAB_DIR / "usbc_horiz_52x26_prod-gerbers.zip"
    bom_csv = FAB_DIR / "BOM.csv"
    cpl_csv = FAB_DIR / "CPL.csv"
    if not (gerbers_zip.is_file() and bom_csv.is_file() and cpl_csv.is_file()):
        raise FileNotFoundError(f"Missing fab files in {FAB_DIR}; run --build first")

    jq.UPLOAD_ALLOWED_DIRS = (FAB_DIR.resolve(),)
    result: dict = {
        "probed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "id": "usbc_horiz_52x26_prod",
        "board_l": res_meta["board_l"],
        "board_w": res_meta["board_w"],
        "layers": res_meta["layers"],
        "pcba_type_requested": "Economic",
        "side": "Top Side",
        "qty": 5,
        "warnings": [],
    }
    gerbers = jq.load_upload(gerbers_zip, "gerbers")
    bom_up = jq.load_upload(bom_csv, "bom")
    cpl_up = jq.load_upload(cpl_csv, "cpl")

    async with await jq.open_browser(headed=False) as context:
        await ep.guard_network(context, PROD_DIR / "quote_requests.log", result)
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(90000)
        try:
            await page.goto(jq.JLC_QUOTE_URL, wait_until="load")
            await page.wait_for_timeout(3000)
            await ep.check_no_captcha_or_login(page)
            await page.wait_for_function(
                "() => Boolean(document.querySelector('input[type=file]') && document.body && document.body.innerText && (document.body.innerText.includes('Add gerber file') || document.body.innerText.includes('Re-Upload')))",
                timeout=45000,
            )
            await page.wait_for_timeout(1500)
            await ep.check_no_captcha_or_login(page)
            await ep.assert_cart_zero(page, "start", result)

            await page.locator("input[type=file]").first.set_input_files(gerbers.payload())
            await page.wait_for_function(
                "() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Detected 4 layer'))",
                timeout=120_000,
            )
            await page.wait_for_timeout(3500)

            await ep.option(page, "PCB Thickness", "1.6mm")
            await ep.option(page, "PCB Color", "Green")
            await ep.option(page, "Surface Finish", "LeadFree HASL")
            result["bare_board_charges"] = ep.charges_block(await jq.body_text(page))

            await jq.guarded_click(page, "div.switch-box")
            await page.wait_for_timeout(2500)
            await ep.handle_dialogs_stay_economic(page, result, "enable-pcba", allow_switch_to_standard=False)

            await jq.guarded_click(page, 'button:visible:text-is("Economic")')
            await page.wait_for_timeout(1800)
            await ep.handle_dialogs_stay_economic(page, result, "pcba-tier", allow_switch_to_standard=False)

            await jq.guarded_click(page, 'button:visible:text-is("Top Side")')
            await page.wait_for_timeout(1800)
            await ep.handle_dialogs_stay_economic(page, result, "pcba-side", allow_switch_to_standard=False)

            result["pcba_type_selected"] = await ep.selected(page, "PCBA Type")
            result["assembly_side_selected"] = await ep.selected(page, "Assembly Side")
            result["assembly_page_charges"] = ep.charges_block(await jq.body_text(page))
            print(f"[quote] Selected: PCBA={result['pcba_type_selected']} Side={result['assembly_side_selected']}", flush=True)

            await page.wait_for_timeout(3000)
            await ep.go_to_bom_upload_and_process(page, result, bom_up, cpl_up)
            lcsc_map = jq.bom_lcsc_by_reference(bom_up.data)
            for _ in range(55):
                cand = None
                for r in await page.locator("tr:has(label.el-checkbox:not(.is-checked)):visible").element_handles():
                    cells = await r.evaluate("r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))")
                    info = ep.bom_row_info(cells)
                    if info:
                        for c_txt in cells[:2]:
                            c_refs = [x.strip() for x in c_txt.split(",") if x.strip()]
                            if c_refs and all(x in lcsc_map for x in c_refs):
                                info["refs"] = c_refs
                                break
                        cand = (r, info)
                        break
                if cand is None:
                    break
                r, info = cand
                wanted = {lcsc_map.get(ref) for ref in info["refs"]}
                if set(info["lcsc"]) != wanted or "No Part Selected" in info["detail"]:
                    raise jq.QuoteError(f"BOM mismatch on {info['refs']}: {info['lcsc']} vs {wanted} | {info['detail']}")
                cb = await r.query_selector("label.el-checkbox")
                await cb.click()
                await page.wait_for_timeout(1400)
                await ep.handle_dialogs_stay_economic(page, result, f"confirm-{info['refs'][0]}", allow_switch_to_standard=False)

            flat = " ".join((await jq.body_text(page)).split())
            m = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
            if m:
                result["parts_detected"], result["parts_confirmed"] = int(m.group(1)), int(m.group(2))
            print(f"[quote] BOM confirmed: {result.get('parts_confirmed')}/{result.get('parts_detected')}", flush=True)

            ep.require_no_blocked(result)
            await ep.next_step(page, result, "smt")
            await page.wait_for_timeout(3500)
            await ep.handle_dialogs_stay_economic(page, result, "bom-next", allow_switch_to_standard=False)
            await page.wait_for_selector("canvas", timeout=180_000)
            await page.wait_for_timeout(7000)
            if "offset from the PCB" in await jq.body_text(page):
                result["warnings"].append("JLC reports placements offset from the PCB")
                await jq.guarded_click(page, 'text="Cancel" >> visible=true')
                await page.wait_for_timeout(1500)
            await ep.handle_dialogs_stay_economic(page, result, "preview", allow_switch_to_standard=False)

            preview_local = PROD_DIR / "jlc_placement_preview.png"
            preview_art = ARTIFACT_DIR / "usbc_horiz_52x26_jlc_preview.png"
            try:
                await page.wait_for_function(
                    "() => !document.body.innerText.includes('Rendering 3D models')",
                    timeout=30_000,
                )
            except Exception:
                pass
            canvas_loc = page.locator("canvas").first
            await page.evaluate(
                "() => { const c = document.querySelector('canvas'); if (c) c.scrollIntoView({block: 'center', inline: 'center'}); }"
            )
            await page.wait_for_timeout(1800)
            await canvas_loc.screenshot(path=str(preview_local))
            shutil.copy2(preview_local, preview_art)
            result["placement_preview_png"] = str(preview_art)
            print(f"[quote] Saved placement preview -> {preview_art}", flush=True)

            ep.require_no_blocked(result)
            await ep.next_step(page, result, "smt")
            await page.wait_for_timeout(2500)
            await ep.handle_dialogs_stay_economic(page, result, "preview-next", allow_switch_to_standard=False)
            await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=180_000)
            await jq.disable_ordering(page)
            await page.wait_for_timeout(3500)
            await jq.disable_ordering(page)

            text = await jq.body_text(page)
            result["charges"] = jq.parse_charges(text)
            result["price_drawer"] = ep.charges_block(text)
            jq.charge_warnings(result)
            await ep.assert_cart_zero(page, "end", result)
            ep.require_no_blocked(result)
            result["live_total_usd"] = float(result["charges"].get("Total Price", 0.0))
            result["safety"] = {
                "cart_always_zero": (result.get("cart_badge_start") == "0" and result.get("cart_badge_end") == "0"),
                "blocked_requests_total": len(result.get("blocked_requests", [])),
            }
            LIVE_QUOTE_JSON.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[quote] Live JLCPCB Total=${result['live_total_usd']:.2f} | Safety={result['safety']}", flush=True)
            return result
        finally:
            await context.unroute("**/*")


def main() -> int:
    ap = argparse.ArgumentParser(description="Build, quote, and 3D-render production usbc_horiz 52x26 board")
    ap.add_argument("--verify-bom", action="store_true")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--finalize-only", action="store_true")
    ap.add_argument("--export-only", action="store_true")
    ap.add_argument("--render", action="store_true")
    ap.add_argument("--scale-only", action="store_true")
    ap.add_argument("--quote", action="store_true")
    args = ap.parse_args()

    if args.verify_bom:
        verify_bom_live(use_compact_inductor=False)
    if args.build:
        verify_bom_live(use_compact_inductor=False)
        build_and_verify()
    elif args.finalize_only:
        _finalize_winner_board()
    elif args.export_only:
        res_meta = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
        export_prod_fab(use_compact_inductor=bool(res_meta.get("use_compact_inductor", False)))
    if args.render:
        render_3d_views()
    if args.scale_only:
        res_meta = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
        scale_path = _render_scale_comparison(float(res_meta["board_l"]), float(res_meta["board_w"]))
        print(f"Rendered scale comparison -> {scale_path}")
    if args.quote:
        try:
            asyncio.run(_run_live_quote_async())
        except Exception as exc:
            print("LIVE QUOTE FAILED:", exc)
            traceback.print_exc()
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
