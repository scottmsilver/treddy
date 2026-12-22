#!/usr/bin/env python3
"""Get a JLCPCB board-plus-assembly quote for Rev E without ordering anything.

Drives JLC's own quote pages in a browser, because JLC has no public quote
API for assembly: upload the Gerber archive, pick the board options, turn on
Standard assembly, upload the BOM and placement file, select any part JLC did
not match by its LCSC number, capture the placement preview, and read the
price. By default it stops on the last page and saves nothing: `guarded_click`
refuses any control whose text looks like cart, order or pay, and the
"SAVE TO CART" button is disabled in the page as soon as it appears.

`quote --save-to-cart --max-total USD` goes one step further and saves the
order to the account's cart, for the account owner to review and pay for. It
does so only if JLC raised no warning, every part is confirmed, the total is
at or under the limit given, and `jlc_rotation_check.py` passes on the preview
just captured. It never opens the cart's checkout, orders or pays.

Runs under a Python that has `camoufox` installed (not the system Python).
The session lives in a browser profile directory, so you sign in once:

    python tools/jlc_quote.py login            # opens a window; sign in yourself
    python tools/jlc_quote.py quote --out DIR  # headless from then on

`quote --out DIR` needs DIR new or empty, so no capture from an earlier run
can reach the rotation check. It writes DIR/quote.json (charges, matched parts, warnings), DIR/quote.png
and DIR/tile*.png + tile*.json, which `jlc_rotation_check.py` turns into a
per-part pin-1 verdict. Exit status is non-zero if JLC left a part unmatched,
warned that placements are offset from the board, or charged for hand
soldering.

Only files under UPLOAD_ALLOWED_DIRS are uploaded, never through a symbolic
link, and only once they parse as what they claim to be (a Gerber/drill zip,
a BOM or placement CSV). Each is read once, and those exact bytes are what
the page receives. `--save-to-cart` also requires them to match the Rev E
hashes in REV_E_SHA256.

This tool handles no password. If the saved session has expired it says so
and stops; run `login` again.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import json
import math
import os
import re
import stat
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JLC_QUOTE_URL = os.environ.get("JLC_QUOTE_URL", "https://cart.jlcpcb.com/quote")
PROFILE_DIR = Path(os.environ.get("JLC_PROFILE_DIR", Path.home() / ".cache" / "jlc-quote" / "profile"))

GERBERS = ROOT / "kicad" / "Esp32Tap-gerbers.zip"
BOM = ROOT / "bom" / "BOM.csv"
CPL = ROOT / "bom" / "CPL-positions.csv"

# The only places an upload may come from: Rev E's fab outputs and
# CouplerTap's fab tree. Anything else (tools/, the key file beside it, a
# home directory) is refused before the browser starts.
UPLOAD_ALLOWED_DIRS = (ROOT / "kicad", ROOT / "bom", ROOT.parent / "CouplerTap" / "fab")
# sha256 of the checked-in Rev E files: --save-to-cart uploads these bytes or
# nothing. Regenerating Rev E's fab files means reviewing and updating these.
REV_E_SHA256 = {
    "gerbers": "a22659b79d96e59ddb3c1b71a8a72e4432c8d52ffe83726e9aaacc3a0b5467bb",
    "bom": "3f1f839403734b5d5d65c05ac7118a2d1a5415a78f418237dbe476052ce706cc",
    "cpl": "5e7d7b67d97743317c090f1e6136c5fdbc296dfa8bd48fce297f3e4ba3f32bd4",
}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_ZIP_MEMBERS = 64
# Gerber layers (KiCad's Protel names and .gbr), drill files and the job file.
GERBER_MEMBER = re.compile(r"\.(g[tb][lsop]|gm\d+|g\d+|gko|gbr|gbrjob|drl|xln)$", re.IGNORECASE)
DRILL_MEMBER = re.compile(r"\.(drl|xln)$", re.IGNORECASE)
CSV_HEADERS = {
    "bom": {"Comment", "Designator", "Footprint", "LCSC Part #"},
    "cpl": {"Designator", "Mid X", "Mid Y", "Rotation", "Layer"},
}
UPLOAD_MIME = {"gerbers": "application/zip", "bom": "text/csv", "cpl": "text/csv"}

# Board options, by the quote page's own labels. See ORDERING.md for why.
BOARD_OPTIONS = (
    'text="Epoxy Filled & Capped"',
    'button:visible:text-is("ENIG")',
    'button:visible:has-text("0.2mm/(0.3/0.35mm)")',
)

# The customs description JLC requires before an order can be saved, by the
# page's own labels (the first is JLC's spelling).
PRODUCT_DESCRIPTION = ("Reserch\\Education\\DIY\\Entertainment", "DIY - HS Code 902300")
# The page writes the label in mixed case and upper-cases it with a style.
SAVE_TO_CART_LABEL = re.compile(r"^\s*save to cart\s*$", re.IGNORECASE)
# jlc_rotation_check.py needs KiCad's pcbnew, which lives in the system Python.
PCBNEW_PYTHON = os.environ.get("JLC_PCBNEW_PYTHON", "/usr/bin/python3")

FORBIDDEN = re.compile(r"cart|pay|checkout|place\s+order|submit|buy", re.IGNORECASE)

# Placement preview capture: four views that together cover the board, in
# Gerber millimetres (board spans X 100..195, Y -155..-97).
TILE_CENTRES = ((127, -113), (168, -113), (127, -137), (168, -137))
CANVAS_CENTRE = (495, 626)

# Standard PCBA has a 70 x 70 mm minimum, so a small board needs JLC
# panelization. "Panel by JLCPCB" opens JLC's panel tool, an iframe at
# /pcb/editor whose confirm button reads "Submit"; labels as seen on the live
# page 2026-11-28 (CouplerTap fab/quote-early/quote_coupler.py).
PANEL_BY_JLC_LABEL = "Panel by JLCPCB"
PANEL_ROW_LABEL = "Row"
PANEL_COLUMN_LABEL = "Column"
PANEL_RAIL_WIDTH_LABEL = "Rail Width"
PANEL_RAIL_OPTIONS = ("On top and bottom sides", "On left and right sides", "On four sides")
PANEL_NO_RAILS = "No rails"
PANEL_RAILS = PANEL_RAIL_OPTIONS[0]
PANEL_TOOL_PATH = "/pcb/editor"
QUOTE_PAGE = ("https", "cart.jlcpcb.com", "/quote")
PANEL_TOOL = ("https", "cart.jlcpcb.com", PANEL_TOOL_PATH)
ASSEMBLY_SIDE_LABELS = {"top": "Top Side", "both": "Both Sides"}  # "Both Sides": live page 2026-11-28
# Tiles needed to cover a board on the placement preview, at most this wide.
TILE_SPAN_MM = (60.0, 40.0)


@dataclass(frozen=True)
class QuoteConfig:
    """Everything that differs between boards. The defaults are Rev E exactly."""

    gerbers: Path = GERBERS
    bom: Path = BOM
    cpl: Path = CPL
    tiles: tuple[tuple[float, float], ...] = TILE_CENTRES
    assembly_side: str = "top"
    panel: tuple[int, int] | None = None  # (columns, rows) by JLC, with edge rails
    quantity: int = 5

    def is_rev_e(self) -> bool:
        return self == QuoteConfig()


def tiles_for_board(origin: tuple[float, float], size: tuple[float, float]) -> tuple[tuple[float, float], ...]:
    """Tile centres, in Gerber mm, covering a board whose lower-left is `origin`.

    Gerber Y runs the opposite way to the board's drawing, so the board spans
    X origin..origin+w and Y origin..origin+h as given; the caller passes the
    corner that makes this true (Rev E: origin (100, -155), size (95, 58)).
    """
    (ox, oy), (width, height) = origin, size
    nx, ny = max(1, math.ceil(width / TILE_SPAN_MM[0])), max(1, math.ceil(height / TILE_SPAN_MM[1]))
    return tuple((round(ox + width * (i + 0.5) / nx, 3), round(oy + height * (j + 0.5) / ny, 3))
                 for j in reversed(range(ny)) for i in range(nx))


def parse_tiles(text: str) -> tuple[tuple[float, float], ...]:
    """'127,-113;168,-113' -> ((127.0, -113.0), (168.0, -113.0))."""
    tiles = tuple(tuple(float(v) for v in pair.split(",")) for pair in text.split(";") if pair.strip())
    if not tiles or any(len(t) != 2 for t in tiles):
        raise ValueError(f"bad --tiles {text!r}: want 'x,y;x,y'")
    return tiles  # type: ignore[return-value]


VIEW_HELPERS = r"""
(() => {
  const c = document.querySelector('canvas');
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const move = (x, y) => {
    c.dispatchEvent(new PointerEvent('pointermove', {clientX: x, clientY: y, bubbles: true, pointerId: 1, pointerType: 'mouse'}));
    c.dispatchEvent(new MouseEvent('mousemove', {clientX: x, clientY: y, bubbles: true}));
  };
  const readout = () => {
    const e = [...document.querySelectorAll('*')].find(e => e.children.length < 3 && /^X:\s*-?[\d.]+mm/.test((e.innerText || '').trim()));
    return e ? e.innerText.match(/X:\s*(-?[\d.]+)mm\s*Y:\s*(-?[\d.]+)mm/) : null;
  };
  // Screen = scale * millimetres + offset, from the viewer's own cursor readout.
  const transform = async () => {
    const pts = [];
    for (const [x, y] of [[100, 300], [800, 900]]) {
      move(x, y); await sleep(250);
      const m = readout(); if (!m) return null;
      pts.push([x, y, +m[1], +m[2]]);
    }
    const sx = (pts[1][0] - pts[0][0]) / (pts[1][2] - pts[0][2]);
    const sy = (pts[1][1] - pts[0][1]) / (pts[1][3] - pts[0][3]);
    return {sx, sy, ox: pts[0][0] - sx * pts[0][2], oy: pts[0][1] - sy * pts[0][3]};
  };
  const wheel = async (x, y, d) => {
    c.dispatchEvent(new WheelEvent('wheel', {deltaY: d, clientX: x, clientY: y, bubbles: true, cancelable: true}));
    await sleep(250);
  };
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  window.__jlcTile = async (mmX, mmY, C) => {
    window.scrollTo(0, 0);
    document.querySelector('i[class*=adapt-window-icon]').click();
    await sleep(1200);
    for (let i = 0; i < 3; i++) await wheel(C[0], C[1], -120);
    // A zoom out about P followed by a zoom in about Q pans by (P - Q) / 2.
    for (let j = 0; j < 12; j++) {
      const t = await transform(); if (!t) return null;
      const d = [C[0] - (t.sx * mmX + t.ox), C[1] - (t.sy * mmY + t.oy)];
      if (Math.hypot(d[0], d[1]) < 6) break;
      await wheel(clamp(C[0] + d[0], 20, 970), clamp(C[1] + d[1], 270, 980), 120);
      await wheel(clamp(C[0] - d[0], 20, 970), clamp(C[1] - d[1], 270, 980), -120);
    }
    const t = await transform();
    move(5, 255);
    return t;
  };
})()
"""


class QuoteError(RuntimeError):
    pass


@dataclass(frozen=True)
class Upload:
    """A validated input file, held as the bytes that were checked."""

    kind: str
    path: Path
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def payload(self) -> dict:
        """What set_input_files receives: these bytes, not a path read again."""
        return {"name": self.path.name, "mimeType": UPLOAD_MIME[self.kind], "buffer": self.data}


def check_gerber_zip(path: Path, data: bytes) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise QuoteError(f"{path} is not a zip archive") from None
    with archive:
        members = archive.infolist()
        if not members or len(members) > MAX_ZIP_MEMBERS:
            raise QuoteError(f"{path} holds {len(members)} files")
        for member in members:
            name = member.filename
            if member.is_dir() or "/" in name or "\\" in name or name.startswith(".") or not GERBER_MEMBER.search(name):
                raise QuoteError(f"{path}: {name!r} is not a Gerber or drill file at the archive root")
        if sum(m.file_size for m in members) > MAX_UPLOAD_BYTES:
            raise QuoteError(f"{path} unpacks to more than {MAX_UPLOAD_BYTES} bytes")
        names = [m.filename for m in members]
        if not any(DRILL_MEMBER.search(n) for n in names) or all(DRILL_MEMBER.search(n) for n in names):
            raise QuoteError(f"{path} needs both Gerber layers and a drill file")
        if archive.testzip() is not None:
            raise QuoteError(f"{path} is corrupt")


def check_csv(path: Path, data: bytes, kind: str) -> None:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise QuoteError(f"{path} is not UTF-8 text") from None
    if "\0" in text:
        raise QuoteError(f"{path} is not text")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    missing = CSV_HEADERS[kind] - set(reader.fieldnames or ())
    if missing:
        raise QuoteError(f"{path} is not a {kind.upper()} file: no column {sorted(missing)}")
    if next(reader, None) is None:
        raise QuoteError(f"{path} has no rows")


def load_upload(path: Path, kind: str) -> Upload:
    """Read an input once, from an approved directory, and check its format."""
    path = Path(path)
    if path.is_symlink():
        raise QuoteError(f"{path} is a symbolic link; give the file itself")
    try:
        resolved = path.resolve(strict=True)
    except (FileNotFoundError, RuntimeError):
        raise QuoteError(f"missing {path}") from None
    if resolved != Path(os.path.abspath(path)):
        raise QuoteError(f"{path} goes through a symbolic link or '..'; give the real path")
    if not any(resolved.is_relative_to(Path(d).resolve()) for d in UPLOAD_ALLOWED_DIRS):
        raise QuoteError(f"{path} is not in an approved artifact directory: "
                         + ", ".join(str(d) for d in UPLOAD_ALLOWED_DIRS))
    try:
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except OSError as error:
        raise QuoteError(f"cannot open {path}: {error.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise QuoteError(f"{path} is not a regular file")
        if info.st_size > MAX_UPLOAD_BYTES:
            raise QuoteError(f"{path} is larger than {MAX_UPLOAD_BYTES} bytes")
        data = handle.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise QuoteError(f"{path} is larger than {MAX_UPLOAD_BYTES} bytes")
    if kind == "gerbers":
        check_gerber_zip(path, data)
    else:
        check_csv(path, data, kind)
    return Upload(kind, resolved, data)


def load_uploads(config: QuoteConfig) -> dict[str, Upload]:
    return {kind: load_upload(getattr(config, kind), kind) for kind in ("gerbers", "bom", "cpl")}


def require_rev_e_bytes(uploads: dict[str, Upload]) -> None:
    for kind, upload in uploads.items():
        if upload.sha256 != REV_E_SHA256[kind]:
            raise QuoteError(f"--save-to-cart: {upload.path} has sha256 {upload.sha256}, "
                             f"not the trusted Rev E {kind} {REV_E_SHA256[kind]}")


def require_fresh_out(out: Path) -> None:
    """--out must be new or empty, so the rotation check sees only this run's tiles."""
    if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
        raise QuoteError(f"--out {out} must be a new or empty directory")


