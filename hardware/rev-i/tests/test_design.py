"""Treddy (CouplerTap Rev G) must be Rev E's circuit apart from its listed changes.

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


design = _load("couplertapg_design", TOOLS / "design.py")
gen_footprints = _load("couplertapg_gen_footprints", TOOLS / "gen_footprints.py")
COMPACT = design.COMPACT
REV_E = design.REV_E
PINS_RS = ROOT.parents[1] / "firmware" / "treddy" / "src" / "pins.rs"

# Independent oracle, transcribed from ESP32-S3-MINI-1 & MINI-1U Datasheet
# v1.7 Table 3-1 (not from design.MINI1U_PINS).
DATASHEET_PAD = {
    "3V3": "3", "IO0": "4", "IO4": "8", "IO5": "9", "IO6": "10", "IO7": "11",
    "IO8": "12", "IO15": "19", "IO16": "20", "IO17": "21", "IO18": "22",
    "IO19": "23", "IO20": "24", "IO21": "25", "IO38": "34", "TXD0": "39",
    "RXD0": "40", "EN": "45",
}
DATASHEET_GND = {"1", "2", "42", "43"} | {str(n) for n in range(46, 66)}
# Rev G against Rev E, in full: parts gone, the U2 pin map (by signal name),
# the J3 shell pad name, and the nets that go or arrive.
REMOVED = {"R3", "R14", "C3", "C7", "C12"}
U2_PAD = {"GND": "4", "SW": "5", "VIN": "3", "FB": "8", "BOOT": "6"}  # SLUSEA4D Fig. 7-1; EN floats
J3_PAD = {"S1": "SH"}
REMOVED_NETS = {"BUCK_EN"}
ADDED = {"GND": {("U2", "1"), ("C24", "2")}, "BUCK_SS": {("U2", "7"), ("C24", "1")}}


def expected_members(net: str) -> set[tuple[str, str]]:
    """Rev E's members of a net, as Rev G should carry them: (ref, pad)."""
    out = set()
    for ref, pad in REV_E.NETS.get(net, []):
        if ref in REMOVED:
            continue
        if ref == "U1":
            out |= {("U1", p) for p in design.COMPACT.u1_pads(REV_E.COMPONENTS["U1"][7][pad])}
        elif ref == "U2":
            name = REV_E.COMPONENTS["U2"][7][pad]
            if name in U2_PAD:
                out.add(("U2", U2_PAD[name]))
        elif ref == "J3":
            out.add(("J3", J3_PAD.get(pad, pad)))
        else:
            out.add((ref, pad))
    return out | ADDED.get(net, set())


def signal(module, ref: str, pad: str) -> str:
    return module.COMPONENTS[ref][7][pad]


# --- Net parity -------------------------------------------------------------
def test_rev_e_and_coupler_both_validate() -> None:
    assert REV_E.validate()
    assert design.validate()


def test_net_names_are_rev_e_less_buck_en_plus_buck_ss() -> None:
    assert list(design.NETS) == [n for n in REV_E.NETS if n not in REMOVED_NETS] + ["BUCK_SS"]


def test_every_net_has_rev_e_members_apart_from_the_listed_changes() -> None:
    for net in design.NETS:
        assert set(design.NETS[net]) == expected_members(net), f"{net}: {sorted(set(design.NETS[net]) ^ expected_members(net))}"
    for net in REMOVED_NETS:
        assert expected_members(net) == set(), net  # nothing is left on a removed net but the floating EN pin


def test_signals_keep_their_names_on_every_carried_over_pin() -> None:
    for net, members in REV_E.NETS.items():
        if net in REMOVED_NETS:
            continue
        expected = {(ref, signal(REV_E, ref, pad)) for ref, pad in members
                    if ref not in REMOVED and not (ref == "U2" and signal(REV_E, ref, pad) == "EN")}
        actual = {(ref, signal(design, ref, pad)) for ref, pad in design.NETS[net]} - {
            (ref, signal(design, ref, pad)) for ref, pad in ADDED.get(net, set())}
        assert actual == expected, f"{net}: {sorted(actual ^ expected)}"


