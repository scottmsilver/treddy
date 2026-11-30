#!/usr/bin/env python3
"""CouplerTap Rev G design data, derived from CouplerTap Rev F (and so Rev E).

Rev E's ``hardware/Esp32Tap/tools/design.py`` stays the electrical source of
truth; Rev F's ``hardware/CouplerTap/tools/design.py`` shrinks its packages
and swaps U1 for the MINI-1U.  This module imports Rev F's result and applies
only Rev G's changes:

  1. J1/J2 -> HanRun/Heling MJ56881-B011 (C501473), same pin numbers,
  2. J3 -> all-SMD Hroparts TYPE-C-31-M-22 (C530612) in KiCad's GCT USB4110
     land pattern; the shell pad is named SH there (S1 in Rev E),
  3. SW1 (EN) / SW2 (IO0) are real switches again (Omron B3U-1000P) on Rev
     E's nets; Rev F's TP14/TP15 pads go,
  4. the buck: U2 -> TPS62933DRLR at 1.2 MHz (RT to GND), L1 2.2 uH, new FB
     divider, soft-start cap C24; C3, C7, C12 and the EN divider R3/R14 go.

Every other net keeps Rev E's (ref, signal) members; tests/test_design.py
proves it and pins the differences listed in NET_CHANGES.

Tuple layout is Rev E's: ref -> (value, footprint_lib, footprint_name, LCSC,
jlc_class, unit_cost_usd, description, pins {pad: signal}).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import MappingProxyType

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REV_F_ROOT = ROOT.parent / "CouplerTap"
REV_F_DESIGN = REV_F_ROOT / "tools" / "design.py"


def _load(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


REV_F = _load("couplertap_rev_f_design", REV_F_DESIGN)
REV_E = REV_F.REV_E
REV_E_ROOT = REV_F.REV_E_ROOT

# Footprint search order: Rev G project libraries (tools/gen_footprints.py),
# Rev E's pinned copies of the KiCad stock library, the installed KiCad library.
PROJECT_FP_DIR = ROOT / "kicad"
REV_E_STOCK_FP_DIR = REV_F.REV_E_STOCK_FP_DIR
KICAD_STOCK_FP_DIR = Path(os.environ.get("KICAD10_FOOTPRINT_DIR", "/usr/share/kicad/footprints"))
FOOTPRINT_ROOTS = (PROJECT_FP_DIR, REV_E_STOCK_FP_DIR, KICAD_STOCK_FP_DIR)

SNAPSHOT = ROOT / "bom" / "JLC-STOCK-SNAPSHOT.json"
# Boards the stock check must cover (the board is below JLC's 70 mm assembly
# minimum, so it ships panelized; two panels of six, as Rev F).
BUILD_BOARDS = 12


def footprint_file(lib: str, name: str) -> Path | None:
    for root in FOOTPRINT_ROOTS:
        path = root / f"{lib}.pretty" / f"{name}.kicad_mod"
        if path.exists():
            return path
    return None


MINI1U_PINS = REV_F.MINI1U_PINS
U1_PINS = REV_F.U1_PINS

# --- What Rev G removes, replaces and adds -----------------------------------
# Removed with the TPS54202 stage (see README "Power"): the EN divider (the
# TPS62933 EN pin floats: internal pull-up, 6 V absolute maximum), the second
# VIN and VOUT bulk caps, and the feed-forward cap (R1 is under 100 k).
REMOVED = ("R3", "R14", "C3", "C7", "C12", "TP14", "TP15")
REMOVED_NETS = ("BUCK_EN",)

# TPS62933DRL, SLUSEA4D Fig. 7-1 / Table 7-1 (SOT583, top view).
U2_PINS = MappingProxyType(
    {"1": "RT", "2": "EN", "3": "VIN", "4": "GND", "5": "SW", "6": "BOOT", "7": "SS", "8": "FB"}
)
# TYPE-C-31-M-22 in KiCad's USB4110 pattern: Rev E's pad names, shell = SH.
J3_PAD = {"S1": "SH"}

# ref -> (value, footprint_lib, footprint_name, LCSC, jlc_class, description, pins or None to keep)
_J_DESCRIPTION = (
    "HanRun/Heling MJ56881-B011 unshielded right-angle SMD 8P8C RJ45 jack, 12.5 mm high, "
    "13.3 mm deep, two plastic pegs (1.2 mm NPTH), rated 1.5 A per contact — {role}"
)
CHANGES = MappingProxyType(
    {
        "J1": ("MJ56881-B011-HLRN1-C", "RJ45_SMD", "RJ45-SMD_MJ56881-B011", "C501473", "Extended",
               _J_DESCRIPTION.format(role="console interface, mouth off the X=0 short edge"), None),
        "J2": ("MJ56881-B011-HLRN1-C", "RJ45_SMD", "RJ45-SMD_MJ56881-B011", "C501473", "Extended",
               _J_DESCRIPTION.format(role="motor interface, mouth off the X=L short edge"), None),
        "J3": ("TYPE-C-31-M-22", "Connector_USB", "USB_C_Receptacle_HRO_TYPE-C-31-M-22", "C530612", "Extended",
               "USB-C receptacle, 16-pin USB 2.0, all SMD (four shell pads, two 0.65 mm NPTH pegs, no plated "
               "holes), on the bottom face with its mouth on a long edge — firmware loading only. "
               "GCT USB4110-GF-A (C5143397) is a drop-in alternate", "J3"),
        "U2": ("TPS62933DRLR", "Package_TO_SOT_SMD", "SOT-583-8", "C3200405", "Extended",
               "Buck converter 3.8-30 V in, 3 A, peak current mode, 1.2 MHz (RT to GND) — 8 V rail to 3.3 V",
               dict(U2_PINS)),
        "L1": ("2.2uH FTC303020D2R2MBCA", "Inductor_SMD", "L_Changjiang_FTC303020D", "C7423318", "Extended",
               "Buck inductor, 3x3x2 mm molded, 2.2 uH, DCR 37 mOhm, Irms 4.7 A, Isat 6 A — at or above the "
               "TPS62933 high-side current limit (5.8 A max); a 2520 part (3.8 A) would saturate in a short", None),
        "R1": ("47k", "Resistor_SMD", "R_0402_1005Metric", "C25792", "Basic",
               "Buck FB divider top (VFB 0.800 V -> 3.307 V with 15k)", None),
        "R2": ("15k", "Resistor_SMD", "R_0402_1005Metric", "C25756", "Basic", "Buck FB divider bottom", None),
        "C6": ("47uF/10V X5R 1206", "Capacitor_SMD", "C_1206_3216Metric", "C96123", "Basic",
               "Buck output cap (Samsung CL31A476MPHNNNE): about 27 uF effective at 3.3 V, inside the "
               "TPS62933's 10 uF minimum / 30 uF typical for 3.3 V at 1.2 MHz (SLUSEA4D Table 10-2)", None),
        **{
            f"TP{n}": ("TP", "TestPoint", "TestPoint_Pad_0.8x0.8mm", "", "none",
                       f"Test pad TP{n} shrunk from 1.0x1.0 mm to 0.8x0.8 mm for Rev H compact layout", None)
            for n in range(1, 14)
        },
    }
)
_SWITCH = ("B3U-1000P", "Button_Switch_SMD", "SW_SPST_B3U-1000P", "C231329", "Extended")
ADDED = MappingProxyType(
    {
        "SW1": (*_SWITCH, "Omron B3U-1000P SMD tactile switch (3 x 2.5 x 1.6 mm, top-actuated) on the bottom "
                "face under a floor hole — reset (EN)", {"1": "A", "2": "B"}),
        "SW2": (*_SWITCH, "Omron B3U-1000P SMD tactile switch (3 x 2.5 x 1.6 mm, top-actuated) on the bottom "
                "face under a floor hole — boot (IO0)", {"1": "A", "2": "B"}),
        "C24": ("33nF/50V X7R 0402", "Capacitor_SMD", "C_0402_1005Metric", "C106862", "Extended",
                "Buck soft-start cap: tSS = C x 0.8 V / 5.5 uA = 4.8 ms (SLUSEA4D Eq. 6; 6.8 nF minimum)",
                {"1": "1", "2": "2"}),
    }
)
# Net changes against Rev F (everything not listed is Rev F's net).
ADDED_NET_MEMBERS = MappingProxyType(
    {
        "GND": [("U2", "1"), ("C24", "2"), ("SW1", "2"), ("SW2", "2")],  # RT to GND = 1.2 MHz
        "EN": [("SW1", "1")],
        "IO0": [("SW2", "1")],
        "BUCK_SS": [("U2", "7"), ("C24", "1")],
    }
)
NEW_NETS = ("BUCK_SS",)
NEW_NC = (("U2", "2"),)  # EN floats: enabled by its internal pull-up


def _build_components() -> dict:
    components = {}
    for ref, part in REV_F.COMPONENTS.items():
        if ref in REMOVED:
            continue
        if ref in CHANGES:
            value, lib, name, lcsc, jlc_class, description, pins = CHANGES[ref]
            if pins == "J3":
                pins = {J3_PAD.get(pad, pad): signal for pad, signal in part[7].items()}
            part = (value, lib, name, lcsc, jlc_class, part[5], description, pins or part[7])
        components[ref] = part
    for ref, (value, lib, name, lcsc, jlc_class, description, pins) in ADDED.items():
        components[ref] = (value, lib, name, lcsc, jlc_class, 0, description, dict(pins))
    return components


COMPONENTS = _build_components()


def _remap(ref: str, pad: str) -> list[tuple[str, str]]:
    if ref in REMOVED:
        return []
    if ref == "U2":
        signal = REV_E.COMPONENTS["U2"][7][pad]
        return [("U2", new) for new, name in U2_PINS.items() if name == signal and signal != "EN"]
    if ref == "J3":
        return [("J3", J3_PAD.get(pad, pad))]
    return [(ref, pad)]


def _build_nets() -> dict:
    nets = {}
    for net, members in REV_F.NETS.items():
        if net in REMOVED_NETS:
            continue
        out: list[tuple[str, str]] = []
        for ref, pad in members:
            for member in _remap(ref, pad):
                if member not in out:
                    out.append(member)
        nets[net] = out
    for net, members in ADDED_NET_MEMBERS.items():
        nets.setdefault(net, [])
        nets[net] += [member for member in members if member not in nets[net]]
    return nets


NETS = _build_nets()
_NETTED = {member for members in NETS.values() for member in members}
NC = [m for m in REV_F.NC if m[0] in COMPONENTS and m not in _NETTED] + list(NEW_NC)
DNP = set(REV_F.DNP)

PIN_TYPES = {}
for _ref, _part in COMPONENTS.items():
    for _pad in _part[7]:
        if (_ref, _pad) in NC:
            PIN_TYPES[(_ref, _pad)] = "no_connect"
        elif _ref == "U2":
            _old = [p for p, name in REV_E.COMPONENTS["U2"][7].items() if name == U2_PINS[_pad]]
            PIN_TYPES[(_ref, _pad)] = REV_E.PIN_TYPES[("U2", _old[0])] if _old else "passive"
        elif _ref == "J3":
            _old_pad = next((old for old, new in J3_PAD.items() if new == _pad), _pad)
            PIN_TYPES[(_ref, _pad)] = REV_F.PIN_TYPES[(_ref, _old_pad)]
        else:
            PIN_TYPES[(_ref, _pad)] = REV_F.PIN_TYPES.get((_ref, _pad), "passive")

# --- JLC placement corrections ---------------------------------------------
# Rev E's and Rev F's preview-measured corrections carry over for the parts
# Rev G keeps.  The parts new in Rev G have NOT been seen on a JLC preview:
# their corrections are derived from LCSC's footprints (below) and every one
# of them is on JLC_PREVIEW_PENDING until a capture shows it.
# Pad 1 (for J3: pad A1/B12) in LCSC's own EasyEDA footprint of each part
# new in Rev G, mm from that footprint's origin, Y down, read from
# easyeda.com/api/products/<LCSC>/components on 2026-11-29.  JLC places its
# part model in that footprint's frame, so the angle from this vector to pad
# 1 of the KiCad footprint is the rotation correction (tests/test_pcb.py
# derives it).  It is a derivation, not a preview reading.
LCSC_FOOTPRINT_PAD1 = MappingProxyType(
    {
        "C501473": ("1", (3.57, -3.85)),  # J1/J2 MJ56881: the KiCad footprint is this one
        "C530612": ("A1", (-3.2, -2.237)),  # J3 TYPE-C-31-M-22, mouth toward +Y in both
        "C3200405": ("1", (0.64, 0.75)),  # U2 SOT-583: LCSC draws it half a turn from KiCad
        "C231329": ("1", (-1.7, 0.0)),  # SW1/SW2 B3U-1000P
        "C7423318": ("1", (-1.1, 0.0)),  # L1 FTC303020D
    }
)
REV_G_ROTATION_OFFSET_DEG = MappingProxyType({"C3200405": 180})
JLC_ROTATION_OFFSET_DEG = MappingProxyType(
    {
        **{
            lcsc: offset
            for lcsc, offset in REV_F.JLC_ROTATION_OFFSET_DEG.items()
            if any(part[3] == lcsc for part in COMPONENTS.values())
        },
        **REV_G_ROTATION_OFFSET_DEG,
    }
)
# J3 (C530612): JLC centred Rev F's USB-C model on the pad bounding box.  In
# the USB4110 pattern that box runs y = -4.255 .. +1.825 mm from the KiCad
# origin (centre -1.215 mm), so the same correction is assumed here, unseen.
JLC_POSITION_OFFSET_MM: MappingProxyType = MappingProxyType({"C530612": (0.0, -1.215)})


def _layout():
    return _load("couplertapg_layout", HERE / "layout.py")


def _preview_checklist() -> frozenset[str]:
    """Refs whose JLC placement a preview capture must check (Rev F's rule):
    every orientable part on the bottom, every orientable part whose LCSC
    number is new since Rev E, and the connectors."""
    rev_e = {part[3] for part in REV_E.COMPONENTS.values()}
    placed_bottom = {ref for ref, (_x, _y, _o, side) in _layout().PLACE.items() if side == "B"}
    checklist = set()
    for ref, part in COMPONENTS.items():
        if ref in DNP or part[4] == "none":
            continue
        polar = part[1] in ("Diode_SMD", "LED_SMD") and "bidirectional" not in part[6].lower()
        orientable = len(part[7]) >= 3 or polar
        if ref in ("J1", "J2", "J3") or (orientable and (ref in placed_bottom or part[3] not in rev_e)):
            checklist.add(ref)
    return frozenset(checklist)


JLC_PREVIEW_CHECKLIST = _preview_checklist()
# What a JLC preview has shown correct: ref -> (rotation offset, centroid
# offset).  Rev F's verdicts stand for a part only while it is the same LCSC
# part on the same board side as on Rev F's preview; REV_H_PREVIEW_VERIFIED
# records the remaining 8 parts verified on the 2026-11-30 live Treddy Rev H
# capture (fab/quote/jlc_preview_check.txt and fab/quote/preview/crops/).
_REV_F_SIDE = {ref: place[3] for ref, place in REV_F._layout().PLACE.items()}
REV_H_PREVIEW_VERIFIED = MappingProxyType(
    {
        "D8": (JLC_ROTATION_OFFSET_DEG.get("C78606", 0), (0.0, 0.0)),
        "J1": (JLC_ROTATION_OFFSET_DEG.get("C501473", 0), (0.0, 0.0)),
        "J2": (JLC_ROTATION_OFFSET_DEG.get("C501473", 0), (0.0, 0.0)),
        "J3": (JLC_ROTATION_OFFSET_DEG.get("C530612", 0), JLC_POSITION_OFFSET_MM["C530612"]),
        "Q1": (JLC_ROTATION_OFFSET_DEG.get("C75565", 0), (0.0, 0.0)),
        "U2": (JLC_ROTATION_OFFSET_DEG.get("C3200405", 0), (0.0, 0.0)),
        "U6": (JLC_ROTATION_OFFSET_DEG.get("C456135", 0), (0.0, 0.0)),
        "U7": (JLC_ROTATION_OFFSET_DEG.get("C88039", 0), (0.0, 0.0)),
    }
)
JLC_PREVIEW_VERIFIED = MappingProxyType(
    {
        **{
            ref: seen
            for ref, seen in REV_F.JLC_PREVIEW_VERIFIED.items()
            if ref in COMPONENTS
            and COMPONENTS[ref][3] == REV_F.COMPONENTS[ref][3]
            and ref in _layout().PLACE
            and _layout().PLACE[ref][3] == _REV_F_SIDE[ref]
        },
        **REV_H_PREVIEW_VERIFIED,
    }
)


def preview_pending() -> frozenset[str]:
    """Checklist parts not yet seen correct with their current corrections."""
    pending = set()
    for ref in JLC_PREVIEW_CHECKLIST:
        lcsc = COMPONENTS[ref][3]
        current = (JLC_ROTATION_OFFSET_DEG.get(lcsc, 0), tuple(JLC_POSITION_OFFSET_MM.get(lcsc, (0.0, 0.0))))
        seen = JLC_PREVIEW_VERIFIED.get(ref)
        if seen is None or (seen[0], tuple(seen[1])) != current:
            pending.add(ref)
    return frozenset(pending)


JLC_PREVIEW_PENDING = preview_pending()


# --- BOM and catalog snapshot ------------------------------------------------
def bom_lines() -> dict[str, dict]:
    """Populated, orderable parts grouped by LCSC number."""
    lines: dict[str, dict] = {}
    for ref, part in COMPONENTS.items():
        value, lib, name, lcsc, jlc_class = part[:5]
        if ref in DNP or not lcsc:
            continue
        line = lines.setdefault(
            lcsc,
            {"value": value, "footprint": f"{lib}:{name}", "jlc_class": jlc_class, "refs": []},
        )
        line["refs"].append(ref)
    for line in lines.values():
        line["qty_per_board"] = len(line["refs"])
    return lines


def load_snapshot() -> dict | None:
    try:
        return json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


tier_price = REV_F.tier_price


def _apply_snapshot_costs() -> None:
    snapshot = load_snapshot()
    if not snapshot:
        return
    for lcsc, line in bom_lines().items():
        record = snapshot["parts"].get(lcsc)
        if not record:
            continue
        price = tier_price(record["price_tiers"], line["qty_per_board"] * BUILD_BOARDS)
        for ref in line["refs"]:
            COMPONENTS[ref] = COMPONENTS[ref][:5] + (price,) + COMPONENTS[ref][6:]


_apply_snapshot_costs()


# --- Validation --------------------------------------------------------------
def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate() -> bool:
    REV_F.validate()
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


if __name__ == "__main__":
    validate()
    npins = sum(len(c[7]) for c in COMPONENTS.values())
    print(f"OK: {len(COMPONENTS)} components, {npins} pins, {len(NETS)} nets, {len(NC)} no-connects")
