#!/usr/bin/env python3
"""Read-only JLCPCB board + assembly quote for CouplerTap Rev F (final package).

Extends fab/quote-early/quote_coupler.py past sign-in: BOM/CPL upload, part
matching, placement preview (top and bottom) and the price page. It never
adds to or saves a cart, orders or pays:

- every click goes through the vendored jlc_quote.guarded_click (refuses
  cart/pay/checkout/place order/submit/buy), except the step button NEXT,
  which next_step clicks only when it is the one visible button reading
  exactly "Next" on the page each step expects;
- guard_network aborts any non-GET request whose path looks like
  add/save/create/submit/place cart or order, checkout or payment, and logs
  every non-GET request to requests.log;
- the price page's cart/pay/order buttons are disabled in the page as soon
  as it loads, and nothing is clicked there.

    <camoufox python> quote_final.py --out runs/NAME --inputs single|panel
        [--pcb-qty 5] [--pcba-qty 5] [--preview] [--stop-after board|smt|bom|preview]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
from pathlib import Path

from common import HERE, jq, load_inputs, guard_network, dump, cart_count, upload_gerbers, section, parse_pairs

# Board outlines in Gerber mm (lower-left, size), from each archive's Edge_Cuts.
OUTLINE = {"single": ((0.0, -25.0), (38.4, 25.0)), "panel": ((99.6, -123.0), (97.8, 103.0))}
PANEL_COLS_ROWS = (2, 3)  # KiKit 2x3: two 38.4 mm columns, three 25 mm rows
CANVAS_PX = (900.0, 650.0)  # usable preview canvas after margins, at a 1400x1000 viewport
BOTTOM_VIEW_CANDIDATES = (
    'text="Bottom" >> visible=true',
    'text="Bottom Layer" >> visible=true',
    'text="Bottom Side" >> visible=true',
    'text="BOTTOM" >> visible=true',
)

# Where each NEXT may be clicked: (scheme, host, exact path), a page text that
# proves the step, and the step button's identity. On the board page the step
# button is <button id="savetocart" class="... saveCart ...">, reading NEXT
# once assembly is on; it is accepted there only. The SMT wizard's NEXT is
# <button class="... next-btn ...">, or "next-button" on the BOM page, and is refused on any page that shows a
# SAVE TO CART button (the price page).
NEXT_STEPS = {
    "board": (("https", "cart.jlcpcb.com", "/quote"), "Standard PCBA Price"),
    "smt": (("https", "cart.jlcpcb.com", "/smt-order"), None),
}
IDENTITY_JS = """e => [e.id, e.className, e.getAttribute('aria-label'), e.getAttribute('title'), e.getAttribute('name')]
    .map(v => (v || '').toString())"""


async def next_step(page, result: dict, step: str) -> None:
    """Click the one button reading exactly NEXT, on the page this step expects."""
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
    result.setdefault("next_buttons", []).append({"step": step, "url": page.url.split("?")[0], "id": ident,
                                                 "text": text, "cart_badge_before": await cart_count(page)})
    if step == "board":
        result["_arm_temp_board_record"] = True  # common.request_verdict lets one temp record through
    await handle.click()


def require_no_blocked(result: dict) -> None:
    if result.get("blocked_requests"):
        raise jq.QuoteError(f"the network guard blocked {result['blocked_requests']}")


async def pick_pcb_qty(page, value: int) -> None:
    """The PCB/Panel Qty box opens a popover of quantity buttons."""
    await jq.guarded_click(page, "#QtyDom .formgroup .el-popover__reference-wrapper")
    await page.wait_for_timeout(1000)
    await jq.guarded_click(page, f'ul.qty-select-list button:visible:text-is("{value}")')
    await page.wait_for_timeout(2500)


async def set_field_after_label(page, label: str, index: int, value) -> None:
    handle = await page.evaluate_handle("""([l, i]) => { const lab = [...document.querySelectorAll('label')].find(e => e.innerText.trim() === l);
        if (!lab) return null; let row = lab.parentElement; while (row && !row.querySelector('input')) row = row.parentElement;
        const inputs = row ? [...row.querySelectorAll('input')].filter(e => e.offsetParent) : []; return inputs[i - 1] || null }""", [label, index])
    field = handle.as_element()
    if field is None:
        raise jq.QuoteError(f"no input {index} in the {label!r} row")
    await field.fill(str(value))
    await field.evaluate("e => { e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); e.blur(); }")
    await page.wait_for_timeout(1500)


async def option(page, label: str, value: str) -> None:
    """Click the button reading exactly `value` in the row labelled `label`."""
    await jq.guarded_click(page, f'xpath=//*[normalize-space(text())="{label}"]/following::*[(self::button or self::a) and normalize-space(.)="{value}"][1]')
    await page.wait_for_timeout(2500)


async def selected(page, label: str) -> str:
    """The highlighted ('cur') button text in a labelled row."""
    return await page.evaluate("""l => { const lab = [...document.querySelectorAll('label')].find(e => e.innerText.trim() === l);
        if (!lab) return null; let row = lab.parentElement; while (row && !row.querySelector('button, a.btn')) row = row.parentElement;
        const b = row && [...row.querySelectorAll('button, a.btn')].filter(b => /\\bcur\\b/.test(b.className)); return b ? b.map(x => x.innerText.trim()).join(' / ') : null }""", label)


async def board_state(page) -> dict:
    labels = ("Layers", "Delivery Format", "PCB Thickness", "Material Type", "Surface Finish", "Outer Copper Weight",
              "Inner Copper Weight", "Specify Stackup", "Layer Stackup", "Impedance Control", "Via Covering",
              "Via Plating Method", "Min via hole size/diameter", "Board Outline Tolerance", "Confirm Production file",
              "Mark on PCB", "Electrical Test", "PCBA Type", "Assembly Side", "Edge Rails/Fiducials",
              "Confirm Parts Placement", "Parts Selection")
    return {label: await selected(page, label) for label in labels}


def charges_block(text: str) -> dict:
    block = section(text, "Charge Details", "Online Chat")
    ship = re.search(r"Shipping Estimate\s*\n\s*(\$[\d.,]+)\s*\n\s*([^\n]+)\n\s*([^\n]+)\n(?:\s*Weight\s*\n\s*([\d.]+\s*kg))?", block)
    return {"text": block, "pairs": parse_pairs(block),
            "shipping": {"price": ship.group(1), "method": ship.group(2).strip(), "days": ship.group(3).strip(),
                         "weight": ship.group(4)} if ship else None}


async def capture_view(page, out: Path, origin, size) -> list[dict]:
    """Calibrated tiles covering the board in the current preview view."""
    out.mkdir(parents=True, exist_ok=True)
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
        await page.screenshot(path=str(out / f"tile{index}.png"))
        (out / f"tile{index}.json").write_text(json.dumps(transform))
        record.append({"tile": index, "centre_mm": [mm_x, mm_y], "transform": transform})
    await page.evaluate("document.querySelector('i[class*=adapt-window-icon]').click()")
    await page.wait_for_timeout(1500)
    return record


FILE_MODE = {"single": "Single Piece", "panel": "Complete File"}  # "..., pls help me repeat the data" / "..., just proceed with my own files"
BOARDS_PER_PCBA_UNIT = {"single": 1, "panel": PANEL_COLS_ROWS[0] * PANEL_COLS_ROWS[1]}


LCSC = re.compile(r"\bC\d{3,}\b")


def bom_row(cells: list[str]) -> dict | None:
    """JLC's BOM table row: Top Designator, Bottom Designator, Comment, Footprint, Matched Part Detail, Qty..."""
    if len(cells) < 5:
        return None
    refs = [r.strip() for c in cells[:2] for r in c.split(",") if r.strip()]
    lcsc = set(LCSC.findall(cells[4]))
    qty = int(cells[5]) if len(cells) > 5 and re.fullmatch(r"\d+", cells[5]) else None
    return {"refs": refs, "lcsc": lcsc, "qty": qty}


