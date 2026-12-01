#!/usr/bin/env python3
"""Read-only live JLCPCB quote validator for the top 2 new qty=5 Pareto winners.

Run with Camoufox Python (spawns /usr/bin/python3 for KiCad Gerber/BOM/CPL export):
    /home/ssilver/development/camoufox-play/.venv/bin/python hardware/pareto/live_quote.py
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import zipfile
from datetime import datetime, timezone
from pathlib import Path

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
RESULTS_DIR = PARETO_DIR / "results"
OUT_JSON = PARETO_DIR / "live_quotes.json"
PCBNEW_PYTHON = "/usr/bin/python3"

ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
BOM_HEADER = ["Comment", "Designator", "Footprint", "LCSC Part #", "JLC class", "Qty"]
CPL_HEADER = ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]

TARGETS = [
    {
        "id": "qfn_s3_ssr_flush_W21.5_L66.0",
        "variant": "qfn_s3_ssr_flush",
        "board_l": 66.0,
        "board_w": 21.5,
        "pcba_type": "Economic",
        "side": "Top Side",
        "qty": 5,
        "allow_switch_to_standard": False,
    },
    {
        "id": "qfn_s3_ssr_6l_W16.2_L42.0",
        "variant": "qfn_s3_ssr_6l",
        "board_l": 42.0,
        "board_w": 16.2,
        "pcba_type": "Standard",
        "side": "Both Sides",
        "qty": 5,
        "allow_switch_to_standard": True,
    },
]


def _normalize_gerbers(stage: Path) -> None:
    for path in stage.iterdir():
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        text = re.sub(r"%TF\.CreationDate,[^*]*\*%", "%TF.CreationDate,1970-01-01T00:00:00+00:00*%", text)
        text = re.sub(r"(G04 #@! TF\.CreationDate,)[^*]*\*", r"\g<1>1970-01-01T00:00:00+00:00*", text)
        text = re.sub(r"(?m)^(G04 Created by KiCad .* date )[^\r\n*]+(\*)$", r"\g<1>1970-01-01 00:00:00\g<2>", text)
        text = re.sub(r"(?m)^(;\s*DRILL file KiCad .* date )[^\r\n]+$", r"\g<1>1970-01-01T00:00:00", text)
        path.write_text(text, encoding="utf-8")


def export_fab_one(result_dir: Path, out_dir: Path) -> dict:
    """Export Gerbers zip, BOM.csv, and CPL.csv from a saved result directory (needs KiCad Python)."""
    if str(PARETO_DIR) not in sys.path:
        sys.path.insert(0, str(PARETO_DIR))
    import pcbnew
    from pcbnew import ToMM
    import cost_model
    import variants

    sys.path.insert(0, str(REPO_ROOT / "hardware" / "TreddyI" / "tools"))
    import design as tre_i_design  # noqa: E402

    res_meta = json.loads((result_dir / "result.json").read_text(encoding="utf-8"))
    variant_name = res_meta["variant"]
    design = variants.build_variant(variant_name)
    spec = design.spec
    board_path = result_dir / "board.kicad_pcb"

    out_dir.mkdir(parents=True, exist_ok=True)
    stage = out_dir / "gerbers_stage"
    stage.mkdir(parents=True, exist_ok=True)

    layers = ["F.Cu", "In1.Cu", "In2.Cu"]
    if spec.copper_layers == 6:
        layers.extend(["In3.Cu", "In4.Cu"])
    layers.extend(["B.Cu", "F.Mask", "B.Mask", "F.Paste", "B.Paste", "F.Silkscreen", "B.Silkscreen", "Edge.Cuts"])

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
    _normalize_gerbers(stage)

    gerbers_zip = out_dir / f"{variant_name}-gerbers.zip"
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

    # BOM (one row per unique LCSC part)
    groups: dict[str, list[tuple[str, tuple]]] = {}
    for ref, comp in sorted(design.components.items()):
        if ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        groups.setdefault(comp[3], []).append((ref, comp))

    bom_buf = io.StringIO(newline="")
    bw = csv.writer(bom_buf, lineterminator="\n")
    bw.writerow(BOM_HEADER)
    for lcsc, members in groups.items():
        first = members[0][1]
        comment = max((m[1][0] for m in members), key=lambda v: (len(v), v))
        refs = [m[0] for m in members]
        bw.writerow([comment, ",".join(refs), first[2], lcsc, first[4], len(refs)])
    bom_csv = out_dir / "BOM.csv"
    bom_csv.write_text(bom_buf.getvalue(), encoding="utf-8")

    # CPL from routed board.kicad_pcb using JLCPCB coordinate/rotation conventions
    rot_offsets = dict(tre_i_design.JLC_ROTATION_OFFSET_DEG)
    pos_offsets = dict(tre_i_design.JLC_POSITION_OFFSET_MM)
    board = pcbnew.LoadBoard(str(board_path))
    cpl_rows = []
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

    cpl_rows.sort(key=lambda r: r[0])
    cpl_buf = io.StringIO(newline="")
    cw = csv.writer(cpl_buf, lineterminator="\n")
    cw.writerow(CPL_HEADER)
    cw.writerows(cpl_rows)
    cpl_csv = out_dir / "CPL.csv"
    cpl_csv.write_text(cpl_buf.getvalue(), encoding="utf-8")

    est = cost_model.estimate_cost(variant_name, res_meta["min_pass_length"], res_meta["width"], qty=5)
    return {
        "gerbers_zip": str(gerbers_zip),
        "bom_csv": str(bom_csv),
        "cpl_csv": str(cpl_csv),
        "layers": spec.copper_layers,
        "thickness_mm": spec.thickness_mm,
        "finish": "ENIG" if "ENIG" in spec.finish.upper() else "LeadFree HASL",
        "pcb_color": spec.pcb_color,
        "pofv": spec.pofv,
        "sides": spec.sides,
        "board_l": res_meta["min_pass_length"],
        "board_w": res_meta["width"],
        "model_estimate": est,
    }


async def run_target_quote(context, tmpdir: Path, target: dict, fab: dict, ep, jq) -> dict:
    name = target["id"]
    sub = tmpdir / name
    sub.mkdir(parents=True, exist_ok=True)
    result: dict = {
        "id": name,
        "variant": target["variant"],
        "pcba_type_requested": target["pcba_type"],
        "side": target["side"],
        "qty": target["qty"],
        "warnings": [],
    }
    gerbers = jq.load_upload(Path(fab["gerbers_zip"]), "gerbers")
    bom_up = jq.load_upload(Path(fab["bom_csv"]), "bom")
    cpl_up = jq.load_upload(Path(fab["cpl_csv"]), "cpl")

    await ep.guard_network(context, sub / "requests.log", result)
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
        layers = int(fab["layers"])
        await page.wait_for_function(
            f"() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Detected {layers} layer'))",
            timeout=120_000,
        )
        await page.wait_for_timeout(3500)

        thickness_label = f"{fab['thickness_mm']}mm"
        try:
            await ep.option(page, "PCB Thickness", thickness_label)
        except Exception as exc:
            result["warnings"].append(f"thickness option {thickness_label}: {exc}")
        await ep.option(page, "PCB Color", fab["pcb_color"])
        await ep.option(page, "Surface Finish", fab["finish"])

        if fab.get("pofv"):
            for sel in ('text="Epoxy Filled & Capped"', 'button:visible:has-text("0.2mm/(0.3/0.35mm)")'):
                loc = page.locator(sel)
                if await loc.count() > 0:
                    try:
                        await jq.guarded_click(page, sel)
                        await page.wait_for_timeout(1800)
                    except Exception as exc:
                        result["warnings"].append(f"pofv option {sel}: {exc}")

        result["bare_board_charges"] = ep.charges_block(await jq.body_text(page))

        await jq.guarded_click(page, "div.switch-box")
        await page.wait_for_timeout(2500)
        await ep.handle_dialogs_stay_economic(page, result, "enable-pcba", allow_switch_to_standard=target["allow_switch_to_standard"])

        await jq.guarded_click(page, f'button:visible:text-is("{target["pcba_type"]}")')
        await page.wait_for_timeout(1800)
        await ep.handle_dialogs_stay_economic(page, result, "pcba-tier", allow_switch_to_standard=target["allow_switch_to_standard"])

        await jq.guarded_click(page, f'button:visible:text-is("{target["side"]}")')
        await page.wait_for_timeout(1800)
        await ep.handle_dialogs_stay_economic(page, result, "pcba-side", allow_switch_to_standard=target["allow_switch_to_standard"])

        result["pcba_type_selected"] = await ep.selected(page, "PCBA Type")
        result["assembly_side_selected"] = await ep.selected(page, "Assembly Side")
        result["assembly_page_charges"] = ep.charges_block(await jq.body_text(page))
        print(f"  [{name}] Configured: PCBA={result['pcba_type_selected']} Side={result['assembly_side_selected']}", flush=True)

        await ep.go_to_bom_upload_and_process(page, result, bom_up, cpl_up)
        lcsc_map = jq.bom_lcsc_by_reference(bom_up.data)
        for _ in range(35):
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
                raise jq.QuoteError(f"BOM mismatch on {info['refs']}: {info['lcsc']} vs {wanted}")
            cb = await r.query_selector("label.el-checkbox")
            await cb.click()
            await page.wait_for_timeout(1500)
            await ep.handle_dialogs_stay_economic(page, result, f"confirm-{info['refs'][0]}", allow_switch_to_standard=target["allow_switch_to_standard"])

        flat = " ".join((await jq.body_text(page)).split())
        m = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
        if m:
            result["parts_detected"], result["parts_confirmed"] = int(m.group(1)), int(m.group(2))
        print(f"  [{name}] BOM confirmed: {result.get('parts_confirmed')}/{result.get('parts_detected')}", flush=True)

        ep.require_no_blocked(result)
        await ep.next_step(page, result, "smt")
        await page.wait_for_timeout(3500)
        await ep.handle_dialogs_stay_economic(page, result, "bom-next", allow_switch_to_standard=target["allow_switch_to_standard"])
        await page.wait_for_selector("canvas", timeout=180_000)
        await page.wait_for_timeout(6000)
        if "offset from the PCB" in await jq.body_text(page):
            result["warnings"].append("JLC reports placements offset from the PCB")
            await jq.guarded_click(page, 'text="Cancel" >> visible=true')
            await page.wait_for_timeout(1500)
        await ep.handle_dialogs_stay_economic(page, result, "preview", allow_switch_to_standard=target["allow_switch_to_standard"])

        ep.require_no_blocked(result)
        await ep.next_step(page, result, "smt")
        await page.wait_for_timeout(2500)
        await ep.handle_dialogs_stay_economic(page, result, "preview-next", allow_switch_to_standard=target["allow_switch_to_standard"])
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
        print(f"  [{name}] Live JLCPCB Total=${result['charges'].get('Total Price', 0):.2f}", flush=True)
        return result
    finally:
        await context.unroute("**/*")


async def run_all_quotes() -> dict:
    sys.path.insert(0, str(PARETO_DIR))
    sys.path.insert(0, str(REPO_ROOT / "hardware" / "Esp32Tap" / "tools"))
    import econ_probe as ep
    import jlc_quote as jq

    tmpdir = Path(tempfile.mkdtemp(prefix="pareto_live_quote_"))
    fab_map: dict[str, dict] = {}
    try:
        for tgt in TARGETS:
            res_dir = RESULTS_DIR / tgt["id"]
            fab_out = tmpdir / f"fab_{tgt['id']}"
            proc = subprocess.run(
                [PCBNEW_PYTHON, str(Path(__file__).resolve()), "--export-one", str(res_dir), str(fab_out)],
                capture_output=True, text=True, check=True,
            )
            fab_map[tgt["id"]] = json.loads(proc.stdout.strip().splitlines()[-1])

        jq.UPLOAD_ALLOWED_DIRS = (tmpdir.resolve(),)
        out: dict = {
            "probed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "qty": 5,
            "quotes": {},
            "safety": {"cart_always_zero": False, "blocked_requests_total": 0},
        }
        async with await jq.open_browser(headed=False) as context:
            for tgt in TARGETS:
                q_res = await run_target_quote(context, tmpdir, tgt, fab_map[tgt["id"]], ep, jq)
                est = fab_map[tgt["id"]]["model_estimate"]
                live_tot = float(q_res.get("charges", {}).get("Total Price", 0.0))
                model_tot = float(est["total_usd"])
                q_res["model_estimate_qty5_usd"] = model_tot
                q_res["model_bare_pcb_usd"] = float(est["bare_pcb_usd"])
                q_res["model_pcba_total_usd"] = float(est["pcba_total_usd"])
                q_res["live_total_usd"] = live_tot
                q_res["delta_live_minus_model_usd"] = round(live_tot - model_tot, 2)
                q_res["panelization_note"] = est["panelization_note"]
                out["quotes"][tgt["id"]] = q_res

        all_zero = all(
            q.get("cart_badge_start") == "0" and q.get("cart_badge_end") == "0"
            for q in out["quotes"].values()
        )
        blocked_tot = sum(len(q.get("blocked_requests", [])) for q in out["quotes"].values())
        out["safety"] = {"cart_always_zero": all_zero, "blocked_requests_total": blocked_tot}
        return out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Live read-only JLCPCB qty=5 quotes for top 2 Pareto winners")
    ap.add_argument("--export-one", nargs=2, metavar=("RESULT_DIR", "OUT_DIR"), help="Internal: export fab package under KiCad Python")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    args = ap.parse_args()

    if args.export_one:
        info = export_fab_one(Path(args.export_one[0]), Path(args.export_one[1]))
        print(json.dumps(info))
        return 0

    try:
        res = asyncio.run(run_all_quotes())
    except Exception as exc:
        print("LIVE QUOTE FAILED:", exc)
        traceback.print_exc()
        return 2

    args.out.write_text(json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {args.out}")
    print("Safety:", res["safety"])
    for qid, q in res["quotes"].items():
        print(
            f"  {qid}: live=${q['live_total_usd']:.2f} vs model=${q['model_estimate_qty5_usd']:.2f} "
            f"(delta={q['delta_live_minus_model_usd']:+.2f}, parts={q.get('parts_confirmed')}/{q.get('parts_detected')})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