def bom_lcsc_by_reference(bom: Path | bytes = BOM) -> dict[str, str]:
    text = bom.decode("utf-8-sig") if isinstance(bom, bytes) else Path(bom).read_text(encoding="utf-8")
    mapping: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(text, newline="")):
        for reference in row["Designator"].split(","):
            mapping[reference.strip()] = row["LCSC Part #"].strip()
    return mapping


# What a control says, to the user or to a screen reader.
CONTROL_LABEL_JS = """e => [e.innerText, e.getAttribute('aria-label'), e.tagName === 'INPUT' ? e.value : '']
    .filter(Boolean).join(' ')"""


async def guarded_click(page, selector: str, **kwargs) -> None:
    """Click one element, after checking that element's own label is not an ordering control.

    The check and the click use the same element handle, so the page cannot
    swap in a different element between them.
    """
    if FORBIDDEN.search(selector):
        raise QuoteError(f"refusing to click {selector!r}: this tool only quotes")
    handle = await page.locator(selector).first.element_handle()
    if handle is None:
        raise QuoteError(f"nothing on the page matches {selector!r}")
    text = (await handle.evaluate(CONTROL_LABEL_JS) or "").strip()
    if FORBIDDEN.search(text):
        raise QuoteError(f"refusing to click {text!r}: this tool only quotes")
    await handle.click(**kwargs)