def check_u1_quantity(result: dict, args) -> None:
    """JLC's purchase quantity for U1 (one per board, no attrition) must equal the boards assembled."""
    per_unit = BOARDS_PER_PCBA_UNIT[args.inputs]
    boards = per_unit * args.pcba_qty
    result["boards_assembled"] = boards
    want = {"U1"} if args.inputs == "single" else {f"U1_{i}" for i in range(per_unit)}
    rows = [row for row in map(bom_row, result["parts"]) if row and want & set(row["refs"])]
    if len(rows) != 1 or set(rows[0]["refs"]) != want or rows[0]["qty"] is None:
        raise jq.QuoteError(f"U1 is not one row covering {sorted(want)} with a quantity: {rows}")
    result["u1_jlc_qty"] = rows[0]["qty"]
    if rows[0]["qty"] != boards:
        raise jq.QuoteError(f"JLC buys {rows[0]['qty']} of U1 for {boards} boards: the BOM quantity is being multiplied wrongly")


async def confirm_bom_rows(page, lcsc_by_reference: dict[str, str]) -> list[dict]:
    """Tick a row JLC left unticked only when its matched LCSC is exactly the BOM's for every designator in it."""
    done = []
    for _ in range(20):
        target = None
        for row in await page.locator("tr:has(label.el-checkbox:not(.is-checked)):visible").element_handles():
            cells = await row.evaluate("r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))")
            if bom_row(cells):
                target = (row, cells)
                break
        if target is None:
            return done
        row, cells = target
        parsed = bom_row(cells)
        wanted = {lcsc_by_reference.get(r) for r in parsed["refs"]}
        if (not parsed["refs"] or len(parsed["lcsc"]) != 1 or None in wanted or parsed["lcsc"] != wanted
                or "No Part Selected" in cells[4]):
            raise jq.QuoteError(f"not ticking {parsed['refs']}: JLC matched {sorted(parsed['lcsc'])}, BOM says {sorted(map(str, wanted))}")
        boxes = await row.query_selector_all("label.el-checkbox")
        if len(boxes) != 1:
            raise jq.QuoteError(f"row {parsed['refs']} has {len(boxes)} checkboxes")
        await boxes[0].click()
        await page.wait_for_timeout(2500)
        done.append({"designators": ",".join(parsed["refs"]), "lcsc": next(iter(parsed["lcsc"]))})
    raise jq.QuoteError("rows still unticked after 20 attempts")


