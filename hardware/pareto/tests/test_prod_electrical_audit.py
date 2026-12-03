"""Verification tests for the production-audited QFN+SSR coupler builds."""
from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

PARETO_DIR = Path(__file__).resolve().parents[1]
RESULTS_DIR = PARETO_DIR / "results"
PCBNEW_PY = "/usr/bin/python3"

if str(PARETO_DIR) not in sys.path:
    sys.path.insert(0, str(PARETO_DIR))


def _run_pcbnew(code: str) -> str:
    proc = subprocess.run(
        [PCBNEW_PY, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return proc.stdout


def test_prod_designs_pass_electrical_and_firmware_pin_audit():
    """All three production QFN+SSR designs match KiCad's ESP32-S3 symbol and firmware pins.rs."""
    out = _run_pcbnew(
        f"""
import json, sys
sys.path.insert(0, {str(PARETO_DIR)!r})
import build_pogo_real as bp
import build_usbc_vert_real as bu
import build_usbc_horiz_real as bh
import qfn_s3_prod_common as qc

sym = qc.parse_kicad_esp32s3_pins()
assert len(sym) == 57
fw = qc.parse_firmware_pins_rs()

pogo = bp.build_pogo_prod_design()
aud_pogo = qc.verify_qfn_s3_electrical_audit(pogo, has_usbc=False)

usbc = bu.build_usbc_vert_prod_design()
aud_usbc = qc.verify_qfn_s3_electrical_audit(usbc, has_usbc=True)

horiz = bh.build_usbc_horiz_prod_design()
aud_horiz = qc.verify_qfn_s3_electrical_audit(horiz, has_usbc=True, strict_all_fw_keys=True)

# Spot-check critical QFN-56 pin fixes & isolation
assert sym["1"] == "LNA_IN" and ("U1", "1") in pogo.nets["RF_ANT"]
assert sym["4"] == "CHIP_PU" and ("U1", "4") in pogo.nets["EN"]
assert sym["5"] == "GPIO0" and ("U1", "5") in pogo.nets["IO0"]
assert sym["29"] == "VDD_SPI" and ("U1", "29") not in pogo.nets["+3V3"]
assert ("U1", "29") in pogo.nets["VDD_SPI"]
assert sym["46"] == "VDD3P3_CPU" and ("U1", "46") in pogo.nets["+3V3"]
for u_des in (usbc, horiz):
    assert sym["25"] == "GPIO19/USB_D-" and ("U1", "25") in u_des.nets["USB_DN_MCU"]
    assert sym["26"] == "GPIO20/USB_D+" and ("U1", "26") in u_des.nets["USB_DP_MCU"]
assert sym["49"] == "U0TXD" and ("U1", "49") in pogo.nets["U0TXD"]
assert sym["50"] == "U0RXD" and ("U1", "50") in pogo.nets["U0RXD"]

# Firmware pins.rs GPIOs
for net_name in ("TREAD_OK_MCU", "RELAY_PULSE", "TX_ENABLE", "PIN3_RX", "ESP_TX", "CONS_RX", "RELAY_CMD", "STATUS_LED"):
    assert net_name in aud_pogo["firmware_gpio_matches"]
    assert aud_pogo["firmware_gpio_matches"][net_name]["gpio"] == fw[net_name]
assert aud_usbc["firmware_gpio_matches"]["VBUS_PRESENT_N"]["gpio"] == fw["VBUS_PRESENT_N"]
assert aud_horiz["firmware_gpio_matches"]["VBUS_PRESENT_N"]["gpio"] == fw["VBUS_PRESENT_N"]
assert len(aud_horiz["firmware_gpio_matches"]) == 11
for fb_net in ("K1_NC_FB", "K1_NO_FB"):
    assert aud_horiz["firmware_gpio_matches"][fb_net]["gpio"] == fw[fb_net]

# RELAY_PULSE liveness charge pump gates K1 & K2 cathodes (never tied to GND)
for d in (pogo, usbc):
    assert set(d.nets["SSR_RTN"]) == {{("Q3", "3"), ("K1", "2"), ("K2", "2")}}
    assert ("K1", "2") not in d.nets["GND"] and ("K2", "2") not in d.nets["GND"]
    assert d.components["C1"][3] == "C12891" and d.components["C6"][3] == "C96123"
assert set(horiz.nets["SSR_RTN"]) == {{("Q3", "3"), ("K1", "2"), ("K1B", "2"), ("K2", "2"), ("K2B", "2"), ("Q_BBM", "1")}}
for kref in ("K1", "K1B", "K2", "K2B"):
    assert (kref, "2") not in horiz.nets["GND"]
assert ("U4", "5") in horiz.nets["+3V3"] and ("U4", "5") not in horiz.nets["VIN"]
assert set(horiz.nets["BBM_READY"]) == {{("U_BBM", "4"), ("U6", "6")}}
assert horiz.components["C1"][3] == "C12891" and horiz.components["C6"][3] == "C96123"

print(json.dumps({{
    "pogo": aud_pogo["buck_mlcc_bias"],
    "usbc": aud_usbc["buck_mlcc_bias"],
    "horiz": aud_horiz["buck_mlcc_bias"],
}}))
"""
    )
    bias = json.loads(out.strip().splitlines()[-1])
    for key in ("pogo", "usbc", "horiz"):
        assert bias[key]["vin"]["nominal_uf"] >= 12.0
        assert bias[key]["cout"]["nominal_uf"] >= 20.0
        assert bias[key]["cout"]["worst_uf"] >= 10.0


@pytest.mark.parametrize(
    ("board_dir_name", "gerber_name", "expected_has_usbc"),
    [
        ("pogo_38x26_prod", "pogo_38x26_prod-gerbers.zip", False),
        ("usbc_vert_40x26_prod", "usbc_vert_40x26_prod-gerbers.zip", True),
        ("usbc_horiz_52x26_prod", "usbc_horiz_52x26_prod-gerbers.zip", True),
    ],
)
def test_saved_prod_artifacts_drc_thermal_and_bom_valid(
    board_dir_name: str, gerber_name: str, expected_has_usbc: bool
):
    """Saved production outputs have 0 DRC/unconnected, passing thermal, electrical audit, and BOM/CPL parity."""
    bdir = RESULTS_DIR / board_dir_name
    assert (bdir / "board.kicad_pcb").is_file()
    assert (bdir / "placement.json").is_file()
    assert (bdir / "fab" / gerber_name).is_file()

    res = json.loads((bdir / "result.json").read_text(encoding="utf-8"))
    assert res["status"] == "PASS"
    assert res["drc_violations"] == 0
    assert res["drc_unconnected"] == 0
    assert res["use_compact_inductor"] is False
    assert res["thermal_raw_c"] <= 10.0
    assert res["thermal_gnd_c"] <= 10.0
    assert res["thermal_via_1a_c"] <= 10.0
    assert res["thermal_via_2a_c"] <= 20.0

    drc = json.loads((bdir / "fab" / "drc.json").read_text(encoding="utf-8"))
    assert len(drc.get("violations", [])) == 0
    assert len(drc.get("unconnected_items", [])) == 0

    elec = json.loads((bdir / "electrical_audit.json").read_text(encoding="utf-8"))
    assert elec["status"] == "PASS"
    assert elec["has_usbc"] is expected_has_usbc
    assert elec["vdd_spi_isolated"] is True
    assert elec["buck_mlcc_bias"]["vin"]["nominal_uf"] >= 12.0
    assert elec["buck_mlcc_bias"]["cout"]["worst_uf"] >= 10.0

    bom_audit = json.loads((bdir / "bom_audit.json").read_text(encoding="utf-8"))
    assert bom_audit["errors"] == []
    assert all(p["stock"] >= 100 for p in bom_audit["parts"])

    lq = json.loads((bdir / "live_quote.json").read_text(encoding="utf-8"))
    assert lq["board_l"] == res["board_l"] and lq["board_w"] == res["board_w"]
    assert lq["pcba_type_selected"] == "Economic"
    assert lq["assembly_side_selected"] == "Top Side"
    assert lq["parts_confirmed"] >= lq["parts_detected"] == bom_audit["unique_bom_lines"]
    assert lq["live_total_usd"] > 0.0
    assert lq["safety"]["cart_always_zero"] is True
    assert lq["safety"]["blocked_requests_total"] == 0

    # Verify BOM.csv / CPL.csv parity if present (csv is gitignored locally after build)
    bom_csv = bdir / "fab" / "BOM.csv"
    cpl_csv = bdir / "fab" / "CPL.csv"
    assert bom_csv.is_file() and cpl_csv.is_file()
    bom_refs: set[str] = set()
    with bom_csv.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            bom_refs.update(r.strip() for r in row["Designator"].split(",") if r.strip())
    with cpl_csv.open(newline="", encoding="utf-8") as fh:
        cpl_refs = {row["Designator"].strip() for row in csv.DictReader(fh) if row["Designator"].strip()}
    assert bom_refs == cpl_refs


def test_horiz_leds_are_horizontally_aligned():
    """usbc_horiz_52x26_prod pins LED1 and LED2 in an aligned horizontal pair symmetric about board_l/2."""
    horiz_dir = RESULTS_DIR / "usbc_horiz_52x26_prod"
    place = json.loads((horiz_dir / "placement.json").read_text(encoding="utf-8"))["place"]
    res = json.loads((horiz_dir / "result.json").read_text(encoding="utf-8"))
    x1, y1, _, side1 = place["LED1"]
    x2, y2, _, side2 = place["LED2"]
    assert side1 == "F" and side2 == "F"
    assert abs(y1 - y2) < 0.01
    assert abs((x1 + x2) / 2.0 - res["board_l"] / 2.0) < 0.01
