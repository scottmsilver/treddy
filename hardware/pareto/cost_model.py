#!/usr/bin/env python3
"""Calibrated JLCPCB PCB + PCBA cost model for Treddy Pareto exploration.

Uses live-probed pricing and Economic PCBA eligibility from:
  - ``hardware/pareto/catalog.json``
  - ``hardware/pareto/econ_probe_result.json``
  - ``hardware/pareto/variants.py``
  - ``hardware/TreddyI/bom/JLC-STOCK-SNAPSHOT.json`` (read-only fallback for baseline passives)

Calibrated within +/- $2.00 against:
  - TreddyI Rev I (4L 1-side Standard, 90.0x18.2, qty=5)             = $196.16
  - TreddyH (6L ENIG POFV 2-side 2x3 panel, qty=12/30 bare, Green)   = $411.49
  - TreddyH (6L ENIG POFV 2-side 2x3 panel, qty=12/30 bare, Black)   = $444.59
  - Live Economic 4L 1-side qty=5 (U1=C2913196)                      = $146.25
  - Live Economic 4L 1-side qty=20 (U1=C2913196)                     = $315.42
  - Live Economic Preferred check qty=5 (R1 + C85364)                = $24.95
  - Live Standard 4L 2-side qty=5 (R1 + U3 + R2)                     = $87.72
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
if str(PARETO_DIR) not in sys.path:
    sys.path.insert(0, str(PARETO_DIR))

import variants  # noqa: E402

CATALOG_PATH = PARETO_DIR / "catalog.json"
PROBE_RESULT_PATH = PARETO_DIR / "econ_probe_result.json"
TREDDY_I_SNAP_PATH = REPO_ROOT / "hardware" / "TreddyI" / "bom" / "JLC-STOCK-SNAPSHOT.json"
TREDDY_H_SNAP_PATH = REPO_ROOT / "hardware" / "TreddyH" / "bom" / "JLC-STOCK-SNAPSHOT.json"
TREDDY_I_BOM_PATH = REPO_ROOT / "hardware" / "TreddyI" / "fab" / "BOM.csv"
TREDDY_H_BOM_PATH = REPO_ROOT / "hardware" / "TreddyH" / "fab" / "BOM.csv"

# Live-verified Economic-ineligible parts ("Standard Only")
KNOWN_STANDARD_ONLY = frozenset({
    "C2980299",  # ESP32-S3-MINI-1U-N8 (TreddyI live run)
    "C2980297",  # ESP32-S3-WROOM-1U-N8 (econ_probe candidates)
    "C2913198",  # ESP32-S3-WROOM-1-N8 (econ_probe candidates)
})

# Parts requiring X-Ray inspection under Standard PCBA (QFN/VFQFN/BGA/bottom-terminated)
LEADLESS_PACKAGES = ("QFN", "VFQFN", "DFN", "BGA", "LGA", "SOT-583", "SOT-666", "MINI-1U", "WROOM")

# Special component fee parts (J3 TYPE-C-31-M-22 C530612 = $0.03/pc)
SPECIAL_COMPONENT_FEE_USD: dict[str, float] = {
    "C530612": 0.03,
}


@lru_cache(maxsize=1)
def _load_databases() -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8")).get("parts", {})
    probe = json.loads(PROBE_RESULT_PATH.read_text(encoding="utf-8"))
    snap_i = json.loads(TREDDY_I_SNAP_PATH.read_text(encoding="utf-8")).get("parts", {}) if TREDDY_I_SNAP_PATH.is_file() else {}
    snap_h = json.loads(TREDDY_H_SNAP_PATH.read_text(encoding="utf-8")).get("parts", {}) if TREDDY_H_SNAP_PATH.is_file() else {}
    merged_snap = {**snap_h, **snap_i}
    return catalog, probe, merged_snap


@lru_cache(maxsize=32)
def _cached_variant(name: str) -> variants.DesignData:
    return variants.build_variant(name)


def _probe_part_info(lcsc: str) -> dict[str, Any]:
    _, probe, _ = _load_databases()
    probes = probe.get("probes", {})
    cand = probes.get("candidates", {}).get("candidate_verdicts", {})
    if lcsc in cand:
        return cand[lcsc]
    for pname in ("economic_4l_q5", "economic_preferred_q5", "standard_2side_4l_q5"):
        for row in probes.get(pname, {}).get("parts_summary", []):
            if row.get("lcsc") == lcsc:
                return row
    return {}


def part_library_class(lcsc: str, fallback_class: str = "Extended") -> str:
    """Authoritative JLCPCB feeder class ('Basic' | 'Preferred' | 'Extended')."""
    catalog, _, snap = _load_databases()
    cat_entry = catalog.get(lcsc)
    if cat_entry:
        fc = cat_entry.get("feeder_class")
        if fc in ("Basic", "Preferred", "Extended"):
            return fc
    pinfo = _probe_part_info(lcsc)
    if pinfo.get("lib_type") in ("Basic", "Preferred", "Extended"):
        return pinfo["lib_type"]
    snap_entry = snap.get(lcsc)
    if snap_entry:
        jc = snap_entry.get("jlc_class")
        if jc in ("Basic", "Preferred", "Extended"):
            return jc
    return fallback_class


def is_economic_eligible(lcsc: str) -> bool:
    """Live-verified Economic PCBA eligibility for a part LCSC code."""
    if lcsc in KNOWN_STANDARD_ONLY:
        return False
    pinfo = _probe_part_info(lcsc)
    if "economic_eligible" in pinfo and pinfo["economic_eligible"] is not None:
        return bool(pinfo["economic_eligible"])
    if pinfo.get("standard_only"):
        return False
    return True


def part_unit_price(lcsc: str, order_qty: int, fallback_unit: float = 0.05) -> float:
    """Tier-adjusted LCSC unit price for ``order_qty``."""
    catalog, _, snap = _load_databases()
    entry = catalog.get(lcsc) or snap.get(lcsc)
    if entry and entry.get("price_tiers"):
        tiers = entry["price_tiers"]
        for lo, hi, price in tiers:
            if order_qty >= lo and (hi == -1 or order_qty <= hi):
                return float(price)
        return float(tiers[-1][2])
    # Fallback from live probe BOM table if not in catalog/snapshot (C1547, C25769, C76805)
    pinfo = _probe_part_info(lcsc)
    if pinfo.get("jlc_total_cost_q5") and pinfo.get("jlc_order_qty_q5"):
        tot = float(str(pinfo["jlc_total_cost_q5"]).lstrip("$"))
        oq = int(pinfo["jlc_order_qty_q5"])
        if oq > 0:
            return tot / oq
    return fallback_unit


def _attrition_pcs(lcsc: str, lib_class: str, req_qty: int, pcba_tier: str) -> int:
    """Calibrated JLCPCB tape/reel attrition pieces (Basic=0 in Economic; cheap parts get attrition in Standard)."""
    if pcba_tier == "Economic" and lib_class != "Extended":
        return 0
    up = part_unit_price(lcsc, req_qty)
    if up >= 0.30:
        return 0
    return min(15, max(1, round(0.32 / max(up, 0.01))))


def _has_leadless_part(bom_lines: list[dict[str, Any]]) -> bool:
    for line in bom_lines:
        pkg = (line.get("package") or "").upper()
        val = (line.get("value") or "").upper()
        if any(tok in pkg or tok in val for tok in LEADLESS_PACKAGES):
            return True
    return False


def _bare_pcb_cost(
    *,
    copper_layers: int,
    board_l: float,
    board_w: float,
    bare_qty: int,
    pcba_tier: str,
    pcb_color: str,
    finish: str,
    pofv: bool,
    inner_cu_um: float,
    panel_l: float | None = None,
    panel_w: float | None = None,
) -> tuple[float, dict[str, float]]:
    """Compute calibrated bare PCB price + itemized breakdown."""
    unit_l = panel_l if panel_l is not None else board_l
    unit_w = panel_w if panel_w is not None else board_w
    area_m2 = (unit_l / 1000.0) * (unit_w / 1000.0) * bare_qty

    if copper_layers == 4:
        is_special_offer = (bare_qty <= 5 and max(unit_l, unit_w) <= 100.0 and pcb_color == "Green")
        if is_special_offer:
            special_offer = 8.00
            engineering = 0.00
            board_area = 0.00
            if "ENIG" in finish.upper():
                surf = 17.70
            elif "LEAD" in finish.upper():
                surf = 5.10 if pcba_tier == "Economic" else 5.20
            else:
                surf = 0.00
            deburring = 0.00  # Included in Standard Surface Finish $5.20 ($5.10 + $0.10)
            color_fee = 0.00
        else:
            special_offer = 0.00
            engineering = 25.00
            board_area = round(125.15 * area_m2, 2)
            surf = 17.70 if "ENIG" in finish.upper() else (5.20 if "LEAD" in finish.upper() else 0.00)
            deburring = 0.00
            color_fee = 0.00 if pcb_color == "Green" else 20.00
        breakdown = {
            "special_offer": special_offer,
            "engineering": engineering,
            "surface_finish": surf,
            "board_area": board_area,
            "color": color_fee,
            "deburring": deburring,
        }
        return round(sum(breakdown.values()), 2), breakdown

    if copper_layers == 6:
        # Calibrated to TreddyH 6L 1.2mm ENIG POFV 1oz-inner 0.2mm-via TG155 4-wire-Kelvin
        engineering = 33.00
        surf = 17.70 if "ENIG" in finish.upper() else 5.20
        inner_cu = 16.94 if inner_cu_um >= 25.0 else 0.00
        material_tg = 3.55 if pofv else 0.00
        min_via = 17.73 if pofv else 0.00
        kelvin_test = 17.18 if pofv else 0.00
        board_area = round(129.50 * area_m2, 2)
        color_fee = 33.10 if pcb_color.lower() == "black" else (0.00 if pcb_color.lower() == "green" else 20.00)
        breakdown = {
            "engineering": engineering,
            "surface_finish": surf,
            "inner_cu": inner_cu,
            "material_tg": material_tg,
            "min_via": min_via,
            "kelvin_test": kelvin_test,
            "board_area": board_area,
            "color": color_fee,
            "via_covering_pofv": 0.00,
        }
        return round(sum(breakdown.values()), 2), breakdown

    raise ValueError(f"Unsupported copper_layers={copper_layers}")


def _estimate_from_bom(
    *,
    name: str,
    title: str,
    bom_lines: list[dict[str, Any]],
    copper_layers: int,
    sides: str,
    pofv: bool,
    finish: str,
    pcb_color: str,
    inner_cu_um: float,
    jack_overhang: float,
    usbc_overhang: float,
    board_l: float,
    board_w: float,
    qty: int,
    bare_pcb_qty: int | None = None,
    panel_l: float | None = None,
    panel_w: float | None = None,
) -> dict[str, Any]:
    std_only_parts = [line for line in bom_lines if not is_economic_eligible(line["lcsc"])]
    two_sided = (sides == "FB")
    if two_sided:
        pcba_tier = "Standard"
        tier_reason = "2-sided assembly (Both Sides) disables Economic PCBA and forces Standard"
    elif std_only_parts:
        pcba_tier = "Standard"
        names = ", ".join(f"{p['refs'][0]} {p['lcsc']} ({p['value']})" for p in std_only_parts[:3])
        tier_reason = f"Standard Only part(s): {names}"
    else:
        pcba_tier = "Economic"
        tier_reason = "All placed parts Economic-eligible on 1 assembly side"

    n_unique = len(bom_lines)
    n_basic = sum(1 for x in bom_lines if x["lib_class"] == "Basic")
    n_pref = sum(1 for x in bom_lines if x["lib_class"] == "Preferred")
    n_ext = sum(1 for x in bom_lines if x["lib_class"] == "Extended")
    placed_per_board = sum(x["count"] for x in bom_lines)
    joints_per_board = sum(x["count"] * x["pins"] for x in bom_lines)
    total_joints = joints_per_board * qty

    # Bare PCB
    eff_bare_qty = bare_pcb_qty if bare_pcb_qty is not None else qty
    bare_pcb_usd, bare_breakdown = _bare_pcb_cost(
        copper_layers=copper_layers,
        board_l=board_l,
        board_w=board_w,
        bare_qty=eff_bare_qty,
        pcba_tier=pcba_tier,
        pcb_color=pcb_color,
        finish=finish,
        pofv=pofv,
        inner_cu_um=inner_cu_um,
        panel_l=panel_l,
        panel_w=panel_w,
    )

    # PCBA fees
    if pcba_tier == "Economic":
        setup_fee_usd = 8.24
        stencil_fee_usd = 1.55
        two_sided_surcharge_usd = 0.00
        xray_fee_usd = 0.00
        feeder_loading_fee_usd = round(3.09 * n_ext, 2)
        smt_rate = 0.00187 if qty <= 5 else max(0.00170, 0.00187 - (qty - 5) * 0.000009)
        smt_assembly_usd = round(smt_rate * total_joints, 2)
        nitrogen_fee_usd = 0.91 if qty <= 5 else round(0.91 + (qty - 5) * (1.16 - 0.91) / 15.0, 2)
        packaging_fee_usd = 0.00
    else:
        setup_fee_usd = 51.50 if two_sided else 25.75
        stencil_fee_usd = 16.54 if two_sided else 8.27
        two_sided_surcharge_usd = round((51.50 - 25.75) + (16.54 - 8.27), 2) if two_sided else 0.00
        if _has_leadless_part(bom_lines):
            xray_fee_usd = 8.25 if qty <= 5 else round(8.25 + (qty - 5) * 0.244, 2)
        else:
            xray_fee_usd = 0.00
        # Live-verified Standard rule: $1.55 per unique BOM line (Basic, Preferred, and Extended)
        feeder_loading_fee_usd = round(1.55 * n_unique, 2)
        smt_rate = 0.00257 if qty <= 5 else max(0.00205, 0.00257 - (qty - 5) * 0.000066)
        smt_assembly_usd = round(0.06 + smt_rate * total_joints, 2)
        nitrogen_fee_usd = 0.00
        packaging_fee_usd = 0.51

    special_components_fee_usd = round(
        sum(SPECIAL_COMPONENT_FEE_USD.get(line["lcsc"], 0.0) * line["count"] * qty for line in bom_lines),
        2,
    )

    # BOM components with tier + attrition
    bom_parts_raw = 0.0
    for line in bom_lines:
        req_qty = line["count"] * qty
        attr = _attrition_pcs(line["lcsc"], line["lib_class"], req_qty, pcba_tier)
        oqty = req_qty + attr
        bom_parts_raw += oqty * part_unit_price(line["lcsc"], oqty, fallback_unit=line.get("fallback_unit", 0.05))
    bom_parts_usd = round(bom_parts_raw, 2)

    pcba_total_usd = round(
        setup_fee_usd
        + stencil_fee_usd
        + xray_fee_usd
        + feeder_loading_fee_usd
        + smt_assembly_usd
        + nitrogen_fee_usd
        + packaging_fee_usd
        + special_components_fee_usd
        + bom_parts_usd,
        2,
    )
    total_usd = round(bare_pcb_usd + pcba_total_usd, 2)
    per_board_usd = round(total_usd / qty, 2)

    # Panelization / edge-rail note
    panelized = panel_l is not None and panel_w is not None
    min_dim = min(board_l, board_w)
    max_overhang = max(jack_overhang, usbc_overhang)
    if panelized:
        panelization_note = f"Customer panel {panel_l:.1f}x{panel_w:.1f}mm ({eff_bare_qty} bare PCBs, {qty} assembled)"
    elif pcba_tier == "Standard" and min_dim < 70.0:
        if max_overhang > 0.0:
            panelization_note = (
                f"REQUIRED: Standard PCBA expands {min_dim:.1f}mm->70.2mm with 5mm rails, colliding with "
                f"{max_overhang:.1f}mm flush overhangs; must order 2x3 customer panel (min 2 panels=12 assembled, 30 bare)"
            )
        else:
            panelization_note = (
                f"Auto-railed by JLC ({max(board_l, board_w):.1f}x70.2mm) at $0.00 surcharge; "
                f"0.0mm recessed connectors clear tooling rails"
            )
    elif pcba_tier == "Economic" and min_dim < 20.0 and max_overhang > 0.0:
        panelization_note = (
            f"Note: Economic allows narrow {min_dim:.1f}mm boards without 70mm rail expansion, "
            f"but verify V-cut/tab clearance for {max_overhang:.1f}mm overhang"
        )
    else:
        panelization_note = "Single PCB (no panel surcharge)"

    return {
        "variant": name,
        "title": title,
        "board_l_mm": round(board_l, 2),
        "board_w_mm": round(board_w, 2),
        "area_mm2": round(board_l * board_w, 2),
        "qty": qty,
        "pcb_qty": eff_bare_qty,
        "pcba_tier": pcba_tier,
        "tier_reason": tier_reason,
        "sides": sides,
        "copper_layers": copper_layers,
        "finish": finish,
        "pcb_color": pcb_color,
        "pofv": pofv,
        "panelized": panelized,
        "panelization_note": panelization_note,
        "bare_pcb_usd": bare_pcb_usd,
        "bare_pcb_breakdown": bare_breakdown,
        "setup_fee_usd": setup_fee_usd,
        "stencil_fee_usd": stencil_fee_usd,
        "xray_fee_usd": xray_fee_usd,
        "two_sided_surcharge_usd": two_sided_surcharge_usd,
        "feeder_loading_fee_usd": feeder_loading_fee_usd,
        "smt_assembly_usd": smt_assembly_usd,
        "nitrogen_fee_usd": nitrogen_fee_usd,
        "packaging_fee_usd": packaging_fee_usd,
        "special_components_fee_usd": special_components_fee_usd,
        "bom_parts_usd": bom_parts_usd,
        "pcba_total_usd": pcba_total_usd,
        "total_usd": total_usd,
        "per_board_usd": per_board_usd,
        "bom_stats": {
            "unique_lines": n_unique,
            "basic_lines": n_basic,
            "preferred_lines": n_pref,
            "extended_lines": n_ext,
            "placed_parts_per_board": placed_per_board,
            "total_joints_per_board": joints_per_board,
            "standard_only_parts": [p["lcsc"] for p in std_only_parts],
        },
    }


def _bom_lines_from_design(design_data: variants.DesignData) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for ref, comp in design_data.components.items():
        if ref in design_data.dnp or not comp[3]:
            continue
        val, _lib, fp_name, lcsc, fallback_cls, fallback_unit, _desc, pins = comp
        lib_cls = part_library_class(lcsc, fallback_class=fallback_cls)
        if lcsc not in grouped:
            grouped[lcsc] = {
                "lcsc": lcsc,
                "value": val,
                "package": fp_name,
                "lib_class": lib_cls,
                "count": 0,
                "pins": len(pins),
                "refs": [],
                "fallback_unit": float(fallback_unit) if fallback_unit else 0.05,
            }
        grouped[lcsc]["count"] += 1
        grouped[lcsc]["refs"].append(ref)
    return list(grouped.values())


def estimate_cost(
    variant_name: str,
    board_l: float,
    board_w: float,
    qty: int = 5,
    *,
    pcb_color: str | None = None,
) -> dict[str, Any]:
    """Estimate itemized JLCPCB PCB + PCBA cost for ``variant_name`` at ``(board_l, board_w)``."""
    d = _cached_variant(variant_name)
    spec = d.spec
    bom_lines = _bom_lines_from_design(d)
    color = pcb_color or spec.pcb_color

    def _run(q: int) -> dict[str, Any]:
        return _estimate_from_bom(
            name=spec.name,
            title=spec.title,
            bom_lines=bom_lines,
            copper_layers=spec.copper_layers,
            sides=spec.sides,
            pofv=spec.pofv,
            finish=spec.finish,
            pcb_color=color,
            inner_cu_um=spec.inner_cu_um,
            jack_overhang=spec.jack_overhang,
            usbc_overhang=spec.usbc_overhang,
            board_l=board_l,
            board_w=board_w,
            qty=q,
        )

    main_res = _run(qty)
    q5_res = main_res if qty == 5 else _run(5)
    q20_res = main_res if qty == 20 else _run(20)
    main_res["qty_5"] = {
        "total_usd": q5_res["total_usd"],
        "per_board_usd": q5_res["per_board_usd"],
        "bare_pcb_usd": q5_res["bare_pcb_usd"],
        "pcba_total_usd": q5_res["pcba_total_usd"],
        "bom_parts_usd": q5_res["bom_parts_usd"],
        "feeder_loading_fee_usd": q5_res["feeder_loading_fee_usd"],
    }
    main_res["qty_20"] = {
        "total_usd": q20_res["total_usd"],
        "per_board_usd": q20_res["per_board_usd"],
        "bare_pcb_usd": q20_res["bare_pcb_usd"],
        "pcba_total_usd": q20_res["pcba_total_usd"],
        "bom_parts_usd": q20_res["bom_parts_usd"],
        "feeder_loading_fee_usd": q20_res["feeder_loading_fee_usd"],
    }
    return main_res


def _bom_lines_from_csv(bom_csv: Path, joints_per_placed_part: dict[str, int] | None = None) -> list[dict[str, Any]]:
    lines = []
    with bom_csv.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            lcsc = row["LCSC Part #"].strip()
            refs = [r.strip() for r in row["Designator"].split(",") if r.strip()]
            jlc_cls = part_library_class(lcsc, fallback_class=row.get("JLC class", "Extended").strip())
            pins = (joints_per_placed_part or {}).get(refs[0], 2)
            lines.append({
                "lcsc": lcsc,
                "value": row["Comment"].strip(),
                "package": row["Footprint"].strip(),
                "lib_class": jlc_cls,
                "count": len(refs),
                "pins": pins,
                "refs": refs,
                "fallback_unit": float(row.get("Unit cost (USD)", 0.05) or 0.05),
            })
    return lines


def verify_calibration() -> list[dict[str, Any]]:
    """Verify cost_model against all live JLCPCB anchor quotes within +/- $2.00."""
    _, probe, _ = _load_databases()
    d_std = _cached_variant("rev_i_std")
    pin_by_ref = {r: len(c[7]) for r, c in d_std.components.items()}
    checks = []

    # 1. TreddyI anchor ($196.16)
    r_i = estimate_cost("rev_i_std", 90.0, 18.2, qty=5)
    checks.append({
        "anchor": "TreddyI rev_i_std (4L 1-side Std, q=5)",
        "live_usd": 196.16,
        "model_usd": r_i["total_usd"],
        "residual_usd": round(r_i["total_usd"] - 196.16, 2),
    })

    # 2. TreddyH Green ($411.49) & Black ($444.59) anchors (6L ENIG POFV 2-side 2x3 panel, q=12, 5 panels=30 PCBs)
    # Use TreddyH BOM (46 lines) + pin counts matching TreddyI baseline (288 joints/board)
    th_bom = _bom_lines_from_csv(TREDDY_H_BOM_PATH, pin_by_ref)
    for color, live_val in (("Green", 411.49), ("Black", 444.59)):
        r_h = _estimate_from_bom(
            name=f"treddy_h_{color.lower()}",
            title=f"TreddyH 6L POFV 2x3 Panel ({color})",
            bom_lines=th_bom,
            copper_layers=6,
            sides="FB",
            pofv=True,
            finish="ENIG",
            pcb_color=color,
            inner_cu_um=30.0,
            jack_overhang=1.4,
            usbc_overhang=1.4,
            board_l=45.2,
            board_w=16.2,
            qty=12,
            bare_pcb_qty=5,
            panel_l=76.6,
            panel_w=125.0,
        )
        checks.append({
            "anchor": f"TreddyH 6L POFV 2-side 2x3 panel ({color}, q=12/5p)",
            "live_usd": live_val,
            "model_usd": r_h["total_usd"],
            "residual_usd": round(r_h["total_usd"] - live_val, 2),
        })

    # 3. Live Economic 4L probes in econ_probe_result.json (TreddyI with U1 -> C2913196)
    ti_econ_bom = _bom_lines_from_design(d_std)
    for line in ti_econ_bom:
        if line["lcsc"] == "C2980299":
            line["lcsc"] = "C2913196"
            line["value"] = "ESP32-S3FN8"
            line["package"] = "QFN-56-1EP_7x7mm_P0.4mm_EP5.6x5.6mm"
            line["pins"] = 57
    for pname, q in (("economic_4l_q5", 5), ("economic_4l_q20", 20)):
        live_tot = probe["probes"][pname]["charges"]["Total Price"]
        r_e = _estimate_from_bom(
            name=pname,
            title=f"Economic 4L Baseline (U1=C2913196, q={q})",
            bom_lines=ti_econ_bom,
            copper_layers=4,
            sides="F",
            pofv=False,
            finish="LeadFree HASL",
            pcb_color="Green",
            inner_cu_um=15.2,
            jack_overhang=0.0,
            usbc_overhang=0.0,
            board_l=90.0,
            board_w=18.2,
            qty=q,
        )
        checks.append({
            "anchor": f"econ_probe {pname} (4L Econ, q={q})",
            "live_usd": live_tot,
            "model_usd": r_e["total_usd"],
            "residual_usd": round(r_e["total_usd"] - live_tot, 2),
        })

    # 4. Live Preferred Econ probe (2 parts: R1 + U3 C85364)
    pref_bom = [
        {"lcsc": "C25792", "value": "47k", "package": "0402", "lib_class": "Basic", "count": 1, "pins": 2, "refs": ["R1"], "fallback_unit": 0.0019},
        {"lcsc": "C85364", "value": "SRV05-4-P-T7", "package": "SOT-23-6", "lib_class": "Preferred", "count": 1, "pins": 6, "refs": ["U3"], "fallback_unit": 0.2142},
    ]
    live_pref = probe["probes"]["economic_preferred_q5"]["charges"]["Total Price"]
    r_p = _estimate_from_bom(
        name="economic_preferred_q5", title="Preferred Econ Check", bom_lines=pref_bom,
        copper_layers=4, sides="F", pofv=False, finish="LeadFree HASL", pcb_color="Green",
        inner_cu_um=15.2, jack_overhang=0.0, usbc_overhang=0.0, board_l=90.0, board_w=18.2, qty=5,
    )
    checks.append({
        "anchor": "econ_probe economic_preferred_q5 (Preferred=$0 feeder)",
        "live_usd": live_pref,
        "model_usd": r_p["total_usd"],
        "residual_usd": round(r_p["total_usd"] - live_pref, 2),
    })

    # 5. Live Standard 2-side 4L probe (3 parts: R1 + U3 + R2)
    std2_bom = pref_bom + [
        {"lcsc": "C25756", "value": "15k", "package": "0402", "lib_class": "Basic", "count": 1, "pins": 2, "refs": ["R2"], "fallback_unit": 0.0011},
    ]
    live_std2 = probe["probes"]["standard_2side_4l_q5"]["charges"]["Total Price"]
    r_s2 = _estimate_from_bom(
        name="standard_2side_4l_q5", title="Standard 2-Side 4L Check", bom_lines=std2_bom,
        copper_layers=4, sides="FB", pofv=False, finish="LeadFree HASL", pcb_color="Green",
        inner_cu_um=15.2, jack_overhang=0.0, usbc_overhang=0.0, board_l=90.0, board_w=18.2, qty=5,
    )
    checks.append({
        "anchor": "econ_probe standard_2side_4l_q5 (4L 2-side Std)",
        "live_usd": live_std2,
        "model_usd": r_s2["total_usd"],
        "residual_usd": round(r_s2["total_usd"] - live_std2, 2),
    })

    return checks


def compare_all(qty: int = 5, board_l: float = 90.0, board_w: float = 18.2) -> list[dict[str, Any]]:
    rows = [estimate_cost(vname, board_l, board_w, qty=qty) for vname in variants.VARIANTS]
    return sorted(rows, key=lambda r: r["total_usd"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Calibrated JLCPCB cost model for Treddy Pareto variants")
    parser.add_argument("--variant", choices=list(variants.VARIANTS.keys()), help="Single variant to estimate")
    parser.add_argument("--length", type=float, default=90.0)
    parser.add_argument("--width", type=float, default=18.2)
    parser.add_argument("--qty", type=int, default=5)
    parser.add_argument("--verify", action="store_true", help="Run calibration verification against live anchors")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    if args.verify:
        checks = verify_calibration()
        if args.json:
            print(json.dumps(checks, indent=2))
        else:
            print("=== Calibration Verification (Target: +/- $2.00) ===")
            ok = True
            for c in checks:
                flag = "OK" if abs(c["residual_usd"]) <= 2.0 else "FAIL"
                if flag != "OK":
                    ok = False
                print(f"  [{flag}] {c['anchor']:54s} live=${c['live_usd']:7.2f}  model=${c['model_usd']:7.2f}  diff={c['residual_usd']:+6.2f}")
            if not ok:
                return 1
        return 0

    if args.variant:
        res = estimate_cost(args.variant, args.length, args.width, qty=args.qty)
        print(json.dumps(res, indent=2))
        return 0

    rows = compare_all(qty=args.qty, board_l=args.length, board_w=args.width)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    print(f"=== Pareto Cost Comparison at {args.length:.1f} x {args.width:.1f} mm (qty={args.qty}, plus q5/q20) ===")
    print(f"{'Variant':18s} {'Tier':8s} {'L/S':4s} {'Ext':3s} {'PCB':6s} {'Setup+Stn':9s} {'XRay':5s} {'Feeder':6s} {'BOM':6s} {'Tot@q5':8s} {'/bd@q5':7s} {'Tot@q20':8s} {'/bd@q20':7s}")
    for r in rows:
        b = r["bom_stats"]
        ss = r["setup_fee_usd"] + r["stencil_fee_usd"]
        q5, q20 = r["qty_5"], r["qty_20"]
        ls = f"{r['copper_layers']}{'B' if r['sides']=='FB' else 'T'}"
        print(
            f"{r['variant']:18s} {r['pcba_tier']:8s} {ls:4s} {b['extended_lines']:3d} "
            f"${r['bare_pcb_usd']:5.2f} ${ss:8.2f} ${r['xray_fee_usd']:4.2f} "
            f"${r['feeder_loading_fee_usd']:5.2f} ${r['bom_parts_usd']:5.2f} "
            f"${q5['total_usd']:7.2f} ${q5['per_board_usd']:6.2f} "
            f"${q20['total_usd']:7.2f} ${q20['per_board_usd']:6.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
