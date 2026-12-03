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
    assert live["summary"]["warnings"] == 0
    assert saved["summary"]["warnings"] == 0
    assert live["summary"]["passed"] == live["summary"]["total_checks"] >= 59
    assert live["summary"]["total_checks"] == saved["summary"]["total_checks"]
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
    """Verify Opus 5.5 BOM upgrades, electrical interlock/feedback, stackup, EP vias, RF/XTAL/Buck geometry."""
    bom_audit = json.loads((HORIZ_DIR / "bom_audit.json").read_text(encoding="utf-8"))
    by_lcsc = {p["lcsc"]: p for p in bom_audit["parts"]}
    assert "C8678" in by_lcsc and "D1" in by_lcsc["C8678"]["refs"]
    assert by_lcsc["C8678"]["feeder_class"] == "Basic"
    assert "C49318369" in by_lcsc and "F1" in by_lcsc["C49318369"]["refs"]
    assert "C7420784" in by_lcsc and "X1" in by_lcsc["C7420784"]["refs"]
    assert "C1547" in by_lcsc and {"C30", "C31"}.issubset(set(by_lcsc["C1547"]["refs"]))
    assert "C25079" in by_lcsc and "R11" in by_lcsc["C25079"]["refs"]
    assert "C10425" in by_lcsc and "U_BBM" in by_lcsc["C10425"]["refs"]
    assert "C10488" in by_lcsc and {"Q3", "Q_BBM"}.issubset(set(by_lcsc["C10488"]["refs"]))
    assert "C19188667" in by_lcsc and {"K1", "K1B"}.issubset(set(by_lcsc["C19188667"]["refs"]))
    assert "C7435105" in by_lcsc and {"K2", "K2B"}.issubset(set(by_lcsc["C7435105"]["refs"]))
    assert "C47546" in by_lcsc and {"D8", "D_BBM"}.issubset(set(by_lcsc["C47546"]["refs"]))
    assert "C25076" in by_lcsc and {"R6", "R_BBM_DIS"}.issubset(set(by_lcsc["C25076"]["refs"]))
    assert "C25741" in by_lcsc and {"R22", "R_BBM"}.issubset(set(by_lcsc["C25741"]["refs"]))
    assert "C25091" in by_lcsc and {"R35", "R_K1", "R_K1B", "R_K2", "R_K2B"}.issubset(set(by_lcsc["C25091"]["refs"]))

    elec = json.loads((HORIZ_DIR / "electrical_audit.json").read_text(encoding="utf-8"))
    assert elec["u6_2b_bbm_net"] == "BBM_READY"
    assert elec["ssr_single_pole_unpopulated_fw_keys"] == []

    sdkcfg = (PARETO_DIR.parents[1] / "hardware" / "Esp32Tap" / "firmware" / "esp32_rs" / "sdkconfig.defaults").read_text(encoding="utf-8")
    assert "CONFIG_ESPTOOLPY_FLASHSIZE_4MB=y" in sdkcfg
    assert "CONFIG_ESPTOOLPY_FLASHSIZE_8MB=y" not in sdkcfg

    proc = subprocess.run(
        [
            PCBNEW_PY,
            "-c",
            f"""
import math, pcbnew
from pathlib import Path
from pcbnew import ToMM

pcb_path = Path({str(HORIZ_DIR / 'board.kicad_pcb')!r})
txt = pcb_path.read_text(encoding='utf-8')
assert '(stackup' in txt and '(tenting' in txt

b = pcbnew.LoadBoard(str(pcb_path))
j4 = b.FindFootprintByReference('J4')
jx, jy = ToMM(j4.GetPosition().x), ToMM(j4.GetPosition().y)
assert jx >= 50.0 and jy >= 23.0, (jx, jy)
p1 = next(p for p in j4.Pads() if str(p.GetNumber()) == '1')
p2 = next(p for p in j4.Pads() if str(p.GetNumber()) == '2')
assert p1.GetNetname() == 'RF_UFL'
assert p2.GetNetname() == ''

ko = (49.00, 21.40, 60.00, 26.00)
ko_f = (50.60, 21.40, 60.00, 26.00)
def ovl(a, c):
    return not (a[2] <= c[0] or a[0] >= c[2] or a[3] <= c[1] or a[1] >= c[3])

def seg_hits_rect(sx, sy, ex, ey, rect, w):
    pad = w * 0.5
    rx0, ry0, rx1, ry1 = rect[0] - pad, rect[1] - pad, rect[2] + pad, rect[3] + pad
    for k in range(41):
        t = k / 40.0
        px = sx + t * (ex - sx)
        py = sy + t * (ey - sy)
        if rx0 <= px <= rx1 and ry0 <= py <= ry1:
            return True
    return False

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
        sx, sy, ex, ey = ToMM(s.x), ToMM(s.y), ToMM(e.x), ToMM(e.y)
        w = ToMM(tr.GetWidth())
        lay = tr.GetLayerName()
        if lay in ('In1.Cu', 'In2.Cu', 'B.Cu'):
            assert not seg_hits_rect(sx, sy, ex, ey, ko, w), (lay, sx, sy, ex, ey)
        elif lay == 'F.Cu' and tr.GetNetname() != 'RF_UFL':
            assert not seg_hits_rect(sx, sy, ex, ey, ko_f, w), (lay, tr.GetNetname(), sx, sy, ex, ey)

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

# Opus 5.5 structural fixes verification
def pad_xy(ref, pin):
    fp = b.FindFootprintByReference(ref)
    for p in fp.Pads():
        if str(p.GetNumber()) == str(pin):
            pos = p.GetPosition()
            return (ToMM(pos.x), ToMM(pos.y))
    raise KeyError((ref, pin))

def pad_box(ref, pin):
    fp = b.FindFootprintByReference(ref)
    for p in fp.Pads():
        if str(p.GetNumber()) == str(pin):
            bb = p.GetBoundingBox()
            return (ToMM(bb.GetLeft()), ToMM(bb.GetTop()), ToMM(bb.GetRight()), ToMM(bb.GetBottom()))
    raise KeyError((ref, pin))

ep = pad_box('U1', '57')
ep_vias = [t for t in b.GetTracks() if t.GetClass() == 'PCB_VIA' and t.GetNetname() == 'GND'
           and ep[0] <= ToMM(t.GetPosition().x) <= ep[2] and ep[1] <= ToMM(t.GetPosition().y) <= ep[3]]
assert len(ep_vias) >= 9, len(ep_vias)

tp_refs = {{fp.GetReference() for fp in b.GetFootprints() if fp.GetReference().startswith('TP')}}
assert 'TP14' in tp_refs and 'TP15' in tp_refs
for tp in tp_refs:
    fp = b.FindFootprintByReference(tp)
    x, y = ToMM(fp.GetPosition().x), ToMM(fp.GetPosition().y)
    assert not (34.0 <= x <= 43.2 and 8.5 <= y <= 17.7), (tp, x, y)

def net_segs_vias(net):
    segs = [t for t in b.GetTracks() if t.GetClass() == 'PCB_TRACK' and t.GetNetname() == net]
    vias = [t for t in b.GetTracks() if t.GetClass() == 'PCB_VIA' and t.GetNetname() == net]
    tot = sum(math.dist((ToMM(t.GetStart().x), ToMM(t.GetStart().y)), (ToMM(t.GetEnd().x), ToMM(t.GetEnd().y))) for t in segs)
    return tot, segs, vias

rf1_l, rf1_s, rf1_v = net_segs_vias('RF_ANT')
rf2_l, rf2_s, rf2_v = net_segs_vias('RF_UFL')
assert len(rf1_v) == 0 and len(rf2_v) == 0
assert rf1_l + rf2_l <= 12.0, rf1_l + rf2_l
assert all(s.GetLayerName() == 'F.Cu' for s in rf1_s + rf2_s)

xp_l, xp_s, xp_v = net_segs_vias('XTAL_P')
xn_l, xn_s, xn_v = net_segs_vias('XTAL_N')
assert len(xp_v) == 0 and len(xn_v) == 0
assert xp_l <= 5.0 and xn_l <= 7.5, (xp_l, xn_l)

sw_l, sw_s, sw_v = net_segs_vias('SW_NODE')
assert len(sw_v) == 0 and math.dist(pad_xy('U2', '5'), pad_xy('L1', '1')) <= 3.5

assert math.dist(pad_xy('U2', '3'), pad_xy('C17', '1')) <= 2.5
assert math.dist(pad_xy('U2', '3'), pad_xy('C2', '1')) <= 3.0
for up, cref in [('29', 'C_VDDSPI1'), ('3', 'C_VDD_RF'), ('20', 'C_VDD_RTC'), ('46', 'C_VDD_CPU'), ('55', 'C_VDDA')]:
    assert math.dist(pad_xy('U1', up), pad_xy(cref, '1')) <= 3.0, (up, cref)

for ref in ('J1', 'J2'):
    for pin in ('1', '2', '7', '8'):
        px, py = pad_xy(ref, pin)
        near_v = [t for t in b.GetTracks() if t.GetClass() == 'PCB_VIA' and abs(ToMM(t.GetPosition().y) - py) < 0.15 and abs(ToMM(t.GetPosition().x) - px) < 5.0]
        assert len(near_v) >= 3, (ref, pin, len(near_v))

# Opus 5.5 re-audit HIGH-1, HIGH-2, MEDIUM-2, MEDIUM-3, LOW-2 structural assertions
rf_corridor = (42.80, 16.20, 46.80, 22.50)
l2_gap = (44.15, 19.05, 45.05, 19.55)
for tr in b.GetTracks():
    if tr.GetClass() != 'PCB_TRACK' or tr.GetLayerName() != 'F.Cu':
        continue
    s, e = tr.GetStart(), tr.GetEnd()
    sx, sy, ex, ey = ToMM(s.x), ToMM(s.y), ToMM(e.x), ToMM(e.y)
    w = ToMM(tr.GetWidth())
    nn = tr.GetNetname()
    assert not seg_hits_rect(sx, sy, ex, ey, l2_gap, w), ('track_in_L2_gap', nn, sx, sy, ex, ey)
    if nn not in ('RF_ANT', 'RF_UFL', 'GND'):
        assert not seg_hits_rect(sx, sy, ex, ey, rf_corridor, w), ('digital_in_rf_corridor', nn, sx, sy, ex, ey)

gnd_vias = [(ToMM(t.GetPosition().x), ToMM(t.GetPosition().y)) for t in b.GetTracks() if t.GetClass() == 'PCB_VIA' and t.GetNetname() == 'GND']
for ref, pin, max_d in (('U2', '4', 1.2), ('U2', '1', 1.2), ('C_RF1', '2', 1.2), ('C_RF2', '2', 1.2)):
    px, py = pad_xy(ref, pin)
    assert min(math.dist((px, py), v) for v in gnd_vias) <= max_d, (ref, pin)
u2_4_xy = pad_xy('U2', '4')
assert sum(1 for v in gnd_vias if math.dist(u2_4_xy, v) <= 2.5) >= 2
assert math.dist(u2_4_xy, pad_xy('C17', '2')) <= 1.6

fb_l, fb_s, fb_v = net_segs_vias('FB')
assert len(fb_v) == 0 and fb_l <= 4.0 and all(s.GetLayerName() == 'F.Cu' for s in fb_s), (fb_l, len(fb_v))

assert math.dist(pad_xy('U3', '1'), pad_xy('J3', 'B6')) <= 3.0 and math.dist(pad_xy('U3', '1'), pad_xy('J3', 'A6')) <= 3.2

# Opus 5.5 second-pass caveats M-1, L-1, L-2
c6_2_xy = pad_xy('C6', '2')
assert min(math.dist(c6_2_xy, v) for v in gnd_vias) <= 1.6, c6_2_xy
d3_2_xy = pad_xy('D3', '2')
assert min(math.dist(d3_2_xy, v) for v in gnd_vias) <= 1.8, d3_2_xy
assert math.dist(pad_xy('U_BBM', '5'), pad_xy('C_BBM_VDD', '1')) <= 3.5

dp_l, dp_s, dp_v = net_segs_vias('USB_DP')
dn_l, dn_s, dn_v = net_segs_vias('USB_DN')
assert len(dp_v) == 0 and dp_l <= 7.0 and all(s.GetLayerName() == 'F.Cu' for s in dp_s), (dp_l, len(dp_v))
assert dn_l <= 15.0, dn_l
for s in dn_s:
    if s.GetLayerName() == 'F.Cu':
        assert max(ToMM(s.GetStart().y), ToMM(s.GetEnd().y)) <= 21.05
assert math.dist(pad_xy('U3', '1'), pad_xy('R16', '2')) <= 2.0
assert math.dist(pad_xy('U3', '3'), pad_xy('R15', '2')) <= 2.0

# H4: J3 TYPE-C-31-M-12 front shield slots 0.60x1.40 mm & SMD length 1.25 mm at Y~19.90 mm
j3 = b.FindFootprintByReference('J3')
front_pth = [p for p in j3.Pads() if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH and ToMM(p.GetPosition().y) > 24.0]
assert len(front_pth) == 2
for p in front_pth:
    ds = p.GetDrillSize()
    assert abs(ToMM(ds.x) - 0.60) <= 0.02 and abs(ToMM(ds.y) - 1.40) <= 0.02, (ToMM(ds.x), ToMM(ds.y))
smd_j3 = [p for p in j3.Pads() if p.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and p.GetNumber()]
assert len(smd_j3) == 16
assert all(abs(ToMM(p.GetPosition().y) - 19.99) <= 0.05 and abs(ToMM(p.GetSize().y) - 1.21) <= 0.05 for p in smd_j3)

# M4: +8V_RAW B.Cu wide feeder spines >= 1.25 mm
v8_bcu_w = [ToMM(t.GetWidth()) for t in b.GetTracks() if t.GetClass() == 'PCB_TRACK' and t.GetLayerName() == 'B.Cu' and t.GetNetname() == '+8V_RAW']
assert any(w >= 1.25 for w in v8_bcu_w), v8_bcu_w

print('RF_KEEPOUT_VERIFIED')
""",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert "RF_KEEPOUT_VERIFIED" in proc.stdout
