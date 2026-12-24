#!/usr/bin/env python3
"""Shared datasheet-verified ESP32-S3FN8 (QFN-56) electrical fixes & audit.

Fixes the rough routing-study pin map inherited from ``variants.py`` and restores
Treddy/Esp32Tap production electrical margins on both QFN+SSR production boards:

1. Exact official ``ESP32-S3FN8`` QFN-56 pinout matching KiCad's ``ESP32-S3``
   symbol and ``hardware/Esp32Tap/firmware/esp32_rs/esp32tap/src/pins.rs``.
2. ``VDD_SPI`` (Pin 29) isolated from ``+3V3`` with dedicated ``100nF`` + ``1uF``
   bypass caps (``C_VDDSPI1``, ``C_VDDSPI2``).
3. Per-domain 3.3V decoupling (``C_VDD_RF``, ``C_VDD_RTC``, ``C_VDD_CPU``, ``C_VDDA``).
4. RF CLC Pi-match at ``LNA_IN`` Pin 1 (``C_RF1`` 1.5pF, ``L2`` 2.7nH, ``C_RF2`` 1.5pF).
5. 40 MHz XTAL load capacitors swapped from ``12pF`` to ``18pF`` Basic ``C0G`` (``C30``/``C31``).
6. Full ``TreddyI`` buck MLCC DC-bias margin (``C1`` 22uF 1206, ``C2`` 10uF 0603, ``C6`` 47uF 1206).
7. Restored Rev E/I ``RELAY_PULSE`` (``GPIO8`` / Pin 13) hardware liveness charge pump
   (``R35 -> C22 -> D8 (BAT54S) -> C23/R34 -> Q3 (AO3400A) -> SSR_RTN``) gating both
   ``K1`` and ``K2`` PhotoMOS cathodes instead of tying them directly to ``GND``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
KICAD_MCU_SYM = Path("/usr/share/kicad/symbols/MCU_Espressif.kicad_sym")
PINS_RS_PATH = REPO_ROOT / "hardware" / "Esp32Tap" / "firmware" / "esp32_rs" / "esp32tap" / "src" / "pins.rs"
MLCC_BIAS_JSON = REPO_ROOT / "hardware" / "TreddyI" / "bom" / "MLCC-DC-BIAS.json"
STOCK_SNAPSHOT_JSON = REPO_ROOT / "hardware" / "TreddyI" / "bom" / "JLC-STOCK-SNAPSHOT.json"

# Exact official ESP32-S3FN8 QFN-56 pin mapping (verified against KiCad ESP32-S3 symbol + pins.rs)
S3_QFN56_PROD_MAP: dict[str, tuple[str, ...]] = {
    "RF_ANT": ("1",),             # LNA_IN
    "+3V3": ("2", "3", "20", "46", "55", "56"),  # VDD3P3 x2, VDD3P3_RTC, VDD3P3_CPU, VDDA x2
    "EN": ("4",),                 # CHIP_PU
    "IO0": ("5",),                # GPIO0
    "TREAD_OK_MCU": ("11",),      # GPIO6  (K_TREAD_OK_MCU = 6)
    "VBUS_PRESENT_N": ("12",),    # GPIO7  (K_VBUS_PRESENT_N = 7, USB-C only)
    "RELAY_PULSE": ("13",),       # GPIO8  (K_RELAY_PULSE = 8)
    "TX_ENABLE": ("21",),         # XTAL_32K_P / GPIO15 (K_TX_ENABLE = 15)
    "PIN3_RX": ("22",),           # XTAL_32K_N / GPIO16 (K_PIN3_RX = 16)
    "ESP_TX": ("23",),            # GPIO17 (K_ESP_TX = 17)
    "CONS_RX": ("24",),           # GPIO18 (K_CONS_RX = 18)
    "USB_DN_MCU": ("25",),        # GPIO19/USB_D- (USB-C only)
    "USB_DP_MCU": ("26",),        # GPIO20/USB_D+ (USB-C only)
    "RELAY_CMD": ("27",),         # GPIO21 (K_RELAY_CMD = 21)
    "VDD_SPI": ("29",),           # VDD_SPI internal flash supply (isolated from +3V3!)
    "STATUS_LED": ("43",),        # GPIO38 (K_STATUS_LED = 38)
    "U0TXD": ("49",),             # U0TXD / GPIO43
    "U0RXD": ("50",),             # U0RXD / GPIO44
    "XTAL_N": ("53",),            # XTAL_N
    "XTAL_P": ("54",),            # XTAL_P
    "GND": ("57",),               # Exposed thermal/GND pad
}

# Expected official KiCad symbol pin names per net for runtime self-check
EXPECTED_SYMBOL_PIN_NAMES: dict[str, set[str]] = {
    "RF_ANT": {"LNA_IN"},
    "+3V3": {"VDD3P3", "VDD3P3_RTC", "VDD3P3_CPU", "VDDA"},
    "EN": {"CHIP_PU"},
    "IO0": {"GPIO0"},
    "TREAD_OK_MCU": {"GPIO6"},
    "VBUS_PRESENT_N": {"GPIO7"},
    "RELAY_PULSE": {"GPIO8"},
    "TX_ENABLE": {"XTAL_32K_P"},
    "PIN3_RX": {"XTAL_32K_N"},
    "ESP_TX": {"GPIO17"},
    "CONS_RX": {"GPIO18"},
    "USB_DN_MCU": {"GPIO19/USB_D-"},
    "USB_DP_MCU": {"GPIO20/USB_D+"},
    "RELAY_CMD": {"GPIO21"},
    "VDD_SPI": {"VDD_SPI"},
    "STATUS_LED": {"GPIO38"},
    "U0TXD": {"U0TXD"},
    "U0RXD": {"U0RXD"},
    "XTAL_N": {"XTAL_N"},
    "XTAL_P": {"XTAL_P"},
    "GND": {"GND"},
}

# Mapping from KiCad symbol names without embedded GPIO number to GPIO int
SYMBOL_ALIAS_TO_GPIO: dict[str, int] = {
    "XTAL_32K_P": 15,
    "XTAL_32K_N": 16,
    "U0TXD": 43,
    "U0RXD": 44,
}


def parse_kicad_esp32s3_pins(sym_path: Path = KICAD_MCU_SYM) -> dict[str, str]:
    """Return ``{pad_num: official_pin_name}`` for all 57 pins of KiCad's ``ESP32-S3`` symbol."""
    txt = sym_path.read_text(encoding="utf-8")
    marker = '\t(symbol "ESP32-S3"'
    start = txt.index(marker)
    depth = 0
    end = start
    for i in range(start, len(txt)):
        ch = txt[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    block = txt[start:end]
    pairs = re.findall(r'\(pin .*?\(name "([^"]+)".*?\(number "([^"]+)"', block, re.S)
    by_num = {num: name for name, num in pairs}
    if len(by_num) != 57:
        raise ValueError(f"Expected 57 pins in ESP32-S3 symbol, parsed {len(by_num)}")
    return by_num


def parse_firmware_pins_rs(pins_rs_path: Path = PINS_RS_PATH) -> dict[str, int]:
    """Parse ``pub const K_<NET>: u32 = <gpio>;`` from Esp32Tap + origin/main Rust firmware."""
    import subprocess
    txt = pins_rs_path.read_text(encoding="utf-8")
    out: dict[str, int] = {}
    for m in re.finditer(r"pub const K_([A-Z0-9_]+):\s*u32\s*=\s*(\d+)\s*;", txt):
        out[m.group(1)] = int(m.group(2))
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", "origin/main:firmware/treddy/src/pins.rs"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0 and proc.stdout:
        main_out = {
            m.group(1): int(m.group(2))
            for m in re.finditer(r"pub const K_([A-Z0-9_]+):\s*(?:u32|i32|u8)\s*=\s*(\d+)\s*;", proc.stdout)
        }
        if main_out:
            assert main_out == out, f"origin/main pins.rs drifted from Esp32Tap pins.rs: {main_out} vs {out}"
    return out


def _interp_delta_c(curve: list[list[float]], volts: float) -> float:
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x0 <= volts <= x1:
            return (y0 + (y1 - y0) * (volts - x0) / (x1 - x0)) / 100.0
    raise ValueError(f"{volts} V outside MLCC bias curve ({curve[0][0]}..{curve[-1][0]} V)")


def _cap_uf(value: str) -> float:
    m = re.match(r"(\d+(?:\.\d+)?)(u|n)F", value)
    if not m:
        raise ValueError(f"Cannot parse capacitance from {value!r}")
    return float(m.group(1)) * (1.0 if m.group(2) == "u" else 1e-3)


def _part_tol(desc: str) -> float:
    m = re.search(r"±(\d+)%", desc)
    if not m:
        raise ValueError(f"Cannot parse capacitance tolerance from {desc!r}")
    return int(m.group(1)) / 100.0


def compute_buck_mlcc_margins(comps: dict[str, tuple]) -> dict[str, dict[str, float]]:
    """Compute effective VIN and COUT MLCC capacitances from ``TreddyI`` vendor bias curves."""
    curves = json.loads(MLCC_BIAS_JSON.read_text(encoding="utf-8"))["parts"]
    stock = json.loads(STOCK_SNAPSHOT_JSON.read_text(encoding="utf-8"))["parts"]

    def _eff(refs: tuple[str, ...], volts: float) -> dict[str, float]:
        nom = worst = rated_sum = 0.0
        for ref in refs:
            lcsc = comps[ref][3]
            rec = stock[lcsc]
            rated = _cap_uf(comps[ref][0])
            kept = 1.0 + _interp_delta_c(curves[rec["model"]]["delta_c_percent_vs_vdc"], volts)
            nom += rated * kept
            worst += rated * kept * (1.0 - _part_tol(rec["description"]))
            rated_sum += rated
        return {"nominal_uf": round(nom, 2), "worst_uf": round(worst, 2), "rated_uf": round(rated_sum, 2)}

    vin_extra = sum(_cap_uf(comps[r][0]) for r in ("C4", "C17") if r in comps)
    vin = _eff(("C1", "C2", "C15"), 7.5)
    vin = {k: round(v + (vin_extra if k != "rated_uf" else vin_extra), 2) for k, v in vin.items()}
    cout = _eff(("C6",), 3.3)
    return {"vin": vin, "cout": cout}


def _dedup_append(members: list[tuple[str, str]], item: tuple[str, str]) -> None:
    if item not in members:
        members.append(item)


def apply_qfn_s3_electrical_fixes(
    comps: dict[str, tuple],
    nets: dict[str, list[tuple[str, str]]],
    nc: list[tuple[str, str]],
    dnp: set[str],
    clusters: dict[str, list[str]],
    *,
    has_usbc: bool,
    relay_mode: str = "ssr",
) -> None:
    """Mutate ``comps``, ``nets``, ``nc``, ``dnp``, ``clusters`` in-place with all QFN-S3 fixes."""
    import variants

    def _pin2(lib: str = "Capacitor_SMD", fp: str = "C_0402_1005Metric") -> frozenset[str]:
        return variants._pin_set(lib, fp)

    def _swap(ref: str, value: str, lib: str, fp_name: str, lcsc: str, jlc_class: str, desc: str) -> None:
        old = comps[ref]
        comps[ref] = (value, lib, fp_name, lcsc, jlc_class, old[5], desc, variants._pin_set(lib, fp_name))

    pins_c0402 = _pin2("Capacitor_SMD", "C_0402_1005Metric")
    pins_r0402 = _pin2("Resistor_SMD", "R_0402_1005Metric")
    pins_sot23 = variants._pin_set("Package_TO_SOT_SMD", "SOT-23")

    # 1. Strip old U1 net memberships and stale USB_DN_R/USB_DP_R aliases; rewire U1 to official pinout
    for nname in list(nets.keys()):
        nets[nname] = [m for m in nets[nname] if m[0] != "U1"]
        if not nets[nname]:
            nets.pop(nname, None)
    nets.pop("USB_DN_R", None)
    nets.pop("USB_DP_R", None)
    nc[:] = [m for m in nc if m[0] != "U1"]

    usbc_only_nets = {"VBUS_PRESENT_N", "USB_DN_MCU", "USB_DP_MCU"}
    used_u1_pins: set[str] = set()
    for net_name, plist in S3_QFN56_PROD_MAP.items():
        if not has_usbc and net_name in usbc_only_nets:
            if not (relay_mode == "g6k" and net_name == "VBUS_PRESENT_N"):
                continue
        nets.setdefault(net_name, [])
        for p in plist:
            _dedup_append(nets[net_name], ("U1", p))
            used_u1_pins.add(p)
    if relay_mode == "g6k":
        for fb_net, fb_pin in (("K1_NC_FB", "9"), ("K1_NO_FB", "10")):
            nets.setdefault(fb_net, [])
            _dedup_append(nets[fb_net], ("U1", fb_pin))
            used_u1_pins.add(fb_pin)

    all_u1_pins = set(comps["U1"][7])
    for p in sorted(all_u1_pins - used_u1_pins, key=lambda x: int(x)):
        nc.append(("U1", p))

    # 2. VDD_SPI (Pin 29) dedicated bypass caps
    comps["C_VDDSPI1"] = ("100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", 0.002, "VDD_SPI HF bypass", pins_c0402)
    comps["C_VDDSPI2"] = ("1uF", "Capacitor_SMD", "C_0402_1005Metric", "C52923", "Basic", 0.004, "VDD_SPI bulk bypass", pins_c0402)
    nets["VDD_SPI"] = [("U1", "29"), ("C_VDDSPI1", "1"), ("C_VDDSPI2", "1")]
    for cref in ("C_VDDSPI1", "C_VDDSPI2"):
        _dedup_append(nets["GND"], (cref, "2"))

    # 3. Per-domain 3.3V decoupling (Espressif HW Design Guidelines)
    domain_caps = (
        ("C_VDD_RF", "1uF", "C52923", "VDD3P3 RF decoupling"),
        ("C_VDD_RTC", "100nF", "C307331", "VDD3P3_RTC decoupling"),
        ("C_VDD_CPU", "100nF", "C307331", "VDD3P3_CPU decoupling"),
        ("C_VDDA", "100nF", "C307331", "VDDA analog decoupling"),
    )
    for cref, val, lcsc, desc in domain_caps:
        comps[cref] = (val, "Capacitor_SMD", "C_0402_1005Metric", lcsc, "Basic", 0.003, desc, pins_c0402)
        _dedup_append(nets["+3V3"], (cref, "1"))
        _dedup_append(nets["GND"], (cref, "2"))

    # 4. RF CLC Pi-match around L2 (Pin 1 LNA_IN -> C_RF1 // GND -> L2 -> C_RF2 // GND -> J4)
    comps["C_RF1"] = ("1.5pF", "Capacitor_SMD", "C_0402_1005Metric", "C1552", "Preferred", 0.004, "RF Pi-match C1 (shunt)", pins_c0402)
    comps["C_RF2"] = ("1.5pF", "Capacitor_SMD", "C_0402_1005Metric", "C1552", "Preferred", 0.004, "RF Pi-match C2 (shunt)", pins_c0402)
    nets.setdefault("RF_ANT", [])
    nets.setdefault("RF_UFL", [])
    _dedup_append(nets["RF_ANT"], ("L2", "1"))
    _dedup_append(nets["RF_ANT"], ("C_RF1", "1"))
    _dedup_append(nets["RF_UFL"], ("L2", "2"))
    _dedup_append(nets["RF_UFL"], ("J4", "1"))
    _dedup_append(nets["RF_UFL"], ("C_RF2", "1"))
    _dedup_append(nets["GND"], ("C_RF1", "2"))
    _dedup_append(nets["GND"], ("C_RF2", "2"))

    # 5. 40 MHz XTAL load capacitors -> 18pF Basic C0G (C1549)
    _swap("C30", "18pF", "Capacitor_SMD", "C_0402_1005Metric", "C1549", "Basic", "40MHz XTAL load 18pF")
    _swap("C31", "18pF", "Capacitor_SMD", "C_0402_1005Metric", "C1549", "Basic", "40MHz XTAL load 18pF")

    # 6. Full TreddyI Buck MLCC DC-bias margin
    _swap("C1", "22uF/25V X5R 1206", "Capacitor_SMD", "C_1206_3216Metric", "C12891", "Basic", "VIN bulk cap 1206 Basic")
    _swap("C2", "10uF/25V X5R 0603", "Capacitor_SMD", "C_0603_1608Metric", "C96446", "Basic", "VIN bulk cap 0603 Basic")
    _swap("C6", "47uF/10V X5R 1206", "Capacitor_SMD", "C_1206_3216Metric", "C96123", "Basic", "3V3 buck output cap 1206 Basic")

    # 7. Restore Rev E/I RELAY_PULSE hardware liveness charge pump
    comps["R35"] = ("510R", "Resistor_SMD", "R_0402_1005Metric", "C25123", "Basic", 0.002, "Relay liveness charge-pump limit", pins_r0402)
    comps["C22"] = ("100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", 0.002, "Relay liveness pump coupling", pins_c0402)
    comps["D8"] = ("BAT54S,215", "Package_TO_SOT_SMD", "SOT-23", "C47546", "Extended", 0.02, "Liveness charge-pump rectifier", pins_sot23)
    comps["C23"] = ("1uF", "Capacitor_SMD", "C_0402_1005Metric", "C52923", "Basic", 0.004, "Q3 gate hold capacitor", pins_c0402)
    if relay_mode == "g6k":
        comps["R34"] = ("75k", "Resistor_SMD", "R_0402_1005Metric", "C25798", "Preferred", 0.001, "Q3 gate bleed resistor (<=200ms stuck-high/low release + -20C 10ms gap)", pins_r0402)
    else:
        comps["R34"] = ("100k", "Resistor_SMD", "R_0402_1005Metric", "C25741", "Basic", 0.002, "Q3 gate bleed resistor", pins_r0402)
    comps["Q3"] = ("AO3400A", "Package_TO_SOT_SMD", "SOT-23", "C20917", "Basic", 0.03, "Relay liveness NFET switch", pins_sot23)

    nets["RELAY_PULSE"] = [("U1", "13"), ("R35", "1")]
    nets["PUMP_IN"] = [("R35", "2"), ("C22", "1")]
    nets["PUMP_AC"] = [("C22", "2"), ("D8", "3")]
    nets["Q3_G"] = [("D8", "2"), ("C23", "1"), ("R34", "1"), ("Q3", "1")]
    if relay_mode == "g6k":
        nets["RELAY_RTN"] = [("Q1", "2"), ("Q3", "3")]
    else:
        nets["GND"] = [m for m in nets["GND"] if m not in {("K1", "2"), ("K2", "2")}]
        nets["SSR_RTN"] = [("Q3", "3"), ("K1", "2"), ("K2", "2")]
    for gnd_m in (("D8", "1"), ("C23", "2"), ("R34", "2"), ("Q3", "2")):
        _dedup_append(nets["GND"], gnd_m)

    # 8. USB-C specific fixes: merge Q2 -> AO3400A and guarantee native USB D+/D- wiring
    if has_usbc:
        _swap("Q2", "AO3400A", "Package_TO_SOT_SMD", "SOT-23", "C20917", "Basic", "VBUS-present NFET (merged w/ Q3)")
        nets["USB_DN"] = [("J3", "A7"), ("J3", "B7"), ("U3", "3"), ("R15", "2"), ("C13", "1")]
        nets["USB_DN_MCU"] = [("R15", "1"), ("U1", "25")]
        nets["USB_DP"] = [("J3", "A6"), ("J3", "B6"), ("U3", "1"), ("R16", "2"), ("C14", "1")]
        nets["USB_DP_MCU"] = [("R16", "1"), ("U1", "26")]
        nc[:] = [m for m in nc if m[0] != "U3"] + [("U3", "4"), ("U3", "6")]
        dnp.update({"C13", "C14"})

    # 9. Update placement clusters so SA keeps RF/decoupling near U1 and pump near K1/K2
    clusters.setdefault("U1-S", [])
    for ref in ("C_VDDSPI1", "C_VDDSPI2", "C_VDD_RF", "C_VDD_RTC", "C_VDD_CPU", "C_VDDA", "C_RF1", "C_RF2"):
        if ref not in clusters["U1-S"]:
            clusters["U1-S"].append(ref)
    clusters.setdefault("W-RLY", [])
    rly_refs = ("Q3", "D8", "C22", "C23", "R34", "R35") if relay_mode == "g6k" else ("R_K1", "R_K2", "Q3", "D8", "C22", "C23", "R34", "R35")
    for ref in rly_refs:
        if ref not in clusters["W-RLY"]:
            clusters["W-RLY"].append(ref)
    if has_usbc:
        clusters.setdefault("W-USB", [])
        if "Q2" not in clusters["W-USB"]:
            clusters["W-USB"].append("Q2")


def verify_qfn_s3_electrical_audit(
    design: Any,
    *,
    has_usbc: bool,
    strict_all_fw_keys: bool = False,
    relay_mode: str = "ssr",
) -> dict[str, Any]:
    """Audit ``DesignData`` against official KiCad ESP32-S3 symbol, firmware ``pins.rs``,
    RF/power decoupling rules, liveness charge-pump topology, and ``TreddyI`` buck MLCC bias curves.
    """
    comps = design.components
    nets = design.nets

    sym_pins = parse_kicad_esp32s3_pins()
    fw_gpios = parse_firmware_pins_rs()

    # Check every net wired to U1 matches official KiCad ESP32-S3 symbol + firmware pins.rs
    u1_connections: dict[str, list[tuple[str, str]]] = {}
    for net_name, members in nets.items():
        pads = [p for r, p in members if r == "U1"]
        if pads:
            u1_connections[net_name] = [(p, sym_pins[p]) for p in sorted(pads, key=int)]

    has_dual_pole_fb = "K1B" in comps and "K2B" in comps
    is_g6k = relay_mode == "g6k"
    expected_nets = set(S3_QFN56_PROD_MAP.keys())
    if not has_usbc:
        expected_nets -= {"USB_DN_MCU", "USB_DP_MCU"}
        if not is_g6k:
            expected_nets.discard("VBUS_PRESENT_N")
    if has_dual_pole_fb or is_g6k:
        expected_nets |= {"K1_NC_FB", "K1_NO_FB"}
    assert set(u1_connections.keys()) == expected_nets, (
        f"U1 net mismatch: actual={sorted(u1_connections.keys())} expected={sorted(expected_nets)}"
    )

    fw_checks_extra = {
        "K1_NC_FB": ("9", "GPIO4"),
        "K1_NO_FB": ("10", "GPIO5"),
    }
    gpio_checks: dict[str, dict[str, Any]] = {}
    for net_name, pad_pairs in u1_connections.items():
        actual_pads = tuple(p for p, _ in pad_pairs)
        if net_name in S3_QFN56_PROD_MAP:
            assert actual_pads == S3_QFN56_PROD_MAP[net_name], (
                f"U1.{net_name} pads mismatch: {actual_pads} vs {S3_QFN56_PROD_MAP[net_name]}"
            )
            sym_names = {sname for _, sname in pad_pairs}
            assert sym_names <= EXPECTED_SYMBOL_PIN_NAMES[net_name], (
                f"U1.{net_name} symbol name mismatch: {sym_names} vs {EXPECTED_SYMBOL_PIN_NAMES[net_name]}"
            )
        elif net_name in fw_checks_extra:
            exp_pad, exp_sym = fw_checks_extra[net_name]
            assert actual_pads == (exp_pad,) and pad_pairs[0][1] == exp_sym
        # Verify firmware pins.rs K_<NET> GPIO number matches symbol pin
        fw_key = net_name
        if fw_key in fw_gpios:
            expected_gpio = fw_gpios[fw_key]
            assert len(pad_pairs) == 1
            sname = pad_pairs[0][1]
            if sname in SYMBOL_ALIAS_TO_GPIO:
                sym_gpio = SYMBOL_ALIAS_TO_GPIO[sname]
            else:
                m_gpio = re.search(r"GPIO(\d+)", sname)
                assert m_gpio, f"Cannot extract GPIO from {sname}"
                sym_gpio = int(m_gpio.group(1))
            assert sym_gpio == expected_gpio, (
                f"Firmware GPIO mismatch for {net_name}: pin {pad_pairs[0][0]} ({sname}) is GPIO{sym_gpio}, pins.rs expects K_{fw_key}={expected_gpio}"
            )
            gpio_checks[net_name] = {"pad": pad_pairs[0][0], "symbol": sname, "gpio": sym_gpio}

    unpop_fw = sorted({"K1_NC_FB", "K1_NO_FB"} - set(gpio_checks.keys()))
    if strict_all_fw_keys:
        missing_fw = set(fw_gpios.keys()) - set(gpio_checks.keys())
        if has_dual_pole_fb or is_g6k:
            assert not missing_fw, f"Dual-pole board must match all pins.rs K_* keys; missing: {sorted(missing_fw)}"
        else:
            assert missing_fw <= {"K1_NC_FB", "K1_NO_FB"}, f"Unmatched pins.rs K_* keys on board: {sorted(missing_fw)}"

    # Check VDD_SPI (Pin 29) isolation & bypass
    assert ("U1", "29") not in nets.get("+3V3", []), "U1.29 VDD_SPI must NOT short to +3V3"
    vdd_spi_members = set(nets.get("VDD_SPI", []))
    assert vdd_spi_members == {("U1", "29"), ("C_VDDSPI1", "1"), ("C_VDDSPI2", "1")}, f"Bad VDD_SPI net: {vdd_spi_members}"
    assert comps["C_VDDSPI1"][3] == "C307331" and comps["C_VDDSPI2"][3] == "C52923"

    # Check per-domain decoupling
    for cref, lcsc in (("C_VDD_RF", "C52923"), ("C_VDD_RTC", "C307331"), ("C_VDD_CPU", "C307331"), ("C_VDDA", "C307331")):
        assert comps[cref][3] == lcsc
        assert (cref, "1") in nets["+3V3"] and (cref, "2") in nets["GND"]

    # Check RF CLC Pi-match and XTAL caps (18pF C1549 for 12pF XTAL, or 12pF C1547 for 9pF 10ppm XTAL)
    assert {("U1", "1"), ("L2", "1"), ("C_RF1", "1")} <= set(nets["RF_ANT"])
    assert {("L2", "2"), ("J4", "1"), ("C_RF2", "1")} <= set(nets["RF_UFL"])
    assert comps["C_RF1"][3] == "C1552" and comps["C_RF2"][3] == "C1552"
    assert comps["C30"][3] in ("C1549", "C1547") and comps["C31"][3] == comps["C30"][3]

    # Check U6 interlock & RELAY_PULSE charge pump -> SSR_RTN (or RELAY_RTN for G6K)
    if is_g6k:
        assert comps["U1"][3] == "C2913196" and comps["U1"][2] == "QFN-56-1EP_7x7mm_P0.4mm_EP4x4mm"
        assert comps["K1"][3] == "C47190" and comps["U5"][3] == "C96028"
        assert comps["Q1"][3] in ("C20526", "C58011") and comps["D4"][3] == "C118264"
        assert comps["Q3"][3] == "C20917" and comps["D8"][3] in ("C47546", "C12741", "C77325")
        assert comps["U7"][3] == "C88039" and comps["R6"][3] == "C25076"
        assert ("U4", "5") in nets["+3V3"] and ("U4", "5") not in nets["VIN"]
        assert ("U5", "1") in nets["VIN"] and ("U5", "3") in nets["RELAY_GATE"] and ("U5", "5") in nets["+5V_RLY"]
        assert ("U6", "7") in nets["RELAY_GATE"] and ("U6", "6") in nets["TREAD_OK"]
        assert ("U6", "3") in nets["TX_GATE"] and ("U7", "1") in nets["TX_GATE"]
        assert set(nets["+5V_RLY"]) >= {("U5", "5"), ("C16", "1"), ("K1", "1"), ("D4", "1")}
        assert set(nets["RELAY_SW"]) >= {("K1", "8"), ("Q1", "3"), ("D4", "2")}
        assert set(nets["RELAY_RTN"]) == {("Q1", "2"), ("Q3", "3")}
        assert set(nets["K1_NC_FB"]) >= {("K1", "7"), ("R25", "2"), ("U1", "9")}
        assert set(nets["K1_NO_FB"]) >= {("K1", "5"), ("R26", "2"), ("U1", "10")}
        assert ("R25", "1") in nets["+3V3"] and ("R26", "1") in nets["+3V3"]
        assert ("K1", "6") in nets["GND"]
        assert set(nets["VBUS_PRESENT_N"]) == {("U1", "12"), ("R30", "2")} and ("R30", "1") in nets["+3V3"]
        assert set(nets["RELAY_PULSE"]) == {("U1", "13"), ("R35", "1")}
        assert set(nets["PUMP_IN"]) == {("R35", "2"), ("C22", "1")}
        assert set(nets["PUMP_AC"]) == {("C22", "2"), ("D8", "3")}
        assert set(nets["Q3_G"]) == {("D8", "2"), ("C23", "1"), ("R34", "1"), ("Q3", "1")}
        assert {("D8", "1"), ("C23", "2"), ("R34", "2"), ("Q3", "2")} <= set(nets["GND"])
        for pnum, exp_net in (("1", "+3V3"), ("2", "U0TXD"), ("3", "U0RXD"), ("4", "EN"), ("5", "IO0"), ("6", "GND")):
            assert ("J_PROG", pnum) in nets[exp_net], f"J_PROG.{pnum} missing on {exp_net}"
    else:
        assert ("U6", "7") in nets["RELAY_GATE"] and ("R_K1", "1") in nets["RELAY_GATE"]
        assert set(nets["K1_LED_A"]) == {("R_K1", "2"), ("K1", "1")}
        if has_dual_pole_fb:
            assert ("R_K1B", "1") in nets["RELAY_GATE"]
            assert set(nets["K1B_LED_A"]) == {("R_K1B", "2"), ("K1B", "1")}
            assert set(nets["K1_NC_FB"]) == {("U1", "9"), ("R25", "2"), ("K1B", "3")}
            assert set(nets["K1_NO_FB"]) == {("U1", "10"), ("R26", "2"), ("K2B", "3")}
            assert ("R25", "1") in nets["+3V3"] and ("R26", "1") in nets["+3V3"]
            assert ("K1B", "4") in nets["GND"] and ("K2B", "4") in nets["GND"]
        if strict_all_fw_keys:
            if "U_BBM" in comps:
                assert set(nets.get("BBM_READY", [])) == {("U_BBM", "4"), ("U6", "6")}
                assert ("R_BBM", "1") in nets["RELAY_GATE"] and (("R_BBM_DIS", "1") in nets["RELAY_GATE"] or ("D_BBM", "3") in nets["RELAY_GATE"])
                assert ("U4", "5") in nets["+3V3"] and ("U4", "5") not in nets["VIN"]
            else:
                assert ("U6", "6") in nets["RELAY_GATE"], "U6.6 must gate TX_GATE on RELAY_GATE for BBM interlock"
        assert ("U6", "3") in nets["TX_GATE"] and ("R_K2", "1") in nets["TX_GATE"]
        assert set(nets["K2_LED_A"]) == {("R_K2", "2"), ("K2", "1")}
        if has_dual_pole_fb:
            assert ("R_K2B", "1") in nets["TX_GATE"]
            assert set(nets["K2B_LED_A"]) == {("R_K2B", "2"), ("K2B", "1")}

        assert set(nets["RELAY_PULSE"]) == {("U1", "13"), ("R35", "1")}
        expected_pump_in = {("R35", "2"), ("C22", "1")} | ({("C22B", "1")} if "C22B" in comps else set())
        expected_pump_ac = {("C22", "2"), ("D8", "3")} | ({("C22B", "2")} if "C22B" in comps else set())
        assert set(nets["PUMP_IN"]) == expected_pump_in
        assert set(nets["PUMP_AC"]) == expected_pump_ac
        assert set(nets["Q3_G"]) == {("D8", "2"), ("C23", "1"), ("R34", "1"), ("Q3", "1")}
        expected_ssr_rtn = {("Q3", "3"), ("K1", "2"), ("K2", "2")}
        if has_dual_pole_fb:
            expected_ssr_rtn |= {("K1B", "2"), ("K2B", "2")}
        if "Q_BBM" in comps:
            expected_ssr_rtn.add(("Q_BBM", "1"))
        assert set(nets["SSR_RTN"]) == expected_ssr_rtn
        assert ("K1", "2") not in nets["GND"] and ("K2", "2") not in nets["GND"]
        if has_dual_pole_fb:
            assert ("K1B", "2") not in nets["GND"] and ("K2B", "2") not in nets["GND"]
        assert {("D8", "1"), ("C23", "2"), ("R34", "2"), ("Q3", "2")} <= set(nets["GND"])

    if has_usbc:
        assert comps["Q2"][3] == "C20917"
        assert set(nets["USB_DN_MCU"]) == {("R15", "1"), ("U1", "25")}
        assert set(nets["USB_DP_MCU"]) == {("R16", "1"), ("U1", "26")}
        assert ("J3", "A7") in nets["USB_DN"] and ("U3", "3") in nets["USB_DN"] and ("R15", "2") in nets["USB_DN"]
        assert ("J3", "A6") in nets["USB_DP"] and ("U3", "1") in nets["USB_DP"] and ("R16", "2") in nets["USB_DP"]

    # Check Buck MLCC DC-bias margins
    mlcc = compute_buck_mlcc_margins(comps)
    assert mlcc["vin"]["nominal_uf"] >= 12.0, f"VIN effective cap too low: {mlcc['vin']}"
    assert mlcc["cout"]["nominal_uf"] >= 20.0, f"COUT nominal effective cap too low: {mlcc['cout']}"
    assert mlcc["cout"]["worst_uf"] >= 10.0, f"COUT worst effective cap below TI floor: {mlcc['cout']}"

    u6_2b_net = next((nn for nn, members in nets.items() if ("U6", "6") in members), "")

    pump_parts = [f"R35({comps['R35'][0]}/{comps['R35'][3]})", f"C22({comps['C22'][0]}/{comps['C22'][3]})"]
    if "C22B" in comps:
        pump_parts.append(f"C22B({comps['C22B'][0]}/{comps['C22B'][3]})")
    pump_parts.extend([
        f"D8({comps['D8'][0]}/{comps['D8'][3]})",
        f"C23({comps['C23'][0]}/{comps['C23'][3]})",
        f"R34({comps['R34'][0]}/{comps['R34'][3]})",
        f"Q3({comps['Q3'][0]}/{comps['Q3'][3]})",
    ])

    return {
        "status": "PASS",
        "variant": design.spec.name,
        "has_usbc": has_usbc,
        "u1_pin_count": len(comps["U1"][7]),
        "u1_wired_nets": {k: [list(x) for x in v] for k, v in sorted(u1_connections.items())},
        "firmware_gpio_matches": gpio_checks,
        "vdd_spi_isolated": True,
        "u6_2b_bbm_net": u6_2b_net,
        "ssr_single_pole_unpopulated_fw_keys": unpop_fw,
        "rf_pi_match": ["C_RF1(1.5pF/C1552)", "L2(2.7nH/C27123)", "C_RF2(1.5pF/C1552)"],
        "xtal_load_caps": [f"C30({comps['C30'][0]}/{comps['C30'][3]})", f"C31({comps['C31'][0]}/{comps['C31'][3]})"],
        "liveness_charge_pump": pump_parts,
        "buck_mlcc_bias": mlcc,
    }
