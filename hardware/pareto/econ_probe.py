#!/usr/bin/env python3
"""Read-only JLCPCB Economic PCBA eligibility & pricing probe for Treddy Pareto.

Uses Camoufox with the persistent signed-in profile (~/.cache/jlc-quote/profile)
and enforces strict read-only network/UI guards:
  - Asserts cart == 0 at start and end of every probe.
  - Blocks all cart/order/checkout/pay mutations; requires blocked_requests == 0.
  - Never clicks Save to Cart, Add to Cart, Checkout, or Order Now.
  - Reuses hardware/TreddyI/fab/Treddy-gerbers.zip read-only.
  - Creates synthetic BOM/CPL files in /tmp/jlc_econ_probe_* and cleans them up.

Run with Camoufox Python:
    /home/ssilver/development/camoufox-play/.venv/bin/python hardware/pareto/econ_probe.py
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import re
import shutil
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
TREDDY_I_FAB = REPO_ROOT / "hardware" / "TreddyI" / "fab"
ESP32TAP_TOOLS = REPO_ROOT / "hardware" / "Esp32Tap" / "tools"
if str(ESP32TAP_TOOLS) not in sys.path:
    sys.path.insert(0, str(ESP32TAP_TOOLS))

import jlc_quote as jq  # noqa: E402

RESULT_PATH = PARETO_DIR / "econ_probe_result.json"
GERBERS_ZIP = TREDDY_I_FAB / "Treddy-gerbers.zip"
TREDDY_I_BOM = TREDDY_I_FAB / "BOM.csv"
TREDDY_I_CPL = TREDDY_I_FAB / "CPL.csv"

# Required candidate parts + Pareto swap parts to check for Economic eligibility
CANDIDATE_PARTS: list[tuple[str, str, str, str]] = [
    # (ref, comment, footprint, lcsc)
    ("U1", "ESP32-S3-WROOM-1U-N8", "ESP32-S3-WROOM-1U", "C2980297"),
    ("U2", "ESP32-S3-WROOM-1-N8", "ESP32-S3-WROOM-1", "C2913198"),
    ("U3", "ESP32-S3FN8", "QFN-56-1EP_7x7mm_P0.4mm_EP5.6x5.6mm", "C2913196"),
    ("U4", "ESP32-C3FH4", "QFN-32-1EP_5x5mm_P0.5mm_EP3.6x3.6mm", "C2858491"),
    ("K1", "GAQY414S", "SOP-4_3.8x4.1mm_P2.54mm", "C19188667"),
    ("K2", "HFD4/5-SR", "Relay_DPDT_AXICOM_IMSeries_JLeg", "C64399"),
    ("U5", "ESP32-S3", "QFN-56-1EP_7x7mm_P0.4mm_EP5.6x5.6mm", "C2913192"),
    ("X1", "40MHz-3225", "Crystal_SMD_3225-4Pin_3.2x2.5mm", "C9010"),
    ("J4", "U.FL-IPEX", "U.FL_Hirose_U.FL-R-SMT-1_Vertical", "C5137195"),
    ("L2", "2.7nH", "C_0402_1005Metric", "C76805"),
    ("C30", "12pF", "C_0402_1005Metric", "C1547"),
    ("J3", "TYPE-C-31-M-12", "USB_C_Receptacle", "C165948"),
    ("U6", "SRV05-4-P-T7", "SOT-23-6", "C85364"),
    ("U7", "78L05G-AB3-R", "SOT-89-3", "C71136"),
    ("SW1", "TS-1187A", "SW_Push_1P1T_XKB_TS-1187A", "C318884"),
    ("R19", "240k", "R_0402_1005Metric", "C25769"),
]
TARGET_SIX_LCSCS = ["C2980297", "C2913198", "C2913196", "C2858491", "C19188667", "C64399"]

ORDERING_REQUEST = re.compile(
    r"(add|save|insert|create|submit|place|confirm)[-_]?(to)?[-_]?(shopping)?[-_]?(cart|order)"
    r"|checkout|payment|/pay(/|$|\?)",
    re.IGNORECASE,
)
CART_ORDER_PATH = re.compile(r"cart|order|pay|checkout", re.IGNORECASE)
_API = "/api/overseas-core-platform/"
ALLOWED_CART_ORDER_POSTS = frozenset({
    _API + "newShoppingCart/calculation",
    _API + "newShoppingCart/generatePatchMapV2",
    _API + "newShoppingCart/smt/updatePcbTempAndSmtCache",
    _API + "order/analysisGerber",
    _API + "order/checkPcbOrderSizeLimit",
    _API + "shoppingCart/calculateGoodsFreight",
    _API + "shoppingCart/calculationGoodsCostsNew",
    _API + "shoppingCart/checkOrderPlateBrand",
    _API + "shoppingCart/orderPlateBrand",
    _API + "shoppingCart/getEdaFileDiscounts",
    _API + "shoppingCart/getImpedanceTemplateSettings",
    _API + "shoppingCart/quereyOrderService",
    _API + "shoppingCart/selectOrderDiscountMoneyByCosts",
    _API + "shoppingCart/smtOrderLimitCheck",
    _API + "shoppingCart/smtGood/selectSmtComponentList",
    _API + "shoppingCart/smtGood/getDfmResultFile/V2",
    _API + "shoppingCart/smtGood/downloadDfmResultFileByAccessId",
    "/api/overseas-pcb-order/v1/componentSearch/filterComponentAttribute",
    "/api/overseas-pcb-order/v1/registerTrace",
    "/api/overseas-shop-cart/v1/secret/update",
})
TEMP_BOARD_RECORD = _API + "newShoppingCart/temp/pcbGoods/add"
NEXT_STEPS = {
    "board": (("https", "cart.jlcpcb.com", "/quote"), None),
    "smt": (("https", "cart.jlcpcb.com", "/smt-order"), None),
}
IDENTITY_JS = """e => [e.id, e.className, e.getAttribute('aria-label'), e.getAttribute('title'), e.getAttribute('name')]
    .map(v => (v || '').toString())"""


def request_verdict(method: str, url: str, result: dict) -> str | None:
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if re.search(r"checkout|payment|/pay(/|$)", path, re.IGNORECASE):
        return "checkout/payment path"
    if method == "GET":
        return None
    if ORDERING_REQUEST.search(path):
        return "ordering verb"
    if CART_ORDER_PATH.search(path):
        if (
            path == TEMP_BOARD_RECORD
            and parts.hostname == "cart.jlcpcb.com"
            and result.pop("_arm_temp_board_record", False)
        ):
            return None
        if path not in ALLOWED_CART_ORDER_POSTS or parts.hostname != "cart.jlcpcb.com":
            return f"cart/order path {path} not on allowlist"
    return None


async def guard_network(context, log_path: Path, result: dict) -> None:
    log = log_path.open("a", encoding="utf-8")

    async def route(r):
        req = r.request
        why = request_verdict(req.method, req.url, result)
        if why:
            log.write(f"BLOCKED ({why}) {req.method} {req.url.split('?')[0]}\n")
            log.flush()
            result.setdefault("blocked_requests", []).append(f"{req.method} {urlsplit(req.url).path} ({why})")
            await r.abort()
            return
        if req.method != "GET":
            log.write(f"{req.method} {req.url.split('?')[0]}\n")
            log.flush()
        await r.continue_()

    await context.route("**/*", route)


def require_no_blocked(result: dict) -> None:
    if result.get("blocked_requests"):
        raise jq.QuoteError(f"network guard blocked {result['blocked_requests']}")


async def check_no_captcha_or_login(page) -> None:
    url = page.url
    if "passport.jlcpcb.com" in url:
        raise jq.QuoteError(f"Login gate hit ({url}); stopping without bypassing.")
    txt = await jq.body_text(page)
    lower = txt.lower()
    if any(k in lower for k in ("verify you are human", "captcha", "turnstile", "geetest", "slider verification")):
        raise jq.QuoteError("CAPTCHA / human verification gate detected; stopping immediately.")
    if "Sign In" in txt.split("Online PCB Quote")[0] and "My Account" not in txt.split("Online PCB Quote")[0]:
        raise jq.QuoteError("JLCPCB session is not signed in; stopping.")


async def cart_count(page) -> str:
    return await page.evaluate("""() => {
        const e = document.querySelector('[class*=cart] sup, [class*=cart] [class*=badge], .el-badge__content');
        return e ? e.innerText.trim() : '?';
    }""")


async def assert_cart_zero(page, when: str, result: dict) -> None:
    cnt = await cart_count(page)
    result[f"cart_badge_{when}"] = cnt
    if cnt != "0":
        raise jq.QuoteError(f"Expected cart == 0 at {when}, got {cnt!r}")


def section(text: str, start: str, end: str) -> str:
    i = text.find(start)
    j = text.find(end, i + 1) if i >= 0 else -1
    return text[i:j if j > 0 else None] if i >= 0 else ""


def parse_pairs(text: str) -> dict[str, str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return {a: b for a, b in zip(lines, lines[1:]) if re.fullmatch(r"\$[\d,]+\.\d\d", b) and not a.startswith("$")}


def charges_block(text: str) -> dict:
    block = section(text, "Charge Details", "Online Chat")
    return {"text": block, "pairs": parse_pairs(block)}


async def option(page, label: str, value: str) -> None:
    loc = page.locator(
        f'xpath=//*[normalize-space(text())="{label}"]/following::*[(self::button or self::a) and normalize-space(.)="{value}"][1]'
    )
    if await loc.count() == 0:
        raise jq.QuoteError(f"option {label!r}={value!r} not found")
    await jq.guarded_click(
        page,
        f'xpath=//*[normalize-space(text())="{label}"]/following::*[(self::button or self::a) and normalize-space(.)="{value}"][1]',
    )
    await page.wait_for_timeout(1800)


async def selected(page, label: str) -> str | None:
    return await page.evaluate(
        """l => { const lab = [...document.querySelectorAll('label')].find(e => e.innerText.trim() === l);
        if (!lab) return null; let row = lab.parentElement; while (row && !row.querySelector('button, a.btn')) row = row.parentElement;
        const b = row && [...row.querySelectorAll('button, a.btn')].filter(b => /\\bcur\\b/.test(b.className)); return b ? b.map(x => x.innerText.trim()).join(' / ') : null }""",
        label,
    )


async def pick_pcb_qty(page, value: int) -> None:
    await jq.guarded_click(page, "#QtyDom .formgroup .el-popover__reference-wrapper")
    await page.wait_for_timeout(1000)
    await jq.guarded_click(page, f'ul.qty-select-list button:visible:text-is("{value}")')
    await page.wait_for_timeout(2000)


async def upload_gerbers_and_configure(
    page,
    gerbers: jq.Upload,
    result: dict,
    *,
    pcba_type: str = "Economic",
    side: str = "Top Side",
    qty: int = 5,
    probe_both_sides_availability: bool = False,
) -> None:
    await page.goto(jq.JLC_QUOTE_URL, wait_until="load")
    await page.wait_for_timeout(3000)
    await check_no_captcha_or_login(page)
    await page.wait_for_function(
        "() => Boolean(document.querySelector('input[type=file]') && document.body && document.body.innerText && (document.body.innerText.includes('Add gerber file') || document.body.innerText.includes('Re-Upload')))",
        timeout=45000,
    )
    await page.wait_for_timeout(1500)
    await check_no_captcha_or_login(page)
    await assert_cart_zero(page, "start", result)

    await page.locator("input[type=file]").first.set_input_files(gerbers.payload())
    await page.wait_for_function(
        "() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Detected 4 layer'))",
        timeout=120_000,
    )
    await page.wait_for_timeout(3500)

    await option(page, "PCB Thickness", "1.6mm")
    await option(page, "PCB Color", "Green")
    await option(page, "Surface Finish", "LeadFree HASL")
    if qty != 5:
        await pick_pcb_qty(page, qty)

    result["bare_board_charges"] = charges_block(await jq.body_text(page))

    # Enable PCB Assembly
    await jq.guarded_click(page, "div.switch-box")
    await page.wait_for_timeout(2500)

    if probe_both_sides_availability:
        # Check Both Sides state under Economic, and Economic state under Standard + Both Sides
        await jq.guarded_click(page, 'button:visible:text-is("Economic")')
        await page.wait_for_timeout(1500)
        both_under_econ = page.locator('button:visible:text-is("Both Sides")').first
        top_under_econ = page.locator('button:visible:text-is("Top Side")').first
        result["ui_capabilities"] = {
            "economic_top_disabled": await top_under_econ.is_disabled(),
            "economic_both_sides_disabled": await both_under_econ.is_disabled(),
            "economic_both_sides_class": await both_under_econ.get_attribute("class"),
        }
        await jq.guarded_click(page, 'button:visible:text-is("Standard")')
        await page.wait_for_timeout(1500)
        both_under_std = page.locator('button:visible:text-is("Both Sides")').first
        result["ui_capabilities"]["standard_both_sides_disabled"] = await both_under_std.is_disabled()
        if not await both_under_std.is_disabled():
            await jq.guarded_click(page, 'button:visible:text-is("Both Sides")')
            await page.wait_for_timeout(1500)
            econ_under_both = page.locator('button:visible:text-is("Economic")').first
            result["ui_capabilities"]["economic_disabled_when_both_sides"] = await econ_under_both.is_disabled()
            result["ui_capabilities"]["economic_class_when_both_sides"] = await econ_under_both.get_attribute("class")
        # Restore Top Side + Economic
        await jq.guarded_click(page, 'button:visible:text-is("Top Side")')
        await page.wait_for_timeout(1500)

    await jq.guarded_click(page, f'button:visible:text-is("{pcba_type}")')
    await page.wait_for_timeout(1800)
    await jq.guarded_click(page, f'button:visible:text-is("{side}")')
    await page.wait_for_timeout(1800)

    if qty != 2:
        exact = f'xpath=//*[normalize-space(text())="PCBA Qty"]/following::button[normalize-space(.)="{qty}"][1]'
        if await page.locator(exact).count():
            await jq.guarded_click(page, exact)
            await page.wait_for_timeout(1800)
        else:
            field = page.locator('input[placeholder="Custom Qty"]:visible').first
            await field.fill(str(qty))
            await field.evaluate("e => { e.dispatchEvent(new Event('change', {bubbles: true})); e.blur(); }")
            await page.wait_for_timeout(1800)

    result["pcba_type_selected"] = await selected(page, "PCBA Type")
    result["assembly_side_selected"] = await selected(page, "Assembly Side")
    result["assembly_page_charges"] = charges_block(await jq.body_text(page))
    print(f"  Board configured: PCBA={result['pcba_type_selected']}, Side={result['assembly_side_selected']}, qty={qty}", flush=True)
    if "ui_capabilities" in result:
        print(f"  UI capabilities: {result['ui_capabilities']}", flush=True)


async def next_step(page, result: dict, step: str) -> None:
    expected, _ = NEXT_STEPS[step]
    if jq.url_parts(page.url) != expected:
        raise jq.QuoteError(f"NEXT ({step}) refused on {page.url}")
    if step == "smt" and await page.locator("button:visible", has_text=jq.SAVE_TO_CART_LABEL).count():
        raise jq.QuoteError("NEXT (smt) refused: page shows SAVE TO CART")
    buttons = page.locator("button:visible", has_text=re.compile(r"^\s*next\s*$", re.IGNORECASE))
    if await buttons.count() != 1:
        raise jq.QuoteError(f"expected one NEXT button, found {await buttons.count()}")
    handle = await buttons.first.element_handle()
    text = (await handle.inner_text()).strip()
    ident, cls, aria, title, name = await handle.evaluate(IDENTITY_JS)
    if text.upper() != "NEXT" or jq.FORBIDDEN.search(" ".join((text, aria, title, name))):
        raise jq.QuoteError(f"step button reads {text!r}")
    if step == "board":
        if ident != "savetocart" or "saveCart" not in cls.split():
            raise jq.QuoteError(f"board NEXT unexpected id={ident!r}")
        result["_arm_temp_board_record"] = True
        await page.evaluate("window.scrollTo(0, 0)")
    else:
        if not {"next-btn", "next-button"} & set(cls.split()) or jq.FORBIDDEN.search(ident + " " + cls):
            raise jq.QuoteError(f"SMT NEXT unexpected id={ident!r}, class={cls!r}")
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await page.wait_for_timeout(400)
    await handle.click()


async def go_to_bom_upload_and_process(page, result: dict, bom_up: jq.Upload, cpl_up: jq.Upload) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    await page.wait_for_timeout(2000)
    require_no_blocked(result)
    await next_step(page, result, "board")
    await page.wait_for_timeout(5000)
    if not re.search(r"smt-order|passport", page.url):
        print(f"[quote] url after board next_step: {page.url}", flush=True)
        await check_no_captcha_or_login(page)
        await handle_dialogs_stay_economic(page, result, "board-next-retry", allow_switch_to_standard=False)
        diag_loc = page.locator(".el-dialog:visible, .el-message-box:visible, .el-form-item__error:visible")
        for idx in range(await diag_loc.count()):
            txt = " ".join((await diag_loc.nth(idx).inner_text()).split())
            if txt:
                print(f"[quote][diag] {txt[:220]}", flush=True)
        if not re.search(r"smt-order|passport", page.url):
            await next_step(page, result, "board")
            await page.wait_for_timeout(5000)
            await handle_dialogs_stay_economic(page, result, "board-next-retry2", allow_switch_to_standard=False)
    if not re.search(r"smt-order|passport", page.url):
        await page.wait_for_url(re.compile(r"smt-order|passport"), timeout=60000, wait_until="domcontentloaded")
    await page.wait_for_timeout(3500)
    await check_no_captcha_or_login(page)
    result["order_url"] = page.url.split("?")[0]

    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    require_no_blocked(result)
    await page.wait_for_timeout(1200)
    await next_step(page, result, "smt")
    try:
        await page.wait_for_function("document.querySelectorAll('input[type=file]').length >= 2", timeout=15000)
    except Exception:
        await jq.guarded_click(page, "#tab-SmtBill:visible:not(.is-disabled)")
        await page.wait_for_function("document.querySelectorAll('input[type=file]').length >= 2", timeout=60000)
    await page.wait_for_timeout(1500)

    files = page.locator("input[type=file]")
    await files.nth(0).set_input_files(bom_up.payload())
    await files.nth(1).set_input_files(cpl_up.payload())
    print("  Uploaded BOM+CPL; waiting for Process BOM...", flush=True)
    proc_sel = 'button:visible:has-text("Process BOM"):not([disabled]):not(.is-disabled)'
    await page.locator(proc_sel).first.wait_for(state="visible", timeout=30000)
    await page.wait_for_timeout(4000)
    await jq.guarded_click(page, proc_sel)
    print("  Clicked Process BOM; waiting for parts detected...", flush=True)
    try:
        await page.wait_for_function(
            "() => document.body.innerText.includes('parts detected') || [...document.querySelectorAll('.el-dialog__wrapper, .el-message-box__wrapper')].some(e => e.offsetParent !== null)",
            timeout=20_000,
        )
    except Exception:
        if await page.locator(proc_sel).count():
            print("  Process BOM still visible; clicking once more...", flush=True)
            await jq.guarded_click(page, proc_sel)
        try:
            await page.wait_for_function(
                "() => document.body.innerText.includes('parts detected') || [...document.querySelectorAll('.el-dialog__wrapper, .el-message-box__wrapper')].some(e => e.offsetParent !== null)",
                timeout=100_000,
            )
        except Exception:
            txt = await jq.body_text(page)
            print("  [DEBUG] Process BOM body_text snippet:\n" + txt[:2500], flush=True)
            raise
    await page.wait_for_timeout(2500)
    # Dismiss any initial notice without switching to Standard
    await handle_dialogs_stay_economic(page, result, "process-bom")
    await page.wait_for_function("document.body.innerText.includes('parts detected')", timeout=60_000)
    await page.wait_for_timeout(2500)

    result["selected_by_lcsc"] = await jq.select_unmatched_parts(page, jq.bom_lcsc_by_reference(bom_up.data))
    await page.wait_for_timeout(2000)


async def handle_dialogs_stay_economic(page, result: dict, stage: str, *, allow_switch_to_standard: bool = False) -> list[dict]:
    dialogs = page.locator(".el-dialog:visible, .el-message-box:visible")
    recorded = []
    for _ in range(6):
        if await dialogs.count() == 0:
            break
        dlg = dialogs.first
        try:
            txt = (await dlg.inner_text(timeout=3000)).strip()
        except Exception:
            break
        if not txt:
            break
        entry = {"stage": stage, "text": txt}
        if allow_switch_to_standard:
            prefs = ("Switch to Standard", "Do not place", "Confirm", "OK", "I Know", "Continue")
        else:
            prefs = ("Do not place", "Confirm", "OK", "I Know", "Continue", "Cancel")
        clicked_any = False
        for btn_text in prefs:
            btn = dlg.locator(f'button:visible:has-text("{btn_text}")')
            if await btn.count() > 0:
                btxt = (await btn.first.inner_text()).strip()
                if not jq.FORBIDDEN.search(btxt):
                    entry["clicked"] = btxt
                    await btn.first.click()
                    clicked_any = True
                    await page.wait_for_timeout(2000)
                    break
        result.setdefault("dialogs", []).append(entry)
        recorded.append(entry)
        if not clicked_any:
            break
    return recorded


def bom_row_info(cells: list[str]) -> dict | None:
    if len(cells) < 5:
        return None
    ref_cell = cells[0] if re.match(r"^[A-Z]+\d+", cells[0].strip()) else cells[1]
    refs = [r.strip() for r in ref_cell.split(",") if r.strip()]
    detail = " ".join(cells[3:5])
    lcsc = sorted(set(re.findall(r"\bC\d{3,}\b", detail)))
    return {
        "refs": refs,
        "lcsc": lcsc,
        "detail": detail,
        "cells": cells,
        "standard_only_badge": any("Standard Only" in c for c in cells),
    }


def make_synthetic_candidates(tmpdir: Path) -> tuple[jq.Upload, jq.Upload]:
    bom_path = tmpdir / "BOM.csv"
    cpl_path = tmpdir / "CPL.csv"
    with bom_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        for ref, comment, fp, lcsc in CANDIDATE_PARTS:
            w.writerow([comment, ref, fp, lcsc])
    with cpl_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"])
        for idx, (ref, comment, fp, _lcsc) in enumerate(CANDIDATE_PARTS):
            x = 12.0 + (idx % 8) * 9.0
            y = -5.0 if idx < 8 else -13.0
            w.writerow([ref, comment, fp, f"{x:.3f}mm", f"{y:.3f}mm", "0", "Top"])
    return jq.load_upload(bom_path, "bom"), jq.load_upload(cpl_path, "cpl")


def make_swapped_treddy_i(tmpdir: Path, new_u1_lcsc: str, new_u1_comment: str, new_u1_fp: str) -> tuple[jq.Upload, jq.Upload]:
    bom_path = tmpdir / "BOM.csv"
    cpl_path = tmpdir / "CPL.csv"
    with TREDDY_I_BOM.open("r", encoding="utf-8-sig", newline="") as fin, bom_path.open("w", encoding="utf-8", newline="") as fout:
        r = csv.DictReader(fin)
        w = csv.DictWriter(fout, fieldnames=r.fieldnames)
        w.writeheader()
        for row in r:
            if row["Designator"].strip() == "U1":
                row["Comment"] = new_u1_comment
                row["Footprint"] = new_u1_fp
                row["LCSC Part #"] = new_u1_lcsc
            w.writerow(row)
    with TREDDY_I_CPL.open("r", encoding="utf-8-sig", newline="") as fin, cpl_path.open("w", encoding="utf-8", newline="") as fout:
        r = csv.DictReader(fin)
        w = csv.DictWriter(fout, fieldnames=r.fieldnames)
        w.writeheader()
        for row in r:
            if row["Designator"].strip() == "U1":
                row["Val"] = new_u1_comment
                row["Package"] = new_u1_fp
            w.writerow(row)
    return jq.load_upload(bom_path, "bom"), jq.load_upload(cpl_path, "cpl")


def make_preferred_econ_minimal(tmpdir: Path) -> tuple[jq.Upload, jq.Upload]:
    bom_path = tmpdir / "BOM.csv"
    cpl_path = tmpdir / "CPL.csv"
    with bom_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        w.writerow(["47k", "R1", "R_0402_1005Metric", "C25792"])
        w.writerow(["SRV05-4-P-T7", "U3", "SOT-23-6", "C85364"])
    with cpl_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"])
        w.writerow(["R1", "47k", "R_0402_1005Metric", "30.000mm", "-9.000mm", "0", "Top"])
        w.writerow(["U3", "SRV05-4-P-T7", "SOT-23-6", "45.000mm", "-9.000mm", "0", "Top"])
    return jq.load_upload(bom_path, "bom"), jq.load_upload(cpl_path, "cpl")


def make_two_sided_minimal(tmpdir: Path) -> tuple[jq.Upload, jq.Upload]:
    bom_path = tmpdir / "BOM.csv"
    cpl_path = tmpdir / "CPL.csv"
    with bom_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        w.writerow(["47k", "R1", "R_0402_1005Metric", "C25792"])
        w.writerow(["15k", "R2", "R_0402_1005Metric", "C25756"])
        w.writerow(["SRV05-4-P-T7", "U3", "SOT-23-6", "C85364"])
    with cpl_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"])
        w.writerow(["R1", "47k", "R_0402_1005Metric", "30.000mm", "-9.000mm", "0", "Top"])
        w.writerow(["U3", "SRV05-4-P-T7", "SOT-23-6", "45.000mm", "-9.000mm", "0", "Top"])
        w.writerow(["R2", "15k", "R_0402_1005Metric", "60.000mm", "-9.000mm", "0", "Bottom"])
    return jq.load_upload(bom_path, "bom"), jq.load_upload(cpl_path, "cpl")


async def probe_candidates(context, tmpdir: Path, gerbers: jq.Upload) -> dict:
    sub = tmpdir / "candidates"
    sub.mkdir(parents=True, exist_ok=True)
    bom_up, cpl_up = make_synthetic_candidates(sub)
    result: dict = {"probe": "candidates", "warnings": []}
    await guard_network(context, sub / "requests.log", result)
    page = context.pages[0] if context.pages else await context.new_page()
    page.set_default_timeout(90000)
    try:
        await upload_gerbers_and_configure(
            page, gerbers, result, pcba_type="Economic", side="Top Side", qty=5, probe_both_sides_availability=True
        )
        await go_to_bom_upload_and_process(page, result, bom_up, cpl_up)

        rows_raw = await page.evaluate("""() => [...document.querySelectorAll('tr')].map(r => {
            const cells = [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '));
            const cb = r.querySelector('label.el-checkbox');
            return {cells, has_cb: Boolean(cb), checked: cb ? cb.classList.contains('is-checked') : null};
        }).filter(x => x.cells.length > 5)""")

        part_verdicts: dict[str, dict] = {}
        for item in rows_raw:
            info = bom_row_info(item["cells"])
            if not info or not info["lcsc"]:
                continue
            lcsc = info["lcsc"][0]
            part_verdicts[lcsc] = {
                "designator": ",".join(info["refs"]),
                "lcsc": lcsc,
                "initial_checked": item["checked"],
                "standard_only_badge": info["standard_only_badge"],
                "cells": item["cells"],
                "dialog": None,
            }

        # Click any unticked checkbox while staying in Economic mode ("Do not place this part" on Standard Only dialog)
        for _ in range(len(CANDIDATE_PARTS) + 5):
            unticked = await page.locator("tr:has(label.el-checkbox:not(.is-checked)):visible").element_handles()
            target_row = None
            target_info = None
            for r in unticked:
                cells = await r.evaluate("r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))")
                info = bom_row_info(cells)
                if info and info["lcsc"] and info["lcsc"][0] in part_verdicts and not part_verdicts[info["lcsc"][0]].get("_clicked"):
                    target_row = r
                    target_info = info
                    break
            if target_row is None:
                break
            lcsc = target_info["lcsc"][0]
            part_verdicts[lcsc]["_clicked"] = True
            cb = await target_row.query_selector("label.el-checkbox")
            await cb.click()
            await page.wait_for_timeout(1800)
            dlgs = await handle_dialogs_stay_economic(page, result, f"check-{lcsc}", allow_switch_to_standard=False)
            if dlgs:
                part_verdicts[lcsc]["dialog"] = dlgs[0]["text"]

        # Summarize Economic eligibility
        summary = {}
        for ref, comment, _fp, lcsc in CANDIDATE_PARTS:
            pv = part_verdicts.get(lcsc, {})
            dlg = pv.get("dialog") or ""
            badge = bool(pv.get("standard_only_badge"))
            std_dlg = "Standard PCBA" in dlg or "only available for Standard" in dlg
            cells = pv.get("cells", [])
            lib_type = next((c for c in cells if c in ("Basic", "Extended", "Preferred")), None)
            cost_cell = next((c for c in cells if c.startswith("$")), None)
            qty_cell = cells[4] if len(cells) > 4 else None
            summary[lcsc] = {
                "ref": ref,
                "comment": comment,
                "lcsc": lcsc,
                "economic_eligible": (not badge and not std_dlg) if pv else None,
                "standard_only_badge": badge,
                "standard_only_dialog": std_dlg,
                "initial_checked": pv.get("initial_checked"),
                "lib_type": lib_type,
                "jlc_order_qty_q5": qty_cell,
                "jlc_total_cost_q5": cost_cell,
                "dialog": dlg or None,
                "matched": bool(pv),
            }
        result["candidate_verdicts"] = summary
        await assert_cart_zero(page, "end", result)
        require_no_blocked(result)
        return result
    finally:
        await context.unroute("**/*")


async def run_full_quote_probe(
    context,
    tmpdir: Path,
    name: str,
    gerbers: jq.Upload,
    bom_up: jq.Upload,
    cpl_up: jq.Upload,
    *,
    pcba_type: str,
    side: str,
    qty: int,
    allow_switch_to_standard: bool = False,
) -> dict:
    sub = tmpdir / name
    sub.mkdir(parents=True, exist_ok=True)
    result: dict = {
        "probe": name,
        "pcba_type_requested": pcba_type,
        "side": side,
        "qty": qty,
        "warnings": [],
    }
    await guard_network(context, sub / "requests.log", result)
    page = context.pages[0] if context.pages else await context.new_page()
    page.set_default_timeout(90000)
    try:
        await upload_gerbers_and_configure(page, gerbers, result, pcba_type=pcba_type, side=side, qty=qty)
        await go_to_bom_upload_and_process(page, result, bom_up, cpl_up)

        lcsc_map = jq.bom_lcsc_by_reference(bom_up.data)
        # Confirm any unticked rows (verifying exact LCSC match)
        for _ in range(30):
            target = None
            for r in await page.locator("tr:has(label.el-checkbox:not(.is-checked)):visible").element_handles():
                cells = await r.evaluate("r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))")
                info = bom_row_info(cells)
                if info:
                    target = (r, info)
                    break
            if target is None:
                break
            r, info = target
            wanted = {lcsc_map.get(ref) for ref in info["refs"]}
            if set(info["lcsc"]) != wanted or "No Part Selected" in info["detail"]:
                raise jq.QuoteError(f"BOM mismatch on {info['refs']}: {info['lcsc']} vs {wanted}")
            cb = await r.query_selector("label.el-checkbox")
            await cb.click()
            await page.wait_for_timeout(1800)
            await handle_dialogs_stay_economic(page, result, f"confirm-{info['refs'][0]}", allow_switch_to_standard=allow_switch_to_standard)

        raw_parts = await jq.scrape_parts(page)
        parts_summary = []
        for row in raw_parts:
            info = bom_row_info(row)
            if not info:
                continue
            lib_type = next((c for c in row if c in ("Basic", "Extended", "Preferred")), None)
            cost_cell = next((c for c in row if c.startswith("$")), None)
            parts_summary.append({
                "refs": ",".join(info["refs"]),
                "lcsc": info["lcsc"][0] if info["lcsc"] else None,
                "lib_type": lib_type,
                "order_qty": row[4] if len(row) > 4 else None,
                "cost": cost_cell,
                "standard_only": info["standard_only_badge"],
            })
        result["parts_summary"] = parts_summary
        flat = " ".join((await jq.body_text(page)).split())
        m = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
        if m:
            result["parts_detected"], result["parts_confirmed"] = int(m.group(1)), int(m.group(2))
        print(f"  [{name}] BOM confirmed: {result.get('parts_confirmed')}/{result.get('parts_detected')}", flush=True)

        # Placement preview -> Price page
        require_no_blocked(result)
        await next_step(page, result, "smt")
        await page.wait_for_timeout(3500)
        await handle_dialogs_stay_economic(page, result, "bom-next", allow_switch_to_standard=allow_switch_to_standard)
        await page.wait_for_selector("canvas", timeout=180_000)
        await page.wait_for_timeout(6000)
        if "offset from the PCB" in await jq.body_text(page):
            result["warnings"].append("JLC reports placements offset from the PCB")
            await jq.guarded_click(page, 'text="Cancel" >> visible=true')
            await page.wait_for_timeout(1500)
        await handle_dialogs_stay_economic(page, result, "preview", allow_switch_to_standard=allow_switch_to_standard)
        print(f"  [{name}] Placement preview loaded; going to Quote & Order...", flush=True)

        require_no_blocked(result)
        await next_step(page, result, "smt")
        await page.wait_for_timeout(2500)
        await handle_dialogs_stay_economic(page, result, "preview-next", allow_switch_to_standard=allow_switch_to_standard)
        await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=180_000)
        await jq.disable_ordering(page)
        await page.wait_for_timeout(3500)
        await jq.disable_ordering(page)

        text = await jq.body_text(page)
        result["charges"] = jq.parse_charges(text)
        result["price_drawer"] = charges_block(text)
        jq.charge_warnings(result)
        await assert_cart_zero(page, "end", result)
        require_no_blocked(result)
        print(f"  [{name}] Price page captured: Total=${result['charges'].get('Total Price', 0):.2f}", flush=True)
        return result
    finally:
        await context.unroute("**/*")


async def run_all(only: list[str] | None = None) -> dict:
    tmpdir = Path(tempfile.mkdtemp(prefix="jlc_econ_probe_"))
    jq.UPLOAD_ALLOWED_DIRS = (TREDDY_I_FAB, tmpdir.resolve())
    gerbers = jq.load_upload(GERBERS_ZIP, "gerbers")

    out: dict = {
        "probed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gerbers": str(GERBERS_ZIP),
        "probes": {},
        "safety": {"cart_always_zero": False, "blocked_requests_total": 0},
    }
    try:
        async with await jq.open_browser(headed=False) as context:
            want = set(only) if only else {"candidates", "economic_4l_q5", "economic_4l_q20", "standard_2side_4l_q5"}

            econ_mcu = ("C2913196", "ESP32-S3FN8", "QFN-56-1EP_7x7mm_P0.4mm_EP5.6x5.6mm")
            if "candidates" in want:
                cand_res = await probe_candidates(context, tmpdir, gerbers)
                out["probes"]["candidates"] = cand_res
                verdicts = cand_res.get("candidate_verdicts", {})
                # Pick Economic-eligible S3 MCU for baseline probe (prefer C2913196, else C2980297, else C2858491)
                for lcsc, comment, fp in (
                    ("C2913196", "ESP32-S3FN8", "QFN-56-1EP_7x7mm_P0.4mm_EP5.6x5.6mm"),
                    ("C2980297", "ESP32-S3-WROOM-1U-N8", "ESP32-S3-WROOM-1U"),
                    ("C2858491", "ESP32-C3FH4", "QFN-32-1EP_5x5mm_P0.5mm_EP3.6x3.6mm"),
                ):
                    if verdicts.get(lcsc, {}).get("economic_eligible"):
                        econ_mcu = (lcsc, comment, fp)
                        break

            if "economic_4l_q5" in want:
                sub = tmpdir / "econ_q5_files"
                sub.mkdir(parents=True, exist_ok=True)
                bom_up, cpl_up = make_swapped_treddy_i(sub, *econ_mcu)
                out["probes"]["economic_4l_q5"] = await run_full_quote_probe(
                    context, tmpdir, "economic_4l_q5", gerbers, bom_up, cpl_up,
                    pcba_type="Economic", side="Top Side", qty=5,
                )
                out["probes"]["economic_4l_q5"]["u1_substituted"] = econ_mcu[0]

            if "economic_4l_q20" in want:
                sub = tmpdir / "econ_q20_files"
                sub.mkdir(parents=True, exist_ok=True)
                bom_up, cpl_up = make_swapped_treddy_i(sub, *econ_mcu)
                out["probes"]["economic_4l_q20"] = await run_full_quote_probe(
                    context, tmpdir, "economic_4l_q20", gerbers, bom_up, cpl_up,
                    pcba_type="Economic", side="Top Side", qty=20,
                )
                out["probes"]["economic_4l_q20"]["u1_substituted"] = econ_mcu[0]

            if "standard_2side_4l_q5" in want:
                sub = tmpdir / "std_2side_files"
                sub.mkdir(parents=True, exist_ok=True)
                bom_up, cpl_up = make_two_sided_minimal(sub)
                out["probes"]["standard_2side_4l_q5"] = await run_full_quote_probe(
                    context, tmpdir, "standard_2side_4l_q5", gerbers, bom_up, cpl_up,
                    pcba_type="Standard", side="Both Sides", qty=5, allow_switch_to_standard=True,
                )

            if "economic_preferred_q5" in want:
                sub = tmpdir / "econ_pref_files"
                sub.mkdir(parents=True, exist_ok=True)
                bom_up, cpl_up = make_preferred_econ_minimal(sub)
                out["probes"]["economic_preferred_q5"] = await run_full_quote_probe(
                    context, tmpdir, "economic_preferred_q5", gerbers, bom_up, cpl_up,
                    pcba_type="Economic", side="Top Side", qty=5,
                )

        # Aggregate safety check
        all_zero = True
        total_blocked = 0
        for p in out["probes"].values():
            if p.get("cart_badge_start") != "0" or p.get("cart_badge_end") != "0":
                all_zero = False
            total_blocked += len(p.get("blocked_requests", []))
        out["safety"] = {"cart_always_zero": all_zero, "blocked_requests_total": total_blocked}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", help="Subset of probes: candidates economic_4l_q5 economic_4l_q20 standard_2side_4l_q5 economic_preferred_q5")
    parser.add_argument("--merge", action="store_true", help="Merge new probe results into existing --out JSON")
    parser.add_argument("--out", type=Path, default=RESULT_PATH)
    args = parser.parse_args()

    try:
        res = asyncio.run(run_all(only=args.only))
    except Exception as exc:
        print("PROBE FAILED:", exc)
        traceback.print_exc()
        return 2

    if args.merge and args.out.is_file():
        existing = json.loads(args.out.read_text(encoding="utf-8"))
        existing.setdefault("probes", {}).update(res["probes"])
        existing["probed_at_utc"] = res["probed_at_utc"]
        all_zero = all(
            p.get("cart_badge_start") == "0" and p.get("cart_badge_end") == "0"
            for p in existing["probes"].values()
        )
        total_blocked = sum(len(p.get("blocked_requests", [])) for p in existing["probes"].values())
        existing["safety"] = {"cart_always_zero": all_zero, "blocked_requests_total": total_blocked}
        res = existing

    args.out.write_text(json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {args.out}")
    print("Safety:", res["safety"])
    if "candidates" in res["probes"]:
        print("\n=== Candidate Economic Eligibility ===")
        for lcsc in TARGET_SIX_LCSCS:
            v = res["probes"]["candidates"]["candidate_verdicts"].get(lcsc, {})
            print(f"  {lcsc} ({v.get('comment')}): econ={v.get('economic_eligible')} lib={v.get('lib_type')} std_badge={v.get('standard_only_badge')} dlg={bool(v.get('dialog'))}")
    for k in ("economic_4l_q5", "economic_4l_q20", "standard_2side_4l_q5", "economic_preferred_q5"):
        if k in res["probes"]:
            print(f"\n=== {k} charges ===")
            for lbl, val in res["probes"][k].get("charges", {}).items():
                print(f"  {lbl:34s} ${val:8.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
