#!/usr/bin/env python3
"""Refresh bom/JLC-STOCK-SNAPSHOT.json for every orderable Treddy (CouplerTap Rev G) part.

Read-only, anonymous catalog lookups; nothing here touches a cart, quote or
order.  Identity, library class and assembly stock come from the official
part-detail page through Rev E's fail-closed parser
(``Esp32Tap/tools/check_jlc_stock.py``).  Price tiers and brand come from
JLC's public parts-search endpoint, matched on the exact LCSC code.

Tests read the snapshot offline; re-run this to re-date it:
    python3 tools/jlc_snapshot.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gen_footprints import coupler_design  # noqa: E402

DESIGN = coupler_design()
REV_E_STOCK = DESIGN._load("esp32tap_rev_e_check_jlc_stock", DESIGN.REV_E_ROOT / "tools" / "check_jlc_stock.py")
JLC_SEARCH_URL = os.environ.get(
    "JLC_PARTS_SEARCH_URL",
    "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList",
)
USER_AGENT = "Treddy-stock-audit/1 (read-only)"


def search_record(code: str) -> dict:
    body = json.dumps({"keyword": code, "currentPage": 1, "pageSize": 10}).encode()
    request = urllib.request.Request(
        JLC_SEARCH_URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        rows = json.load(response)["data"]["componentPageInfo"]["list"] or []
    matches = [row for row in rows if row.get("componentCode") == code]
    if len(matches) != 1:
        raise RuntimeError(f"{code}: parts search returned {len(matches)} exact matches")
    return matches[0]


def snapshot_part(code: str) -> dict:
    page = REV_E_STOCK.parse_catalog_page(REV_E_STOCK._fetch(code), code)
    found = search_record(code)
    if found["componentModelEn"] != page["model"]:
        raise RuntimeError(f"{code}: search model {found['componentModelEn']!r} != page {page['model']!r}")
    tiers = sorted(
        [tier["startNumber"], tier["endNumber"], tier["productPrice"]] for tier in found.get("componentPrices") or []
    )
    if not tiers:
        raise RuntimeError(f"{code}: parts search returned no price tiers")
    return {
        "model": page["model"],
        "brand": found.get("componentBrandEn") or "",
        "description": found.get("describe") or "",
        "package": page["package"],
        "library_type": page["library_type"],
        "jlc_class": page["jlc_class"],
        "stock": page["overseas_stock_count"],
        "can_presale_number": page["can_presale_number"],
        "price_tiers": tiers,
        "source_url": REV_E_STOCK.SOURCE_TEMPLATE.format(code=code),
    }


def main() -> int:
    lines = DESIGN.bom_lines()
    parts = {}
    for code in sorted(lines):
        parts[code] = snapshot_part(code)
        print(f"{code:<10} {parts[code]['jlc_class']:<8} stock={parts[code]['stock']:<9} {parts[code]['model']}")
    snapshot = {
        "schema_version": 1,
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "official JLCPCB part-detail pages (identity, class, stock) + JLC parts search (price, brand)",
        "build_boards": DESIGN.BUILD_BOARDS,
        "parts": parts,
    }
    DESIGN.SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    tmp = DESIGN.SNAPSHOT.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, DESIGN.SNAPSHOT)
    print(f"wrote {DESIGN.SNAPSHOT} ({len(parts)} parts)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
