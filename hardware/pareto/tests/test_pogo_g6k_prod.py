"""Production hardware, SPICE, enclosure, and quote checks for Option A (pogo_g6k_prod)."""

from __future__ import annotations

import csv
import json
from pathlib import Path
import subprocess
import sys

import pytest

PARETO_DIR = Path(__file__).resolve().parents[1]
PROD_DIR = PARETO_DIR / "results" / "pogo_g6k_prod"
ENC_DIR = PROD_DIR / "enclosure"


def test_pogo_g6k_bom_and_electrical_audit() -> None:
    elec = json.loads((PROD_DIR / "electrical_audit.json").read_text(encoding="utf-8"))
    assert elec["status"] == "PASS"
    assert elec["vdd_spi_isolated"] is True
    assert len(elec["firmware_gpio_matches"]) == 11

    bom = json.loads((PROD_DIR / "bom_audit.json").read_text(encoding="utf-8"))
    by_lcsc = {p["lcsc"]: p for p in bom["parts"]}
    assert "C2913196" in by_lcsc and by_lcsc["C2913196"]["refs"] == ["U1"]
    assert "C47190" in by_lcsc and by_lcsc["C47190"]["refs"] == ["K1"]
    assert "C96028" in by_lcsc and by_lcsc["C96028"]["refs"] == ["U5"]
    assert "C58011" in by_lcsc and by_lcsc["C58011"]["refs"] == ["Q1"]
    assert "C20917" in by_lcsc and by_lcsc["C20917"]["refs"] == ["Q3"]
    assert "C118264" in by_lcsc and by_lcsc["C118264"]["refs"] == ["D4"]
    assert "C12741" in by_lcsc and by_lcsc["C12741"]["refs"] == ["D8"]
    assert "C719833" in by_lcsc and by_lcsc["C719833"]["refs"] == ["D1"]
    assert "C97005" in by_lcsc and by_lcsc["C97005"]["refs"] == ["L1"]
    assert "C17430588" in by_lcsc and by_lcsc["C17430588"]["refs"] == ["J4"]
    assert "C501473" in by_lcsc and by_lcsc["C501473"]["refs"] == ["J1", "J2"]
    assert "C25798" in by_lcsc and "R34" in by_lcsc["C25798"]["refs"]
    assert "C25123" in by_lcsc and {"R9", "R35"}.issubset(set(by_lcsc["C25123"]["refs"]))

    # Verify canonical C501473 (no silent RJ45 substitution) in fab/BOM.csv
    with (PROD_DIR / "fab" / "BOM.csv").open(encoding="utf-8") as fb:
        bom_rows = list(csv.DictReader(fb))
    j_rows = [r for r in bom_rows if "J1" in r["Designator"]]
    assert len(j_rows) == 1 and j_rows[0]["LCSC Part #"] == "C501473", j_rows

    # Verify zero B.Cu assembled BOM parts in CPL.csv
    with (PROD_DIR / "fab" / "CPL.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == bom["assembled_parts"]
    assert all(r["Layer"] == "Top" for r in rows)


def test_pogo_g6k_pcb_geometry_and_drc() -> None:
    res = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
    assert res["status"] == "PASS"
    assert res["layers"] == 4 and res["sides"] == "F"
    assert res["board_w"] <= 17.5 and res["board_l"] * res["board_w"] <= 1250.0
    assert res["drc_violations"] == 0 and res["drc_unconnected"] == 0
    assert res["thermal_raw_c"] <= 10.0 and res["thermal_via_2a_c"] <= 20.0

    pro = json.loads((PROD_DIR / "board.kicad_pro").read_text(encoding="utf-8"))
    safety_cls = next((c for c in pro.get("net_settings", {}).get("classes", []) if c.get("name") == "Safety"), None)
    assert safety_cls is not None
    assert safety_cls["track_width"] >= 0.20 and safety_cls["clearance"] >= 0.20

    board_path = PROD_DIR / "board.kicad_pcb"
    script = f"""
import math, pcbnew
from pcbnew import ToMM
b = pcbnew.LoadBoard({str(board_path)!r})
assert b.GetCopperLayerCount() == 4
assert abs(ToMM(b.GetDesignSettings().GetBoardThickness()) - 1.6) <= 0.05

# U1: ESP32-S3FN8 on Espressif EP4x4mm with 2x2=4 interstitial GND thermal vias and 0.000 mm^2 F.Paste overlap
u1 = b.FindFootprintByReference('U1')
assert u1.GetValue() == 'ESP32-S3FN8'
assert 'EP4x4mm' in u1.GetFPIDAsString(), u1.GetFPIDAsString()
ep = [p for p in u1.Pads() if p.GetNumber() == '57'][0]
ex, ey = ToMM(ep.GetPosition().x), ToMM(ep.GetPosition().y)
assert abs(ToMM(ep.GetSize().x) - 4.0) <= 0.05 and abs(ToMM(ep.GetSize().y) - 4.0) <= 0.05
gnd_vias = [(ToMM(t.GetPosition().x), ToMM(t.GetPosition().y), ToMM(t.GetDrillValue())/2.0) for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == 'GND']
ep_vias = [v for v in gnd_vias if abs(v[0] - ex) <= 1.85 and abs(v[1] - ey) <= 1.85]
assert len(ep_vias) == 4, f'Expected 4 interstitial EP thermal vias, got {{len(ep_vias)}}'
for p in u1.Pads():
    if p.GetNumber() == '' and pcbnew.F_Paste in p.GetLayerSet().Seq():
        pb = p.GetBoundingBox()
        px0, py0, px1, py1 = ToMM(pb.GetLeft()), ToMM(pb.GetTop()), ToMM(pb.GetRight()), ToMM(pb.GetBottom())
        for vx, vy, vr in ep_vias:
            cx_n = min(max(vx, px0), px1)
            cy_n = min(max(vy, py0), py1)
            assert math.hypot(vx - cx_n, vy - cy_n) > vr + 0.04, (vx, vy, vr, px0, py0, px1, py1)
gnd_vias = [(v[0], v[1]) for v in gnd_vias]

# L1: Sunlord WPN201610H2R2MT 0.70x1.70 mm lands at +/-0.70 mm centers
l1_pads = sorted([(ToMM(p.GetPosition().x), ToMM(p.GetPosition().y), ToMM(p.GetSize().x), ToMM(p.GetSize().y)) for p in b.FindFootprintByReference('L1').Pads()])
assert len(l1_pads) == 2
assert abs((l1_pads[1][0] - l1_pads[0][0]) - 1.40) <= 0.03, l1_pads
assert abs(l1_pads[0][2] - 0.70) <= 0.03 and abs(l1_pads[0][3] - 1.70) <= 0.03, l1_pads

# Corner-spread global fiducials + CONSOLE/MOTOR silkscreen
fids = [b.FindFootprintByReference(f'FID{{i}}').GetPosition() for i in (1, 2, 3)]
fxs, fys = [ToMM(p.x) for p in fids], [ToMM(p.y) for p in fids]
assert (max(fxs) - min(fxs)) >= 30.0 and (max(fys) - min(fys)) >= 10.0, (fxs, fys)
silk_texts = [d.GetText() for d in b.GetDrawings() if isinstance(d, pcbnew.PCB_TEXT) and d.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS)]
assert any('CONSOLE' in s for s in silk_texts) and any('MOTOR' in s for s in silk_texts), silk_texts

# J_PROG on B.Cu with zero F.Cu pad overlap on its 3 NPTH drills
jp = b.FindFootprintByReference('J_PROG')
assert jp.GetLayer() == pcbnew.B_Cu, jp.GetLayerName()
npths = [(ToMM(p.GetPosition().x), ToMM(p.GetPosition().y), ToMM(p.GetDrillSize().x)/2.0) for p in jp.Pads() if p.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH]
assert len(npths) == 3
for fp in b.GetFootprints():
    if fp.GetReference() == 'J_PROG' or fp.GetLayer() != pcbnew.F_Cu:
        continue
    for p in fp.Pads():
        if p.GetAttribute() != pcbnew.PAD_ATTRIB_SMD:
            continue
        px, py = ToMM(p.GetPosition().x), ToMM(p.GetPosition().y)
        r_pad = min(ToMM(p.GetSize().x), ToMM(p.GetSize().y)) / 2.0
        for hx, hy, hr in npths:
            assert math.dist((px, py), (hx, hy)) > hr + r_pad + 0.15, (fp.GetReference(), p.GetNumber(), px, py)

# Helpers
def fp_xy(ref):
    pos = b.FindFootprintByReference(ref).GetPosition()
    return (ToMM(pos.x), ToMM(pos.y))

def pad_xy(ref, num):
    fp = b.FindFootprintByReference(ref)
    for p in fp.Pads():
        if p.GetNumber() == num:
            return (ToMM(p.GetPosition().x), ToMM(p.GetPosition().y))
    raise AssertionError((ref, num))

# Dead-centered RJ45 jacks (J1, J2 centered at Y = board_w / 2)
edges = [d.GetBoundingBox() for d in b.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
ey0 = min(ToMM(e.GetTop()) for e in edges) + 0.05
ey1 = max(ToMM(e.GetBottom()) for e in edges) - 0.05
yc = 0.5 * (ey0 + ey1)
assert abs(fp_xy('J1')[1] - yc) <= 0.03, (fp_xy('J1'), yc)
assert abs(fp_xy('J2')[1] - yc) <= 0.03, (fp_xy('J2'), yc)

# J4 chip antenna pin 2 NC
j4_pads = [(p.GetNumber(), p.GetNetname()) for p in b.FindFootprintByReference('J4').Pads()]
assert j4_pads == [('1', 'RF_UFL'), ('2', '')], j4_pads

# Buck hot-loop & RF separation
def net_len(net):
    return sum(
        math.hypot(ToMM(t.GetStart().x - t.GetEnd().x), ToMM(t.GetStart().y - t.GetEnd().y))
        for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T and t.GetNetname() == net
    )

sw_len, bst_len = net_len('SW_NODE'), net_len('BST')
assert sw_len <= 8.0 and bst_len <= 6.0, (sw_len, bst_len)
assert math.dist(fp_xy('U2'), fp_xy('J4')) >= 20.0
assert math.dist(fp_xy('U2'), fp_xy('C15')) <= 4.0
assert math.dist(fp_xy('U2'), fp_xy('L1')) <= 6.0

# Tight U1 decoupling
for cref, pin_nums in (
    ('C_VDD_RF', ('2', '3')),
    ('C_VDDA', ('55', '56')),
    ('C_VDD_RTC', ('20',)),
    ('C_VDD_CPU', ('46',)),
    ('C_VDDSPI1', ('29',)),
    ('C_VDDSPI2', ('29',)),
):
    cxy = fp_xy(cref)
    d = min(math.dist(cxy, pad_xy('U1', pn)) for pn in pin_nums)
    assert d <= 4.0, (cref, d)

# Local GND vias & logic IC +3V3 solid-plane / bypass decoupling
assert min(math.dist(pad_xy('C6', '2'), v) for v in gnd_vias) <= 1.6
assert min(math.dist(pad_xy('D3', '2'), v) for v in gnd_vias) <= 1.8

vias_3v3 = [(ToMM(t.GetPosition().x), ToMM(t.GetPosition().y)) for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == '+3V3']
caps_3v3 = [
    (ToMM(cp.GetPosition().x), ToMM(cp.GetPosition().y))
    for c in b.GetFootprints() if c.GetReference().startswith('C')
    for cp in c.Pads() if cp.GetNetname() == '+3V3'
]
for ic, pin in (('U4', '5'), ('U6', '8'), ('U7', '5')):
    d_via = min(math.dist(pad_xy(ic, pin), xy) for xy in vias_3v3)
    d_cap = min(math.dist(pad_xy(ic, pin), xy) for xy in caps_3v3)
    assert d_via <= 3.5 and d_cap <= 4.5, (ic, pin, d_via, d_cap)

# Tight U4.3 UV_SENSE filter placement & zero foreign tracks under L1 or inside RF match
assert math.dist(pad_xy('C18', '1'), pad_xy('U4', '3')) <= 3.5
l1_pos = fp_xy('L1')
j4_pos = fp_xy('J4')
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_TRACE_T and t.GetLayerName() == 'F.Cu':
        mx = 0.5 * (ToMM(t.GetStart().x) + ToMM(t.GetEnd().x))
        my = 0.5 * (ToMM(t.GetStart().y) + ToMM(t.GetEnd().y))
        assert not (abs(mx - l1_pos[0]) < 0.25 and abs(my - l1_pos[1]) < 0.70), t.GetNetname()
        if (j4_pos[0] - 4.0) <= mx <= (j4_pos[0] + 1.5) and (j4_pos[1] - 1.5) <= my <= (j4_pos[1] + 1.5):
            assert t.GetNetname() in ('RF_ANT', 'RF_UFL', 'GND'), (t.GetNetname(), mx, my)

# RF, XTAL & VDD_SPI 0 vias
for net in ('RF_ANT', 'RF_UFL', 'XTAL_P', 'XTAL_N', 'VDD_SPI'):
    nv = sum(1 for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == net)
    assert nv == 0, f'{{net}} has {{nv}} vias'

# PIN5_SAFETY Safety netclass trunk >= 0.20 mm (pad-escape neckdowns >= 0.15 mm)
ps_tracks = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T and t.GetNetname() == 'PIN5_SAFETY']
assert ps_tracks
assert min(ToMM(t.GetWidth()) for t in ps_tracks) >= 0.149
assert max(ToMM(t.GetWidth()) for t in ps_tracks) >= 0.199
print('PCB checks OK:', len(ep_vias), 'EP vias,', len(ps_tracks), 'PIN5_SAFETY segs')
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"pcbnew check failed:\n{proc.stdout}\n{proc.stderr}"


def test_pogo_g6k_spice_report_passes() -> None:
    rep = json.loads((PROD_DIR / "spice_report.json").read_text(encoding="utf-8"))
    s = rep["summary"]
    assert s["overall_status"] == "PASS"
    assert s["warnings"] == 0 and s["failed"] == 0
    assert s["passed"] == s["total_checks"] >= 50


def test_pogo_g6k_enclosure_valid() -> None:
    assert (ENC_DIR / "treddy_base.stl").is_file()
    assert (ENC_DIR / "treddy_lid.stl").is_file()
    assert (ENC_DIR / "DIMENSIONS.md").is_file()
    proc = subprocess.run([sys.executable, str(ENC_DIR / "sync_scad.py"), "--check"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    proc2 = subprocess.run([sys.executable, str(ENC_DIR / "validate_enclosure.py"), "--no-render"], capture_output=True, text=True, check=False)
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr


def test_pogo_g6k_live_quote_safe() -> None:
    quote_path = PROD_DIR / "live_quote.json"
    assert quote_path.is_file(), f"Missing {quote_path}"
    q = json.loads(quote_path.read_text(encoding="utf-8"))
    res = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
    assert q["board_l"] == res["board_l"] and q["board_w"] == res["board_w"]
    assert q["pcba_type_selected"] == "Economic"
    assert q["assembly_side_selected"] == "Top Side"
    assert q["parts_detected"] == 43 and q["parts_confirmed"] >= 42
    bad_warnings = [
        w for w in q["warnings"]
        if not ("Hand-soldering labor fee" in w or "Manual Assembly" in w)
    ]
    assert bad_warnings == [], bad_warnings
    assert q["safety"]["cart_always_zero"] is True
    assert q["safety"]["blocked_requests_total"] == 0
    assert 0 < q["live_total_usd"] <= 185.0
