#!/usr/bin/env python3
"""Read-only JLCPCB 4-layer single-sided PCBA quote & 2D preview capture for Treddy Rev I.

Quote-only: never saves to cart, checks out, orders, or pays. Guarded by
`guard_network`, `guarded_click`, `next_step`, and `disable_ordering`.

Run with Camoufox Python:
    /home/ssilver/development/camoufox-play/.venv/bin/python quote_treddy_i.py \
        --out runs/rev-i-q5 --preview-dir preview/top
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
import traceback
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
FAB_DIR = HERE.parent
REPO = HERE.parents[3]
ESP32TAP_TOOLS = REPO / "hardware" / "Esp32Tap" / "tools"
if str(ESP32TAP_TOOLS) not in sys.path:
    sys.path.insert(0, str(ESP32TAP_TOOLS))
import jlc_quote as jq  # noqa: E402

OUTLINE = ((0.0, -18.2), (90.0, 18.2))
CANVAS_PX = (900.0, 650.0)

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

CONTROLS_JS = """() => [...document.querySelectorAll('button, a, [role=button], [role=tab], .el-tabs__item, label, input, i[class*=icon]')]
  .filter(e => e.offsetParent || e.getClientRects().length)
  .map(e => { const r = e.getBoundingClientRect();
     return [e.tagName, (e.id||''), (e.className && e.className.baseVal === undefined ? e.className : '').toString().slice(0,60),
             (e.innerText||e.value||e.getAttribute('title')||e.getAttribute('aria-label')||'').trim().replace(/\\s+/g,' ').slice(0,60),
             e.disabled ? 'disabled' : '', Math.round(r.x)+','+Math.round(r.y)+' '+Math.round(r.width)+'x'+Math.round(r.height)].join(' | ') })"""

NEXT_STEPS = {
    "board": (("https", "cart.jlcpcb.com", "/quote"), None),
    "smt": (("https", "cart.jlcpcb.com", "/smt-order"), None),
}
IDENTITY_JS = """e => [e.id, e.className, e.getAttribute('aria-label'), e.getAttribute('title'), e.getAttribute('name')]
    .map(v => (v || '').toString())"""


def request_verdict(method: str, url: str, result: dict) -> str | None:
    """None to let the request through, or why it is refused."""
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


async def guard_network(context, out: Path, result: dict) -> None:
    """Log every non-GET request; abort cart/order/pay requests not on the allowlist."""
    log = (out / "requests.log").open("a", encoding="utf-8")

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


def section(text: str, start: str, end: str) -> str:
    i = text.find(start)
    j = text.find(end, i + 1) if i >= 0 else -1
    return text[i:j if j > 0 else None] if i >= 0 else ""


def parse_pairs(text: str) -> dict[str, str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return {a: b for a, b in zip(lines, lines[1:]) if re.fullmatch(r"\$[\d,]+\.\d\d", b) and not a.startswith("$")}


async def cart_count(page) -> str:
    return await page.evaluate("""() => { const e = document.querySelector('[class*=cart] sup, [class*=cart] [class*=badge], .el-badge__content');
        return e ? e.innerText.trim() : '?' }""")


async def dump(page, out: Path, name: str) -> str:
    text = await jq.body_text(page)
    (out / f"{name}.txt").write_text(page.url + "\n\n" + text, encoding="utf-8")
    (out / f"{name}.controls.txt").write_text("\n".join(await page.evaluate(CONTROLS_JS)), encoding="utf-8")
    try:
        await page.screenshot(path=str(out / f"{name}.png"), full_page=True, timeout=15000)
    except Exception:
        pass
    return text


def require_no_blocked(result: dict) -> None:
    if result.get("blocked_requests"):
        raise jq.QuoteError(f"the network guard blocked {result['blocked_requests']}")


async def upload_gerbers_safe(page, upload) -> None:
    await page.goto(jq.JLC_QUOTE_URL, wait_until="load")
    await page.wait_for_timeout(3000)
    if "passport.jlcpcb.com" in page.url:
        try:
            await page.wait_for_url(re.compile(r"^https://cart\.jlcpcb\.com/quote"), timeout=20000)
        except Exception:
            raise jq.QuoteError("the saved JLC session is not signed in / expired (stayed on passport.jlcpcb.com)")
    await page.wait_for_function(
        "() => Boolean(document.querySelector('input[type=file]') && document.body && document.body.innerText && (document.body.innerText.includes('Add gerber file') || document.body.innerText.includes('Re-Upload')))",
        timeout=45000,
    )
    await page.wait_for_timeout(2000)
    if "passport.jlcpcb.com" in page.url:
        raise jq.QuoteError("redirected to passport.jlcpcb.com before file upload")
    await page.locator("input[type=file]").first.set_input_files(upload.payload())
    await page.wait_for_function(
        "() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Detected 4 layer'))",
        timeout=120_000,
    )
    await page.wait_for_timeout(4000)


async def next_step(page, result: dict, step: str) -> None:
    expected, proof = NEXT_STEPS[step]
    if jq.url_parts(page.url) != expected:
        raise jq.QuoteError(f"NEXT ({step}) refused on {page.url}")
    if proof and proof not in await jq.body_text(page):
        raise jq.QuoteError(f"NEXT ({step}) refused: page does not show {proof!r}")
    if step == "smt" and await page.locator("button:visible", has_text=jq.SAVE_TO_CART_LABEL).count():
        raise jq.QuoteError("NEXT (smt) refused: this page shows SAVE TO CART")
    buttons = page.locator("button:visible", has_text=re.compile(r"^\s*next\s*$", re.IGNORECASE))
    if await buttons.count() != 1:
        raise jq.QuoteError(f"expected one NEXT button, found {await buttons.count()}")
    handle = await buttons.first.element_handle()
    text = (await handle.inner_text()).strip()
    ident, cls, aria, title, name = await handle.evaluate(IDENTITY_JS)
    if text.upper() != "NEXT" or jq.FORBIDDEN.search(" ".join((text, aria, title, name))):
        raise jq.QuoteError(f"step button reads {text!r} / {aria!r} / {title!r}")
    if step == "board":
        if ident != "savetocart" or "saveCart" not in cls.split():
            raise jq.QuoteError(f"board NEXT is not the known step button (id={ident!r})")
    elif not {"next-btn", "next-button"} & set(cls.split()) or jq.FORBIDDEN.search(ident + " " + cls):
        raise jq.QuoteError(f"SMT NEXT is not the wizard's next-btn (id={ident!r}, class={cls!r})")
    result.setdefault("next_buttons", []).append({
        "step": step,
        "url": page.url.split("?")[0],
        "id": ident,
        "text": text,
        "cart_badge_before": await cart_count(page),
    })
    if step == "board":
        result["_arm_temp_board_record"] = True
        await page.evaluate("window.scrollTo(0, 0)")
    else:
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await page.wait_for_timeout(500)
    await handle.click()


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
    await page.wait_for_timeout(2000)


async def selected(page, label: str) -> str | None:
    return await page.evaluate(
        """l => { const lab = [...document.querySelectorAll('label')].find(e => e.innerText.trim() === l);
        if (!lab) return null; let row = lab.parentElement; while (row && !row.querySelector('button, a.btn')) row = row.parentElement;
        const b = row && [...row.querySelectorAll('button, a.btn')].filter(b => /\\bcur\\b/.test(b.className)); return b ? b.map(x => x.innerText.trim()).join(' / ') : null }""",
        label,
    )


async def board_state(page) -> dict:
    labels = (
        "Layers", "Delivery Format", "PCB Thickness", "PCB Color", "Material Type", "Surface Finish",
        "Outer Copper Weight", "Inner Copper Weight", "Specify Stackup", "Layer Stackup",
        "Impedance Control", "Via Covering", "Via Plating Method", "Min via hole size/diameter",
        "Board Outline Tolerance", "Confirm Production file", "Mark on PCB", "Electrical Test",
        "PCBA Type", "Assembly Side", "Edge Rails/Fiducials", "Confirm Parts Placement", "Parts Selection",
    )
    return {label: await selected(page, label) for label in labels}


def charges_block(text: str) -> dict:
    block = section(text, "Charge Details", "Online Chat")
    ship = re.search(
        r"Shipping Estimate\s*\n\s*(\$[\d.,]+)\s*\n\s*([^\n]+)\n\s*([^\n]+)\n(?:\s*Weight\s*\n\s*([\d.]+\s*kg))?",
        block,
    )
    return {
        "text": block,
        "pairs": parse_pairs(block),
        "shipping": {
            "price": ship.group(1),
            "method": ship.group(2).strip(),
            "days": ship.group(3).strip(),
            "weight": ship.group(4),
        } if ship else None,
    }


def bom_row(cells: list[str]) -> dict | None:
    if len(cells) < 5:
        return None
    ref_cell = cells[0] if re.match(r"^[A-Z]+\d+", cells[0].strip()) else cells[1]
    refs = [r.strip() for r in ref_cell.split(",") if r.strip()]
    detail = " ".join(cells[3:5])
    lcsc = set(re.findall(r"\bC\d{3,}\b", detail))
    return {"refs": refs, "lcsc": lcsc, "detail": detail}


async def handle_visible_dialogs(page, result: dict, stage: str, out: Path) -> None:
    """Record any JLC modal dialogs (e.g., Economic -> Standard downgrade notices) and dismiss/confirm safely."""
    dialogs = page.locator(".el-dialog__wrapper:visible, .el-message-box__wrapper:visible")
    count = await dialogs.count()
    for i in range(count):
        dlg = dialogs.nth(i)
        txt = (await dlg.inner_text()).strip()
        if not txt:
            continue
        await page.screenshot(path=str(out / f"dialog-{stage}-{i}.png"), full_page=True)
        entry = {"stage": stage, "text": txt}
        result.setdefault("dialogs", []).append(entry)
        for btn_text in ("Switch to Standard", "Standard", "Confirm", "OK", "I Know", "Continue"):
            btn = dlg.locator(f'button:visible:has-text("{btn_text}")')
            if await btn.count() > 0:
                btxt = (await btn.first.inner_text()).strip()
                if not jq.FORBIDDEN.search(btxt):
                    entry["clicked"] = btxt
                    await btn.first.click()
                    await page.wait_for_timeout(2500)
                    break


async def confirm_bom_rows(page, lcsc_by_reference: dict[str, str], result: dict, out: Path) -> list[dict]:
    done = []
    for _ in range(30):
        target = None
        for row in await page.locator("tr:has(label.el-checkbox:not(.is-checked)):visible").element_handles():
            cells = await row.evaluate(
                "r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))"
            )
            if bom_row(cells):
                target = (row, cells)
                break
        if target is None:
            return done
        row, cells = target
        parsed = bom_row(cells)
        wanted = {lcsc_by_reference.get(r) for r in parsed["refs"]}
        if (
            not parsed["refs"]
            or len(parsed["lcsc"]) != 1
            or None in wanted
            or parsed["lcsc"] != wanted
            or "No Part Selected" in parsed["detail"]
        ):
            raise jq.QuoteError(
                f"not ticking {parsed['refs']}: JLC matched {sorted(parsed['lcsc'])}, BOM says {sorted(map(str, wanted))}"
            )
        if any("Standard Only" in c for c in cells):
            result.setdefault("standard_only_parts", []).append(
                {"designators": ",".join(parsed["refs"]), "lcsc": next(iter(parsed["lcsc"]))}
            )
        boxes = await row.query_selector_all("label.el-checkbox")
        if len(boxes) != 1:
            raise jq.QuoteError(f"row {parsed['refs']} has {len(boxes)} checkboxes")
        await boxes[0].click()
        await page.wait_for_timeout(2000)
        await handle_visible_dialogs(page, result, f"confirm-{parsed['refs'][0]}", out)
        done.append({"designators": ",".join(parsed["refs"]), "lcsc": next(iter(parsed["lcsc"]))})
    raise jq.QuoteError("rows still unticked after 30 attempts")


async def capture_view(page, preview_top_dir: Path, origin: tuple[float, float], size: tuple[float, float]) -> list[dict]:
    preview_top_dir.mkdir(parents=True, exist_ok=True)
    for old in preview_top_dir.glob("tile*"):
        old.unlink()
    centre = (origin[0] + size[0] / 2, origin[1] + size[1] / 2)
    first = await page.evaluate("([x, y, c]) => window.__jlcTile(x, y, c)", [*centre, list(jq.CANVAS_CENTRE)])
    if not first:
        raise jq.QuoteError("the placement viewer did not report cursor coordinates")
    span = (CANVAS_PX[0] / abs(first["sx"]), CANVAS_PX[1] / abs(first["sy"]))
    nx, ny = (max(1, math.ceil(size[i] / (span[i] * 0.8))) for i in range(2))
    tiles = ((centre,) if nx == ny == 1 else tuple(
        (origin[0] + size[0] * (i + 0.5) / nx, origin[1] + size[1] * (j + 0.5) / ny)
        for j in reversed(range(ny)) for i in range(nx)))
    record = []
    for index, (mm_x, mm_y) in enumerate(tiles):
        transform = await page.evaluate("([x, y, c]) => window.__jlcTile(x, y, c)", [mm_x, mm_y, list(jq.CANVAS_CENTRE)])
        if not transform:
            raise jq.QuoteError("the placement viewer did not report cursor coordinates")
        await page.wait_for_timeout(1500)
        await page.screenshot(path=str(preview_top_dir / f"tile{index}.png"))
        (preview_top_dir / f"tile{index}.json").write_text(json.dumps(transform))
        record.append({"tile": index, "centre_mm": [mm_x, mm_y], "transform": transform})
    await page.evaluate("document.querySelector('i[class*=adapt-window-icon]').click()")
    await page.wait_for_timeout(1500)
    return record


async def configure_board(page, args, out: Path, result: dict, uploads: dict) -> None:
    await upload_gerbers_safe(page, uploads["gerbers"])
    text = await jq.body_text(page)
    if "Sign In" in text.split("Online PCB Quote")[0] or "passport.jlcpcb.com" in page.url:
        raise jq.QuoteError("the saved JLC session is not signed in / expired")
    m = re.search(r"Detected[^\n]*", text)
    result["detected"] = m.group(0) if m else None
    result["defaults_after_upload"] = await board_state(page)

    await option(page, "PCB Thickness", "1.6mm")
    await option(page, "PCB Color", "Green")
    await option(page, "Surface Finish", "LeadFree HASL")
    try:
        if await selected(page, "Outer Copper Weight") != "1 oz":
            await option(page, "Outer Copper Weight", "1 oz")
    except Exception as exc:
        result["warnings"].append(f"Outer Copper Weight check: {exc}")
    try:
        if await selected(page, "Inner Copper Weight") != "0.5 oz":
            await option(page, "Inner Copper Weight", "0.5 oz")
    except Exception as exc:
        result["warnings"].append(f"Inner Copper Weight check: {exc}")
    try:
        if await selected(page, "Via Covering") != "Tented":
            await option(page, "Via Covering", "Tented")
    except Exception as exc:
        result["warnings"].append(f"Via Covering check: {exc}")

    await dump(page, out, "1-board-only-green")
    result["bare_board_green"] = charges_block(await jq.body_text(page))

    # Turn on PCB Assembly
    await jq.guarded_click(page, "div.switch-box")
    await page.wait_for_timeout(2500)

    # Check Economic vs Standard
    econ_btn = page.locator('button:visible:text-is("Economic")').first
    econ_class = await econ_btn.get_attribute("class") if await econ_btn.count() else "missing"
    econ_disabled = await econ_btn.is_disabled() if await econ_btn.count() else True
    result["economic_btn_green"] = {"class": econ_class, "disabled": econ_disabled}

    if not econ_disabled:
        await jq.guarded_click(page, 'button:visible:text-is("Economic")')
        await page.wait_for_timeout(2000)
    await jq.guarded_click(page, 'button:visible:text-is("Top Side")')
    await page.wait_for_timeout(2000)

    if args.pcba_qty != 2:
        exact = f'xpath=//*[normalize-space(text())="PCBA Qty"]/following::button[normalize-space(.)="{args.pcba_qty}"][1]'
        if await page.locator(exact).count():
            await jq.guarded_click(page, exact)
            await page.wait_for_timeout(2000)
        else:
            field = page.locator('input[placeholder="Custom Qty"]:visible').first
            await field.fill(str(args.pcba_qty))
            await field.evaluate("e => { e.dispatchEvent(new Event('change', {bubbles: true})); e.blur(); }")
            await page.wait_for_timeout(2000)

    await handle_visible_dialogs(page, result, "assembly-options", out)
    text = await dump(page, out, "2-assembly-green")
    result["pcba_qty_shown"] = re.search(r"PCBA Qty\s*\n([^\n]*)", text).group(1).strip() if "PCBA Qty" in text else None
    result["assembly_form"] = section(text, "PCB Assembly", "Stencil")
    result["board_state_before_next"] = await board_state(page)
    result["assembly_page_final"] = charges_block(text)


async def flow(page, args, out: Path, result: dict, uploads: dict) -> None:
    await configure_board(page, args, out, result, uploads)

    # Leave board page -> /smt-order
    for attempt in range(2):
        try:
            await page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        await page.wait_for_timeout(3000)
        require_no_blocked(result)
        await next_step(page, result, "board")
        await page.wait_for_timeout(6000)
        await handle_visible_dialogs(page, result, "board-next", out)
        if jq.url_parts(page.url) == ("https", "cart.jlcpcb.com", "/quote") and not result.get("dialogs"):
            result["_arm_temp_board_record"] = True
            await page.evaluate("window.scrollTo(0, 0)")
            await page.wait_for_timeout(500)
            await jq.guarded_click(page, "#savetocart")
            await page.wait_for_timeout(2000)
            await handle_visible_dialogs(page, result, "board-next-retry", out)
        try:
            await page.wait_for_url(re.compile(r"smt-order|up_spm="), timeout=60000)
        except Exception:
            await dump(page, out, "2c-after-next-stuck")
            raise
        await page.wait_for_timeout(4000)
        await jq.require_signed_in(page)
        if "smt-order" in page.url:
            break
        if attempt == 0 and jq.url_parts(page.url) == ("https", "cart.jlcpcb.com", "/quote"):
            result["passport_bounce_retry"] = True
            await configure_board(page, args, out, result, uploads)
            continue
        raise jq.QuoteError(f"unexpected URL after board NEXT: {page.url}")

    result["order_url"] = page.url.split("?")[0]
    try:
        await page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    await dump(page, out, "3-smt-pcb")

    # BOM + CPL upload
    require_no_blocked(result)
    await page.wait_for_timeout(1500)
    await next_step(page, result, "smt")
    try:
        await page.wait_for_function("document.querySelectorAll('input[type=file]').length >= 2", timeout=15000)
    except Exception:
        await jq.guarded_click(page, "#tab-SmtBill:visible:not(.is-disabled)")
        await page.wait_for_function("document.querySelectorAll('input[type=file]').length >= 2", timeout=60000)
    await page.wait_for_timeout(2000)

    files = page.locator("input[type=file]")
    await files.nth(0).set_input_files(uploads["bom"].payload())
    await files.nth(1).set_input_files(uploads["cpl"].payload())
    await page.wait_for_timeout(3000)
    await jq.guarded_click(page, 'button:visible:has-text("Process BOM")')
    await page.wait_for_function(
        "() => document.body.innerText.includes('parts detected') || [...document.querySelectorAll('.el-dialog__wrapper, .el-message-box__wrapper')].some(e => e.offsetParent !== null)",
        timeout=180_000,
    )
    await page.wait_for_timeout(3000)
    await handle_visible_dialogs(page, result, "process-bom", out)
    await page.wait_for_function("document.body.innerText.includes('parts detected')", timeout=60_000)
    await page.wait_for_timeout(3000)

    result["selected_by_lcsc"] = await jq.select_unmatched_parts(page, jq.bom_lcsc_by_reference(uploads["bom"].data))
    await page.wait_for_timeout(2500)
    result["parts"] = await jq.scrape_parts(page)
    text = await dump(page, out, "5-bom-final")
    flat = " ".join(text.split())
    summary = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
    result["bom_summary"] = re.search(r"Total\s+\d+\s+parts detected.{0,300}", flat).group(0) if "parts detected" in flat else None
    if summary:
        result["parts_detected"], result["parts_confirmed"] = int(summary.group(1)), int(summary.group(2))
    result["confirmed_rows"] = await confirm_bom_rows(page, jq.bom_lcsc_by_reference(uploads["bom"].data), result, out)
    await page.wait_for_timeout(2000)
    result["parts_after_confirm"] = await jq.scrape_parts(page)
    text_confirmed = await dump(page, out, "5-bom-confirmed")
    flat_c = " ".join(text_confirmed.split())
    summary_c = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat_c)
    if summary_c:
        result["parts_detected_final"], result["parts_confirmed_final"] = int(summary_c.group(1)), int(summary_c.group(2))

    # Placement preview -> capture 2D top tiles into preview/top
    require_no_blocked(result)
    await next_step(page, result, "smt")
    await page.wait_for_timeout(4000)
    await handle_visible_dialogs(page, result, "bom-next", out)
    await page.wait_for_selector("canvas", timeout=180_000)
    await page.wait_for_timeout(8000)
    body = await jq.body_text(page)
    if "offset from the PCB" in body:
        result["warnings"].append("JLC reports placements offset from the PCB")
        await jq.guarded_click(page, 'text="Cancel" >> visible=true')
        await page.wait_for_timeout(2000)
    await handle_visible_dialogs(page, result, "preview", out)
    await dump(page, out, "6-preview")

    origin, size = OUTLINE
    await jq.guarded_click(page, 'text="2D" >> visible=true')
    await page.wait_for_timeout(5000)
    await page.screenshot(path=str(out / "preview-top-full.png"))
    await page.evaluate(jq.VIEW_HELPERS)
    preview_dir = args.preview_dir if args.preview_dir.is_absolute() else HERE / args.preview_dir
    result["preview_top"] = await capture_view(page, preview_dir, origin, size)

    # Price page (read-only)
    require_no_blocked(result)
    await next_step(page, result, "smt")
    await page.wait_for_timeout(3000)
    await handle_visible_dialogs(page, result, "preview-next", out)
    await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=180_000)
    await jq.disable_ordering(page)
    await page.wait_for_timeout(4000)
    await jq.disable_ordering(page)
    text = await dump(page, out, "7-price")
    result["charges"] = jq.parse_charges(text)
    result["price_page"] = charges_block(text)
    result["price_text"] = section(text, "Charge Details", "Online Chat") or text[:6000]
    result["cart_badge_at_price_page"] = await cart_count(page)
    require_no_blocked(result)


async def run(args, out: Path, result: dict, uploads: dict) -> None:
    async with await jq.open_browser(headed=False) as context:
        await guard_network(context, out, result)
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(90000)
        try:
            await flow(page, args, out, result, uploads)
        except Exception as error:
            result["error"] = f"{type(error).__name__}: {error}"[:2000]
            try:
                (out / "failure.txt").write_text(
                    page.url + "\n\n" + traceback.format_exc() + "\n\n" + await jq.body_text(page),
                    encoding="utf-8",
                )
            except Exception:
                (out / "failure.txt").write_text(page.url + "\n\n" + traceback.format_exc(), encoding="utf-8")
            try:
                await page.screenshot(path=str(out / "failure.png"), full_page=True, timeout=15000)
            except Exception:
                pass
            raise
        finally:
            result["cart_badge_end"] = await cart_count(page)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--preview-dir", type=Path, default=HERE / "preview" / "top")
    parser.add_argument("--gerbers", type=Path, default=FAB_DIR / "Treddy-gerbers.zip")
    parser.add_argument("--bom", type=Path, default=FAB_DIR / "BOM.csv")
    parser.add_argument("--cpl", type=Path, default=FAB_DIR / "CPL.csv")
    parser.add_argument("--pcba-qty", type=int, default=5)
    args = parser.parse_args()

    jq.UPLOAD_ALLOWED_DIRS = (FAB_DIR,)
    uploads = {
        "gerbers": jq.load_upload(args.gerbers, "gerbers"),
        "bom": jq.load_upload(args.bom, "bom"),
        "cpl": jq.load_upload(args.cpl, "cpl"),
    }
    out = args.out if args.out.is_absolute() else HERE / args.out
    out.mkdir(parents=True, exist_ok=True)
    result: dict = {
        "config": {k: str(v) for k, v in vars(args).items()},
        "uploads": {k: {"path": str(u.path), "sha256": u.sha256} for k, u in uploads.items()},
        "warnings": [],
    }
    try:
        asyncio.run(run(args, out, result, uploads))
        status = 0
    except Exception as error:
        print("FAILED:", error)
        status = 2
    if "charges" in result:
        jq.charge_warnings(result)
    (out / "quote.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for label, value in result.get("charges", {}).items():
        print(f"{label:38} ${value:9.2f}")
    print("dialogs:", result.get("dialogs"))
    print("blocked:", result.get("blocked_requests"), "cart:", result.get("cart_badge_end"))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