def url_parts(url: str) -> tuple[str, str, str]:
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return parts.scheme, parts.hostname or "", parts.path.rstrip("/") or "/"


def panel_frame(page):
    frames = [f for f in page.frames if url_parts(f.url) == PANEL_TOOL]
    if len(frames) != 1:
        raise QuoteError(f"expected one JLC panel-tool frame, found {len(frames)}")
    return frames[0]


async def set_panel_field(frame, label: str, value) -> None:
    """Fill a number field in the panel tool and commit it with blur (never Enter)."""
    field = frame.locator(f'xpath=//*[normalize-space(text())="{label}"]/following::input[1]').first
    await field.fill(str(value))
    await field.evaluate("e => { e.dispatchEvent(new Event('change', {bubbles: true})); e.blur(); }")
    await frame.wait_for_timeout(800)


async def confirm_panel_dialog(page) -> None:
    """Click the panel tool's own 'Submit' (it closes the dialog; it is not an order).

    guarded_click refuses any text matching 'submit', so this is the one
    click made without it. It is pinned to the panel-tool iframe on the quote
    page, to a button whose exact text is 'Submit', and checks the page is
    still the quote page before and after.
    """
    if url_parts(page.url) != QUOTE_PAGE:
        raise QuoteError(f"not on the quote page: {page.url}")
    if await page.locator("iframe#jlcpcbPanelTool").count() != 1:
        raise QuoteError("the panel-tool iframe is not the one open dialog")
    frame = panel_frame(page)
    if PANEL_BY_JLC_LABEL not in await frame.evaluate("document.body.innerText"):
        raise QuoteError("the panel tool frame does not look like the panel tool")
    buttons = frame.locator('button:visible:text-is("Submit")')
    if await buttons.count() != 1:
        raise QuoteError("expected exactly one panel-tool button reading 'Submit'")
    handle = await buttons.first.element_handle()
    # Its sibling must be the dialog's Cancel: the confirm of the panel form.
    ok = await handle.evaluate("""b => /^submit_/.test(b.className) && !!b.parentElement
        && [...b.parentElement.querySelectorAll('button')].some(x => x.innerText.trim() === 'Cancel')""")
    if not ok:
        raise QuoteError("the Submit button is not the panel dialog's confirm")
    await handle.click()
    await page.wait_for_timeout(4000)
    if url_parts(page.url) != QUOTE_PAGE:
        raise QuoteError(f"left the quote page after the panel dialog: {page.url}")