async def unchecked_rows(page) -> list[dict]:
    """BOM rows whose select checkbox JLC left unticked, with the warning icon's tooltip."""
    rows = []
    handles = await page.locator("tr:has(.el-checkbox:not(.is-checked)):visible").element_handles()
    for row in handles:
        cells = await row.evaluate("r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))")
        if len(cells) < 5:
            continue
        tooltip = ""
        icon = await row.query_selector("i[class*=warn], i[class*=icon-tip], i[class*=info], i[class*=question], .el-tooltip")
        if icon:
            await icon.hover()
            await page.wait_for_timeout(1200)
            tooltip = await page.evaluate("""() => [...document.querySelectorAll('.el-tooltip__popper, .el-popover, [role=tooltip]')]
                .filter(e => e.offsetParent && getComputedStyle(e).display != 'none').map(e => e.innerText.trim()).join(' | ')""")
        lcsc = next((m for c in cells for m in re.findall(r"\bC\d{3,}\b", c)), "")
        designators = next((c for c in cells if re.match(r"^[A-Z]+\d+(_\d+)?", c)), "")
        rows.append({"designators": designators, "lcsc": lcsc, "cells": cells, "tooltip": tooltip})
    return rows


async def run(args, out: Path, result: dict, uploads: dict) -> None:
    async with await jq.open_browser(headed=False) as context:
        await guard_network(context, out, result)
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(45000)
        try:
            await flow(page, args, out, result, uploads)
        except Exception as error:
            result["error"] = f"{type(error).__name__}: {error}"[:2000]
            await page.screenshot(path=str(out / "failure.png"), full_page=True)
            (out / "failure.txt").write_text(page.url + "\n\n" + await jq.body_text(page), encoding="utf-8")
            raise
        finally:
            result["cart_badge_end"] = await cart_count(page)


