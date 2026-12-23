#!/usr/bin/env python3
"""Production-audited build, fab export, read-only JLCPCB quote, and 3D render
for ``qfn_s3_ssr_usbc_vert_4l_W26.0_L40.0`` (``hardware/cost-study/results/usbc_vert_40x26_prod/``).

Does NOT modify ``variants.py``, ``sweep_summary.json``, or ``live_quotes.json``.

Usage:
  /usr/bin/python3 hardware/cost-study/build_usbc_vert_real.py --verify-bom
  /usr/bin/python3 hardware/cost-study/build_usbc_vert_real.py --build --render
  /home/ssilver/development/camoufox-play/.venv/bin/python hardware/cost-study/build_usbc_vert_real.py --quote
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
from dataclasses import asdict
from datetime import datetime, timezone
import io
import json
import math
import multiprocessing as mp
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
PROD_DIR = PARETO_DIR / "results" / "usbc_vert_40x26_prod"
FAB_DIR = PROD_DIR / "fab"
RENDERS_DIR = PROD_DIR / "renders"
ARTIFACT_DIR = Path(
    "/home/ssilver/.gemini/antigravity-cli/brain/e8aac1f0-f419-4954-b676-eb08bfe51c56"
)
TREDDY_I_STEP = REPO_ROOT / "hardware" / "rev-i" / "kicad" / "3d" / "MJ56881-B011.step"
LIVE_QUOTE_JSON = PROD_DIR / "live_quote.json"
BOM_AUDIT_JSON = PROD_DIR / "bom_audit.json"
ELECTRICAL_AUDIT_JSON = PROD_DIR / "electrical_audit.json"

ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
BOM_HEADER = ["Comment", "Designator", "Footprint", "LCSC Part #", "JLC class", "Qty"]
CPL_HEADER = ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]

PROD_ROTATION_OFFSET_DEG: dict[str, float] = {
    "C19188667": 90.0,  # GAQY414S SOP-4 (0 deg pins are top/bot, KiCad SOP-4 is left/right)
    "C7435105": 270.0,  # GAQY221S SOP-4 (aligns top/bot pins and puts pin 1 at p1 top-right)
    "C20917": 180.0,    # Q2 & Q3 AO3400A SOT-23 (matches TreddyI SOT-23 180 deg offset)
    "C47546": 180.0,    # D8 BAT54S SOT-23 (matches Esp32Tap Rev E BAT54S 180 deg offset)
    "C2913196": 0.0,    # ESP32-S3FN8 QFN-56
    "C191023": 0.0,     # 1N5819WS SOD-323
    "C726899": 0.0,     # SMF10A SOD-123F
    "C2290": 0.0,       # KT-0603W
    "C2286": 0.0,       # KT-0603R
    "C20885029": 0.0,   # T201640MFBDE2X 2016-4P
    "C127629": 0.0,     # RFANT3216120A5T 1206
    "C85364": 180.0,    # SRV05-4-P-T7 SOT-23-6 (matches USBLC6 180 deg offset)
    "C2843970": 0.0,    # GT-USB-7051A vertical USB-C
}


def _patch_variants_build(use_compact_inductor: bool) -> None:
    """Install the audited production builder inside the current Python process."""
    if str(PARETO_DIR) not in sys.path:
        sys.path.insert(0, str(PARETO_DIR))
    import variants

    if getattr(variants, "_orig_build_variant", None) is None:
        variants._orig_build_variant = variants.build_variant

    def _patched(name: str):
        if name == "qfn_s3_ssr_usbc_vert_4l_prod":
            return build_usbc_vert_prod_design(
                use_compact_inductor=use_compact_inductor,
                _raw_builder=variants._orig_build_variant,
            )
        return variants._orig_build_variant(name)

    variants.build_variant = _patched


def build_usbc_vert_prod_design(
    use_compact_inductor: bool = False,
    _raw_builder=None,
):
    """Build DesignData for ``qfn_s3_ssr_usbc_vert_4l`` with all 19 BOM & electrical fixes."""
    if str(PARETO_DIR) not in sys.path:
        sys.path.insert(0, str(PARETO_DIR))
    import variants

    base_fn = _raw_builder or getattr(variants, "_orig_build_variant", None) or variants.build_variant
    base = base_fn("qfn_s3_ssr_usbc_vert_4l")
    comps = {k: tuple(v) for k, v in base.components.items()}
    nets = {k: list(v) for k, v in base.nets.items()}
    nc = list(base.nc)
    dnp = set(base.dnp)

    def _swap(ref: str, value: str, lib: str, fp_name: str, lcsc: str, jlc_class: str, desc: str | None = None):
        old = comps[ref]
        pins = variants._pin_set(lib, fp_name)
        comps[ref] = (
            value,
            lib,
            fp_name,
            lcsc,
            jlc_class,
            old[5],
            desc if desc is not None else old[6],
            pins,
        )

    # 1. K1 (Form-B NC PhotoMOS): real SOP-4 package matching C19188667
    _swap("K1", "GAQY414S", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C19188667", "Extended", "Form-B NC PhotoMOS")
    # 2. K2 (Form-A NO PhotoMOS): real Form-A GAQY221S (C7435105, 2 ohm)
    _swap("K2", "GAQY221S", "Package_SO", "SOP-4_3.8x4.1mm_P2.54mm", "C7435105", "Extended", "Form-A NO PhotoMOS")

    # 3. Restore U6 74LVC2G08 hardware safety interlock + add 220R Basic 0402 LED limiting resistors
    pins_0402 = variants._pin_set("Resistor_SMD", "R_0402_1005Metric")
    comps["R_K1"] = ("220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", 0.002, "K1 LED limit", pins_0402)
    comps["R_K2"] = ("220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", 0.002, "K2 LED limit", pins_0402)

    nets["RELAY_CMD"] = [m for m in nets["RELAY_CMD"] if m != ("K1", "1")]
    nets.setdefault("RELAY_GATE", [])
    nets["RELAY_GATE"].append(("R_K1", "1"))
    nets["K1_LED_A"] = [("R_K1", "2"), ("K1", "1")]

    nets["TX_ENABLE"] = [m for m in nets["TX_ENABLE"] if m != ("K2", "1")]
    nets.setdefault("TX_GATE", [])
    nets["TX_GATE"].append(("R_K2", "1"))
    nets["K2_LED_A"] = [("R_K2", "2"), ("K2", "1")]

    # 4. U4 TPS3700DDCR in true SOT-23-6 package (C33002)
    _swap("U4", "TPS3700DDCR", "Package_TO_SOT_SMD", "SOT-23-6", "C33002", "Extended", "Window supervisor")

    # 5. D1 1N5819WS in true SOD-323 package (C191023, Basic)
    _swap("D1", "1N5819WS", "Diode_SMD", "D_SOD-323", "C191023", "Basic", "Reverse polarity Schottky")

    # 6. D3 SMF10A in true SOD-123F package (C726899, Extended)
    _swap("D3", "SMF10A", "Diode_SMD", "D_SOD-123F", "C726899", "Extended", "10V TVS clamp")

    # 7. F1 0603L075/12AR 12V 750mA hold PTC (C19193028, Extended)
    _swap("F1", "0603L075/12AR", "Fuse", "Fuse_0603_1608Metric", "C19193028", "Extended", "12V 750mA 0603 PTC")

    # 8. L1 2.2uH Buck inductor (default TreddyI FTC303020D 6A; compact 2016 fallback C97005)
    if not use_compact_inductor:
        _swap("L1", "2.2uH FTC303020D", "Inductor_SMD", "L_Changjiang_FTC303020D", "C7423318", "Extended", "2.2uH 6A Isat buck")
    else:
        _swap("L1", "WPN201610H2R2MT", "Inductor_SMD", "L_0805_2012Metric", "C97005", "Extended", "2.2uH 2.15A Isat buck")

    # 9. X1 40MHz 2016 +/-10ppm 12pF crystal (C20885029, Extended)
    _swap("X1", "T201640MFBDE2X", "Crystal", "Crystal_SMD_2016-4Pin_2.0x1.6mm", "C20885029", "Extended", "40MHz 12pF 2016 XTAL")

    # 10. J4 2.4GHz 3216 ceramic chip antenna (C127629, Extended)
    _swap("J4", "RFANT3216120A5T", "RF_Antenna", "Johanson_2450AT18x100", "C127629", "Extended", "2.4GHz ceramic chip antenna")

    # 11. L2 2.7nH 0402 RF match inductor (C27123, Extended)
    _swap("L2", "2.7nH SDCL1005", "Inductor_SMD", "L_0402_1005Metric", "C27123", "Extended", "2.7nH 0402 RF match")

    # 12. LED1 / LED2 KT-0603W (C2290, Basic) and KT-0603R (C2286, Basic)
    _swap("LED1", "KT-0603W", "LED_SMD", "LED_0603_1608Metric", "C2290", "Basic", "Status LED white 0603")
    _swap("LED2", "KT-0603R", "LED_SMD", "LED_0603_1608Metric", "C2286", "Basic", "Power LED red 0603")

    # 13. R17 150k Preferred (C25755) + R19 255k Extended (C270623) exact TreddyI supervisor divider
    _swap("R17", "150k", "Resistor_SMD", "R_0402_1005Metric", "C25755", "Preferred", "UV_SENSE divider top")
    _swap("R19", "255k", "Resistor_SMD", "R_0402_1005Metric", "C270623", "Extended", "OV_SENSE divider top")

    # 14. J3 Vertical USB-C (verified GT-USB-7051A, C2843970)
    _swap("J3", "GT-USB-7051A", "Connector_USB", "USB_C_Receptacle_G-Switch_GT-USB-7051x", "C2843970", "Extended", "Vertical top-entry USB-C")

    # 15. U3 USB ESD array -> SRV05-4-P-T7 (C85364, Preferred, SOT-23-6)
    _swap("U3", "SRV05-4-P-T7", "Package_TO_SOT_SMD", "SOT-23-6", "C85364", "Preferred", "USB ESD array Pref")

    # 16. U6 Dual AND gate -> 74LVC2G08DC,125 (C456135, Extended, VSSOP-8)
    _swap("U6", "74LVC2G08DC,125", "Package_SO", "VSSOP-8_2.3x2mm_P0.5mm", "C456135", "Extended", "Hardware interlock Dual AND")

    # 17-24. Shared QFN-S3 official pinout, VDD_SPI/RF/decoupling, TreddyI buck MLCCs,
    # Q2->AO3400A merge, USB D+/D- pins 25/26, and RELAY_PULSE liveness charge pump -> SSR_RTN.
    assert ("U6", "7") in nets["RELAY_GATE"] and ("R_K1", "1") in nets["RELAY_GATE"]
    assert ("R_K1", "2") in nets["K1_LED_A"] and ("K1", "1") in nets["K1_LED_A"]
    assert ("U6", "3") in nets["TX_GATE"] and ("R_K2", "1") in nets["TX_GATE"]
    assert ("R_K2", "2") in nets["K2_LED_A"] and ("K2", "1") in nets["K2_LED_A"]

    clusters = {k: list(v) for k, v in base.clusters.items()}
    clusters.setdefault("W-RLY", [])
    for ref in ("R_K1", "R_K2"):
        if ref not in clusters["W-RLY"]:
            clusters["W-RLY"].append(ref)

    import qfn_s3_prod_common as qc

    qc.apply_qfn_s3_electrical_fixes(comps, nets, nc, dnp, clusters, has_usbc=True)
    design = variants.DesignData(
        spec=base.spec,
        components=comps,
        nets=nets,
        nc=nc,
        dnp=dnp,
        tp_refs=list(base.tp_refs),
        clusters=clusters,
    )
    qc.verify_qfn_s3_electrical_audit(design, has_usbc=True)
    return design


def verify_bom_live(use_compact_inductor: bool = False) -> dict:
    """Query JLCPCB catalog API for every LCSC part in the production BOM and assert stock >= 100."""
    sys.path.insert(0, str(PARETO_DIR))
    import catalog_probe as cp
    import qfn_s3_prod_common as qc

    design = build_usbc_vert_prod_design(use_compact_inductor=use_compact_inductor)
    elec_audit = qc.verify_qfn_s3_electrical_audit(design, has_usbc=True)
    PROD_DIR.mkdir(parents=True, exist_ok=True)
    ELECTRICAL_AUDIT_JSON.write_text(json.dumps(elec_audit, indent=2) + "\n", encoding="utf-8")
    print(
        f"Electrical audit PASS: VDD_SPI isolated, {len(elec_audit['firmware_gpio_matches'])} GPIOs matched pins.rs, "
        f"CIN={elec_audit['buck_mlcc_bias']['vin']['nominal_uf']}uF, COUT={elec_audit['buck_mlcc_bias']['cout']['nominal_uf']}uF "
        f"(worst {elec_audit['buck_mlcc_bias']['cout']['worst_uf']}uF)"
    )
    groups: dict[str, dict] = {}
    for ref, comp in sorted(design.components.items()):
        lcsc = comp[3]
        if ref in design.dnp or not lcsc or comp[4] == "none":
            continue
        g = groups.setdefault(
            lcsc,
            {
                "lcsc": lcsc,
                "refs": [],
                "value": comp[0],
                "footprint": comp[2],
                "declared_class": comp[4],
            },
        )
        g["refs"].append(ref)

    rows_out: list[dict] = []
    errors: list[str] = []
    for lcsc, g in sorted(groups.items()):
        hits = cp.query(lcsc, 5)
        match = next((h for h in hits if h.get("componentCode") == lcsc), None)
        if match is None:
            errors.append(f"{lcsc} ({','.join(g['refs'])}) NOT FOUND on JLCPCB")
            continue
        s = cp.summarize(match)
        if s["stock"] < 100:
            errors.append(f"{lcsc} ({','.join(g['refs'])}) low stock={s['stock']} < 100")
        rows_out.append({**g, **s})

    summary = {
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_components": len(design.components),
        "dnp_refs": sorted(design.dnp),
        "assembled_parts": sum(len(g["refs"]) for g in groups.values()),
        "unique_bom_lines": len(groups),
        "extended_lines": sum(1 for r in rows_out if r["feeder_class"] == "Extended"),
        "preferred_lines": sum(1 for r in rows_out if r["feeder_class"] == "Preferred"),
        "basic_lines": sum(1 for r in rows_out if r["feeder_class"] == "Basic"),
        "errors": errors,
        "parts": rows_out,
    }
    PROD_DIR.mkdir(parents=True, exist_ok=True)
    BOM_AUDIT_JSON.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    for r in rows_out:
        print(
            f"  {r['lcsc']:10s} {r['feeder_class']:9s} stk={r['stock']:8d} "
            f"${r['unit_price_q5'] or 0:6.4f} pkg={r['package']:16s} | "
            f"fp={r['footprint']:36s} | {','.join(r['refs'])}"
        )
    print(
        f"BOM audit summary: assembled={summary['assembled_parts']}, unique={summary['unique_bom_lines']}, "
        f"ext={summary['extended_lines']}, pref={summary['preferred_lines']}, basic={summary['basic_lines']}, "
        f"dnp={summary['dnp_refs']}, errors={len(errors)}"
    )
    if errors:
        raise RuntimeError("BOM audit failed: " + "; ".join(errors))
    return summary


def _sa_worker_prod(args):
    args_core, use_compact = args
    _patch_variants_build(use_compact)
    import sa_placer

    return sa_placer.run_sa_single(*args_core)


def _oracle_worker_prod(args):
    args_core, use_compact = args
    _patch_variants_build(use_compact)
    import oracle

    vname, board_l, board_w, passes, timeout, threads, pl, cand_idx, cand_out, max_att = args_core
    res = oracle.evaluate(
        vname,
        board_l,
        board_w,
        out_dir=cand_out,
        passes=passes,
        timeout=timeout,
        threads=threads,
        place_res=pl,
        max_attempts=max_att,
    )
    return cand_idx, asdict(res)


def _search_prod_board(
    board_l: float,
    board_w: float,
    use_compact_inductor: bool,
    out_dir: Path,
    restarts: int = 32,
    steps: int = 22000,
    top_k: int = 10,
    workers: int = 12,
) -> dict:
    """Run two-tier SA + parallel fast-fail Oracle funnel for our custom prod DesignData."""
    _patch_variants_build(use_compact_inductor)
    import oracle
    import sa_placer

    t_all = time.monotonic()
    mode_cycle = ("warm", "cluster", "random")
    param_cycle = ((1.0, 1.0), (1.0, 0.8), (1.5, 1.15))
    sa_tasks = [
        (
            (
                "qfn_s3_ssr_usbc_vert_4l_prod",
                board_l,
                board_w,
                1000 + r,
                steps,
                *param_cycle[(r // 3) % len(param_cycle)],
                mode_cycle[r % len(mode_cycle)],
            ),
            use_compact_inductor,
        )
        for r in range(restarts)
    ]

    ctx = mp.get_context("spawn")
    sa_results = []
    with ProcessPoolExecutor(max_workers=min(workers, max(1, restarts)), mp_context=ctx) as pool:
        for res in pool.map(_sa_worker_prod, sa_tasks):
            sa_results.append(res)

    t_sa = round(time.monotonic() - t_all, 2)
    legal = [r for r in sa_results if r[0].ok]
    print(
        f"[SA usbc_vert L={board_l:.1f} W={board_w:.1f} compact_L1={use_compact_inductor}] "
        f"legal={len(legal)}/{restarts} in {t_sa}s",
        flush=True,
    )
    if not legal:
        return {"status": "FAIL_PLACE", "board_l": board_l, "board_w": board_w, "legal": 0}

    diverse = sa_placer._select_diverse(legal, top_k=top_k)
    screen_workers = min(4, len(diverse), max(1, workers))
    screen_outs = []

    with tempfile.TemporaryDirectory(prefix="usbc_vert_prod_screen_") as td:
        screen_tmp = Path(td)
        screen_tasks = [
            (
                ("qfn_s3_ssr_usbc_vert_4l_prod", board_l, board_w, 10, 160, 2, pl, idx, screen_tmp / f"cand_{idx}", 1),
                use_compact_inductor,
            )
            for idx, (pl, _met) in enumerate(diverse)
        ]
        with ProcessPoolExecutor(max_workers=screen_workers, mp_context=ctx) as pool:
            futs = [pool.submit(_oracle_worker_prod, t) for t in screen_tasks]
            for fut in as_completed(futs):
                cand_res = fut.result()
                screen_outs.append(cand_res)
                print(
                    f"  screen cand {cand_res[0]}: {cand_res[1]['status']} "
                    f"unr={cand_res[1]['unrouted_nets'][:3]} drc={cand_res[1]['drc_violations']}",
                    flush=True,
                )
                if cand_res[1]["status"] == "PASS":
                    for f in futs:
                        f.cancel()
                    break

        def _rank(item):
            ci, r = item
            st = r["status"]
            if st == "PASS":
                return (0, 0, diverse[ci][1].energy)
            if st == "FAIL_DRC":
                return (1, int(r["drc_violations"]) + int(r["drc_unconnected"]), diverse[ci][1].energy)
            if st == "FAIL_ROUTE":
                unr = r["unrouted_nets"]
                has_no_out = any(str(u).startswith("autorouter_no_output") for u in unr)
                return (3 if has_no_out else 2, len(unr), diverse[ci][1].energy)
            return (4, 999, diverse[ci][1].energy)

        screen_outs.sort(key=_rank)
        top_ci, top_sr = screen_outs[0]
        if top_sr["status"] == "PASS":
            final_res = dict(top_sr)
            pl, _ = diverse[top_ci]
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            shutil.copytree(screen_tmp / f"cand_{top_ci}", out_dir)
            final_res["board_path"] = str(out_dir / "board.kicad_pcb")
            final_res["use_compact_inductor"] = use_compact_inductor
            (out_dir / "result.json").write_text(json.dumps(final_res, indent=2) + "\n", encoding="utf-8")
            sa_placer.save_placement(pl, out_dir / "placement.json")
            return final_res

        for ci, _sr in screen_outs[: min(3, len(screen_outs))]:
            pl, _ = diverse[ci]
            r = asdict(
                oracle.evaluate(
                    "qfn_s3_ssr_usbc_vert_4l_prod",
                    board_l,
                    board_w,
                    out_dir=out_dir,
                    passes=20,
                    timeout=260,
                    threads=2,
                    place_res=pl,
                    max_attempts=2,
                )
            )
            if r["status"] == "PASS":
                r["use_compact_inductor"] = use_compact_inductor
                (out_dir / "result.json").write_text(json.dumps(r, indent=2) + "\n", encoding="utf-8")
                sa_placer.save_placement(pl, out_dir / "placement.json")
                return r
        return screen_outs[0][1]


def build_and_verify() -> dict:
    """Place, route, DRC-verify, thermal-verify, and export fab for usbc_vert_40x26_prod."""
    attempts = [
        (44.0, 26.0, False),  # Target: FTC303020D 6A inductor at 44x26
        (46.0, 26.0, False),  # Fallback 1: FTC303020D 6A inductor at 46x26
        (48.0, 26.0, False),  # Fallback 2: FTC303020D 6A inductor at 48x26
        (50.0, 26.0, False),  # Fallback 3: FTC303020D 6A inductor at 50x26
        (52.0, 26.0, False),  # Fallback 4: FTC303020D 6A inductor at 52x26
    ]
    winner: dict | None = None
    for bl, bw, compact_l1 in attempts:
        res = _search_prod_board(bl, bw, compact_l1, PROD_DIR)
        if res.get("status") == "PASS":
            winner = res
            break
    if winner is None:
        raise RuntimeError("All placement/routing attempts failed for usbc_vert prod board")

    _finalize_winner_board(winner)
    return winner


def _finalize_winner_board(winner: dict | None = None) -> dict:
    """Attach J3 3D model safely (preserving .kicad_pro/.kicad_dru), verify fresh DRC, audit, and export fab."""
    if winner is None:
        winner = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
        if winner.get("status") != "PASS":
            raise RuntimeError(f"Cannot finalize non-PASS result.json: {winner.get('status')}")

    import qfn_s3_prod_common as qc

    use_compact = bool(winner.get("use_compact_inductor", False))
    design = build_usbc_vert_prod_design(use_compact_inductor=use_compact)
    elec_audit = qc.verify_qfn_s3_electrical_audit(design, has_usbc=True)
    ELECTRICAL_AUDIT_JSON.write_text(json.dumps(elec_audit, indent=2) + "\n", encoding="utf-8")

    board_path = PROD_DIR / "board.kicad_pcb"
    # Ensure oracle's exact 4L JLC project & DRC rules are intact before & after attaching 3D model
    _patch_variants_build(use_compact)
    import oracle
    import sa_placer

    pl = sa_placer.load_placement(PROD_DIR / "placement.json")
    rb = oracle.OracleBoard(design, pl, PROD_DIR)
    rb.write_project(board_path.with_suffix(".kicad_pro"), margin=0.0)
    rb.write_rules(board_path.with_suffix(".kicad_dru"))

    step_dst_dir = PROD_DIR / "3d"
    step_dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TREDDY_I_STEP, step_dst_dir / "MJ56881-B011.step")
    _attach_j3_wrl(board_path)

    FAB_DIR.mkdir(parents=True, exist_ok=True)
    drc_json = FAB_DIR / "drc.json"
    subprocess.run(
        [
            "kicad-cli", "pcb", "drc", "--refill-zones", "--format", "json",
            "--severity-all", "--output", str(drc_json), str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=120,
    )
    drc_rep = json.loads(drc_json.read_text(encoding="utf-8"))
    n_viol = len(drc_rep.get("violations", []))
    n_unconn = len(drc_rep.get("unconnected_items", []))
    if n_viol != 0 or n_unconn != 0:
        raise RuntimeError(f"Fresh DRC failed: violations={n_viol}, unconnected={n_unconn}")
    print("Fresh kicad-cli DRC (--refill-zones --severity-all): 0 violations, 0 unconnected")

    export_prod_fab(use_compact_inductor=use_compact)
    return winner


def export_prod_fab(use_compact_inductor: bool = False) -> dict:
    """Export Gerbers zip, BOM.csv, and CPL.csv under PROD_DIR/fab/."""
    import pcbnew
    from pcbnew import ToMM

    sys.path.insert(0, str(PARETO_DIR))
    import live_quote as lq

    sys.path.insert(0, str(REPO_ROOT / "hardware" / "rev-i" / "tools"))
    import design as tre_i_design  # noqa: E402

    design = build_usbc_vert_prod_design(use_compact_inductor=use_compact_inductor)
    spec = design.spec
    board_path = PROD_DIR / "board.kicad_pcb"
    FAB_DIR.mkdir(parents=True, exist_ok=True)
    stage = FAB_DIR / "_gerbers_stage"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)

    layers = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu", "F.Mask", "B.Mask", "F.Paste", "B.Paste", "F.Silkscreen", "B.Silkscreen", "Edge.Cuts"]
    subprocess.run(
        [
            "kicad-cli", "pcb", "export", "gerbers", "--output", str(stage),
            "--layers", ",".join(layers), "--precision", "6", "--no-x2",
            "--subtract-soldermask", "--check-zones", str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=180,
    )
    subprocess.run(
        [
            "kicad-cli", "pcb", "export", "drill", "--output", str(stage),
            "--format", "excellon", "--drill-origin", "absolute",
            "--excellon-zeros-format", "decimal", "--excellon-oval-format", "route",
            "--excellon-units", "mm", str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=180,
    )
    for gjob in stage.glob("*.gbrjob"):
        gjob.unlink()
    lq._normalize_gerbers(stage)

    gerbers_zip = FAB_DIR / "usbc_vert_40x26_prod-gerbers.zip"
    with zipfile.ZipFile(gerbers_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for member in sorted(stage.iterdir()):
            if not member.is_file():
                continue
            info = zipfile.ZipInfo(member.name, date_time=ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zf.writestr(info, member.read_bytes(), zipfile.ZIP_DEFLATED, 9)
    shutil.rmtree(stage, ignore_errors=True)

    groups: dict[str, list[tuple[str, tuple]]] = {}
    bom_refs: set[str] = set()
    for ref, comp in sorted(design.components.items()):
        if ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        groups.setdefault(comp[3], []).append((ref, comp))
        bom_refs.add(ref)

    bom_buf = io.StringIO(newline="")
    bw = csv.writer(bom_buf, lineterminator="\n")
    bw.writerow(BOM_HEADER)
    for lcsc, members in groups.items():
        first = members[0][1]
        comment = max((m[1][0] for m in members), key=lambda v: (len(v), v))
        refs = [m[0] for m in members]
        bw.writerow([comment, ",".join(refs), first[2], lcsc, first[4], len(refs)])
    bom_csv = FAB_DIR / "BOM.csv"
    bom_csv.write_text(bom_buf.getvalue(), encoding="utf-8")

    rot_offsets = {**dict(tre_i_design.JLC_ROTATION_OFFSET_DEG), **PROD_ROTATION_OFFSET_DEG}
    pos_offsets = dict(tre_i_design.JLC_POSITION_OFFSET_MM)
    board = pcbnew.LoadBoard(str(board_path))
    cpl_rows = []
    cpl_refs: set[str] = set()
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        comp = design.components.get(ref)
        if comp is None or ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        lcsc = comp[3]
        x = ToMM(fp.GetPosition().x)
        y = ToMM(fp.GetPosition().y)
        rot = fp.GetOrientationDegrees()
        side = "B" if fp.GetLayer() == pcbnew.B_Cu else "F"
        dx, dy = pos_offsets.get(lcsc, (0.0, 0.0))
        if dx or dy:
            ang_r = math.radians(rot % 360 if side == "F" else (180 - rot) % 360)
            ox = dx * math.cos(ang_r) + dy * math.sin(ang_r)
            oy = -dx * math.sin(ang_r) + dy * math.cos(ang_r)
            x += ox if side == "F" else -ox
            y += oy
        angle = ((rot % 360 if side == "F" else (180 - rot) % 360) + rot_offsets.get(lcsc, 0)) % 360
        cpl_rows.append((ref, comp[0], comp[2], f"{x:.3f}mm", f"{-y:.3f}mm", f"{angle:.0f}", "Top" if side == "F" else "Bottom"))
        cpl_refs.add(ref)

    if bom_refs != cpl_refs:
        raise RuntimeError(f"BOM/CPL ref mismatch: bom-cpl={bom_refs - cpl_refs}, cpl-bom={cpl_refs - bom_refs}")

    cpl_rows.sort(key=lambda r: r[0])
    cpl_buf = io.StringIO(newline="")
    cw = csv.writer(cpl_buf, lineterminator="\n")
    cw.writerow(CPL_HEADER)
    cw.writerows(cpl_rows)
    cpl_csv = FAB_DIR / "CPL.csv"
    cpl_csv.write_text(cpl_buf.getvalue(), encoding="utf-8")

    print(f"Exported fab package: {gerbers_zip.name}, BOM.csv ({len(groups)} lines), CPL.csv ({len(cpl_rows)} parts)")
    return {
        "gerbers_zip": str(gerbers_zip),
        "bom_csv": str(bom_csv),
        "cpl_csv": str(cpl_csv),
        "layers": spec.copper_layers,
        "thickness_mm": spec.thickness_mm,
        "finish": "LeadFree HASL",
        "pcb_color": spec.pcb_color,
        "pofv": spec.pofv,
        "sides": spec.sides,
        "bom_lines": len(groups),
        "cpl_parts": len(cpl_rows),
    }


def _write_gt_usb_7051a_wrl(wrl_path: Path) -> None:
    """Write a faithful GT-USB-7051A vertical USB-C VRML 2.0 3D model (1 VRML unit = 2.54 mm)."""
    U = 1.0 / 2.54

    def _stadium_ring_verts(rx_s: float, ry_r: float, z0: float, z1: float, n_arc: int = 16) -> list[tuple[float, float]]:
        pts: list[tuple[float, float]] = []
        # Right semicircle (+x centered at +rx_s)
        for i in range(n_arc + 1):
            a = -math.pi / 2 + math.pi * i / n_arc
            pts.append((rx_s + ry_r * math.cos(a), ry_r * math.sin(a)))
        # Left semicircle (-x centered at -rx_s)
        for i in range(n_arc + 1):
            a = math.pi / 2 + math.pi * i / n_arc
            pts.append((-rx_s + ry_r * math.cos(a), ry_r * math.sin(a)))
        return pts

    def _extrude_hollow_stadium(rx_o: float, ry_o: float, wall: float, z0: float, z1: float, color: tuple[float, float, float], shin: float = 0.6) -> str:
        outer = _stadium_ring_verts(rx_o - ry_o, ry_o, z0, z1, 14)
        inner = _stadium_ring_verts(rx_o - ry_o, max(0.2, ry_o - wall), z0, z1, 14)
        n = len(outer)
        coords: list[tuple[float, float, float]] = []
        # 0..n-1 outer bottom, n..2n-1 outer top, 2n..3n-1 inner bottom, 3n..4n-1 inner top
        for z in (z0, z1):
            for x, y in outer:
                coords.append((x * U, y * U, z * U))
        for z in (z0, z1):
            for x, y in inner:
                coords.append((x * U, y * U, z * U))
        faces: list[tuple[int, ...]] = []
        for i in range(n):
            j = (i + 1) % n
            # Outer wall
            faces.append((i, j, n + j, n + i))
            # Inner cavity wall (reversed winding)
            faces.append((2 * n + j, 2 * n + i, 3 * n + i, 3 * n + j))
            # Top rim
            faces.append((n + i, n + j, 3 * n + j, 3 * n + i))
            # Bottom rim
            faces.append((j, i, 2 * n + i, 2 * n + j))
        c_str = ", ".join(f"{x:.4f} {y:.4f} {z:.4f}" for x, y, z in coords)
        f_str = ", ".join(f"{a}, {b}, {c}, {d}, -1" for a, b, c, d in faces)
        return (
            "Shape {\n"
            f"  appearance Appearance {{ material Material {{ diffuseColor {color[0]:.2f} {color[1]:.2f} {color[2]:.2f} specularColor 0.6 0.6 0.6 shininess {shin:.2f} }} }}\n"
            "  geometry IndexedFaceSet {\n"
            "    solid FALSE\n"
            f"    coord Coordinate {{ point [ {c_str} ] }}\n"
            f"    coordIndex [ {f_str} ]\n"
            "  }\n"
            "}\n"
        )

    def _box(cx: float, cy: float, cz: float, sx: float, sy: float, sz: float, color: tuple[float, float, float], shin: float = 0.25) -> str:
        return (
            "Transform {\n"
            f"  translation {cx * U:.4f} {cy * U:.4f} {cz * U:.4f}\n"
            "  children [ Shape {\n"
            f"    appearance Appearance {{ material Material {{ diffuseColor {color[0]:.2f} {color[1]:.2f} {color[2]:.2f} specularColor 0.4 0.4 0.4 shininess {shin:.2f} }} }}\n"
            f"    geometry Box {{ size {sx * U:.4f} {sy * U:.4f} {sz * U:.4f} }}\n"
            "  } ]\n"
            "}\n"
        )

    parts = [
        "#VRML V2.0 utf8\n",
        # Outer brushed stainless oval USB-C shield (8.94 x 3.20 mm, z = 0.4..10.5 mm)
        _extrude_hollow_stadium(4.47, 1.60, 0.35, 0.40, 10.50, (0.72, 0.74, 0.77), 0.75),
        # Lower black LCP molding collar / base block (8.30 x 3.55 x 4.20 mm)
        _box(0.0, 0.0, 1.80, 8.20, 3.45, 3.20, (0.11, 0.11, 0.13), 0.18),
        # Internal USB-C receptacle floor inside cavity (dark LCP)
        _box(0.0, 0.0, 3.50, 7.60, 2.20, 1.20, (0.10, 0.10, 0.12), 0.15),
        # Central USB-C mating tongue (5.80 x 0.68 x 6.20 mm up to z=9.7 mm)
        _box(0.0, 0.0, 6.60, 5.80, 0.68, 6.20, (0.14, 0.14, 0.16), 0.20),
    ]
    # Gold contact strips on both faces of the tongue
    for k in range(8):
        px = -2.10 + k * 0.60
        parts.append(_box(px, 0.36, 7.20, 0.26, 0.06, 4.60, (0.88, 0.72, 0.25), 0.8))
        parts.append(_box(px, -0.36, 7.20, 0.26, 0.06, 4.60, (0.88, 0.72, 0.25), 0.8))
    # 4 through-hole shield solder legs at (+/-2.40, +/-2.15)
    for sx in (-2.40, 2.40):
        for sy in (-2.15, 2.15):
            parts.append(_box(sx, sy, 0.10, 0.55, 0.35, 2.40, (0.72, 0.74, 0.77), 0.7))

    wrl_path.parent.mkdir(parents=True, exist_ok=True)
    wrl_path.write_text("".join(parts), encoding="utf-8")


def _attach_j3_wrl(board_path: Path) -> None:
    """Attach local GT-USB-7051A.wrl to J3 so KiCad 10 renders the vertical USB-C body."""
    import pcbnew

    wrl_path = PROD_DIR / "3d" / "GT-USB-7051A.wrl"
    _write_gt_usb_7051a_wrl(wrl_path)
    board = pcbnew.LoadBoard(str(board_path))
    changed = False
    for fp in board.GetFootprints():
        if fp.GetReference() == "J3":
            models = fp.Models()
            target_uri = "${KIPRJMOD}/3d/GT-USB-7051A.wrl"
            if len(models) == 0:
                m = pcbnew.FP_3DMODEL()
                m.m_Filename = target_uri
                models.append(m)
                changed = True
            elif models[0].m_Filename != target_uri:
                models[0].m_Filename = target_uri
                changed = True
    if changed:
        pro_p = board_path.with_suffix(".kicad_pro")
        dru_p = board_path.with_suffix(".kicad_dru")
        pro_bak = pro_p.read_bytes() if pro_p.is_file() else None
        dru_bak = dru_p.read_bytes() if dru_p.is_file() else None
        pcbnew.SaveBoard(str(board_path), board)
        # pcbnew.SaveBoard resets .kicad_pro/.kicad_dru to KiCad defaults; restore oracle's JLC constraints.
        if pro_bak is not None:
            pro_p.write_bytes(pro_bak)
        if dru_bak is not None:
            dru_p.write_bytes(dru_bak)


def render_3d_views() -> dict[str, str]:
    """Render high-res KiCad 10 3D views for usbc_vert_40x26_prod."""
    board_path = PROD_DIR / "board.kicad_pcb"
    _attach_j3_wrl(board_path)
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

    views = [
        ("usbc_vert_40x26_top.png", ["--side", "top", "--zoom", "1.02", "--light-top", "0.88", "--light-side", "0.45", "--light-camera", "0.35"]),
        ("usbc_vert_40x26_bottom.png", ["--side", "bottom", "--zoom", "1.02", "--light-bottom", "0.88", "--light-side", "0.45", "--light-camera", "0.35"]),
        ("usbc_vert_40x26_iso_front.png", ["--side", "top", "--perspective", "--floor", "--rotate", "-48,0,32", "--zoom", "0.86", "--light-top", "0.82", "--light-side", "0.52", "--light-camera", "0.38"]),
        ("usbc_vert_40x26_iso_back.png", ["--side", "top", "--perspective", "--floor", "--rotate", "-48,0,-148", "--zoom", "0.86", "--light-top", "0.82", "--light-side", "0.52", "--light-camera", "0.38"]),
        ("usbc_vert_40x26_side.png", ["--side", "front", "--perspective", "--floor", "--rotate", "22,0,18", "--zoom", "0.84", "--light-top", "0.85", "--light-side", "0.58", "--light-camera", "0.42"]),
    ]

    rendered: dict[str, str] = {}
    for fname, extra_args in views:
        out_r = RENDERS_DIR / fname
        cmd = [
            "kicad-cli", "pcb", "render",
            "--quality", "high",
            "--use-board-stackup-colors",
            "--background", "opaque",
            "--width", "1600",
            "--height", "1100",
            *extra_args,
            "--output", str(out_r),
            str(board_path),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
        art_dst = ARTIFACT_DIR / fname
        shutil.copy2(out_r, art_dst)
        rendered[fname] = str(art_dst)
        print(f"Rendered {fname} -> {art_dst}")
    return rendered


def _render_scale_comparison(bl: float, bw: float) -> Path:
    """Create crisp 1:1 physical scale comparison PNG comparing TreddyI, pogo_38x26_prod, usbc_vert, and US Quarter."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    board_path = PROD_DIR / "board.kicad_pcb"
    with tempfile.TemporaryDirectory(prefix="usbc_vert_alpha_top_") as td:
        alpha_png = Path(td) / "top_alpha.png"
        subprocess.run(
            [
                "kicad-cli", "pcb", "render",
                "--quality", "high",
                "--use-board-stackup-colors",
                "--background", "transparent",
                "--width", "1800",
                "--height", "1200",
                "--side", "top",
                "--zoom", "1.0",
                "--light-top", "0.88",
                "--light-side", "0.45",
                "--light-camera", "0.35",
                "--output", str(alpha_png),
                str(board_path),
            ],
            check=True, capture_output=True, text=True, timeout=180,
        )
        im = Image.open(alpha_png).convert("RGBA")
    arr = np.asarray(im)
    ys, xs = np.where(arr[:, :, 3] > 200)
    crop = im.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))

    px_per_mm = 16.0
    margin_l, margin_t = 120, 95
    w_px = int(124 * px_per_mm)
    h_px = int(66 * px_per_mm)
    canvas = Image.new("RGB", (w_px, h_px), (15, 23, 42))
    draw = ImageDraw.Draw(canvas)

    f_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    f_bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 21)
    f_reg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 18)

    def px(xmm: float, ymm: float) -> tuple[int, int]:
        return (int(round(margin_l + xmm * px_per_mm)), int(round(margin_t + ymm * px_per_mm)))

    draw.text(
        (w_px // 2, 34),
        "True 1:1 Physical Scale Comparison — Inline RJ45s + Vertical USB-C",
        fill=(248, 250, 252), font=f_title, anchor="mm",
    )

    # Row 1: TreddyI baseline (75.0 x 22.0 mm + 1.4mm RJ45 overhangs)
    ti_x0, ti_y0, ti_l, ti_w = 2.0, 2.0, 75.0, 22.0
    for jx0 in (ti_x0 - 1.4, ti_x0 + ti_l - 13.3 + 1.4):
        draw.rectangle([px(jx0, ti_y0 + 3.3), px(jx0 + 13.3, ti_y0 + 3.3 + 15.4)], fill=(51, 65, 85), outline=(148, 163, 184), width=2)
    draw.rectangle([px(ti_x0, ti_y0), px(ti_x0 + ti_l, ti_y0 + ti_w)], fill=(20, 83, 45), outline=(74, 222, 128), width=3)
    draw.multiline_text(
        px(ti_x0 + ti_l / 2.0, ti_y0 + ti_w / 2.0),
        "TreddyI Baseline (Rev I): 75.0 x 22.0 mm (1,650 mm^2)\nESP32-S3-MINI-1U + Mechanical Relay + Horizontal USB-C",
        fill=(248, 250, 252), font=f_bold, anchor="mm", align="center", spacing=8,
    )

    # Row 2: usbc_vert_40x26_prod with real 1:1 transparent-alpha top render + dynamic Pogo reference
    uv_x0, uv_y0 = 2.0, 29.0
    full_l = bl + 2.8
    crop_resized = crop.resize((int(round(full_l * px_per_mm)), int(round(bw * px_per_mm))), Image.Resampling.LANCZOS)
    canvas.paste(crop_resized, px(uv_x0 - 1.4, uv_y0), mask=crop_resized)
    draw.rectangle([px(uv_x0, uv_y0), px(uv_x0 + bl, uv_y0 + bw)], outline=(56, 189, 248), width=3)
    pogo_res_path = PARETO_DIR / "results" / "pogo_38x26_prod" / "result.json"
    pogo_l = float(json.loads(pogo_res_path.read_text(encoding="utf-8")).get("board_l", 40.0)) if pogo_res_path.is_file() else 40.0
    x_pogo = uv_x0 + pogo_l
    delta_pogo = bl - pogo_l
    draw.line([px(x_pogo, uv_y0), px(x_pogo, uv_y0 + bw)], fill=(251, 191, 36), width=3)
    draw.text((px(x_pogo, uv_y0)[0], px(x_pogo, uv_y0)[1] - 10), f"Pogo {pogo_l:.1f}mm (+{delta_pogo:.1f}mm for USB-C)", fill=(251, 191, 36), font=f_reg, anchor="mb")

    draw.multiline_text(
        px(uv_x0 + full_l + 3.0, uv_y0 + bw * 0.48),
        f"usbc_vert_40x26_prod (4L Economic Top-Only)\n"
        f"PCB: {bl:.1f} x {bw:.1f} mm ({bl * bw:.0f} mm^2)\n"
        f"{75.0 - bl:.1f} mm shorter ({100.0 * (1.0 - bl / 75.0):.1f}% vs TreddyI) | +{delta_pogo:.1f} mm vs Pogo\n"
        f"{1650.0 - bl * bw:.0f} mm^2 smaller ({100.0 * (1.0 - bl * bw / 1650.0):.1f}% area reduction)",
        fill=(224, 242, 254), font=f_bold, anchor="lm", spacing=10,
    )

    # US Quarter circle at exact 1:1 (24.26 mm diameter)
    q_cx, q_cy, q_r = 96.0, 13.0, 24.26 / 2.0
    draw.ellipse([px(q_cx - q_r, q_cy - q_r), px(q_cx + q_r, q_cy + q_r)], fill=(71, 85, 105), outline=(203, 213, 225), width=3)
    draw.multiline_text(
        px(q_cx, q_cy),
        "US Quarter\n24.26 mm dia\n(1:1 scale)",
        fill=(248, 250, 252), font=f_reg, anchor="mm", align="center", spacing=6,
    )

    # 10.0 mm scale bar
    sb0 = px(2.0, 57.5)
    sb1 = px(12.0, 57.5)
    draw.line([sb0, sb1], fill=(250, 204, 21), width=5)
    draw.text((sb1[0] + 12, sb1[1]), "10.0 mm (1:1 scale)", fill=(250, 204, 21), font=f_reg, anchor="lm")

    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    out_local = RENDERS_DIR / "usbc_vert_40x26_scale_compare.png"
    out_art = ARTIFACT_DIR / "usbc_vert_40x26_scale_compare.png"
    canvas.save(out_local)
    shutil.copy2(out_local, out_art)
    return out_art


async def _run_live_quote_async() -> dict:
    sys.path.insert(0, str(PARETO_DIR))
    sys.path.insert(0, str(REPO_ROOT / "hardware" / "rev-e" / "tools"))
    import econ_probe as ep
    import jlc_quote as jq

    res_meta = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
    gerbers_zip = FAB_DIR / "usbc_vert_40x26_prod-gerbers.zip"
    bom_csv = FAB_DIR / "BOM.csv"
    cpl_csv = FAB_DIR / "CPL.csv"
    if not (gerbers_zip.is_file() and bom_csv.is_file() and cpl_csv.is_file()):
        raise FileNotFoundError(f"Missing fab files in {FAB_DIR}; run --build first")

    jq.UPLOAD_ALLOWED_DIRS = (FAB_DIR.resolve(),)
    result: dict = {
        "probed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "id": "usbc_vert_40x26_prod",
        "board_l": res_meta["board_l"],
        "board_w": res_meta["board_w"],
        "layers": res_meta["layers"],
        "pcba_type_requested": "Economic",
        "side": "Top Side",
        "qty": 5,
        "warnings": [],
    }
    gerbers = jq.load_upload(gerbers_zip, "gerbers")
    bom_up = jq.load_upload(bom_csv, "bom")
    cpl_up = jq.load_upload(cpl_csv, "cpl")

    async with await jq.open_browser(headed=False) as context:
        await ep.guard_network(context, PROD_DIR / "quote_requests.log", result)
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(90000)
        try:
            await page.goto(jq.JLC_QUOTE_URL, wait_until="load")
            await page.wait_for_timeout(3000)
            await ep.check_no_captcha_or_login(page)
            await page.wait_for_function(
                "() => Boolean(document.querySelector('input[type=file]') && document.body && document.body.innerText && (document.body.innerText.includes('Add gerber file') || document.body.innerText.includes('Re-Upload')))",
                timeout=45000,
            )
            await page.wait_for_timeout(1500)
            await ep.check_no_captcha_or_login(page)
            await ep.assert_cart_zero(page, "start", result)

            await page.locator("input[type=file]").first.set_input_files(gerbers.payload())
            await page.wait_for_function(
                "() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Detected 4 layer'))",
                timeout=120_000,
            )
            await page.wait_for_timeout(3500)

            await ep.option(page, "PCB Thickness", "1.6mm")
            await ep.option(page, "PCB Color", "Green")
            await ep.option(page, "Surface Finish", "LeadFree HASL")
            result["bare_board_charges"] = ep.charges_block(await jq.body_text(page))

            await jq.guarded_click(page, "div.switch-box")
            await page.wait_for_timeout(2500)
            await ep.handle_dialogs_stay_economic(page, result, "enable-pcba", allow_switch_to_standard=False)

            await jq.guarded_click(page, 'button:visible:text-is("Economic")')
            await page.wait_for_timeout(1800)
            await ep.handle_dialogs_stay_economic(page, result, "pcba-tier", allow_switch_to_standard=False)

            await jq.guarded_click(page, 'button:visible:text-is("Top Side")')
            await page.wait_for_timeout(1800)
            await ep.handle_dialogs_stay_economic(page, result, "pcba-side", allow_switch_to_standard=False)

            result["pcba_type_selected"] = await ep.selected(page, "PCBA Type")
            result["assembly_side_selected"] = await ep.selected(page, "Assembly Side")
            result["assembly_page_charges"] = ep.charges_block(await jq.body_text(page))
            print(f"[quote] Selected: PCBA={result['pcba_type_selected']} Side={result['assembly_side_selected']}", flush=True)

            await ep.go_to_bom_upload_and_process(page, result, bom_up, cpl_up)
            lcsc_map = jq.bom_lcsc_by_reference(bom_up.data)
            for _ in range(55):
                cand = None
                for r in await page.locator("tr:has(label.el-checkbox:not(.is-checked)):visible").element_handles():
                    cells = await r.evaluate("r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))")
                    info = ep.bom_row_info(cells)
                    if info:
                        cand = (r, info)
                        break
                if cand is None:
                    break
                r, info = cand
                wanted = {lcsc_map.get(ref) for ref in info["refs"]}
                if set(info["lcsc"]) != wanted or "No Part Selected" in info["detail"]:
                    raise jq.QuoteError(f"BOM mismatch on {info['refs']}: {info['lcsc']} vs {wanted} | {info['detail']}")
                cb = await r.query_selector("label.el-checkbox")
                await cb.click()
                await page.wait_for_timeout(1400)
                await ep.handle_dialogs_stay_economic(page, result, f"confirm-{info['refs'][0]}", allow_switch_to_standard=False)

            flat = " ".join((await jq.body_text(page)).split())
            m = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
            if m:
                result["parts_detected"], result["parts_confirmed"] = int(m.group(1)), int(m.group(2))
            print(f"[quote] BOM confirmed: {result.get('parts_confirmed')}/{result.get('parts_detected')}", flush=True)

            ep.require_no_blocked(result)
            await ep.next_step(page, result, "smt")
            await page.wait_for_timeout(3500)
            await ep.handle_dialogs_stay_economic(page, result, "bom-next", allow_switch_to_standard=False)
            await page.wait_for_selector("canvas", timeout=180_000)
            await page.wait_for_timeout(7000)
            if "offset from the PCB" in await jq.body_text(page):
                result["warnings"].append("JLC reports placements offset from the PCB")
                await jq.guarded_click(page, 'text="Cancel" >> visible=true')
                await page.wait_for_timeout(1500)
            await ep.handle_dialogs_stay_economic(page, result, "preview", allow_switch_to_standard=False)

            # Save unobstructed JLCPCB live 2D placement preview canvas
            preview_local = PROD_DIR / "jlc_placement_preview.png"
            preview_art = ARTIFACT_DIR / "usbc_vert_40x26_jlc_preview.png"
            canvas_loc = page.locator("canvas").first
            await page.evaluate(
                "() => { const c = document.querySelector('canvas'); if (c) c.scrollIntoView({block: 'center', inline: 'center'}); }"
            )
            await page.wait_for_timeout(1200)
            await canvas_loc.screenshot(path=str(preview_local))
            shutil.copy2(preview_local, preview_art)
            result["placement_preview_png"] = str(preview_art)
            print(f"[quote] Saved placement preview -> {preview_art}", flush=True)

            ep.require_no_blocked(result)
            await ep.next_step(page, result, "smt")
            await page.wait_for_timeout(2500)
            await ep.handle_dialogs_stay_economic(page, result, "preview-next", allow_switch_to_standard=False)
            await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=180_000)
            await jq.disable_ordering(page)
            await page.wait_for_timeout(3500)
            await jq.disable_ordering(page)

            text = await jq.body_text(page)
            result["charges"] = jq.parse_charges(text)
            result["price_drawer"] = ep.charges_block(text)
            jq.charge_warnings(result)
            await ep.assert_cart_zero(page, "end", result)
            ep.require_no_blocked(result)
            result["live_total_usd"] = float(result["charges"].get("Total Price", 0.0))
            result["safety"] = {
                "cart_always_zero": (result.get("cart_badge_start") == "0" and result.get("cart_badge_end") == "0"),
                "blocked_requests_total": len(result.get("blocked_requests", [])),
            }
            LIVE_QUOTE_JSON.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[quote] Live JLCPCB Total=${result['live_total_usd']:.2f} | Safety={result['safety']}", flush=True)
            return result
        finally:
            await context.unroute("**/*")


