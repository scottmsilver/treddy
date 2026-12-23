#!/usr/bin/env python3
"""Query JLCPCB's public read-only SMT component catalog for Pareto candidates.

Writes ``hardware/cost-study/catalog.json`` with pricing, stock, library class
(``base`` vs ``expand`` + ``preferredComponentFlag``), and package data.
Strict read-only: anonymous JSON POST to ``selectSmtComponentList`` only.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "rev-i" / "tools"))
import design  # noqa: E402

URL = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
UA = "Treddy-pareto-catalog/1 (read-only)"

SEARCH_GROUPS: dict[str, list[tuple[str, bool]]] = {
    # (keyword, filter_base_or_preferred)
    "mcu_s3": [
        ("C2980299", False),   # ESP32-S3-MINI-1U-N8
        ("C2980297", False),   # ESP32-S3-WROOM-1U-N8
        ("C2913198", False),   # ESP32-S3-WROOM-1-N8
        ("C2913196", False),   # ESP32-S3FN8 (QFN-56 7x7)
        ("C2913192", False),   # ESP32-S3 (QFN-56 7x7)
    ],
    "mcu_c3": [
        ("C2858491", False),   # ESP32-C3FH4 (QFN-32 5x5)
        ("C2838502", False),   # ESP32-C3-MINI-1-N4
        ("C2911374", False),   # ESP32-C3-MINI-1U-N4
    ],
    "xtal_and_rf": [
        ("C9010", False),      # 40MHz SMD3225-4P Xtal
        ("C5137195", False),   # BWU.FL-IPEX1 U.FL connector
        ("C53433123", False),  # U.FL-IPEX-1
    ],
    "relays": [
        ("C47190", False),     # G6K-2F-Y-TR DC5
        ("C64399", False),     # HFD4/5-SR
        ("C19188667", False),  # GAQY414S SOP-4 NC PhotoMOS
        ("C2890346", False),   # KAQY414S SOP-4 NC PhotoMOS
    ],
    "usbc": [
        ("C530612", False),    # TYPE-C-31-M-22 (Treddy baseline)
        ("C165948", False),    # TYPE-C-31-M-12 (16P)
        ("C2765186", False),   # TYPE-C 16P
        ("TYPE-C-31-M", False),
    ],
    "esd": [
        ("C15999", False),     # USBLC6-2P6
        ("C85364", True),      # SRV05-4-P-T7 (Preferred!)
        ("C97640", False),     # PESD5V0S1BB
        ("C118264", False),    # SD05C-01FTG
        ("PESD", True),
        ("ESD", True),
    ],
    "ldo_5v": [
        ("C96028", False),     # TPS70950DBVR
        ("C16106", True),      # HT7550-1 SOT-89-3 (Preferred!)
        ("C71136", True),      # 78L05G-AB3-R SOT-89-3 (Basic!)
        ("AMS1117-5.0", True),
    ],
    "buck_24v": [
        ("C3200405", False),   # TPS62933DRLR (28V 3A SOT-583)
        ("C9865", True),       # TPS54331DR SOIC-8 (Preferred!)
        ("TPS54302", False),
        ("MP2359", False),
        ("LM2596", True),
        ("XL1509", True),
    ],
    "inductor": [
        ("C7423318", False),   # 2.2uH FTC303020D2R2MBCA
        ("C19398", False),     # SWPA3015S4R7MT 4.7uH 3x3
        ("C50543", False),     # SWPA4018S2R2MT 2.2uH 4x4
        ("C18734461", False),  # CD54-3R3M
    ],
    "supervisor": [
        ("C33002", False),     # TPS3700DDCR
        ("C7955", True),       # LM393DR2G Basic SOIC-8
        ("C6970", False),      # TL431AIDR SOIC-8
    ],
    "logic_switch_diode_fuse": [
        ("C456135", False),    # 74LVC2G08DC
        ("C88039", False),     # SN74LVC1G126DCKR
        ("C5593", True),       # 74HC08D,653 Preferred SO-14
        ("C231329", False),    # B3U-1000P
        ("C318884", True),     # TS-1187A-B-A-B Basic 5.1x5.1
        ("C78606", False),     # BAT54SW
        ("C37704", True),      # BAT54C,215 Preferred SOT-23
        ("C2500", True),       # BAV99,215 Basic SOT-23
        ("C2128", True),       # 1N4148WS Basic SOD-323
        ("C8598", True),       # B5819W SL Basic SOD-123
        ("C207254", False),    # SMF10A
        ("C86819", False),     # SMAJ15A
        ("C99563", False),     # 1206L075THYR PTC
        ("C25123", True),      # 510R 0402 Basic
        ("C1523", True),       # 22nF 0402 Basic
        ("C17168", True),      # 0R 0402 Basic
    ],
}


def query(keyword: str, page_size: int = 20) -> list[dict]:
    body = json.dumps({"keyword": keyword, "currentPage": 1, "pageSize": page_size}).encode()
    req = urllib.request.Request(
        URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": UA},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.load(resp)["data"]["componentPageInfo"]["list"] or []
        except (TimeoutError, OSError):
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    return []


def summarize(x: dict) -> dict:
    prices = sorted(
        [t["startNumber"], t["endNumber"], t["productPrice"]] for t in (x.get("componentPrices") or [])
    )
    lib = x.get("componentLibraryType") or ""
    pref = bool(x.get("preferredComponentFlag"))
    feeder_fee_usd = 0.0 if (lib == "base" or pref) else 3.41  # observed $68.20 / 20 in QUOTE.md -> ~$3.41/line
    return {
        "lcsc": x["componentCode"],
        "model": x.get("componentModelEn") or "",
        "brand": x.get("componentBrandEn") or "",
        "package": x.get("componentSpecificationEn") or "",
        "description": x.get("describe") or "",
        "library_type": lib,
        "preferred": pref,
        "feeder_class": "Basic" if lib == "base" else ("Preferred" if pref else "Extended"),
        "est_feeder_fee_usd": feeder_fee_usd,
        "stock": int(x.get("stockCount") or 0),
        "price_tiers": prices,
        "unit_price_q5": design.tier_price(prices, 5) if prices else None,
    }


def main() -> int:
    catalog: dict[str, dict] = {}
    groups_out: dict[str, list[str]] = {}
    for group, queries in SEARCH_GROUPS.items():
        codes: list[str] = []
        for kw, free_only in queries:
            rows = query(kw, 25 if free_only else 10)
            for row in rows:
                stk = int(row.get("stockCount") or 0)
                if stk < 100 or not row.get("componentPrices"):
                    continue
                is_free = (row.get("componentLibraryType") == "base") or bool(row.get("preferredComponentFlag"))
                if free_only and not is_free:
                    continue
                s = summarize(row)
                catalog[s["lcsc"]] = s
                if s["lcsc"] not in codes:
                    codes.append(s["lcsc"])
        groups_out[group] = codes[:20]
        print(f"[{group}] {len(codes)} candidates cached")

    out = {
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "parts": catalog,
        "groups": groups_out,
    }
    path = HERE / "catalog.json"
    path.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {path} ({len(catalog)} parts)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
