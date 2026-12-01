"""Shared read-only helpers for the Treddy Rev H JLCPCB quote."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
ESP32TAP_TOOLS = REPO / "hardware" / "Esp32Tap" / "tools"
if str(ESP32TAP_TOOLS) not in sys.path:
    sys.path.insert(0, str(ESP32TAP_TOOLS))
import jlc_quote as jq  # noqa: E402

INPUTS = HERE / "inputs"
# Pin uploads strictly to this directory's staged inputs snapshot.
jq.UPLOAD_ALLOWED_DIRS = (INPUTS,)


def input_sets(base: Path = INPUTS) -> dict:
    return {
        "single": {
            "gerbers": base / "Treddy-gerbers.zip",
            "bom": base / "BOM.csv",
            "cpl": base / "CPL.csv",
        },
        "panel": {
            "gerbers": base / "panel" / "Treddy-panel-gerbers.zip",
            "bom": base / "panel" / "BOM.csv",
            "cpl": base / "panel" / "CPL.csv",
        },
    }


def load_inputs(which: str, base: Path = INPUTS) -> dict:
    """Load validated upload bytes from inputs/ inside this directory."""
    base = Path(base)
    if base.parent.resolve() != HERE or not base.name.startswith("inputs"):
        raise SystemExit(f"--inputs-dir must be an inputs* directory in {HERE}")
    jq.UPLOAD_ALLOWED_DIRS = (base,)
    return {kind: jq.load_upload(path, kind) for kind, path in input_sets(base)[which].items()}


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


CONTROLS_JS = """() => [...document.querySelectorAll('button, a, [role=button], [role=tab], .el-tabs__item, label, input, i[class*=icon]')]
  .filter(e => e.offsetParent || e.getClientRects().length)
  .map(e => { const r = e.getBoundingClientRect();
     return [e.tagName, (e.id||''), (e.className && e.className.baseVal === undefined ? e.className : '').toString().slice(0,60),
             (e.innerText||e.value||e.getAttribute('title')||e.getAttribute('aria-label')||'').trim().replace(/\\s+/g,' ').slice(0,60),
             e.disabled ? 'disabled' : '', Math.round(r.x)+','+Math.round(r.y)+' '+Math.round(r.width)+'x'+Math.round(r.height)].join(' | ') })"""


async def dump(page, out: Path, name: str) -> str:
    text = await jq.body_text(page)
    (out / f"{name}.txt").write_text(page.url + "\n\n" + text, encoding="utf-8")
    (out / f"{name}.controls.txt").write_text("\n".join(await page.evaluate(CONTROLS_JS)), encoding="utf-8")
    await page.screenshot(path=str(out / f"{name}.png"), full_page=True)
    return text


async def cart_count(page) -> str:
    return await page.evaluate("""() => { const e = document.querySelector('[class*=cart] sup, [class*=cart] [class*=badge], .el-badge__content');
        return e ? e.innerText.trim() : '?' }""")


async def upload_gerbers(page, upload) -> None:
    await page.goto(jq.JLC_QUOTE_URL, wait_until="load")
    try:
        await page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    await page.wait_for_function("() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Add gerber file'))")
    await page.set_input_files("input[type=file]", upload.payload())
    await page.wait_for_function("() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Re-Upload'))", timeout=180_000)
    await page.wait_for_timeout(5000)


def section(text: str, start: str, end: str) -> str:
    i = text.find(start)
    j = text.find(end, i + 1) if i >= 0 else -1
    return text[i:j if j > 0 else None] if i >= 0 else ""


def parse_pairs(text: str) -> dict[str, str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return {a: b for a, b in zip(lines, lines[1:]) if re.fullmatch(r"\$[\d,]+\.\d\d", b) and not a.startswith("$")}