async def disable_ordering(page) -> None:
    await page.evaluate("""() => {
        for (const b of document.querySelectorAll('button')) {
            if (/cart|pay|order now/i.test(b.innerText)) { b.disabled = true; b.style.pointerEvents = 'none'; }
        }
    }""")


async def body_text(page) -> str:
    return await page.evaluate("document.body.innerText")


async def require_signed_in(page) -> None:
    if "passport.jlcpcb.com" in page.url:
        raise QuoteError("the saved JLC session has expired: run `jlc_quote.py login` and sign in")
    if "updated our Terms" in await body_text(page):
        raise QuoteError("JLC is asking you to accept updated terms: run `jlc_quote.py login`, accept them, then retry")


async def open_browser(headed: bool):
    from camoufox.async_api import AsyncCamoufox

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_DIR.chmod(0o700)
    return AsyncCamoufox(
        headless=False if headed else "virtual",
        os="linux",
        persistent_context=True,
        user_data_dir=str(PROFILE_DIR),
        viewport={"width": 1400, "height": 1000},
    )


async def login() -> int:
    async with await open_browser(headed=True) as context:
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("https://jlcpcb.com/user-center/", wait_until="domcontentloaded")
        print("Sign in in the browser window. This command exits once you are signed in.")
        await page.wait_for_url(lambda url: "passport.jlcpcb.com" not in url, timeout=600_000)
        await page.wait_for_timeout(3000)
        print("Signed in; session saved in", PROFILE_DIR)
    return 0


