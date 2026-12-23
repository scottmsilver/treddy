"""Rev E's circuit in smaller parts: the base Rev I's design.py builds on.

Rev E's ``hardware/rev-e/tools/design.py`` stays the electrical source of
truth.  This module imports its COMPONENTS, NETS, NC, DNP and PIN_TYPES and
applies only:

  1. package substitutions that keep each part's value and pinout
     (SUBSTITUTIONS, R_0402, C_SMALL below),
  2. U1 -> ESP32-S3-MINI-1U-N8, its pads remapped by signal name from the
     datasheet pin table (MINI1U_PINS),
  3. SW1/SW2 -> 1.0 mm test pads TP14 (EN) / TP15 (IO0) on the same nets,
  4. TP1-TP13 -> 1.0 mm test pads.

Every net keeps the same set of (ref, signal) members as Rev E apart from
the U1 pad numbers and the switch-to-pad swap; tests/test_compact_parts.py
proves it.  This was the design of Rev F, an unbuilt board; its layout and
quotes are in git at the tag archive-rev-f.

Tuple layout is Rev E's: ref -> (value, footprint_lib, footprint_name, LCSC,
jlc_class, unit_cost_usd, description, pins {pad: signal}).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import MappingProxyType

REV_E_ROOT = Path(__file__).resolve().parents[2] / "rev-e"
REV_E_DESIGN = REV_E_ROOT / "tools" / "design.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REV_E = _load("esp32tap_rev_e_design", REV_E_DESIGN)


# --- U1: ESP32-S3-MINI-1U-N8 -------------------------------------------------
# ESP32-S3-MINI-1 & MINI-1U Datasheet v1.7, Table 3-1 "Pin Definitions" and
# Figure 3-1 "Pin Layout".  Pins 46-60 are the inner GND row, 61 the 3 x 3
# thermal pad, 62-65 the corner pads.
MINI1U_PINS = MappingProxyType(
    {
        "1": "GND", "2": "GND", "3": "3V3", "4": "IO0", "5": "IO1", "6": "IO2",
        "7": "IO3", "8": "IO4", "9": "IO5", "10": "IO6", "11": "IO7", "12": "IO8",
        "13": "IO9", "14": "IO10", "15": "IO11", "16": "IO12", "17": "IO13",
        "18": "IO14", "19": "IO15", "20": "IO16", "21": "IO17", "22": "IO18",
        "23": "IO19", "24": "IO20", "25": "IO21", "26": "IO26", "27": "IO47",
        "28": "IO33", "29": "IO34", "30": "IO48", "31": "IO35", "32": "IO36",
        "33": "IO37", "34": "IO38", "35": "IO39", "36": "IO40", "37": "IO41",
        "38": "IO42", "39": "TXD0", "40": "RXD0", "41": "IO45", "42": "GND",
        "43": "GND", "44": "IO46", "45": "EN",
    }
    | {str(n): "GND" for n in range(46, 66)}
)
# Rev E names a few U1 signals with their alternate function; use the same
# names here so the two U1 pin maps compare signal for signal.
_REV_E_SIGNAL_NAME = {
    "IO19": "IO19/USB_D-",
    "IO20": "IO20/USB_D+",
    "TXD0": "TXD0/IO43",
    "RXD0": "RXD0/IO44",
}
U1_PINS = {pad: _REV_E_SIGNAL_NAME.get(name, name) for pad, name in MINI1U_PINS.items()}
U1_PINS["61"] = "GND_EPAD"


def u1_pads(signal: str) -> list[str]:
    return [pad for pad, name in U1_PINS.items() if name == signal]


# --- Switches -> test pads ---------------------------------------------------
# USB-JTAG auto-reset covers normal flashing; a stuck boot needs tweezers from
# the pad to the GND pad.  The switches' GND side disappears with them.
SWITCH_TO_PAD = MappingProxyType(
    {
        ("SW1", "1"): ("TP14", "1"),
        ("SW1", "2"): None,
        ("SW2", "1"): ("TP15", "1"),
        ("SW2", "2"): None,
    }
)
TP_FOOTPRINT = ("TestPoint", "TestPoint_Pad_1.0x1.0mm")
NEW_TEST_PADS = {
    "TP14": ("EN", "EN (reset) test pad; replaces Rev E SW1 — short to TP4 GND to reset"),
    "TP15": ("IO0", "IO0 (boot) test pad; replaces Rev E SW2 — hold to TP4 GND at reset for ROM download"),
}

# --- Passive substitutions (same value; package and LCSC change) ------------
# 0603 resistors -> 0402 UNI-ROYAL 0402WGF 1 % thick film, keyed by Rev E value.
R_0402 = MappingProxyType(
    {
        "100k": ("C25741", "Basic"),
        "22k": ("C25768", "Basic"),
        "47k": ("C25792", "Basic"),
        "5.1k": ("C25905", "Basic"),
        "100R": ("C25076", "Basic"),
        "10k": ("C25744", "Basic"),
        "560R": ("C25126", "Extended"),
        "330R": ("C25104", "Basic"),
        "1k": ("C11702", "Basic"),
        "22R": ("C25092", "Basic"),
        "150k": ("C25755", "Extended"),
        "255k": ("C270623", "Extended"),
        "4.7k": ("C25900", "Basic"),
        "1M": ("C26083", "Basic"),
    }
)
# Capacitors keyed by Rev E value: (new value, footprint, LCSC, class).
# Rev E's three 22uF/25V 1210 parts split (C1 22uF 1206, C6/C7 47uF 1206),
# so they live in SUBSTITUTIONS instead.
# Capacitance is unchanged and the voltage rating never drops; where the
# dielectric goes X7R -> X5R the value string says so.
C_SMALL = MappingProxyType(
    {
        "100nF": ("100nF", "C_0402_1005Metric", "C307331", "Basic"),  # CL05B104KB54PNC 50V X7R
        "1uF": ("1uF", "C_0402_1005Metric", "C52923", "Basic"),  # CL05A105KA5NQNC 25V X5R
        "56pF C0G 0603": ("56pF C0G 0402", "C_0402_1005Metric", "C107007", "Extended"),
        "1nF/50V C0G 0603": ("1nF/50V C0G 0402", "C_0402_1005Metric", "C113780", "Extended"),
        "1uF/25V X7R 0603": ("1uF/25V X5R 0402", "C_0402_1005Metric", "C52923", "Basic"),
        "DNP": ("DNP", "C_0402_1005Metric", "", "DNP"),
        "10uF/25V X7R 1206": ("10uF/25V X5R 0805", "C_0805_2012Metric", "C15850", "Basic"),
        "10uF/16V 0805": ("10uF/25V X5R 0603", "C_0603_1608Metric", "C96446", "Basic"),
        "4.7uF/25V X7R 0805": ("4.7uF/25V X5R 0603", "C_0603_1608Metric", "C69335", "Extended"),
    }
)

# ref -> (value, footprint_lib, footprint_name, LCSC, jlc_class, manufacturer,
#         description or None to keep Rev E's)
SUBSTITUTIONS = MappingProxyType(
    {
        "U1": (
            "ESP32-S3-MINI-1U-N8",
            "RF_Module",
            "ESP32-S3-MINI-1U",
            "C2980299",
            "Extended",
            "Espressif",
            "ESP32-S3 module, 8MB flash, 15.4 x 15.4 mm, external-antenna "
            "connector (3rd-generation: W.FL / MHF III compatible, not U.FL) "
            "to a wall-mounted antenna; no antenna keepout. Same ESP32-S3 die "
            "and GPIO numbers as Rev E's WROOM-1-N8",
        ),
        "U3": ("USBLC6-2P6", "Package_TO_SOT_SMD", "SOT-666", "C15999", "Extended", "STMicroelectronics", None),
        "U6": (
            "74LVC2G08DC,125",
            "Package_SO",
            "VSSOP-8_2.3x2mm_P0.5mm",
            "C456135",
            "Extended",
            "Nexperia",
            "Dual two-input AND gate with partial-power-down (Ioff) support. "
            "Nexperia 74LVC2G08DC (VSSOP-8, same pinout as TI DCT/DCU): TI "
            "SN74LVC2G08DCUR (C91875) had zero JLC stock on 2026-11-28",
        ),
        "U7": (
            "SN74LVC1G126DCKR",
            "Package_TO_SOT_SMD",
            "SOT-353_SC-70-5",
            "C88039",
            "Extended",
            "Texas Instruments",
            None,
        ),
        "Q1": ("BC817-40W,115", "Package_TO_SOT_SMD", "SOT-323_SC-70", "C75565", "Extended", "Nexperia", None),
        "Q2": ("2N7002W", "Package_TO_SOT_SMD", "SOT-323_SC-70", "C190607", "Extended", "Jiangsu Changjiang", None),
        "D8": ("BAT54SW,115", "Package_TO_SOT_SMD", "SOT-323_SC-70", "C78606", "Extended", "Nexperia", None),
        "D1": (
            "DSK34",
            "Diode_SMD",
            "D_SOD-123F",
            "C41029",
            "Extended",
            "MDD",
            "Series Schottky (3A 40V, SOD-123FL; Rev E SS34 rating) providing "
            "reverse-polarity protection for local VIN",
        ),
        "D3": (
            "SMF10A",
            "Diode_SMD",
            "D_SOD-123F",
            "C207254",
            "Extended",
            "Littelfuse",
            "TVS, Littelfuse SMF10A (10V standoff, 200W 10/1000us; Rev E "
            "SMBJ10A was 600W) — protected-VIN transient clamp; "
            "hotplug_ringing.cir must be re-run",
        ),
        "D4": (
            "SD05C-01FTG",
            "Diode_SMD",
            "D_SOD-323",
            "C118264",
            "Extended",
            "Littelfuse",
            "Bidirectional TVS directly across the relay coil for fast "
            "release (SOD-323: 5V standoff / 6V breakdown min; Rev E "
            "SMAJ6.0CA had 6V standoff)",
        ),
        "D5": (
            "PESD5V0S1BB,115",
            "Diode_SMD",
            "D_SOD-523",
            "C97640",
            "Extended",
            "Nexperia",
            "Bidirectional ESD clamp to GND (NOT rail-referenced), console "
            "pin-6 line. 5V standoff: the treadmill bus level has never been "
            "measured, and this clamp sits on the console-to-motor path even in "
            "unpowered bypass, so it must stay inert on a 5V bus as well as a "
            "3.3V one (Nexperia PESD5V0S1BB, SOD-523 twin of Rev E's "
            "PESD5V0S1BA, 35pF)",
        ),
        "D6": ("PESD5V0S1BB,115", "Diode_SMD", "D_SOD-523", "C97640", "Extended", "Nexperia", None),
        "D7": ("PESD5V0S1BB,115", "Diode_SMD", "D_SOD-523", "C97640", "Extended", "Nexperia", None),
        "LED1": (
            "XL-1005UGC",
            "LED_SMD",
            "LED_0402_1005Metric",
            "C965793",
            "Extended",
            "XINGLIGHT",
            "Status LED green (GPIO38; XINGLIGHT XL-1005UGC, 0402 twin of "
            "Rev E's XL-1608UGC-04)",
        ),
        "LED2": ("XL-1005SURC", "LED_SMD", "LED_0402_1005Metric", "C25503345", "Extended", "XINGLIGHT", None),
        "F1": (
            "1206L075THYR",
            "Fuse",
            "Fuse_1206_3216Metric",
            "C99563",
            "Extended",
            "Littelfuse",
            "Resettable fuse on the local 8V branch, 0.75A hold, 16V maximum " "(Rev E 1812 part was 24V)",
        ),
        # The inductor must not saturate at the TPS54202's high-side current
        # limit (I(LIM_HS) 2.5 / 3.2 / 3.9 A min / typ / max, SLVSD26C Sec.
        # 5.5): a shorted +3V3 or a start-up into the output caps drives it
        # there for up to 512 cycles before hiccup.  A 3 x 3 x 2 mm molded
        # (powder-core, soft-saturating) part keeps Rev F's footprint size.
        "L1": (
            "10uH FTC303020D100MBCA",
            "Inductor_SMD",
            "L_Changjiang_FTC303020D",
            "C7423323",
            "Extended",
            "Changjiang (cjiang)",
            "Buck inductor, 3x3x2mm molded, 10uH, DCR 135 mOhm, Irms 2.5A, "
            "Isat 3.8A typ / 3.3A min (30% L drop) — at or above the TPS54202 "
            "high-side limit (3.2A typ); Rev E 4x4mm SWPA4030S100MT had Isat 2.4A",
        ),
        "C1": (
            "22uF/25V X5R 1206",
            "Capacitor_SMD",
            "C_1206_3216Metric",
            "C12891",
            "Basic",
            "Samsung",
            "Input bulk cap (Samsung CL31A226KAHNNNE ceramic, non-polarized); "
            "check DC-bias derating at 8V",
        ),
        # Buck output caps as sized for Rev E's TPS54202 (derivation: tag
        # archive-rev-f, tools/sim_buck.py).  Rev I's design.py replaces the
        # converter, keeps only C6 and proves it in tests/test_power.py.
        "C6": (
            "47uF/10V X5R 1206",
            "Capacitor_SMD",
            "C_1206_3216Metric",
            "C96123",
            "Basic",
            "Samsung",
            "Buck output bulk cap (Samsung CL31A476MPHNNNE; Rev E 22uF/25V X7R "
            "1210 — value doubled so the derated COUT stays >= 40uF)",
        ),
        "C7": ("47uF/10V X5R 1206", "Capacitor_SMD", "C_1206_3216Metric", "C96123", "Basic", "Samsung", None),
    }
)
DESCRIPTION_NOTES = MappingProxyType(
    {
        "R11": " — computed for Rev E's XL-1608UGC-04; re-check with XL-1005UGC",
    }
)


def _substitute(ref: str, part: tuple) -> tuple:
    value, lib, name, lcsc, jlc_class, cost, description, pins = part
    note = DESCRIPTION_NOTES.get(ref, "")
    if ref in SUBSTITUTIONS:
        value, lib, name, lcsc, jlc_class, _maker, new_description = SUBSTITUTIONS[ref]
        return (value, lib, name, lcsc, jlc_class, cost, (new_description or description) + note, pins)
    if name == "R_0603_1608Metric":
        lcsc, jlc_class = R_0402[value]
        return (value, lib, "R_0402_1005Metric", lcsc, jlc_class, cost, description + note, pins)
    if lib == "Capacitor_SMD":
        value, name, lcsc, jlc_class = C_SMALL[value]
        return (value, lib, name, lcsc, jlc_class, cost, description + note, pins)
    if lib == "TestPoint":
        return (value, *TP_FOOTPRINT, lcsc, jlc_class, cost, description + note, pins)
    return part


def _build_components() -> dict:
    components = {}
    for ref, part in REV_E.COMPONENTS.items():
        if ref in ("SW1", "SW2"):
            continue
        components[ref] = _substitute(ref, part)
    components["U1"] = components["U1"][:7] + (dict(U1_PINS),)
    for ref, (value, description) in NEW_TEST_PADS.items():
        components[ref] = (value, *TP_FOOTPRINT, "", "none", 0, description, {"1": "1"})
    return components


COMPONENTS = _build_components()


def _remap(ref: str, pad: str) -> list[tuple[str, str]]:
    if ref == "U1":
        return [("U1", p) for p in u1_pads(REV_E.COMPONENTS["U1"][7][pad])]
    if (ref, pad) in SWITCH_TO_PAD:
        target = SWITCH_TO_PAD[(ref, pad)]
        return [target] if target else []
    return [(ref, pad)]


def _build_nets() -> dict:
    nets = {}
    for net, members in REV_E.NETS.items():
        out: list[tuple[str, str]] = []
        for ref, pad in members:
            for member in _remap(ref, pad):
                if member not in out:
                    out.append(member)
        nets[net] = out
    return nets


NETS = _build_nets()
_NETTED = {member for members in NETS.values() for member in members}
NC = [("U1", pad) for pad in U1_PINS if ("U1", pad) not in _NETTED] + [
    member for member in REV_E.NC if member[0] != "U1"
]
DNP = set(REV_E.DNP)

# Electrical pin types, carried over from Rev E by signal name for U1.
_REV_E_U1_TYPES = {}
for (_ref, _pad), _type in REV_E.PIN_TYPES.items():
    if _ref == "U1":
        _REV_E_U1_TYPES.setdefault(REV_E.COMPONENTS["U1"][7][_pad], set()).add(_type)
PIN_TYPES = {}
for _ref, _part in COMPONENTS.items():
    for _pad, _signal in _part[7].items():
        if _ref == "U1":
            if ("U1", _pad) in NC:
                PIN_TYPES[(_ref, _pad)] = "no_connect"
            else:
                (PIN_TYPES[(_ref, _pad)],) = _REV_E_U1_TYPES[_signal]
        else:
            PIN_TYPES[(_ref, _pad)] = REV_E.PIN_TYPES.get((_ref, _pad), "passive")

# --- JLC placement corrections ---------------------------------------------
# JLC's part models do not all share KiCad's zero orientation.  Rev E read
# its corrections off JLC's placement preview (top side only, 2026-11-12);
# they carry over for the parts that did not change.
REV_E_ROTATION_OFFSET_DEG = MappingProxyType(
    {
        lcsc: offset
        for lcsc, offset in REV_E.JLC_ROTATION_OFFSET_DEG.items()
        if any(part[3] == lcsc for part in COMPONENTS.values())
    }
)
# Parts new in Rev F.  Where Rev E measured the parent package, the shrink
# started from the same correction (the KiCad footprints share pin numbering
# and orientation: SOT-323 = SOT-23, SC-70-5 = SOT-23-5, SOT-666 = SOT-23-6,
# VSSOP-8 = SSOP-8).  Rev F's preview of 2026-11-29 (archive-rev-f,
# fab/quote-final/QUOTE.md "Placement preview") confirmed D8, U7 and U6 and
# showed U3 turned 90 degrees; its value below was read off that preview, and
# a recheck of the corrected CPL passed it.
REV_F_ROTATION_OFFSET_DEG = MappingProxyType(
    {
        "C78606": 180,  # D8 BAT54SW, SOT-323        (preview OK)
        "C88039": 180,  # U7 SN74LVC1G126DCK, SC-70-5 (preview OK by eye)
        "C15999": 180,  # U3 USBLC6-2P6, SOT-666     (preview: 270 was turned 90 degrees)
        "C456135": 270,  # U6 74LVC2G08DC, VSSOP-8   (preview OK)
    }
)
JLC_ROTATION_OFFSET_DEG = MappingProxyType({**REV_E_ROTATION_OFFSET_DEG, **REV_F_ROTATION_OFFSET_DEG})


def tier_price(tiers: list[list], quantity: int) -> float:
    for start, end, price in tiers:
        if quantity >= start and (end == -1 or quantity <= end):
            return price
    return tiers[0][2]


# --- Validation --------------------------------------------------------------
def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate() -> bool:
    REV_E.validate()
    seen: dict[tuple[str, str], str] = {}
    for net, members in NETS.items():
        for ref, pad in members:
            require(ref in COMPONENTS, f"{net}: unknown ref {ref}")
            require(pad in COMPONENTS[ref][7], f"{net}: {ref} has no pad {pad}")
            require((ref, pad) not in seen, f"{ref}.{pad} on {seen.get((ref, pad))} and {net}")
            seen[(ref, pad)] = net
    for member in NC:
        require(member not in seen, f"NC pad {member} is netted")
    accounted = set(seen) | set(NC)
    for ref, part in COMPONENTS.items():
        for pad in part[7]:
            require((ref, pad) in accounted, f"{ref}.{pad} is neither netted nor NC")
    require(DNP == set(REV_E.DNP), "DNP set changed")
    return True