def test_switches_are_back_on_en_and_io0_with_rev_e_rc() -> None:
    """Rev E's SW1 (EN to GND) and SW2 (IO0 to GND), the EN pull-up R13 and cap C10, and the IO0 pull-up R31."""
    assert {"SW1", "SW2"} <= set(design.COMPONENTS) and not {"TP14", "TP15"} & set(design.COMPONENTS)
    assert set(design.NETS["EN"]) == {("U1", "45"), ("R13", "2"), ("C10", "1"), ("SW1", "1")}
    assert set(design.NETS["IO0"]) == {("U1", "4"), ("SW2", "1"), ("R31", "2")}
    assert {("SW1", "2"), ("SW2", "2"), ("C10", "2")} <= set(design.NETS["GND"])
    for ref in ("SW1", "SW2"):
        assert design.COMPONENTS[ref][1:4] == ("Button_Switch_SMD", "SW_SPST_B3U-1000P", "C231329")
    for ref in ("R13", "C10", "R31"):
        assert design.COMPONENTS[ref][0] == REV_E.COMPONENTS[ref][0], ref


def test_buck_is_the_tps62933_at_1200_khz_with_a_floating_enable() -> None:
    assert design.COMPONENTS["U2"][0] == "TPS62933DRLR"
    assert design.COMPONENTS["U2"][7] == {"1": "RT", "2": "EN", "3": "VIN", "4": "GND", "5": "SW", "6": "BOOT", "7": "SS", "8": "FB"}
    assert ("U2", "1") in design.NETS["GND"]  # RT to GND: 1.2 MHz (SLUSEA4D Table 9-1)
    assert ("U2", "2") in design.NC and not any(("U2", "2") in m for m in design.NETS.values())
    assert set(design.NETS["FB"]) == {("U2", "8"), ("R1", "2"), ("R2", "1")}
    assert set(design.NETS["BUCK_SS"]) == {("U2", "7"), ("C24", "1")}
    r1, r2 = (float(design.COMPONENTS[r][0].rstrip("k")) for r in ("R1", "R2"))
    assert 0.8 * (1 + r1 / r2) == pytest.approx(3.3, abs=0.02)
    assert not REMOVED & set(design.COMPONENTS)


def test_safety_parts_and_nets_are_unchanged() -> None:
    """The supervisor, gates, relay supply and drive keep compact_parts.py's pinouts and nets
    (with Rev I's JLC Basic swaps on Q1, R17, D1, C23)."""
    rev_i_basic = {"Q1": "C20526", "R17": "C22807", "D1": "C8678", "C23": "C1523"}
    for ref in ("U4", "U5", "U6", "U7", "K1", "Q1", "Q3", "D4", "D8", "D3", "D1", "F1",
                "R17", "R18", "R19", "R20", "R21", "R22", "R24", "R33", "R34", "R35", "C22", "C23"):
        if ref in rev_i_basic:
            assert design.COMPONENTS[ref][3:5] == (rev_i_basic[ref], "Basic"), ref
        else:
            assert design.COMPONENTS[ref][:5] == COMPACT.COMPONENTS[ref][:5], ref
        assert design.COMPONENTS[ref][7] == COMPACT.COMPONENTS[ref][7], ref
    for net in ("TREAD_OK", "RELAY_GATE", "RELAY_CMD", "TX_GATE", "TX_ENABLE", "UV_SENSE", "OV_SENSE", "RELAY_SW",
                "RELAY_RTN", "Q3_G", "PUMP_IN", "PUMP_AC", "CONS6", "MOT6", "TX_DRV", "+5V_RLY", "K1_NC_FB", "K1_NO_FB"):
        assert design.NETS[net] == COMPACT.NETS[net], net