async def select_unmatched_parts(page, lcsc_by_reference: dict[str, str]) -> list[dict[str, str]]:
    """JLC leaves some rows 'No Part Selected' even with an LCSC number. Pick exactly that number."""
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    chosen = []
    unmatched = page.locator('tr:has-text("No Part Selected")')
    for _ in range(40):
        if await unmatched.count() == 0:
            return chosen
        row = unmatched.first
        reference = (await row.locator("td").first.inner_text()).strip().split(",")[0].strip()
        lcsc = lcsc_by_reference.get(reference)
        if not lcsc:
            raise QuoteError(f"JLC did not match {reference} and the BOM has no LCSC number for it")
        await row.get_by_text("Search", exact=True).first.click()
        dialog = page.locator(".el-dialog:visible")
        search = dialog.locator('input[placeholder="Search within results"]')
        # The dialog first runs its own search on the BOM comment, and its
        # result (usually empty) replaces whatever a query typed meanwhile
        # returned. There is no signal for when that first search is done, and
        # a reused dialog still shows the previous part's results, so ask
        # again until the row for this exact part is listed. Searching is
        # idempotent; selecting happens once, below, after the row is checked.
        result = dialog.locator(f'tr:has-text("{lcsc}")').last
        for _ in range(10):
            await search.fill(lcsc)
            await search.press("Enter")
            try:
                await result.wait_for(timeout=4000)
                break
            except PlaywrightTimeout:
                continue
        else:
            raise QuoteError(f"{reference}: JLC's part search never listed {lcsc}")
        result_text = " ".join((await result.inner_text()).split())
        if not re.search(rf"\b{re.escape(lcsc)}\b", result_text):
            raise QuoteError(f"{reference}: search for {lcsc} returned {result_text[:120]!r}")
        await result.get_by_text("Select", exact=True).click()
        await dialog.wait_for(state="hidden", timeout=30000)
        # The table redraws a moment after the dialog closes; wait for this
        # row to stop saying it has no part before looking for the next one.
        before = await unmatched.count()
        try:
            await page.wait_for_function(
                "n => [...document.querySelectorAll('tr')].filter(r => r.innerText.includes('No Part Selected')).length < n",
                arg=before, timeout=8000)
        except PlaywrightTimeout:
            continue  # the selection did not take; the loop tries this row again
        chosen.append({"reference": reference, "lcsc": lcsc, "jlc_row": result_text[:300]})
    raise QuoteError("parts are still unmatched after 40 attempts")


async def scrape_parts(page) -> list[list[str]]:
    return await page.evaluate("""() => [...document.querySelectorAll('tr')]
        .map(r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' ')))
        .filter(r => r.length > 5)""")


def parse_charges(text: str) -> dict[str, float]:
    """'Label: | $1.23' pairs between 'Charge Details' and the order button."""
    start = text.find("Charge Details")
    end = text.find("SAVE TO CART", start)
    lines = [line.strip() for line in text[start:end].splitlines() if line.strip()]
    charges: dict[str, float] = {}
    for label, value in zip(lines, lines[1:]):
        match = re.fullmatch(r"\$([\d,]+\.\d\d)", value)
        if match and not label.startswith("$"):
            charges[label.rstrip(": ")] = float(match.group(1).replace(",", ""))
    return charges


def charge_problems(charges: dict[str, float]) -> list[str]:
    problems = [
        f"JLC charges {label}: ${value:.2f}"
        for label, value in charges.items()
        if re.search(r"hand|manual", label, re.IGNORECASE) and value > 0
    ]
    if "Total Price" not in charges:
        problems.append("no total price was found on the quote page")
    return problems


