"""Verification tests for the ESP32-S3FH4R2 upgrade and 5-deck ngspice SPICE suite."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

PARETO_DIR = Path(__file__).resolve().parents[1]
HORIZ_DIR = PARETO_DIR / "results" / "usbc_horiz_52x26_prod"
PCBNEW_PY = "/usr/bin/python3"


def test_usbc_horiz_uses_2mb_psram_esp32_s3fh4r2():
    """usbc_horiz_52x26_prod specifies ESP32-S3FH4R2 (C3013940, 2MB PSRAM) with >=100 stock."""
    bom_audit = json.loads((HORIZ_DIR / "bom_audit.json").read_text(encoding="utf-8"))
    u1_rows = [p for p in bom_audit["parts"] if "U1" in p["refs"]]
    assert len(u1_rows) == 1
    assert u1_rows[0]["lcsc"] == "C3013940"
    assert "FH4R2" in u1_rows[0]["value"]
    assert u1_rows[0]["stock"] >= 100


def test_usbc_horiz_spice_suite_passes_all_five_decks():
    """sim_usbc_horiz.py executes all 5 ngspice decks cleanly with 0 FAIL and matches saved report."""
    proc = subprocess.run(
        [PCBNEW_PY, str(PARETO_DIR / "sim_usbc_horiz.py"), "--no-write", "--json"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, f"sim_usbc_horiz.py failed:\n{proc.stdout}\n{proc.stderr}"
    live = json.loads(proc.stdout)
    saved = json.loads((HORIZ_DIR / "spice_report.json").read_text(encoding="utf-8"))

    assert live["mcu"]["lcsc"] == "C3013940"
    assert live["summary"]["failed"] == 0
    assert saved["summary"]["failed"] == 0
    assert live["summary"]["total_checks"] == saved["summary"]["total_checks"] >= 45
    assert set(live["decks"].keys()) == {
        "1_buck_averaged",
        "2_hotplug_ringing",
        "3_photomos_ssr_liveness",
        "4_photomos_bus_signal",
        "5_supervisor_vbus_uart",
    }
    # Spot-check key physical invariants across the 5 decks
    assert live["d1"]["lcsc"] == "C8678"
    assert live["f1"]["lcsc"] == "C49318369"
    hotplug_statuses = {c["status"] for c in live["decks"]["2_hotplug_ringing"]["checks"]}
    assert hotplug_statuses == {"PASS"}, f"Unexpected hotplug check statuses: {live['decks']['2_hotplug_ringing']['checks']}"
    assert live["decks"]["1_buck_averaged"]["mlcc_cout_3v3_uf"]["worst_uf"] >= 20.0
    assert live["decks"]["2_hotplug_ringing"]["worst"]["vin_peak_v"]["value"] <= 17.0
    assert live["decks"]["3_photomos_ssr_liveness"]["measures"]["nom_if_k1_a"] >= 0.005
    assert live["decks"]["3_photomos_ssr_liveness"]["measures"]["nom_release_0p5ma_s"] <= 0.200
    assert live["decks"]["4_photomos_bus_signal"]["measures"]["pass_typ_voh"] >= 3.0
    assert abs(live["decks"]["5_supervisor_vbus_uart"]["vbus_present_ao3400a"]["vbus_to_dead_rail_peak_a"]) < 1e-9


def test_usbc_horiz_bom_upgrades_and_rf_corner_keepout():
    """Verify SS34 (C8678), 1206L075/24V (C49318369), and SE corner J4 with 4-layer copper keepout."""
    bom_audit = json.loads((HORIZ_DIR / "bom_audit.json").read_text(encoding="utf-8"))
    by_lcsc = {p["lcsc"]: p for p in bom_audit["parts"]}
    assert "C8678" in by_lcsc and "D1" in by_lcsc["C8678"]["refs"]
    assert by_lcsc["C8678"]["feeder_class"] == "Basic"
    assert "C49318369" in by_lcsc and "F1" in by_lcsc["C49318369"]["refs"]

    proc = subprocess.run(
        [
            PCBNEW_PY,
            "-c",
            f"""
import pcbnew
from pcbnew import ToMM

b = pcbnew.LoadBoard({str(HORIZ_DIR / 'board.kicad_pcb')!r})
j4 = b.FindFootprintByReference('J4')
jx, jy = ToMM(j4.GetPosition().x), ToMM(j4.GetPosition().y)
assert jx >= 45.0 and jy >= 22.0, (jx, jy)
p1 = next(p for p in j4.Pads() if str(p.GetNumber()) == '1')
p2 = next(p for p in j4.Pads() if str(p.GetNumber()) == '2')
assert p1.GetNetname() == 'RF_UFL'
assert p2.GetNetname() == ''

ko = (44.80, 21.30, 52.00, 26.00)
ko_f = (47.30, 21.30, 52.00, 26.00)
def ovl(a, c):
    return not (a[2] <= c[0] or a[0] >= c[2] or a[3] <= c[1] or a[1] >= c[3])

for fp in b.GetFootprints():
    if fp.GetReference() == 'J4':
        continue
    bb = fp.GetBoundingBox()
    assert not ovl((ToMM(bb.GetLeft()), ToMM(bb.GetTop()), ToMM(bb.GetRight()), ToMM(bb.GetBottom())), ko), fp.GetReference()

for tr in b.GetTracks():
    if tr.GetClass() == 'PCB_VIA':
        vx, vy = ToMM(tr.GetPosition().x), ToMM(tr.GetPosition().y)
        r = ToMM(tr.GetWidth(pcbnew.F_Cu)) * 0.5
        assert not ovl((vx - r, vy - r, vx + r, vy + r), ko)
    elif tr.GetClass() == 'PCB_TRACK':
        s, e = tr.GetStart(), tr.GetEnd()
        sb = (min(ToMM(s.x), ToMM(e.x)), min(ToMM(s.y), ToMM(e.y)), max(ToMM(s.x), ToMM(e.x)), max(ToMM(s.y), ToMM(e.y)))
        lay = tr.GetLayerName()
        if lay in ('In1.Cu', 'In2.Cu', 'B.Cu'):
            assert not ovl(sb, ko), (lay, sb)
        elif lay == 'F.Cu':
            assert not ovl(sb, ko_f), (lay, sb)

rule_areas = [z for z in b.Zones() if z.GetIsRuleArea()]
assert len(rule_areas) >= 3
for z in b.Zones():
    if z.GetIsRuleArea():
        continue
    for lid in z.GetLayerSet().CuStack():
        ps = z.GetFilledPolysList(lid)
        if ps.OutlineCount() == 0:
            continue
        gx = ko[0] + 0.1
        while gx <= ko[2] - 0.1:
            gy = ko[1] + 0.1
            while gy <= ko[3] - 0.1:
                assert not ps.Contains(pcbnew.VECTOR2I(pcbnew.FromMM(gx), pcbnew.FromMM(gy))), (pcbnew.LayerName(lid), gx, gy)
                gy += 0.25
            gx += 0.25
print('RF_KEEPOUT_VERIFIED')
""",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert "RF_KEEPOUT_VERIFIED" in proc.stdout