def test_pin_6_is_cut_through_the_relay_and_the_rest_pass_straight_through() -> None:
    assert {("J1", "6"), ("K1", "2")} <= set(design.NETS["CONS6"]) and ("J2", "6") not in design.NETS["CONS6"]
    assert {("J2", "6"), ("K1", "3")} <= set(design.NETS["MOT6"])
    assert design.COMPONENTS["K1"][7]["2"] == "NC_A" and design.COMPONENTS["K1"][7]["3"] == "COM_A"  # unpowered: bypass
    for pin, net in {"1": "GND", "2": "+8V_RAW", "3": "PIN3", "4": "PIN4_PASS", "5": "PIN5_SAFETY", "7": "GND", "8": "+8V_RAW"}.items():
        assert {("J1", pin), ("J2", pin)} <= set(design.NETS[net]), pin


def test_every_u1_gnd_pad_is_on_gnd() -> None:
    gnd = {pad for ref, pad in design.NETS["GND"] if ref == "U1"}
    assert gnd == DATASHEET_GND


def test_no_connects_are_rev_e_no_connects_plus_mini_only_gpios() -> None:
    rev_e = {signal(REV_E, r, p) for r, p in REV_E.NC if r == "U1"}
    coupler = {signal(design, r, p) for r, p in design.NC if r == "U1"}
    assert coupler == rev_e | {"IO26", "IO33", "IO34"}
    assert [m for m in design.NC if m[0] != "U1"] == [m for m in REV_E.NC if m[0] != "U1"] + [("U2", "2")]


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
        if ref in ("U1", "U2", "J3") or ref in REMOVED:
            continue
        assert design.COMPONENTS[ref][7] == part[7], ref


def test_only_listed_parts_differ_from_the_compact_parts() -> None:
    """test_compact_parts.py ties the base to Rev E; Rev I may differ from it only in design.CHANGES / ADDED / REMOVED."""
    assert set(design.COMPONENTS) == (set(COMPACT.COMPONENTS) - set(design.REMOVED)) | set(design.ADDED)
    for ref, part in COMPACT.COMPONENTS.items():
        if ref in design.REMOVED or ref in design.CHANGES:
            continue
        assert design.COMPONENTS[ref][:5] == part[:5] and design.COMPONENTS[ref][6:] == part[6:], ref
    assert set(design.CHANGES) == (
        {"J1", "J2", "J3", "U2", "L1", "R1", "R2", "C6", "C21", "C23", "C16", "R11", "R12", "R17",
         "LED1", "LED2", "Q1", "Q2", "D1"}
        | {f"TP{n}" for n in range(1, 14)}
    )
    assert set(design.ADDED) == {"SW1", "SW2", "C24"}
    assert set(design.REMOVED) == REMOVED | {"TP14", "TP15"}


def _cap(value: str) -> tuple[str, int | None]:
    token = value.split()[0]
    cap, _, volts = token.partition("/")
    return cap, int(volts.rstrip("V")) if volts else None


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
    assert len(design.bom_lines()) == 44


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
            assert record["model"].partition("(")[0] in value, (lcsc, value, record["model"])


def test_new_parts_are_the_parts_the_brief_names(snapshot: dict) -> None:
    parts = snapshot["parts"]
    assert parts["C501473"]["model"].startswith("MJ56881-B011")
    assert parts["C530612"]["model"] == "TYPE-C-31-M-22"
    assert parts["C3200405"]["model"] == "TPS62933DRLR"
    assert parts["C231329"]["model"] == "B3U-1000P"
    assert "2.2uH" in parts["C7423318"]["description"] and "6A" in parts["C7423318"]["description"]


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
    assert {p.parent.name for p in rendered} == {"RF_Module.pretty", "RJ45_SMD.pretty", "Connector_USB.pretty", "TestPoint.pretty"}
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