async def flow(page, args, out: Path, result: dict, uploads: dict) -> None:
    # 1. Board options.
    await upload_gerbers(page, uploads["gerbers"])
    text = await jq.body_text(page)
    if "Sign In" in text.split("Online PCB Quote")[0]:
        raise jq.QuoteError("the saved JLC session is not signed in")
    result["detected"] = re.search(r"Detected[^\n]*", text).group(0)
    result["defaults_after_upload"] = await board_state(page)
    if args.inputs == "panel":
        await jq.guarded_click(page, 'button:visible:text-is("Panel by Customer")')
        await page.wait_for_timeout(2500)
        await set_field_after_label(page, "Panel Format", 1, PANEL_COLS_ROWS[0])
        await set_field_after_label(page, "Panel Format", 2, PANEL_COLS_ROWS[1])
        result["panel_format_inputs"] = await page.evaluate(
            """() => [...document.querySelectorAll('input')].filter(e => e.offsetParent).map(e => e.value).slice(0, 8)""")
    if args.stackup != "No":
        await option(page, "Specify Stackup", "Yes")
        # "Yes" opens a Layer Stackup dialog: pick the stackup there and close it with its Confirm.
        dialog = '.el-dialog__wrapper:visible:has-text("Layer Stackup")'
        if await page.locator(dialog).count():
            await jq.guarded_click(page, f'{dialog} button:visible:text-is("{args.stackup}")')
            await page.wait_for_timeout(1500)
            await page.screenshot(path=str(out / "1-stackup-dialog.png"))
            await jq.guarded_click(page, f'{dialog} >> text="Confirm" >> visible=true')
            await page.wait_for_timeout(2500)
        else:
            await option(page, "Layer Stackup", args.stackup)
        if await selected(page, "Layer Stackup") != args.stackup:
            raise jq.QuoteError(f"Layer Stackup reads {await selected(page, 'Layer Stackup')!r}, not {args.stackup}")
    await option(page, "Surface Finish", "LeadFree HASL")
    if args.pcb_qty != 5:
        await pick_pcb_qty(page, args.pcb_qty)
    await dump(page, out, "1-board-hasl")
    result["bare_hasl"] = charges_block(await jq.body_text(page))
    await option(page, "Surface Finish", "ENIG")
    await dump(page, out, "1-board-enig")
    result["bare_enig"] = charges_block(await jq.body_text(page))

    # 2. Standard assembly, both sides.
    await jq.guarded_click(page, "div.switch-box")
    await page.wait_for_timeout(2500)
    await jq.guarded_click(page, 'button:visible:text-is("Standard")')
    await page.wait_for_timeout(2000)
    await jq.guarded_click(page, f'button:visible:text-is("{jq.ASSEMBLY_SIDE_LABELS["both"]}")')
    await page.wait_for_timeout(2000)
    if args.pcba_qty is not None:
        exact = f'xpath=//*[normalize-space(text())="PCBA Qty"]/following::button[normalize-space(.)="{args.pcba_qty}"][1]'
        if await page.locator(exact).count():
            await jq.guarded_click(page, exact)
        else:
            field = page.locator('input[placeholder="Custom Qty"]:visible').first
            await field.fill(str(args.pcba_qty))
            await field.evaluate("e => { e.dispatchEvent(new Event('change', {bubbles: true})); e.blur(); }")
        await page.wait_for_timeout(2500)
    await page.wait_for_function("document.body.innerText.includes('Standard PCBA Price')")
    if args.edge_rails:
        result["assembly_page_jlc_rails_default"] = charges_block(await dump(page, out, "2-assembly-jlc-rails"))
        await option(page, "Edge Rails/Fiducials", args.edge_rails)
    text = await dump(page, out, "2-assembly-enig")
    result["pcba_qty_shown"] = re.search(r"PCBA Qty\s*\n([^\n]*)", text).group(1).strip() if "PCBA Qty" in text else None
    result["assembly_form"] = section(text, "PCB Assembly", "Stencil")
    result["assembly_page_enig"] = charges_block(text)
    result["board_state"] = await board_state(page)
    await option(page, "Surface Finish", "LeadFree HASL")
    result["assembly_page_hasl"] = charges_block(await dump(page, out, "2-assembly-hasl"))
    await option(page, "Surface Finish", "ENIG")
    text = await dump(page, out, "2-assembly-final")
    result["assembly_page_final"] = charges_block(text)
    result["board_state_final"] = await board_state(page)
    if result["board_state_final"].get("Surface Finish") != "ENIG":
        raise jq.QuoteError(f"surface finish did not return to ENIG: {result['board_state_final'].get('Surface Finish')}")
    if args.stop_after == "board":
        return

    # 3. Leave the board page, once the price has finished recalculating
    # (a NEXT clicked mid-recalculation was ignored once).
    try:
        await page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    await page.wait_for_timeout(4000)
    require_no_blocked(result)
    await next_step(page, result, "board")
    await page.wait_for_timeout(1500)
    await page.screenshot(path=str(out / "3-after-board-next.png"))
    await page.wait_for_url(re.compile(r"smt-order|passport"), timeout=90000)
    await page.wait_for_timeout(5000)
    await jq.require_signed_in(page)
    result["order_url"] = page.url.split("?")[0]
    try:
        await page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    await dump(page, out, "3-smt-pcb")
    if args.stop_after == "smt":
        return

    # 4. BOM and placement upload.
    require_no_blocked(result)
    await next_step(page, result, "smt")
    await page.wait_for_function("document.querySelectorAll('input[type=file]').length >= 2", timeout=60000)
    await page.wait_for_timeout(2000)
    await dump(page, out, "4-bom-upload")
    # "File provided as": the panel BOM/CPL already list all six boards
    # (REF_0..REF_5), so JLC must not repeat them; its default "Single Piece,
    # pls help me repeat the data" multiplies every quantity by the six
    # boards per panel again (U1 came out 72 for 2 panels instead of 12).
    if await page.locator("button.jlc-wm-button:visible").count() == 0:
        # JLC offers the choice only for "Panel by Customer"; a single board is one piece.
        if args.inputs == "panel":
            raise jq.QuoteError("the BOM page offers no 'File provided as' choice for the customer panel")
        result["file_provided_as"] = "not offered (single PCB)"
    else:
        file_mode = FILE_MODE[args.inputs]
        await jq.guarded_click(page, f'button.jlc-wm-button:visible:has-text("{file_mode}")')
        await page.wait_for_timeout(2000)
        if await page.locator('.el-popover:visible, .el-message-box__wrapper:visible').count():
            await dump(page, out, "4-file-mode-popover")
        result["file_provided_as"] = await page.evaluate("""() => [...document.querySelectorAll('button.jlc-wm-button')]
            .map(b => [b.innerText.trim(), b.className])""")
        chosen = [text for text, cls in result["file_provided_as"] if "border-primary" in cls]
        if len(chosen) != 1 or not chosen[0].startswith(file_mode):
            result["warnings"].append(f"could not confirm 'File provided as' from the button style ({chosen}); U1 quantity check decides")
    await dump(page, out, "4-bom-upload-mode")
    files = page.locator("input[type=file]")
    await files.nth(0).set_input_files(uploads["bom"].payload())
    await files.nth(1).set_input_files(uploads["cpl"].payload())
    await page.wait_for_timeout(3000)
    await jq.guarded_click(page, 'button:visible:has-text("Process BOM")')
    await page.wait_for_function("document.body.innerText.includes('parts detected')", timeout=180_000)
    await page.wait_for_timeout(4000)
    await dump(page, out, "5-bom-matched")
    result["parts_before_select"] = await jq.scrape_parts(page)
    result["selected_by_lcsc"] = await jq.select_unmatched_parts(page, jq.bom_lcsc_by_reference(uploads["bom"].data))
    await page.wait_for_timeout(3000)
    result["parts"] = await jq.scrape_parts(page)
    text = await dump(page, out, "5-bom-final")
    flat = " ".join(text.split())
    summary = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
    result["bom_summary"] = re.search(r"Total\s+\d+\s+parts detected.{0,300}", flat).group(0) if "parts detected" in flat else None
    if summary:
        result["parts_detected"], result["parts_confirmed"] = int(summary.group(1)), int(summary.group(2))
        if summary.group(1) != summary.group(2):
            result["warnings"].append("JLC did not confirm every part")
    check_u1_quantity(result, args)
    result["unchecked_rows"] = await unchecked_rows(page)
    if result["unchecked_rows"] and args.unselected == "confirm-bom-lcsc":
        result["confirmed_rows"] = await confirm_bom_rows(page, jq.bom_lcsc_by_reference(uploads["bom"].data))
        await page.wait_for_timeout(3000)
        result["parts"] = await jq.scrape_parts(page)
        await dump(page, out, "5-bom-confirmed")
        result["unchecked_rows_after_confirm"] = await unchecked_rows(page)
        if result["unchecked_rows_after_confirm"]:
            raise jq.QuoteError(f"rows still unticked: {[r['designators'] for r in result['unchecked_rows_after_confirm']]}")
        check_u1_quantity(result, args)
    elif result["unchecked_rows"]:
        result["warnings"].append("JLC left BOM rows unselected: " + "; ".join(
            f"{r['designators']} {r['lcsc']} ({r['tooltip']})" for r in result["unchecked_rows"]))
    if args.stop_after == "bom":
        return

    # 5. Placement preview.
    require_no_blocked(result)
    await next_step(page, result, "smt")
    await page.wait_for_timeout(5000)
    if await page.locator("canvas").count() == 0:
        # A dialog (e.g. about unselected parts) may stand between the BOM and the preview.
        text = await dump(page, out, "6-after-bom-next")
        if "Project has unselected parts" in text:
            if args.unselected != "do-not-place":
                raise jq.QuoteError("JLC asks about unselected parts; rerun with --unselected do-not-place to price without them")
            result["warnings"].append("PRICE EXCLUDES the unselected BOM rows above: answered JLC's 'Project has unselected parts' with 'Do not place'")
            box = 'div:visible:has-text("Project has unselected parts") >> button:visible:text-is("Do not place")'
            if await page.locator(box).count() < 1:
                raise jq.QuoteError("the 'Do not place' button is not in the unselected-parts dialog")
            await jq.guarded_click(page, box)
            await page.wait_for_timeout(5000)
    await page.wait_for_selector("canvas", timeout=180_000)
    await page.wait_for_timeout(12000)
    body = await jq.body_text(page)
    if "offset from the PCB" in body:
        result["warnings"].append("JLC reports placements offset from the PCB")
        await dump(page, out, "6-offset-dialog")
        await jq.guarded_click(page, 'text="Cancel" >> visible=true')
        await page.wait_for_timeout(2000)
    await dump(page, out, "6-preview")
    if args.preview:
        origin, size = OUTLINE[args.inputs]
        await jq.guarded_click(page, 'text="2D" >> visible=true')
        await page.wait_for_timeout(5000)
        await page.screenshot(path=str(out / "preview-top-full.png"))
        (out / "preview-controls.txt").write_text("\n".join(await page.evaluate(
            "() => [...document.querySelectorAll('*')].filter(e => e.offsetParent && e.children.length == 0 && (e.innerText||'').trim()"
            " && (e.innerText||'').trim().length < 30).map(e => e.tagName + ' | ' + e.className.toString().slice(0,50) + ' | ' + e.innerText.trim())")))
        await page.evaluate(jq.VIEW_HELPERS)
        result["preview_top"] = await capture_view(page, out / "preview", origin, size)
        for candidate in BOTTOM_VIEW_CANDIDATES:
            if await page.locator(candidate).count():
                await jq.guarded_click(page, candidate)
                await page.wait_for_timeout(6000)
                result["bottom_selector"] = candidate
                await page.screenshot(path=str(out / "preview-bottom-full.png"))
                (out / "6-preview-bottom.txt").write_text(page.url + "\n\n" + await jq.body_text(page), encoding="utf-8")
                result["preview_bottom"] = await capture_view(page, out / "preview" / "bottom", origin, size)
                break
        else:
            result["warnings"].append("no bottom-view control found in the placement preview")
    if args.stop_after == "preview":
        return

    # 6. Price. Disable ordering buttons, read it and stop.
    require_no_blocked(result)
    await next_step(page, result, "smt")
    await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=180_000)
    await jq.disable_ordering(page)
    await page.wait_for_timeout(5000)
    await jq.disable_ordering(page)
    text = await dump(page, out, "7-price")
    result["charges"] = jq.parse_charges(text)
    result["price_page"] = charges_block(text)
    result["price_text"] = section(text, "Charge Details", "Online Chat") or text[:6000]
    result["cart_badge_at_price_page"] = await cart_count(page)
    require_no_blocked(result)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--inputs", choices=("single", "panel"), required=True)
    parser.add_argument("--stackup", default="JLC04161H-7628", help='"No" leaves Specify Stackup at the page default')
    parser.add_argument("--pcb-qty", type=int, default=5)
    parser.add_argument("--pcba-qty", type=int, required=True)
    parser.add_argument("--edge-rails", choices=("Added by Customer", "Added by JLCPCB"))
    parser.add_argument("--unselected", choices=("stop", "confirm-bom-lcsc", "do-not-place"), default="stop",
                        help="answer to JLC's 'Project has unselected parts' (never substitutes a part)")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--stop-after", choices=("board", "smt", "bom", "preview"))
    parser.add_argument("--inputs-dir", default="inputs", help="inputs* snapshot directory in this directory")
    args = parser.parse_args()
    if args.pcba_qty < 1 or args.pcb_qty < 1 or args.pcba_qty > args.pcb_qty:
        parser.error("quantities must be positive and PCBA qty at most PCB qty")
    uploads = load_inputs(args.inputs, HERE / args.inputs_dir)  # validated before the browser starts
    out = args.out if args.out.is_absolute() else HERE / args.out
    out.mkdir(parents=True, exist_ok=False)  # fresh directory per run
    result: dict = {"config": {k: str(v) for k, v in vars(args).items() if k != "out"},
                    "uploads": {k: {"path": str(u.path.relative_to(HERE)), "sha256": u.sha256} for k, u in uploads.items()},
                    "warnings": []}
    try:
        asyncio.run(run(args, out, result, uploads))
        status = 0
    except Exception as error:  # noqa: BLE001 - recorded in quote.json
        print("FAILED:", error)
        status = 2
    if "charges" in result:
        jq.charge_warnings(result)
    (out / "quote.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    for key in ("bare_hasl", "bare_enig", "assembly_page_hasl", "assembly_page_final"):
        if key in result:
            print(key, result[key]["pairs"], result[key]["shipping"])
    for label, value in result.get("charges", {}).items():
        print(f"{label:38} ${value:9.2f}")
    print("blocked:", result.get("blocked_requests"), "cart:", result.get("cart_badge_end"))
    print("warnings:", result["warnings"])
    return status


if __name__ == "__main__":
    raise SystemExit(main())