def main() -> int:
    ap = argparse.ArgumentParser(description="Build, quote, and 3D-render production usbc_vert 40x26 board")
    ap.add_argument("--verify-bom", action="store_true")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--finalize-only", action="store_true")
    ap.add_argument("--export-only", action="store_true")
    ap.add_argument("--render", action="store_true")
    ap.add_argument("--scale-only", action="store_true")
    ap.add_argument("--quote", action="store_true")
    args = ap.parse_args()

    if args.verify_bom:
        verify_bom_live(use_compact_inductor=False)
    if args.build:
        verify_bom_live(use_compact_inductor=False)
        build_and_verify()
    elif args.finalize_only:
        _finalize_winner_board()
    elif args.export_only:
        res_meta = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
        export_prod_fab(use_compact_inductor=bool(res_meta.get("use_compact_inductor", False)))
    if args.render:
        render_3d_views()
    if args.scale_only:
        res_meta = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
        scale_path = _render_scale_comparison(float(res_meta["board_l"]), float(res_meta["board_w"]))
        print(f"Rendered scale comparison -> {scale_path}")
    if args.quote:
        try:
            asyncio.run(_run_live_quote_async())
        except Exception as exc:
            print("LIVE QUOTE FAILED:", exc)
            traceback.print_exc()
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
