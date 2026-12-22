#!/usr/bin/env python3
"""Parametric electrical/BOM/stackup variants for the Treddy Pareto study.

All variants derive cleanly from ``hardware/TreddyI/tools/design.py`` without
modifying any file outside ``hardware/pareto/``.  Every footprint is verified
against KiCad 10's installed libraries and ``hardware/TreddyI/kicad/*.pretty``.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

PARETO_ROOT = Path(__file__).resolve().parent
TREDDY_I_ROOT = PARETO_ROOT.parent / "TreddyI"
sys.path.insert(0, str(TREDDY_I_ROOT / "tools"))

import design as base_design  # noqa: E402
import layout as base_layout  # noqa: E402

CATALOG_PATH = PARETO_ROOT / "catalog.json"

FOOTPRINT_ROOTS = (
    TREDDY_I_ROOT / "kicad",
    base_design.REV_E_STOCK_FP_DIR,
    base_design.KICAD_STOCK_FP_DIR,
)


def footprint_dir(lib: str, name: str | None = None) -> Path:
    for root in FOOTPRINT_ROOTS:
        p = root / f"{lib}.pretty"
        if p.is_dir() and (name is None or (p / f"{name}.kicad_mod").is_file()):
            return p
    raise FileNotFoundError(f"missing footprint {lib}:{name}")


def _pin_set(lib: str, name: str) -> frozenset[str]:
    import pcbnew

    fp = pcbnew.FootprintLoad(str(footprint_dir(lib, name)), name)
    if fp is None:
        raise ValueError(f"cannot load {lib}:{name}")
    nums = {str(p.GetNumber()) for p in fp.Pads() if str(p.GetNumber())}
    return frozenset(nums)


# Verified datasheet pin mappings used ONLY for Pareto layout/routing feasibility.
# WROOM-1U (40 perimeter pins + 1 EP)
WROOM1U_MAP = {
    "GND": ("1", "40", "41"),
    "+3V3": ("2",),
    "EN": ("3",),
    "K1_NC_FB": ("4",),
    "K1_NO_FB": ("5",),
    "TREAD_OK_MCU": ("6",),
    "VBUS_PRESENT_N": ("7",),
    "TX_ENABLE": ("8",),
    "PIN3_RX": ("9",),
    "ESP_TX": ("10",),
    "CONS_RX": ("11",),
    "RELAY_PULSE": ("12",),
    "USB_DN_R": ("13",),
    "USB_DP_R": ("14",),
    "RELAY_CMD": ("23",),
    "IO0": ("27",),
    "STATUS_LED": ("31",),
    "U0RXD": ("36",),
    "U0TXD": ("37",),
}

# ESP32-S3FN8 QFN-56 (56 perimeter pins + 57 EP)
S3_QFN56_MAP = {
    "+3V3": ("1", "3", "4", "20", "29", "55", "56"),
    "RF_ANT": ("2",),
    "EN": ("5",),
    "K1_NC_FB": ("9",),
    "K1_NO_FB": ("10",),
    "TREAD_OK_MCU": ("11",),
    "VBUS_PRESENT_N": ("12",),
    "TX_ENABLE": ("13",),
    "PIN3_RX": ("14",),
    "ESP_TX": ("15",),
    "CONS_RX": ("16",),
    "RELAY_PULSE": ("19",),
    "USB_DN_R": ("24",),
    "USB_DP_R": ("25",),
    "RELAY_CMD": ("26",),
    "STATUS_LED": ("36",),
    "IO0": ("42",),
    "U0TXD": ("43",),
    "U0RXD": ("44",),
    "XTAL_N": ("53",),
    "XTAL_P": ("54",),
    "GND": ("57",),
}

# ESP32-C3FH4 QFN-32 (32 perimeter pins + 33 EP)
C3_QFN32_MAP = {
    "RF_ANT": ("1",),
    "+3V3": ("2", "3", "17", "26", "31", "32"),
    "EN": ("7",),
    "K1_NC_FB": ("9",),
    "K1_NO_FB": ("10",),
    "TREAD_OK_MCU": ("12",),
    "VBUS_PRESENT_N": ("13",),
    "STATUS_LED": ("14",),
    "IO0": ("15",),
    "RELAY_PULSE": ("16",),
    "TX_ENABLE": ("18",),
    "PIN3_RX": ("19",),
    "USB_DN_R": ("21",),
    "USB_DP_R": ("22",),
    "U0RXD": ("24",),
    "U0TXD": ("25",),
    "ESP_TX": ("27",),
    "CONS_RX": ("28",),
    "XTAL_N": ("29",),
    "XTAL_P": ("30",),
    "RELAY_CMD": ("20",),  # GPIO20/21 flexible mux when internal UART via USB-JTAG
    "GND": ("33",),
}


@dataclass(frozen=True)
class VariantSpec:
    name: str
    title: str
    mcu_mode: str         # "mini1u" | "wroom1u" | "s3_qfn56" | "c3_qfn32"
    relay_mode: str       # "g6k" | "hfd4" | "ssr"
    basic_bom: bool       # apply maximum Basic/Preferred swaps ($0 feeder fees)
    copper_layers: int    # 4 | 6
    sides: str            # "F" | "FB"
    pofv: bool            # True (6L filled) | False (open vias)
    jack_overhang: float  # 0.0 (recessed) | 1.4 (flush)
    usbc_overhang: float  # 0.0 (recessed) | 1.4 (flush)
    pcb_color: str = "Green"
    finish: str = "HASL lead free"
    thickness_mm: float = 1.6
    inner_cu_um: float = 15.2
    compact_bom: bool = False
    ultra_compact: bool = False
    pogo_prog: bool = False
    usbc_ultra: bool = False
    usbc_vertical: bool = False
    notes: str = ""


VARIANTS: dict[str, VariantSpec] = {
    "rev_i_std": VariantSpec(
        name="rev_i_std",
        title="Rev I Baseline (4L 1-Side MINI-1U + G6K, Recessed)",
        mcu_mode="mini1u", relay_mode="g6k", basic_bom=False,
        copper_layers=4, sides="F", pofv=False, jack_overhang=0.0, usbc_overhang=0.0,
        notes="Exact TreddyI BOM/rules; sweeps width & tight length vs 90.0x18.2 mm",
    ),
    "rev_i_maxbasic": VariantSpec(
        name="rev_i_maxbasic",
        title="Rev I Max-Basic (4L 1-Side MINI-1U + Basic Swaps, Recessed)",
        mcu_mode="mini1u", relay_mode="g6k", basic_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=0.0, usbc_overhang=0.0,
        notes="Swaps SW/LDO/ESD/BAT54/TPS54331/LM393 to Basic/Preferred (-9 Extended lines)",
    ),
    "econ_wroom": VariantSpec(
        name="econ_wroom",
        title="4L 1-Side WROOM-1U + Basic Swaps (Recessed)",
        mcu_mode="wroom1u", relay_mode="g6k", basic_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=0.0, usbc_overhang=0.0,
        notes="ESP32-S3-WROOM-1U (19.2x18mm castellated) + Basic/Preferred BOM",
    ),
    "qfn_s3": VariantSpec(
        name="qfn_s3",
        title="4L 1-Side ESP32-S3FN8 QFN + G6K + Basic BOM (Recessed)",
        mcu_mode="s3_qfn56", relay_mode="g6k", basic_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=0.0, usbc_overhang=0.0,
        notes="Bare S3 QFN-56 (7x7mm) + 40MHz Xtal + U.FL; tested for Economic PCBA",
    ),
    "qfn_s3_hfd": VariantSpec(
        name="qfn_s3_hfd",
        title="4L 1-Side ESP32-S3FN8 QFN + Slim HFD4 + Basic BOM",
        mcu_mode="s3_qfn56", relay_mode="hfd4", basic_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=0.0, usbc_overhang=0.0,
        notes="6.5mm slim DPDT relay + QFN-56 S3 + Basic/Preferred BOM",
    ),
    "qfn_s3_ssr": VariantSpec(
        name="qfn_s3_ssr",
        title="4L 1-Side ESP32-S3FN8 QFN + GAQY414S PhotoMOS + Basic BOM (Recessed)",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=0.0, usbc_overhang=0.0,
        notes="PhotoMOS NC replaces G6K + 5V LDO + charge pump + driver (14 parts removed)",
    ),
    "qfn_s3_ssr_flush": VariantSpec(
        name="qfn_s3_ssr_flush",
        title="4L 1-Side ESP32-S3FN8 QFN + PhotoMOS + Basic BOM (Flush 1.4mm)",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=1.4, usbc_overhang=1.4,
        notes="Same as qfn_s3_ssr with flush 1.4mm overhang connectors",
    ),
    "qfn_s3_ssr_compact": VariantSpec(
        name="qfn_s3_ssr_compact",
        title="4L 1-Side ESP32-S3FN8 + PhotoMOS + Compact BOM (Flush)",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True, compact_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=1.4, usbc_overhang=1.4,
        notes="Compact Economic 4L BOM (B3U-1000P, SOD-123, C0805, 0402, M-12 USB-C) chasing 50 mm on 4L",
    ),
    "qfn_s3_ssr_4l_2side": VariantSpec(
        name="qfn_s3_ssr_4l_2side",
        title="4L 2-Side ESP32-S3FN8 + PhotoMOS + Compact BOM (Flush)",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True, compact_bom=True,
        copper_layers=4, sides="FB", pofv=False, jack_overhang=1.4, usbc_overhang=1.4,
        notes="Two-sided 4L open-via + compact QFN/SSR BOM targeting L=50 mm without 6L POFV cost",
    ),
    "qfn_c3_ssr": VariantSpec(
        name="qfn_c3_ssr",
        title="4L 1-Side ESP32-C3FH4 QFN-32 + PhotoMOS + Basic BOM (Recessed)",
        mcu_mode="c3_qfn32", relay_mode="ssr", basic_bom=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=0.0, usbc_overhang=0.0,
        notes="Lowest-cost ESP32-C3 (QFN-32 5x5mm) + PhotoMOS + Basic BOM (RISC-V firmware port)",
    ),
    "rev_i_2side": VariantSpec(
        name="rev_i_2side",
        title="4L 2-Side MINI-1U + G6K + Basic BOM (Flush)",
        mcu_mode="mini1u", relay_mode="g6k", basic_bom=True,
        copper_layers=4, sides="FB", pofv=False, jack_overhang=1.4, usbc_overhang=1.4,
        notes="Two-sided 4L open-via assembly with flush jacks",
    ),
    "qfn_s3_ssr_6l": VariantSpec(
        name="qfn_s3_ssr_6l",
        title="6L POFV 2-Side ESP32-S3FN8 + PhotoMOS (Flush)",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True,
        copper_layers=6, sides="FB", pofv=True, jack_overhang=1.4, usbc_overhang=1.4,
        pcb_color="Green", finish="ENIG", thickness_mm=1.2, inner_cu_um=30.0,
        notes="Shortest possible board with 6L POFV + S3 QFN-56 + PhotoMOS",
    ),
    "qfn_s3_ssr_pogo_4l": VariantSpec(
        name="qfn_s3_ssr_pogo_4l",
        title="4L 1-Side S3FN8 + SSOP-4 SSR + Ultra-Compact + Tag-Connect Pogo",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True, compact_bom=True,
        ultra_compact=True, pogo_prog=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=1.4, usbc_overhang=0.0,
        notes="Drops USB-C + ESD + VBUS detect + buttons for TC2030-IDC-NL pogo pads + miniature SSR/XTAL/RF (~38-44mm target on 4L Economic)",
    ),
    "qfn_s3_ssr_pogo_4l_2side": VariantSpec(
        name="qfn_s3_ssr_pogo_4l_2side",
        title="4L 2-Side S3FN8 + SSOP-4 SSR + Ultra-Compact + Tag-Connect Pogo",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True, compact_bom=True,
        ultra_compact=True, pogo_prog=True,
        copper_layers=4, sides="FB", pofv=False, jack_overhang=1.4, usbc_overhang=0.0,
        notes="Two-sided 4L open-via + Tag-Connect pogo flashing + miniature passives pushing well below 40mm on 4L",
    ),
    "qfn_s3_ssr_pogo_6l": VariantSpec(
        name="qfn_s3_ssr_pogo_6l",
        title="6L POFV 2-Side S3FN8 + SSOP-4 SSR + Ultra-Compact + Tag-Connect Pogo",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True, compact_bom=True,
        ultra_compact=True, pogo_prog=True,
        copper_layers=6, sides="FB", pofv=True, jack_overhang=1.4, usbc_overhang=0.0,
        pcb_color="Green", finish="ENIG", thickness_mm=1.2, inner_cu_um=30.0,
        notes="Ultra-short 6L POFV + S3FN8 + SSOP-4 SSR + TC2030 pogo pushing toward 30mm",
    ),
    "qfn_c3_ssr_pogo_6l": VariantSpec(
        name="qfn_c3_ssr_pogo_6l",
        title="6L POFV 2-Side ESP32-C3FH4 + SSOP-4 SSR + Ultra-Compact + Tag-Connect Pogo",
        mcu_mode="c3_qfn32", relay_mode="ssr", basic_bom=True, compact_bom=True,
        ultra_compact=True, pogo_prog=True,
        copper_layers=6, sides="FB", pofv=True, jack_overhang=1.4, usbc_overhang=0.0,
        pcb_color="Green", finish="ENIG", thickness_mm=1.2, inner_cu_um=30.0,
        notes="6L POFV with QFN-32 C3FH4 (5x5mm) via-in-pad + SSOP-4 SSR + TC2030 pogo pushing absolute inline RJ45 floor",
    ),
    "qfn_s3_ssr_usbc_ultra_4l": VariantSpec(
        name="qfn_s3_ssr_usbc_ultra_4l",
        title="4L 1-Side S3FN8 + SSOP-4 SSR + Ultra-Compact USB-C (Flush, No Buttons)",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True, compact_bom=True,
        ultra_compact=True, pogo_prog=False, usbc_ultra=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=1.4, usbc_overhang=1.4,
        notes="Horizontal TYPE-C-31-M-12 USB-C + ESP32-S3FN8 native USB-JTAG (drops SW1/SW2) + SC-70/VSON-8/0603 ultra-compact swaps targeting 44x21mm on 4L 1-side Economic",
    ),
    "qfn_c3_ssr_usbc_ultra_4l": VariantSpec(
        name="qfn_c3_ssr_usbc_ultra_4l",
        title="4L 1-Side C3FH4 + SSOP-4 SSR + Ultra-Compact USB-C (Flush, No Buttons)",
        mcu_mode="c3_qfn32", relay_mode="ssr", basic_bom=True, compact_bom=True,
        ultra_compact=True, pogo_prog=False, usbc_ultra=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=1.4, usbc_overhang=1.4,
        notes="Horizontal TYPE-C-31-M-12 USB-C + ESP32-C3FH4 QFN-32 + SC-70/VSON-8/0603 ultra-compact swaps targeting <=44x21mm on 4L 1-side Economic",
    ),
    "qfn_s3_ssr_usbc_vert_4l": VariantSpec(
        name="qfn_s3_ssr_usbc_vert_4l",
        title="4L 1-Side S3FN8 + SSOP-4 SSR + Ultra-Compact Vertical USB-C (No Buttons)",
        mcu_mode="s3_qfn56", relay_mode="ssr", basic_bom=True, compact_bom=True,
        ultra_compact=True, pogo_prog=False, usbc_ultra=True, usbc_vertical=True,
        copper_layers=4, sides="F", pofv=False, jack_overhang=1.4, usbc_overhang=0.0,
        notes="Vertical top-entry GT-USB-7051A (C2843970, 9.99x6.45mm, -37.6mm^2, free 0/90/180/270 placement) + ESP32-S3FN8 native USB-JTAG + ultra-compact swaps on 4L 1-side Economic",
    ),
}


@dataclass
class DesignData:
    spec: VariantSpec
    components: dict[str, tuple]
    nets: dict[str, list[tuple[str, str]]]
    nc: list[tuple[str, str]]
    dnp: set[str]
    tp_refs: list[str]
    clusters: dict[str, list[str]]


def build_variant(name: str) -> DesignData:
    spec = VARIANTS[name]
    comps = {k: tuple(v) for k, v in base_design.COMPONENTS.items()}
    nets = {k: list(v) for k, v in base_design.NETS.items()}
    nc = list(base_design.NC)
    dnp = set(base_design.DNP)

    def _remove_ref(ref: str):
        comps.pop(ref, None)
        dnp.discard(ref)
        for n, members in list(nets.items()):
            nets[n] = [m for m in members if m[0] != ref]
            if not nets[n]:
                nets.pop(n)
        nc[:] = [m for m in nc if m[0] != ref]

    def _swap_part(ref: str, value: str, lib: str, fp_name: str, lcsc: str, jlc_class: str):
        old = comps[ref]
        pins = _pin_set(lib, fp_name)
        comps[ref] = (value, lib, fp_name, lcsc, jlc_class, old[5], old[6], pins)

    # 1. Basic / Preferred BOM swaps
    if spec.basic_bom:
        # Switches: C231329 -> C318884 TS-1187A Basic (same pins 1, 2)
        for sw in ("SW1", "SW2"):
            _swap_part(sw, "TS-1187A", "Button_Switch_SMD", "SW_Push_1P1T_XKB_TS-1187A", "C318884", "Basic")
        # 5V LDO: U5 TPS70950 (5-pin) -> 78L05 SOT-89-3 C71136 Basic (1=OUT, 2=GND, 3=IN)
        if spec.relay_mode != "ssr":
            _remove_ref("U5")
            pins_89 = _pin_set("Package_TO_SOT_SMD", "SOT-89-3")
            comps["U5"] = ("78L05G-AB3-R", "Package_TO_SOT_SMD", "SOT-89-3", "C71136", "Basic", 0.08, "5V LDO Basic", pins_89)
            nets["+5V_RLY"].append(("U5", "1"))
            nets["GND"].append(("U5", "2"))
            nets["+8V_F"].append(("U5", "3"))
        # USB ESD: U3 USBLC6-2P6 -> SRV05-4 C85364 Pref (1=IO1, 2=GND, 3=IO2, 4=IO3, 5=VCC, 6=IO4)
        _remove_ref("U3")
        pins_sot23_6 = _pin_set("Package_TO_SOT_SMD", "SOT-23-6")
        comps["U3"] = ("SRV05-4-P-T7", "Package_TO_SOT_SMD", "SOT-23-6", "C85364", "Preferred", 0.21, "USB ESD Pref", pins_sot23_6)
        nets["USB_DP_R"].append(("U3", "1"))
        nets["GND"].append(("U3", "2"))
        nets["USB_DN_R"].append(("U3", "3"))
        nets["+3V3"].append(("U3", "5"))
        nc.extend([("U3", "4"), ("U3", "6")])
        # Diode array D8 -> BAV99 C2500 Basic (same SOT-23 3-pin)
        comps["D8"] = ("BAV99,215", "Package_TO_SOT_SMD", "SOT-23", "C2500", "Basic", 0.011, "Diode pair Basic", _pin_set("Package_TO_SOT_SMD", "SOT-23"))
        # 560R -> 510R Basic C25123
        for r in ("R9", "R35"):
            if r in comps:
                comps[r] = ("510R",) + comps[r][1:3] + ("C25123", "Basic") + comps[r][5:]
        # R19 255k -> 100k Basic C25744/C25803 (approx ratio for study)
        if "R19" in comps:
            comps["R19"] = ("240k",) + comps["R19"][1:3] + ("C25769", "Basic") + comps["R19"][5:]
        # USB-C: TYPE-C-31-M-22 C530612 -> C165948 ($0.188, 0 special fee, same 16P pattern)
        comps["J3"] = ("TYPE-C-31-M-12",) + comps["J3"][1:3] + ("C165948", "Extended") + comps["J3"][5:]
        # D3 SMF10A -> SMB/SMA Basic? Keep SMF10A for 10V tight TVS clamp, or swap B340/SMAJ15A if ultra-budget; keep SMF10A safe!

    # 2. Relay swap
    if spec.relay_mode == "hfd4":
        # Slimmer 6.5mm DPDT mechanical relay with same 8-pin footprint class
        comps["K1"] = ("HFD4/5-SR", "Relay_SMD", "Relay_DPDT_AXICOM_IMSeries_JLeg", "C64399", "Extended", 1.45,
                       "Slim DPDT 5V relay", _pin_set("Relay_SMD", "Relay_DPDT_AXICOM_IMSeries_JLeg"))
    elif spec.relay_mode == "ssr":
        # Replace mechanical DPDT + 5V LDO + charge pump + NPN coil driver with GAQY414S SOP-4 NC PhotoMOS
        # cutting 14+ parts (coil driver + 5V regulator + charge pump) while preserving CONS6<->MOT6 fail-closed NC!
        for r in ("K1", "Q1", "D4", "U5", "Q3", "D8", "C16", "C22", "C23",
                  "R9", "R10", "R24", "R25", "R26", "R34", "R35", "K1_NC", "K1_NO", "TP6", "TP9", "TP12", "TP13"):
            _remove_ref(r)
        for n in ("+5V_RLY", "RELAY_SW", "RELAY_RTN", "PUMP_AC", "Q3_G", "K1_NC_FB", "K1_NO_FB", "Q1_B", "RELAY_PULSE"):
            nets.pop(n, None)
        # Re-add CONS6<->MOT6 pass-through across GAQY414S pins 3 & 4 (pins 1/2 are LED input)
        pins_sop4 = _pin_set("Package_SO", "SOP-4_3.8x4.1mm_P2.54mm")
        comps["K1"] = ("GAQY414S", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C19188667", "Extended", 1.34, "Form-B PhotoMOS NC", pins_sop4)
        nets["GND"].append(("K1", "2"))
        nets["RELAY_CMD"].append(("K1", "1"))
        nets["CONS6"].append(("K1", "3"))
        nets["MOT6"].append(("K1", "4"))
        # TX_DRV switches onto MOT6 via a Form-A PhotoMOS SSR driven by TX_ENABLE
        comps["K2"] = ("TLP241A-NO", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C19188667", "Extended", 1.34, "Form-A SSR TX inject", pins_sop4)
        nets["TX_ENABLE"].append(("K2", "1"))
        nets["GND"].append(("K2", "2"))
        nets["TX_DRV"].append(("K2", "3"))
        nets["MOT6"].append(("K2", "4"))

    # 2b. Compact courtyard swaps (keeps all electrical nets, cuts ~110 mm^2 F-side area)
    if spec.compact_bom:
        for sw in ("SW1", "SW2"):
            if sw in comps:
                _swap_part(sw, "B3U-1000P", "Button_Switch_SMD", "SW_SPST_B3U-1000P", "C231329", "Extended")
        if "D1" in comps:
            _swap_part("D1", "B5819W", "Diode_SMD", "D_SOD-123", "C8598", "Basic")
        for cap in ("C1", "C6"):
            if cap in comps:
                _swap_part(cap, "22uF/16V X5R 0805", "Capacitor_SMD", "C_0805_2012Metric", "C45783", "Basic")
        if "LED1" in comps:
            _swap_part("LED1", "LED-0402W", "LED_SMD", "LED_0402_1005Metric", "C72041", "Basic")
        if "LED2" in comps:
            _swap_part("LED2", "LED-0402R", "LED_SMD", "LED_0402_1005Metric", "C84256", "Basic")
        if "R17" in comps:
            _swap_part("R17", "150k", "Resistor_SMD", "R_0402_1005Metric", "C25757", "Basic")
        if "J3" in comps:
            _swap_part("J3", "TYPE-C-31-M-12", "Connector_USB", "USB_C_Receptacle_HRO_TYPE-C-31-M-12", "C165948", "Extended")
            for n, members in nets.items():
                nets[n] = [("J3", "S1") if m == ("J3", "SH") else m for m in members]
            nc[:] = [("J3", "S1") if m == ("J3", "SH") else m for m in nc]

    # 2c. Pogo programming option: drop USB-C, ESD, VBUS sense, SW1/SW2 -> TC2030-IDC-NL 6-pad bench flash
    if spec.pogo_prog:
        for r in ("J3", "U3", "Q2", "SW1", "SW2", "R4", "R5", "R15", "R16", "R29", "R30", "C11", "C13", "C14"):
            _remove_ref(r)
        for n in ("VBUS", "USB_DN", "USB_DP", "USB_DN_R", "USB_DP_R", "USB_DN_MCU", "USB_DP_MCU", "CC1", "CC2", "VBUS_PRESENT_N"):
            nets.pop(n, None)
        for r in [k for k in list(comps.keys()) if k.startswith("TP")]:
            if not any(m[0] == r for ms in nets.values() for m in ms):
                _remove_ref(r)
        pins_tc = _pin_set("Connector", "Tag-Connect_TC2030-IDC-NL_2x03_P1.27mm_Vertical")
        comps["J_PROG"] = (
            "TC2030-IDC-NL", "Connector", "Tag-Connect_TC2030-IDC-NL_2x03_P1.27mm_Vertical",
            "", "none", 0.0, "6-pad Tag-Connect pogo flash header (bare PCB pads)", pins_tc,
        )
        for pnum, net_name in (("1", "+3V3"), ("2", "U0TXD"), ("3", "U0RXD"), ("4", "EN"), ("5", "IO0"), ("6", "GND")):
            nets.setdefault(net_name, []).append(("J_PROG", pnum))

    # 3. MCU swap (always preserve exact net names used by remaining parts)
    if spec.mcu_mode != "mini1u":
        old_u1_pins = {n: [m for m in ms if m[0] == "U1"] for n, ms in nets.items()}
        _remove_ref("U1")
        if spec.mcu_mode == "wroom1u":
            lib, fp_name, lcsc, val = "RF_Module", "ESP32-S3-WROOM-1U", "C2980297", "ESP32-S3-WROOM-1U-N8"
            pin_map = WROOM1U_MAP
        elif spec.mcu_mode == "s3_qfn56":
            lib, fp_name, lcsc, val = "Package_DFN_QFN", "QFN-56-1EP_7x7mm_P0.4mm_EP5.6x5.6mm", "C2913196", "ESP32-S3FN8"
            pin_map = S3_QFN56_MAP
        elif spec.mcu_mode == "c3_qfn32":
            lib, fp_name, lcsc, val = "Package_DFN_QFN", "QFN-32-1EP_5x5mm_P0.5mm_EP3.6x3.6mm", "C2858491", "ESP32-C3FH4"
            pin_map = C3_QFN32_MAP
        else:
            raise ValueError(spec.mcu_mode)

        all_pins = _pin_set(lib, fp_name)
        comps["U1"] = (val, lib, fp_name, lcsc, "Extended", 3.3, f"{val} MCU", all_pins)
        used_pins = set()
        for net_name, plist in pin_map.items():
            # Only hook signals that still exist or are power/MCU pins
            if net_name in nets or net_name in ("+3V3", "GND", "RF_ANT", "XTAL_N", "XTAL_P"):
                nets.setdefault(net_name, [])
                for p in plist:
                    nets[net_name].append(("U1", p))
                    used_pins.add(p)
        for p in sorted(all_pins - used_pins):
            nc.append(("U1", p))

        # QFN bare chips need external 40 MHz crystal + U.FL antenna connector + RF/XTAL passives
        if spec.mcu_mode in ("s3_qfn56", "c3_qfn32"):
            pins_xtal = _pin_set("Crystal", "Crystal_SMD_3225-4Pin_3.2x2.5mm")
            comps["X1"] = ("40MHz-3225", "Crystal", "Crystal_SMD_3225-4Pin_3.2x2.5mm", "C9010", "Extended", 0.11, "40 MHz XTAL", pins_xtal)
            nets["XTAL_P"].append(("X1", "1"))
            nets["GND"].extend([("X1", "2"), ("X1", "4")])
            nets["XTAL_N"].append(("X1", "3"))

            pins_0402 = _pin_set("Capacitor_SMD", "C_0402_1005Metric")
            comps["C30"] = ("12pF", "Capacitor_SMD", "C_0402_1005Metric", "C1547", "Basic", 0.002, "XTAL load", pins_0402)
            comps["C31"] = ("12pF", "Capacitor_SMD", "C_0402_1005Metric", "C1547", "Basic", 0.002, "XTAL load", pins_0402)
            nets["XTAL_P"].append(("C30", "1"))
            nets["XTAL_N"].append(("C31", "1"))
            nets["GND"].extend([("C30", "2"), ("C31", "2")])

            pins_ufl = _pin_set("Connector_Coaxial", "U.FL_Hirose_U.FL-R-SMT-1_Vertical")
            comps["J4"] = ("U.FL-IPEX", "Connector_Coaxial", "U.FL_Hirose_U.FL-R-SMT-1_Vertical", "C5137195", "Extended", 0.04, "2.4GHz U.FL", pins_ufl)
            comps["L2"] = ("2.7nH", "Capacitor_SMD", "C_0402_1005Metric", "C76805", "Extended", 0.01, "RF match series", pins_0402)
            nets["RF_ANT"].append(("L2", "1"))
            nets["RF_UFL"] = [("L2", "2"), ("J4", "1")]
            nets["GND"].append(("J4", "2"))

    # 3b. Ultra-compact miniature package swaps (saves ~100 mm^2 on SSRs, XTAL, RF, passives, supervisor)
    if spec.ultra_compact:
        for kref in ("K1", "K2"):
            if kref in comps:
                _swap_part(kref, comps[kref][0], "OptoDevice", "Panasonic_APV-AQY_SSOP-4_4.45x2.65mm_P1.27mm", comps[kref][3], comps[kref][4])
        if "X1" in comps:
            _swap_part("X1", "40MHz-2016", "Crystal", "Crystal_SMD_2016-4Pin_2.0x1.6mm", "C9010", "Extended")
        if "J4" in comps:
            _swap_part("J4", "2450AT18A100", "RF_Antenna", "Johanson_2450AT18x100", "C5137195", "Extended")
        if "F1" in comps:
            _swap_part("F1", "0603L075", "Fuse", "Fuse_0603_1608Metric", "C182448", "Extended")
        if "D1" in comps:
            _swap_part("D1", "B5819WS", "Diode_SMD", "D_SOD-323", "C8598", "Basic")
        if "D3" in comps:
            _swap_part("D3", "SMF10A-SOD323", "Diode_SMD", "D_SOD-323", "C2689894", "Extended")
        if "L1" in comps:
            _swap_part("L1", "2.2uH-2012", "Inductor_SMD", "L_0805_2012Metric", "C408335", "Extended")
        if "U4" in comps:
            _swap_part("U4", "TPS3700-SC70", "Package_TO_SOT_SMD", "SOT-363_SC-70-6", "C527548", "Extended")

    # 3c. Ultra-compact USB-C swaps (SC-70 ESD/FET, VSON-8 logic, 0603 bulk caps, drop buttons)
    if spec.usbc_ultra:
        # ESP32-S3/C3 native USB-Serial/JTAG handles auto-reset & download mode over USB-C;
        # drop tactile SW1/SW2 while keeping EN/IO0 pull-ups (R13, C10, R31) and test pads.
        for sw in ("SW1", "SW2"):
            if sw in comps:
                _remove_ref(sw)
        if "U3" in comps:
            _swap_part("U3", "ESD-SC70-6", "Package_TO_SOT_SMD", "SOT-363_SC-70-6", "C113514", "Extended")
        if "Q2" in comps:
            _swap_part("Q2", "2N7002W-SC70", "Package_TO_SOT_SMD", "SOT-323_SC-70", "C8545", "Extended")
        if "U6" in comps:
            _swap_part("U6", "74LVC2G08-VSON8", "Package_SON", "VSON-8_1.5x2mm_P0.5mm", "C144376", "Extended")
        for cap in ("C1", "C2", "C6"):
            if cap in comps:
                _swap_part(cap, "10uF/16V X5R 0603", "Capacitor_SMD", "C_0603_1608Metric", "C15850", "Basic")
        # Restore J3 shield pad number to match TYPE-C-31-M-12's actual pad ("SH") so PTH shield ties to GND plane
        if "J3" in comps and "SH" in comps["J3"][7]:
            for n, members in nets.items():
                nets[n] = [("J3", "SH") if m == ("J3", "S1") else m for m in members]
            nc[:] = [("J3", "SH") if m == ("J3", "S1") else m for m in nc]

    if spec.usbc_vertical and "J3" in comps:
        _swap_part("J3", "GT-USB-7051A", "Connector_USB", "USB_C_Receptacle_G-Switch_GT-USB-7051x", "C2843970", "Extended")
        for n, members in nets.items():
            nets[n] = [("J3", "SH") if m == ("J3", "S1") else m for m in members]
        nc[:] = [("J3", "SH") if m == ("J3", "S1") else m for m in nc]

    tp_refs = sorted([r for r in comps if r.startswith("TP")], key=lambda s: int(s[2:]))
    # Filter clusters for parts actually present
    clusters = {
        "W-UI": [r for r in ("LED1", "R11", "LED2", "R12", "SW1", "SW2", "J_PROG") if r in comps],
        "W-RLY": [r for r in ("K2", "Q1", "Q3", "R9", "D4", "D8", "R10", "R24", "R25", "R26", "R34", "C23", "C22", "R35") if r in comps],
        "W-BUS": [r for r in ("U6", "R6", "R28", "D5", "U7", "D7", "C20", "C21", "R27", "R23", "R32", "R21", "R22") if r in comps],
        "W-USB": [r for r in ("U3", "Q2", "R15", "R16", "C13", "C14", "C11", "R30", "R4", "R5", "R29") if r in comps],
        "U1-S": [r for r in ("X1", "C30", "C31", "J4", "L2", "C8", "C9", "R7", "R8", "R31", "R13", "C10") if r in comps],
        "EAST": [r for r in ("D1", "F1", "C15", "C4", "R33", "C5", "U5", "L1", "C2", "C24", "D3", "U2", "R17", "C1", "D6", "C16", "U4", "C6", "C17", "C18", "C19", "R1", "R2", "R18", "R19", "R20") if r in comps],
    }
    return DesignData(spec=spec, components=comps, nets=nets, nc=nc, dnp=dnp, tp_refs=tp_refs, clusters=clusters)


if __name__ == "__main__":
    for vname in VARIANTS:
        d = build_variant(vname)
        boms = {}
        for ref, part in d.components.items():
            if ref in d.dnp or not part[3]:
                continue
            boms.setdefault(part[3], [part[4], 0])[1] += 1
        ext = sum(1 for c, _ in boms.values() if c == "Extended")
        placed = sum(c for _, c in boms.values())
        print(f"{vname:18s}: parts={len(d.components):2d} placed={placed:2d} unique={len(boms):2d} ext={ext:2d} nets={len(d.nets):2d}")