def charge_warnings(result: dict) -> None:
    result["warnings"].extend(charge_problems(result.get("charges", {})))


def cart_refusal(result: dict, max_total: float, rotation_status: int) -> str | None:
    """Why this quote must not be saved to the cart, or None if it may be."""
    # Judged from the charges as they are now, not from warnings recorded
    # earlier: the price is read again just before saving.
    warnings = list(dict.fromkeys(result["warnings"] + charge_problems(result.get("charges", {}))))
    if warnings:
        return "JLC raised warnings: " + "; ".join(warnings)
    if not math.isfinite(max_total):
        return f"the limit {max_total} is not a number"
    confirmed, detected = result.get("parts_confirmed"), result.get("parts_detected")
    if not detected or confirmed != detected:
        return f"parts confirmed {confirmed} of {detected}"
    total = result["charges"]["Total Price"]
    if total > max_total:
        return f"total ${total:.2f} is over the limit ${max_total:.2f}"
    if rotation_status != 0:
        return "jlc_rotation_check.py did not pass on the captured preview"
    return None


async def save_to_cart(page, out: Path, result: dict, max_total: float) -> None:
    rotation = subprocess.run(
        [PCBNEW_PYTHON, str(ROOT / "tools" / "jlc_rotation_check.py"), str(out)],
        capture_output=True, text=True, check=False)
    (out / "rotation_check.txt").write_text(rotation.stdout, encoding="utf-8")
    refusal = cart_refusal(result, max_total, rotation.returncode)
    if refusal:
        raise QuoteError("not saving to the cart: " + refusal)

    category, item = PRODUCT_DESCRIPTION
    await page.locator('input[placeholder="Select"]:visible').first.click()
    await page.locator(".el-cascader-node:visible", has_text=category).first.click()
    await page.locator(".el-cascader-node:visible", has_text=item).first.click()
    await page.wait_for_timeout(1500)
    result["product_description"] = list(PRODUCT_DESCRIPTION)
    # The price can change between reading it and saving; read it again.
    result["charges"] = parse_charges(await body_text(page))
    refusal = cart_refusal(result, max_total, 0)
    if refusal:
        raise QuoteError("not saving to the cart: " + refusal)
    await page.screenshot(path=str(out / "before_save.png"), full_page=True)

    # The one deliberate click on an ordering control in this tool.
    button = page.locator("button:visible", has_text=SAVE_TO_CART_LABEL)
    if await button.count() != 1:
        raise QuoteError(f"expected one SAVE TO CART button, found {await button.count()}")
    await button.click()
    await page.wait_for_timeout(15000)
    result["after_save_url"] = page.url
    await page.screenshot(path=str(out / "after_save.png"), full_page=True)
    (out / "after_save.txt").write_text(page.url + "\n\n" + await body_text(page), encoding="utf-8")
    result["saved_to_cart"] = True


async def quote(out: Path, quantity: int, headed: bool, cpl: Path = CPL, max_total: float | None = None,
                config: QuoteConfig | None = None) -> int:
    config = config or QuoteConfig(cpl=cpl, quantity=quantity)
    # Everything below is checked before the browser starts.
    if max_total is not None and not math.isfinite(max_total):
        raise QuoteError(f"--max-total {max_total} is not a finite number")
    if max_total is not None and not config.is_rev_e():
        raise QuoteError("--save-to-cart is only allowed for the repository's own Rev E files and options")
    require_fresh_out(out)
    uploads = load_uploads(config)
    if max_total is not None:
        require_rev_e_bytes(uploads)
    out.mkdir(parents=True, exist_ok=True)
    result: dict = {"quantity": config.quantity, "warnings": [],
                    "assembly_side": config.assembly_side, "panel": config.panel}
    async with await open_browser(headed) as context:
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(45000)
        try:
            await run_quote_flow(page, out, config.quantity, result, config.cpl, keep_ordering=max_total is not None,
                                 config=config, uploads=uploads)
            if max_total is not None:
                await save_to_cart(page, out, result, max_total)
        except Exception:
            # What the page looked like is the only useful evidence of a
            # selector or flow change on JLC's side.
            await page.screenshot(path=str(out / "failure.png"), full_page=True)
            (out / "failure.txt").write_text(page.url + "\n\n" + await body_text(page), encoding="utf-8")
            raise
    return report(out, result)


