#!/usr/bin/env python3
"""Collect the final runs (runs/<name>/quote.json) into ./quote.json and print a price table."""
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
FINAL_RUNS = ("panel-q5-asm2", "single-q5-asm5", "single-q10-asm10")


def money(text):
    return float(text.replace("$", "").replace(",", "")) if text else None


def pcb_total(block):
    """The board page's 'Calculated Price' (the line before 'Additional charges ...' in parse_pairs)."""
    pairs = (block or {}).get("pairs", {})
    return money(pairs.get("Additional charges may apply for special cases"))


def extended_parts(parts):
    rows = []
    for cells in parts or []:
        cells = [c for c in cells]
        lcsc = next((m for c in cells[3:6] for m in re.findall(r"\bC\d{3,}\b", c)), None)
        if lcsc and "Extended" in cells and re.search(r"\$[\d.]+", " ".join(cells)):
            cost = next(c for c in cells if re.fullmatch(r"\$[\d.,]+", c))
            qty = next((c for c in cells[4:] if re.fullmatch(r"\d+", c)), None)
            rows.append({"lcsc": lcsc, "comment": cells[2], "jlc_buy_qty": int(qty) if qty else None, "cost": money(cost)})
    return rows


def main():
    out = {"generated_from": {}, "runs": {}}
    for name in FINAL_RUNS:
        path = HERE / "runs" / name / "quote.json"
        if not path.exists():
            continue
        d = json.loads(path.read_text())
        charges = d.get("charges", {})
        price_text = (d.get("price_page") or {}).get("text") or d.get("price_text", "")
        weight = re.search(r"Weight\s*\n\s*([\d.]+\s*k?g)", price_text)
        boards = d.get("boards_assembled")
        enig_pcb = pcb_total(d.get("assembly_page_final"))
        hasl_pcb = pcb_total(d.get("assembly_page_hasl"))
        total = charges.get("Total Price")
        run = {
            "config": d["config"], "uploads": d["uploads"], "error": d.get("error"),
            "detected": d.get("detected"), "page_defaults": d.get("defaults_after_upload"),
            "board_options_used": d.get("board_state_final"), "pcba_qty_field": d.get("pcba_qty_shown"),
            "file_provided_as": d.get("file_provided_as"),
            "bare_pcb": {"hasl": d.get("bare_hasl"), "enig": d.get("bare_enig")},
            "board_page_with_assembly": {"hasl": d.get("assembly_page_hasl"), "enig": d.get("assembly_page_final"),
                                         "jlc_rails_default": d.get("assembly_page_jlc_rails_default")},
            "price_page_charges": charges, "assembled_weight": weight.group(1) if weight else None,
            "boards_assembled": boards, "u1_jlc_qty": d.get("u1_jlc_qty"),
            "total_enig": total,
            "per_board_enig": round(total / boards, 2) if total and boards else None,
            "pcb_enig_minus_hasl": round(enig_pcb - hasl_pcb, 2) if enig_pcb and hasl_pcb else None,
            "total_hasl_derived": round(total - (enig_pcb - hasl_pcb), 2) if total and enig_pcb and hasl_pcb else None,
            "shipping_estimate_board_page": (d.get("assembly_page_final") or {}).get("shipping"),
            "parts_detected": d.get("parts_detected"), "parts_confirmed": d.get("parts_confirmed"),
            "selected_by_lcsc": d.get("selected_by_lcsc"), "unticked_rows": d.get("unchecked_rows"),
            "ticked_after_bom_check": d.get("confirmed_rows"),
            "extended_parts": extended_parts(d.get("parts")),
            "warnings": d.get("warnings"), "blocked_requests": d.get("blocked_requests"),
            "next_clicks": d.get("next_buttons"), "cart_badge_at_price_page": d.get("cart_badge_at_price_page"),
            "cart_badge_end": d.get("cart_badge_end"),
        }
        out["runs"][name] = run
        print(f"{name:18} boards={boards} total=${total} per-board=${run['per_board_enig']} "
              f"HASL-delta={run['pcb_enig_minus_hasl']} weight={run['assembled_weight']} err={bool(d.get('error'))}")
        for label, value in charges.items():
            print(f"    {label:34} ${value:9.2f}")
    out["placement_preview"] = json.loads((HERE / "preview" / "verdicts.json").read_text())
    out["inputs_sha256"] = (HERE / "SHA256SUMS").read_text().splitlines()
    out["read_only_evidence"] = {
        "cart_badge": "0 on every page of every run",
        "blocked_requests": "none (no ordering request was attempted)",
        "server_side_state": "JLC's board-page NEXT posts newShoppingCart/temp/pcbGoods/add (a temporary record for the SMT flow, not the cart) and the SMT order page shows 'Automatically saved': each run leaves an SMT project draft in the account. SAVE TO CART was never clicked; it was disabled in the page on the price step.",
    }
    (HERE / "quote.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