def footprint_pads(lib: str, name: str) -> dict[str, list[tuple]]:
    """Pads of a multi-line (current format) footprint: number -> [(kind, x, y, w, h, drill)]."""
    text = design.footprint_file(lib, name).read_text(encoding="utf-8")
    found: dict[str, list[tuple]] = {}
    for m in re.finditer(r'\(pad "([^"]*)" (\w+) \w+\s*\(at ([-\d.]+) ([-\d.]+)[^)]*\)\s*\(size ([\d.]+) ([\d.]+)\)(?:\s*\(drill ([\d.]+)\))?', text):
        found.setdefault(m[1], []).append((m[2], float(m[3]), float(m[4]), float(m[5]), float(m[6]), float(m[7] or 0)))
    assert sum(len(v) for v in found.values()) == text.count("(pad "), name
    return found


def test_mj56881_footprint_matches_the_heling_drawing() -> None:
    """Heling MJ56881-XX11-HXRN1-X rev A02 land pattern: 8 pads 0.70 x 3.28 at 1.02 pitch (7.14 over all),
    two tabs 2.94 x 5.00 with 9.70 between them, two 1.20 mm unplated peg holes 11.20 apart, 2.80 from the
    pad row centre line and 4.90 from the tab centre line."""
    pads = footprint_pads("RJ45_SMD", "RJ45-SMD_MJ56881-B011")
    xs = [pads[str(n)][0][1] for n in range(1, 9)]
    assert all(pads[str(n)][0][3:5] == (0.7, 3.28) and pads[str(n)][0][0] == "smd" for n in range(1, 9))
    assert [round(a - b, 3) for a, b in zip(xs, xs[1:])] == [1.02] * 7 and round(xs[0] - xs[-1], 2) == 7.14
    tabs = [pads["9"][0], pads["10"][0]]
    assert all(tab[3:5] == (2.94, 5.0) for tab in tabs)
    assert round(abs(tabs[0][1] - tabs[1][1]) - 2.94, 2) == 9.70
    holes = pads[""]
    assert [h[0] for h in holes] == ["np_thru_hole"] * 2 and all(h[5] == 1.2 for h in holes)
    assert round(abs(holes[0][1] - holes[1][1]), 2) == 11.20
    assert round(holes[0][2] - pads["1"][0][2], 2) == 2.80 and round(tabs[0][2] - holes[0][2], 2) == 4.90
    assert pads["1"][0][1] > 0 > pads["8"][0][1]  # mouth toward +Y, pin 1 on the +X side (drawing, component side)


def test_usb_footprint_matches_the_hroparts_drawing() -> None:
    """Hroparts TYPE-C-31-M-22: no plated holes; two 0.65 mm pegs 5.78 apart; signal pads on 2.50 / 3.50 /
    4.80 / 6.40 mm spans (0.30 wide, 0.60 for the GND/VBUS pairs); four shell pads 10.14-10.22 apart."""
    pads = footprint_pads("Connector_USB", "USB_C_Receptacle_HRO_TYPE-C-31-M-22")
    assert all(kind in ("smd", "np_thru_hole") for group in pads.values() for kind, *_ in group)
    holes = pads[""]
    assert len(holes) == 2 and all(h[5] == 0.65 for h in holes) and round(abs(holes[0][1] - holes[1][1]), 2) == 5.78
    span = lambda a, b: round(abs(pads[a][0][1] - pads[b][0][1]), 2)  # noqa: E731
    assert (span("A5", "A8"), span("B5", "B8"), span("A4", "A9"), span("A1", "A12")) == (2.5, 3.5, 4.8, 6.4)
    assert pads["A5"][0][3] == 0.3 and pads["A4"][0][3] == 0.6
    shells = pads["SH"]
    assert len(shells) == 4 and 10.1 <= max(s[1] for s in shells) - min(s[1] for s in shells) <= 10.25
    # The GND end pads keep the board's 0.20 mm copper-to-hole rule from the pegs.
    for name in ("A1", "A12", "B1", "B12"):
        _kind, x, y, w, h, _drill = pads[name][0]
        hole = min(holes, key=lambda q: abs(q[1] - x))
        dx = max(abs(hole[1] - x) - w / 2, 0.0)
        dy = max(abs(hole[2] - y) - h / 2, 0.0)
        assert (dx * dx + dy * dy) ** 0.5 - hole[5] / 2 >= 0.2, name
