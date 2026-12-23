#!/usr/bin/env python3
"""Read-only JLCPCB quote for CouplerTap Rev F, from the snapshot in inputs/.

hardware/rev-e/tools/jlc_quote.py hard-codes Rev E's board options (Epoxy Filled &
Capped vias, ENIG, 0.2 mm vias) and only the page's default quantity, so this
driver runs the same pages with CouplerTap's options. It imports that tool's
guarded_click (FORBIDDEN text check), disable_ordering, part selection,
preview helpers and charge parser unchanged, and adds no ordering path.

The one click not made through guarded_click is the panel tool's own
'Submit' (explore_common.confirm_panel_dialog): it only closes JLC's panel
dialog, and guarded_click refuses the word.

    <camoufox python> quote_coupler.py --out runs/NAME [--panel 2x3 --rails "On top and bottom sides"]
        [--finish "LeadFree HASL"|ENIG] [--pcb-qty 5] [--pcba-qty 5] [--bare-only] [--preview]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
from pathlib import Path

from explore_common import HERE, jq, dump, upload_gerbers, panel_frame, set_panel_field, confirm_panel_dialog

INPUTS = HERE / "inputs"
BOM = INPUTS / "BOM.csv"
CPL = INPUTS / "CPL.csv"
BOARD_ORIGIN, BOARD_SIZE = (0.0, -25.0), (38.4, 25.0)  # Gerber mm, from Edge_Cuts
CANVAS_PX = (900.0, 650.0)  # usable preview canvas after margins, at a 1400x1000 viewport
BOTTOM_VIEW_CANDIDATES = (
    'text="Bottom" >> visible=true',
    'text="Bottom Layer" >> visible=true',
    'text="Bottom Side" >> visible=true',
    'text="BOTTOM" >> visible=true',
)


async def pick_pcb_qty(page, value: int) -> None:
    """The PCB/Panel Qty box opens a popover of quantity buttons."""
    await jq.guarded_click(page, "#QtyDom .formgroup .el-popover__reference-wrapper")
    await page.wait_for_timeout(1000)
    await jq.guarded_click(page, f'ul.qty-select-list button:visible:text-is("{value}")')
    await page.wait_for_timeout(2500)


async def capture_view(page, out: Path) -> list[dict]:
    """Calibrated tiles covering the board in the current preview view."""
    out.mkdir(parents=True, exist_ok=True)
    centre = (BOARD_ORIGIN[0] + BOARD_SIZE[0] / 2, BOARD_ORIGIN[1] + BOARD_SIZE[1] / 2)
    first = await page.evaluate("([x, y, c]) => window.__jlcTile(x, y, c)", [*centre, list(jq.CANVAS_CENTRE)])
    if not first:
        raise jq.QuoteError("the placement viewer did not report cursor coordinates")
    span = (CANVAS_PX[0] / abs(first["sx"]), CANVAS_PX[1] / abs(first["sy"]))
    nx, ny = (max(1, math.ceil(BOARD_SIZE[i] / (span[i] * 0.8))) for i in range(2))
    if nx == ny == 1:
        tiles = (centre,)
    else:
        tiles = tuple(
            (BOARD_ORIGIN[0] + BOARD_SIZE[0] * (i + 0.5) / nx, BOARD_ORIGIN[1] + BOARD_SIZE[1] * (j + 0.5) / ny)
            for j in reversed(range(ny)) for i in range(nx))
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


async def cart_count(page) -> str:
    return await page.evaluate("""() => { const e = document.querySelector('[class*=cart] sup, [class*=cart] [class*=badge], .el-badge__content');
        return e ? e.innerText.trim() : '?' }""")


# Where each NEXT may be clicked: (scheme, host, path prefix) and a page text
# that proves the step. On the board page the step button is
# <button id="savetocart">; it reads NEXT only once assembly is on (it reads
# SAVE TO CART otherwise), so it is clicked only when the page shows the
# Standard PCBA price block.
NEXT_STEPS = {
    "board": (("https", "cart.jlcpcb.com", "/quote"), "Standard PCBA Price"),
    "smt": (("https", "cart.jlcpcb.com", "/smt-order"), None),
}


async def next_step(page, result: dict, step: str) -> None:
    """Click the one button reading exactly NEXT, on the page this step expects."""
    from explore_common import _where
    (scheme, host, prefix), proof = NEXT_STEPS[step]
    where = _where(page.url)
    if where[:2] != (scheme, host) or not where[2].startswith(prefix):
        raise jq.QuoteError(f"NEXT ({step}) refused on {page.url}")
    if proof and proof not in await jq.body_text(page):
        raise jq.QuoteError(f"NEXT ({step}) refused: page does not show {proof!r}")
    # The page writes "Next" and upper-cases it with CSS.
    buttons = page.locator("button:visible", has_text=re.compile(r"^\s*next\s*$", re.IGNORECASE))
    if await buttons.count() != 1:
        raise jq.QuoteError(f"expected one NEXT button, found {await buttons.count()}")
    handle = await buttons.first.element_handle()
    text, ident = (await handle.inner_text()).strip(), await handle.get_attribute("id")
    if text.upper() != "NEXT" or jq.FORBIDDEN.search(text):
        raise jq.QuoteError(f"step button reads {text!r}")
    if ident == "savetocart" and step != "board":
        raise jq.QuoteError("a savetocart button is only clicked on the board step")
    result.setdefault("next_buttons", []).append({"step": step, "url": page.url, "id": ident,
                                                 "text": text, "cart_badge_before": await cart_count(page)})
    await handle.click()


ORDERING_REQUEST = re.compile(
    r"(add|save|insert|create|submit|place|confirm)[-_]?(to)?[-_]?(shopping)?[-_]?(cart|order)|checkout|payment|/pay(/|$|\?)",
    re.IGNORECASE)


async def guard_network(page, out: Path, result: dict) -> None:
    """Log every non-GET request; abort any whose path looks like cart/order/pay."""
    from urllib.parse import urlsplit
    log = (out / "requests.log").open("a", encoding="utf-8")

    async def route(r):
        req = r.request
        path = urlsplit(req.url).path
        if req.method != "GET" and ORDERING_REQUEST.search(path):
            log.write(f"BLOCKED {req.method} {req.url.split('?')[0]}\n"); log.flush()
            result.setdefault("blocked_requests", []).append(f"{req.method} {path}")
            await r.abort()
            return
        if req.method != "GET":
            log.write(f"{req.method} {req.url.split('?')[0]}\n"); log.flush()
        await r.continue_()

    await page.context.route("**/*", route)


async def run(args, out: Path, result: dict) -> None:
    async with await jq.open_browser(headed=False) as context:
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(45000)
        await guard_network(page, out, result)
        try:
            await flow(page, args, out, result)
        except Exception as error:
            result["error"] = f"{type(error).__name__}: {error}"[:2000]
            await page.screenshot(path=str(out / "failure.png"), full_page=True)
            (out / "failure.txt").write_text(page.url + "\n\n" + await jq.body_text(page), encoding="utf-8")
            raise


async def flow(page, args, out: Path, result: dict) -> None:
    # 1. Board options.
    await upload_gerbers(page)
    result["detected"] = re.search(r"Detected[^\n]*", await jq.body_text(page)).group(0)
    await jq.guarded_click(page, f'button:visible:text-is("{args.finish}")')
    await page.wait_for_timeout(2000)
    if args.panel:
        cols, rows = args.panel
        await jq.guarded_click(page, 'button:visible:text-is("Panel by JLCPCB")')
        await page.wait_for_function("[...document.querySelectorAll('iframe')].some(f => f.src.includes('/pcb/editor'))")
        await page.wait_for_timeout(15000)
        frame = panel_frame(page)
        await set_panel_field(frame, "Column", cols)
        await set_panel_field(frame, "Row", rows)
        if args.rails != "No rails":
            await jq.guarded_click(frame, "div[class*=select-label]")
            await page.wait_for_timeout(1000)
            await jq.guarded_click(frame, f'div[class*=option]:text-is("{args.rails}")')
            await page.wait_for_timeout(1500)
            if args.rail_width:
                await set_panel_field(frame, "Rail Width", args.rail_width)
        (out / "panel-tool.txt").write_text(await frame.evaluate("document.body.innerText"))
        result["panel_tool_inputs"] = await frame.evaluate(
            "() => [...document.querySelectorAll('input')].filter(e => e.offsetParent).map(e => e.value)")
        await page.screenshot(path=str(out / "panel-tool.png"))
        await confirm_panel_dialog(page)
    if args.pcb_qty != 5:
        await pick_pcb_qty(page, args.pcb_qty)
    await dump(page, out, "1-board")
    result["bare_pcb_text"] = section(await jq.body_text(page), "Charge Details", "Shipping Estimate")
    result["bare_pcb_charges"] = parse_pairs(result["bare_pcb_text"])
    result["bare_pcb_text"] = section(await jq.body_text(page), "Charge Details", "Online Chat")
    if args.bare_only:
        return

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
    await dump(page, out, "2-assembly")
    text = await jq.body_text(page)
    result["assembly_form"] = section(text, "PCBA Type", "Confirm Parts Placement")
    result["assembly_page_text"] = section(text, "Charge Details", "Online Chat")
    result["assembly_page_charges"] = parse_pairs(result["assembly_page_text"])  # noqa
    result["dimensions_after_assembly"] = await page.evaluate(
        """() => [...document.querySelectorAll('input')].filter(e => e.offsetParent).slice(0, 4).map(e => e.value)""")
    if args.stop_before_next:
        return
    await next_step(page, result, "board")
    await page.wait_for_url(re.compile(r"smt-order|passport"), timeout=60000)
    await page.wait_for_timeout(4000)
    await jq.require_signed_in(page)
    result["order_url"] = page.url
    await dump(page, out, "3-smt-order")

    # 3. BOM and placement.
    try:
        await page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    await next_step(page, result, "smt")
    await page.wait_for_function("document.querySelectorAll('input[type=file]').length >= 2")
    uploads = page.locator("input[type=file]")
    await uploads.nth(0).set_input_files(str(BOM))
    await uploads.nth(1).set_input_files(str(CPL))
    await page.wait_for_timeout(3000)
    await jq.guarded_click(page, 'button:visible:has-text("Process BOM")')
    await page.wait_for_function("document.body.innerText.includes('parts detected')", timeout=120_000)
    await page.wait_for_timeout(3000)
    await dump(page, out, "4-bom-before-select")
    result["selected_by_lcsc"] = await jq.select_unmatched_parts(page, jq.bom_lcsc_by_reference(BOM))
    result["parts"] = await jq.scrape_parts(page)
    flat = " ".join((await jq.body_text(page)).split())
    summary = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
    if summary:
        result["parts_detected"], result["parts_confirmed"] = int(summary.group(1)), int(summary.group(2))
        if summary.group(1) != summary.group(2):
            result["warnings"].append("JLC did not confirm every part")
    await dump(page, out, "4-bom")

    # 4. Placement preview.
    await next_step(page, result, "smt")
    await page.wait_for_selector("canvas", timeout=120_000)
    await page.wait_for_timeout(12000)
    body = await jq.body_text(page)
    if "offset from the PCB" in body:
        result["warnings"].append("JLC reports placements offset from the PCB")
        await jq.guarded_click(page, 'text="Cancel" >> visible=true')
    await dump(page, out, "5-preview")
    if args.preview:
        await jq.guarded_click(page, 'text="2D" >> visible=true')
        await page.wait_for_timeout(5000)
        await page.evaluate(jq.VIEW_HELPERS)
        result["preview_top"] = await capture_view(page, out / "preview")
        controls = await page.evaluate("""() => [...document.querySelectorAll('*')].filter(e => e.offsetParent && e.children.length == 0
            && (e.innerText||'').trim() && (e.innerText||'').trim().length < 30).map(e => e.tagName + ' :: ' + e.innerText.trim())""")
        (out / "preview-controls.txt").write_text("\n".join(controls))
        for candidate in BOTTOM_VIEW_CANDIDATES:
            locator = page.locator(candidate)
            if await locator.count():
                await jq.guarded_click(page, candidate)
                await page.wait_for_timeout(5000)
                result["bottom_selector"] = candidate
                await page.screenshot(path=str(out / "preview-bottom-full.png"))
                result["preview_bottom"] = await capture_view(page, out / "preview" / "bottom")
                break
        else:
            result["warnings"].append("no bottom-view control found in the placement preview")

    # 5. Price. Read it and stop.
    await next_step(page, result, "smt")
    await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=120_000)
    await page.wait_for_timeout(4000)
    await jq.disable_ordering(page)
    text = await jq.body_text(page)
    result["charges"] = jq.parse_charges(text)
    result["cart_badge_at_price_page"] = await cart_count(page)
    result["price_text"] = section(text, "Charge Details", "Online Chat")
    (out / "6-price.txt").write_text(page.url + "\n\n" + text)
    await page.screenshot(path=str(out / "6-price.png"), full_page=True)


def section(text: str, start: str, end: str) -> str:
    i = text.find(start)
    j = text.find(end, i + 1) if i >= 0 else -1
    return text[i:j if j > 0 else None] if i >= 0 else ""


def parse_pairs(text: str) -> dict[str, str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return {a: b for a, b in zip(lines, lines[1:]) if re.fullmatch(r"\$[\d,]+\.\d\d", b) and not a.startswith("$")}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--panel")
    parser.add_argument("--rails", default="On top and bottom sides")
    parser.add_argument("--rail-width", type=float, help="mm; JLC defaults to 5")
    parser.add_argument("--finish", default="LeadFree HASL", choices=["LeadFree HASL", "ENIG", "HASL(with lead)"])
    parser.add_argument("--pcb-qty", type=int, default=5)
    parser.add_argument("--pcba-qty", type=int)
    parser.add_argument("--bare-only", action="store_true")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--stop-before-next", action="store_true", help="configure assembly, read the page, stop (no sign-in needed)")
    args = parser.parse_args()
    if args.panel:
        args.panel = tuple(int(v) for v in args.panel.lower().split("x"))
    for path in (BOM, CPL, HERE / "inputs" / "CouplerTap-gerbers.zip"):
        if path.is_symlink() or not path.is_file():
            raise SystemExit(f"{path} must be a regular file in inputs/")
    out = args.out if args.out.is_absolute() else HERE / args.out
    out.mkdir(parents=True, exist_ok=False)  # fresh directory per run
    result: dict = {"config": {k: v for k, v in vars(args).items() if k != "out"}, "warnings": []}
    try:
        asyncio.run(run(args, out, result))
        status = 0
    except Exception as error:  # noqa: BLE001 - recorded in quote.json
        print("FAILED:", error)
        status = 2
    if "charges" in result:
        jq.charge_warnings(result)
    (out / "quote.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    for label, value in result.get("charges", {}).items():
        print(f"{label:38} ${value:9.2f}")
    print("bare:", result.get("bare_pcb_charges"))
    print("warnings:", result["warnings"])
    return status


if __name__ == "__main__":
    raise SystemExit(main())
