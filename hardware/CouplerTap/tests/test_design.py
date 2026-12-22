"""CouplerTap design must be Rev E's circuit in smaller packages.

Runs offline: catalog facts come from the dated bom/JLC-STOCK-SNAPSHOT.json
that tools/jlc_snapshot.py writes.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def _load(name: str, path: Path):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


design = _load("couplertap_design", TOOLS / "design.py")
gen_footprints = _load("couplertap_gen_footprints", TOOLS / "gen_footprints.py")
REV_E = design.REV_E
PINS_RS = design.REV_E_ROOT / "firmware" / "esp32_rs" / "esp32tap" / "src" / "pins.rs"

# Independent oracle, transcribed from ESP32-S3-MINI-1 & MINI-1U Datasheet
# v1.7 Table 3-1 (not from design.MINI1U_PINS).
DATASHEET_PAD = {
    "3V3": "3", "IO0": "4", "IO4": "8", "IO5": "9", "IO6": "10", "IO7": "11",
    "IO8": "12", "IO15": "19", "IO16": "20", "IO17": "21", "IO18": "22",
    "IO19": "23", "IO20": "24", "IO21": "25", "IO38": "34", "TXD0": "39",
    "RXD0": "40", "EN": "45",
}
DATASHEET_GND = {"1", "2", "42", "43"} | {str(n) for n in range(46, 66)}
SWITCH_REFS = {"SW1", "SW2"}
SWITCH_PAD = {"SW1": "TP14", "SW2": "TP15"}


def signal(module, ref: str, pad: str) -> str:
    return module.COMPONENTS[ref][7][pad]


# --- Net parity -------------------------------------------------------------
def test_rev_e_and_coupler_both_validate() -> None:
    assert REV_E.validate()
    assert design.validate()


def test_net_names_are_unchanged() -> None:
    assert list(design.NETS) == list(REV_E.NETS)


def test_every_net_has_rev_e_members_by_signal_name() -> None:
    for net, rev_e_members in REV_E.NETS.items():
        expected = set()
        for ref, pad in rev_e_members:
            if ref in SWITCH_REFS:
                if pad == "1":
                    expected.add((SWITCH_PAD[ref], "1"))
                continue
            expected.add((ref, signal(REV_E, ref, pad)))
        actual = {(ref, signal(design, ref, pad)) for ref, pad in design.NETS[net]}
        assert actual == expected, f"{net}: {sorted(actual ^ expected)}"


def test_only_u1_and_the_switch_pads_change_pad_numbers() -> None:
    for net, rev_e_members in REV_E.NETS.items():
        before = {m for m in rev_e_members if m[0] != "U1" and m[0] not in SWITCH_REFS}
        after = {m for m in design.NETS[net] if m[0] != "U1" and m[0] not in SWITCH_PAD.values()}
        assert before == after, net


def test_switches_became_test_pads_on_en_and_io0() -> None:
    assert not SWITCH_REFS & set(design.COMPONENTS)
    assert ("TP14", "1") in design.NETS["EN"]
    assert ("TP15", "1") in design.NETS["IO0"]
    for ref in ("TP14", "TP15"):
        assert design.COMPONENTS[ref][1:3] == ("TestPoint", "TestPoint_Pad_1.0x1.0mm")
        assert design.COMPONENTS[ref][3] == ""


def test_every_u1_gnd_pad_is_on_gnd() -> None:
    gnd = {pad for ref, pad in design.NETS["GND"] if ref == "U1"}
    assert gnd == DATASHEET_GND


def test_no_connects_are_rev_e_no_connects_plus_mini_only_gpios() -> None:
    rev_e = {signal(REV_E, r, p) for r, p in REV_E.NC if r == "U1"}
    coupler = {signal(design, r, p) for r, p in design.NC if r == "U1"}
    assert coupler == rev_e | {"IO26", "IO33", "IO34"}
    assert [m for m in design.NC if m[0] != "U1"] == [m for m in REV_E.NC if m[0] != "U1"]


def test_pin_types_follow_their_signal() -> None:
    rev_e_by_signal = {
        signal(REV_E, "U1", pad): kind for (ref, pad), kind in REV_E.PIN_TYPES.items() if ref == "U1"
    }
    for (ref, pad), kind in design.PIN_TYPES.items():
        if ref == "U1" and ("U1", pad) not in design.NC:
            assert kind == rev_e_by_signal[signal(design, "U1", pad)], pad
        elif ref != "U1" and ref in REV_E.COMPONENTS:
            assert kind == REV_E.PIN_TYPES[(ref, pad)], (ref, pad)


# --- U1 / firmware ------------------------------------------------------------
def test_u1_pin_map_matches_datasheet() -> None:
    pins = design.COMPONENTS["U1"][7]
    assert len(pins) == 65
    for name, pad in DATASHEET_PAD.items():
        assert name in pins[pad].split("/"), f"pad {pad} is {pins[pad]}, datasheet says {name}"
    assert {p for p, n in pins.items() if n.startswith("GND")} == DATASHEET_GND


def rust_pins() -> dict[str, int]:
    text = PINS_RS.read_text(encoding="utf-8")
    return {name: int(value) for name, value in re.findall(r"pub const K_(\w+): u32 = (\d+);", text)}


def test_every_firmware_gpio_lands_on_its_mini_pad() -> None:
    pins = rust_pins()
    assert len(pins) == 11
    for net, gpio in pins.items():
        pads = [pad for ref, pad in design.NETS[net] if ref == "U1"]
        assert len(pads) == 1, net
        assert pads[0] == DATASHEET_PAD[f"IO{gpio}"], f"K_{net}=GPIO{gpio} routed to pad {pads[0]}"
        assert re.search(r"IO(\d+)", signal(design, "U1", pads[0])).group(1) == str(gpio)


@pytest.mark.parametrize(
    "net, name",
    [("USB_DN_R", "IO19"), ("USB_DP_R", "IO20"), ("+3V3", "3V3"), ("EN", "EN"), ("IO0", "IO0"),
     ("U0TXD", "TXD0"), ("U0RXD", "RXD0")],
)
def test_usb_power_and_boot_pins_land_on_datasheet_pads(net: str, name: str) -> None:
    assert [pad for ref, pad in design.NETS[net] if ref == "U1"] == [DATASHEET_PAD[name]]


# --- Parts ------------------------------------------------------------------------
def test_dnp_set_preserved() -> None:
    assert design.DNP == REV_E.DNP == {"C13", "C14"}
    for ref in design.DNP:
        assert design.COMPONENTS[ref][3] == "" and ref not in {r for l in design.bom_lines().values() for r in l["refs"]}


def test_pinouts_of_every_carried_over_part_are_unchanged() -> None:
    for ref, part in REV_E.COMPONENTS.items():
        if ref == "U1" or ref in SWITCH_REFS:
            continue
        assert design.COMPONENTS[ref][7] == part[7], ref


def test_only_listed_parts_change_footprint_or_value() -> None:
    for ref, part in REV_E.COMPONENTS.items():
        if ref in SWITCH_REFS:
            continue
        new = design.COMPONENTS[ref]
        lib = part[1]
        if ref in design.SUBSTITUTIONS:
            continue
        if lib == "Resistor_SMD":
            assert new[0] == part[0] and new[2] == "R_0402_1005Metric", ref
        elif lib == "Capacitor_SMD":
            assert new[2] in {"C_0402_1005Metric", "C_0603_1608Metric", "C_0805_2012Metric", "C_1206_3216Metric"}, ref
        elif lib == "TestPoint":
            assert new[0] == part[0] and new[2] == "TestPoint_Pad_1.0x1.0mm", ref
        else:
            assert new[:5] == part[:5], f"{ref} changed without a SUBSTITUTIONS entry"


def _cap(value: str) -> tuple[str, int | None]:
    token = value.split()[0]
    cap, _, volts = token.partition("/")
    return cap, int(volts.rstrip("V")) if volts else None


# The buck output caps trade rating for value on purpose: tools/sim_buck.py
# and tests/test_power.py prove the derated capacitance instead.
BUCK_OUTPUT_CAPS = {"C6", "C7"}


def test_capacitors_keep_capacitance_and_never_lose_voltage_rating() -> None:
    for ref, part in REV_E.COMPONENTS.items():
        if part[1] != "Capacitor_SMD" or ref in BUCK_OUTPUT_CAPS:
            continue
        old_cap, old_v = _cap(part[0])
        new_cap, new_v = _cap(design.COMPONENTS[ref][0])
        assert new_cap == old_cap, ref
        if old_v:
            assert new_v and new_v >= old_v, ref


def test_buck_output_caps_only_grow_and_keep_3x_rating_margin() -> None:
    for ref in BUCK_OUTPUT_CAPS:
        old_cap, _old_v = _cap(REV_E.COMPONENTS[ref][0])
        new_cap, new_v = _cap(design.COMPONENTS[ref][0])
        assert float(new_cap.rstrip("uF")) >= float(old_cap.rstrip("uF")), ref
        assert new_v >= 3 * 3.3, ref


# --- Catalog snapshot -------------------------------------------------------------
@pytest.fixture(scope="module")
def snapshot() -> dict:
    data = design.load_snapshot()
    assert data, f"missing {design.SNAPSHOT}; run tools/jlc_snapshot.py"
    datetime.strptime(data["checked_at_utc"], "%Y-%m-%dT%H:%M:%SZ")
    assert data["build_boards"] == design.BUILD_BOARDS
    return data


def _ohms_label(value: str) -> str:
    return (value[:-1] if value.endswith("R") else value) + "Ω"


def test_snapshot_covers_exactly_the_bom(snapshot: dict) -> None:
    assert set(snapshot["parts"]) == set(design.bom_lines())


def test_every_bom_part_is_in_jlc_stock_for_the_build(snapshot: dict) -> None:
    for lcsc, line in design.bom_lines().items():
        record = snapshot["parts"][lcsc]
        need = line["qty_per_board"] * design.BUILD_BOARDS
        assert record["stock"] >= need, f"{lcsc} {record['model']}: stock {record['stock']} < {need}"
        assert record["jlc_class"] == line["jlc_class"], lcsc
        assert record["source_url"].endswith("/" + lcsc)


def test_catalog_identity_matches_the_design(snapshot: dict) -> None:
    for lcsc, line in design.bom_lines().items():
        record = snapshot["parts"][lcsc]
        value = line["value"]
        lib, name = line["footprint"].split(":")
        if lib == "Resistor_SMD":
            assert _ohms_label(value) in record["description"], (lcsc, value)
            assert "±1%" in record["description"], lcsc
        elif lib == "Capacitor_SMD":
            cap, volts = _cap(value)
            assert cap in record["description"], (lcsc, value)
            rated = int(re.search(r"(\d+)V", record["description"]).group(1))
            assert volts is None or rated >= volts, (lcsc, value)
            assert record["package"] == name.split("_")[1], (lcsc, name)
        else:
            assert record["model"] in value, (lcsc, value, record["model"])


def test_bom_unit_costs_come_from_the_snapshot(snapshot: dict) -> None:
    for lcsc, line in design.bom_lines().items():
        for ref in line["refs"]:
            assert design.COMPONENTS[ref][5] > 0, ref


# --- Footprints -------------------------------------------------------------------
PAD_RE = re.compile(r'\(pad "([^"]*)" (\w+) (\w+)\s*\(at ([-\d.]+) ([-\d.]+)(?: ([-\d.]+))?\)\s*\(size ([\d.]+) ([\d.]+)\)')


def pads(path: Path) -> list[tuple]:
    text = path.read_text(encoding="utf-8")
    found = [
        (m[1], m[2], float(m[4]), float(m[5]), float(m[6] or 0), float(m[7]), float(m[8]))
        for m in PAD_RE.finditer(text)
    ]
    assert len(found) == text.count("(pad "), f"{path.name}: pad syntax not understood"
    return found


def test_every_footprint_comes_from_an_allowed_library_and_covers_its_pins() -> None:
    for ref, part in design.COMPONENTS.items():
        path = design.footprint_file(part[1], part[2])
        assert path, f"{ref}: no footprint {part[1]}:{part[2]}"
        assert any(path.is_relative_to(root) for root in design.FOOTPRINT_ROOTS), path
        numbers = {p[0] for p in pads(path) if p[0]}
        assert set(part[7]) == numbers, f"{ref} {path.name}: pins {sorted(set(part[7]) ^ numbers)}"


def test_every_netted_pad_exists_in_its_footprint() -> None:
    for net, members in design.NETS.items():
        for ref, pad in members:
            part = design.COMPONENTS[ref]
            assert pad in {p[0] for p in pads(design.footprint_file(part[1], part[2]))}, (net, ref, pad)


def test_project_footprints_are_generated_and_current() -> None:
    rendered = gen_footprints.render()
    assert {p.parent.name for p in rendered} == {"RF_Module.pretty", "RJ45_SMD.pretty"}
    for path, content in rendered.items():
        assert path.read_text(encoding="utf-8") == content, f"{path} is stale; run tools/gen_footprints.py"


def test_mini_footprint_matches_the_datasheet_land_pattern() -> None:
    """Datasheet v1.7 Fig. 11-2: 60 x 0.4 x 0.8 mm pads at 0.85 mm pitch
    (11.9 mm per side), rows 14 mm apart, 4 x 0.8 x 0.8 mm corner pads, and a
    4.5 mm thermal pad of 3 x 3 1.2 mm squares.  Numbering per Fig. 3-1:
    1-15 down the left, 16-30 along the bottom, 31-45 up the right, 46-60
    along the top, 61 centre, 62-65 corners TL/BL/BR/TR (top view)."""
    path = design.footprint_file("RF_Module", "ESP32-S3-MINI-1U")
    assert path.parent.parent == design.PROJECT_FP_DIR
    found: dict[str, list[tuple]] = {}
    for number, kind, x, y, rot, w, h in pads(path):
        assert kind == "smd"
        if rot in (90.0, 270.0):
            w, h = h, w
        found.setdefault(number, []).append((round(x, 3), round(y, 3), w, h))

    def side(n: int) -> tuple[float, float, float, float]:
        k = (n - 1) % 15
        offset = round(-5.95 + 0.85 * k, 3)
        if n <= 15:
            return (-7.0, offset, 0.8, 0.4)
        if n <= 30:
            return (offset, 7.0, 0.4, 0.8)
        if n <= 45:
            return (7.0, -offset, 0.8, 0.4)
        return (-offset, -7.0, 0.4, 0.8)

    for n in range(1, 61):
        assert found[str(n)] == [side(n)], n
    grid = sorted((x, y, 1.2, 1.2) for x in (-1.65, 0.0, 1.65) for y in (-1.65, 0.0, 1.65))
    assert sorted(found["61"]) == grid
    corners = {"62": (-7.0, -7.0), "63": (-7.0, 7.0), "64": (7.0, 7.0), "65": (7.0, -7.0)}
    for number, (x, y) in corners.items():
        assert found[number] == [(x, y, 0.8, 0.8)], number
    assert set(found) == {str(n) for n in range(1, 66)}