async def apply_panel(page, columns: int, rows: int, rails: str = PANEL_RAILS,
                      rail_width: float | None = None) -> None:
    """Ask JLC to panelize (columns x rows) with its own edge rails, in its panel-tool iframe."""
    if rails not in (*PANEL_RAIL_OPTIONS, PANEL_NO_RAILS):
        raise QuoteError(f"unknown panel rails {rails!r}")
    await guarded_click(page, f'button:visible:text-is("{PANEL_BY_JLC_LABEL}")')
    await page.wait_for_function(
        f"[...document.querySelectorAll('iframe')].some(f => f.src.includes('{PANEL_TOOL_PATH}'))")
    await page.wait_for_timeout(15000)
    frame = panel_frame(page)
    await set_panel_field(frame, PANEL_COLUMN_LABEL, columns)
    await set_panel_field(frame, PANEL_ROW_LABEL, rows)
    if rails != PANEL_NO_RAILS:
        await guarded_click(frame, "div[class*=select-label]")
        await page.wait_for_timeout(1000)
        await guarded_click(frame, f'div[class*=option]:text-is("{rails}")')
        await page.wait_for_timeout(1500)
        if rail_width:
            await set_panel_field(frame, PANEL_RAIL_WIDTH_LABEL, rail_width)
    await confirm_panel_dialog(page)


async def run_quote_flow(page, out: Path, quantity: int, result: dict, cpl: Path, keep_ordering: bool = False,
                         config: QuoteConfig | None = None, uploads: dict[str, Upload] | None = None) -> None:
    config = config or QuoteConfig(cpl=cpl, quantity=quantity)
    # Only validated bytes reach the page, never a path read again later.
    uploads = uploads or load_uploads(config)
    if True:
        # 1. Bare board.
        await page.goto(JLC_QUOTE_URL, wait_until="load")
        # The upload control ignores a file set before the page script has
        # attached to it, so wait until the page is idle first.
        await page.wait_for_load_state("networkidle")
        await page.wait_for_function("document.body.innerText.includes('Add gerber file')")
        await page.set_input_files("input[type=file]", uploads["gerbers"].payload())
        await page.wait_for_function("document.body.innerText.includes('Re-Upload')", timeout=120_000)
        await page.wait_for_timeout(4000)
        for option in BOARD_OPTIONS:
            await guarded_click(page, option)
            await page.wait_for_timeout(2500)
        if config.panel:
            await apply_panel(page, *config.panel)

        # 2. Standard assembly, top side. The page defaults to quantity 5.
        await guarded_click(page, "div.switch-box")
        await guarded_click(page, 'button:visible:text-is("Standard")')
        if config.assembly_side != "top":
            await guarded_click(page, f'button:visible:text-is("{ASSEMBLY_SIDE_LABELS[config.assembly_side]}")')
        await page.wait_for_function("document.body.innerText.includes('Standard PCBA Price')")
        if quantity != 5:
            raise QuoteError("only the page's default quantity of 5 is implemented")
        await guarded_click(page, 'button:visible:has-text("NEXT")')
        await page.wait_for_url(re.compile(r"smt-order|passport"), timeout=60000)
        await page.wait_for_timeout(4000)
        await require_signed_in(page)
        result["order_url"] = page.url

        # 3. BOM and placement file. NEXT does nothing until the page has
        # finished loading the saved board, so wait for it to go idle.
        await page.wait_for_load_state("networkidle")
        await guarded_click(page, 'button:visible:has-text("NEXT")')
        await page.wait_for_function("document.querySelectorAll('input[type=file]').length >= 2")
        inputs = page.locator("input[type=file]")
        await inputs.nth(0).set_input_files(uploads["bom"].payload())
        await inputs.nth(1).set_input_files(uploads["cpl"].payload())
        await page.wait_for_timeout(3000)
        await guarded_click(page, 'button:visible:has-text("Process BOM")')
        await page.wait_for_function("document.body.innerText.includes('parts detected')", timeout=120_000)
        await page.wait_for_timeout(2000)
        result["selected_by_lcsc"] = await select_unmatched_parts(page, bom_lcsc_by_reference(uploads["bom"].data))
        result["parts"] = await scrape_parts(page)
        summary = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", " ".join((await body_text(page)).split()))
        if summary:
            result["parts_detected"], result["parts_confirmed"] = int(summary.group(1)), int(summary.group(2))
            if summary.group(1) != summary.group(2):
                result["warnings"].append("JLC did not confirm every part")

        # 4. Placement preview.
        await guarded_click(page, 'button:visible:has-text("NEXT")')
        await page.wait_for_selector("canvas", timeout=120_000)
        await page.wait_for_timeout(12000)
        if "offset from the PCB" in await body_text(page):
            result["warnings"].append("JLC reports placements offset from the PCB: the placement file is not in Gerber coordinates")
            await page.locator('text="Cancel" >> visible=true').first.click()
        await page.locator('text="2D" >> visible=true').first.click()
        await page.wait_for_timeout(5000)
        await page.evaluate(VIEW_HELPERS)
        for index, (mm_x, mm_y) in enumerate(config.tiles):
            transform = await page.evaluate("([x, y, c]) => window.__jlcTile(x, y, c)", [mm_x, mm_y, list(CANVAS_CENTRE)])
            if not transform:
                raise QuoteError("the placement viewer did not report cursor coordinates")
            await page.wait_for_timeout(1500)
            await page.screenshot(path=str(out / f"tile{index}.png"))
            (out / f"tile{index}.json").write_text(json.dumps(transform))
        await page.evaluate("document.querySelector('i[class*=adapt-window-icon]').click()")

        # 5. Price. Read it and stop.
        await guarded_click(page, 'button:visible:has-text("NEXT")')
        await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=120_000)
        await page.wait_for_timeout(3000)
        if not keep_ordering:
            await disable_ordering(page)
        text = await body_text(page)
        result["charges"] = parse_charges(text)
        await page.screenshot(path=str(out / "quote.png"), full_page=True)


def report(out: Path, result: dict) -> int:
    charge_warnings(result)
    (out / "quote.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    for label, value in result["charges"].items():
        print(f"{label:38} ${value:9.2f}")
    print(f"parts confirmed: {result.get('parts_confirmed')}/{result.get('parts_detected')}; "
          f"selected by LCSC number: {[p['reference'] for p in result['selected_by_lcsc']]}")
    for warning in result["warnings"]:
        print("WARNING:", warning)
    if result.get("saved_to_cart"):
        print("Saved to the JLC cart. Nothing was ordered or paid for: review the cart and check out yourself.")
    else:
        print("Nothing was added to the cart. Now run tools/jlc_rotation_check.py", out)
    return 1 if result["warnings"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="open a window and sign in yourself; the session is saved")
    quote_parser = commands.add_parser("quote", help="run the whole quote flow and stop before the cart")
    quote_parser.add_argument("--out", type=Path, required=True, help="new or empty directory for quote.json and captures")
    quote_parser.add_argument("--quantity", type=int, default=5)
    quote_parser.add_argument("--headed", action="store_true", help="show the browser window")
    quote_parser.add_argument("--cpl", type=Path, default=CPL, help="placement file to upload instead of bom/CPL-positions.csv")
    quote_parser.add_argument("--save-to-cart", action="store_true",
                              help="after a clean quote, save the order to the cart (never checks out or pays)")
    quote_parser.add_argument("--max-total", type=float,
                              help="with --save-to-cart: refuse if the total in USD is above this")
    quote_parser.add_argument("--gerbers", type=Path, default=GERBERS, help="Gerber archive (default: Rev E)")
    quote_parser.add_argument("--bom", type=Path, default=BOM, help="BOM csv (default: Rev E)")
    quote_parser.add_argument("--tiles", help="placement-preview tile centres in Gerber mm, 'x,y;x,y'")
    quote_parser.add_argument("--board-size", help="WxH mm; with --board-origin, tiles are computed to cover the board")
    quote_parser.add_argument("--board-origin", help="X,Y of the board's lower-left in Gerber mm (with --board-size)")
    quote_parser.add_argument("--assembly-side", choices=sorted(ASSEMBLY_SIDE_LABELS), default="top")
    quote_parser.add_argument("--panel", help="JLC panelization COLSxROWS with edge rails, e.g. 2x3 (needed under 70x70 mm)")
    args = parser.parse_args(argv)
    config = None
    if args.command == "quote":
        tiles = TILE_CENTRES
        try:
            if args.tiles and args.board_size:
                parser.error("--tiles and --board-size are alternatives")
            if args.tiles:
                tiles = parse_tiles(args.tiles)
            elif args.board_size:
                if not args.board_origin:
                    parser.error("--board-size needs --board-origin")
                size = tuple(float(v) for v in args.board_size.lower().split("x"))
                origin = tuple(float(v) for v in args.board_origin.split(","))
                if len(size) != 2 or len(origin) != 2 or min(size) <= 0:
                    raise ValueError("want --board-size WxH and --board-origin X,Y")
                tiles = tiles_for_board(origin, size)
            panel = None
            if args.panel:
                cols, rows = (int(v) for v in args.panel.lower().split("x"))
                if cols < 1 or rows < 1:
                    raise ValueError("panel counts must be >= 1")
                panel = (cols, rows)
        except ValueError as error:
            parser.error(str(error))
        config = QuoteConfig(args.gerbers, args.bom, args.cpl, tiles, args.assembly_side, panel, args.quantity)
    if args.command == "quote":
        if args.save_to_cart != (args.max_total is not None):
            parser.error("--save-to-cart and --max-total go together")
        if args.max_total is not None and not math.isfinite(args.max_total):
            parser.error("--max-total must be a number")
        if args.save_to_cart and not config.is_rev_e():
            parser.error("--save-to-cart only uses the repository's own Rev E files and options")
    try:
        if args.command == "login":
            return asyncio.run(login())
        return asyncio.run(quote(args.out, args.quantity, args.headed, args.cpl, args.max_total, config))
    except QuoteError as error:
        print(f"jlc_quote: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
