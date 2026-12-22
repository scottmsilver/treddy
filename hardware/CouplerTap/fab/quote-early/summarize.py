#!/usr/bin/env python3
"""Collect runs/*/quote.json into one table (stdout) and quote.json."""
import json, re
from pathlib import Path

HERE = Path(__file__).resolve().parent

def ship(text):
    m = re.search(r"Shipping Estimate\s*\n\s*(\$[\d.,]+)\s*\n\s*([^\n]+)\n\s*([^\n]+)\n(?:\s*Weight\s*\n\s*([\d.]+kg))?", text or "")
    return {"price": m.group(1), "method": m.group(2).strip(), "days": m.group(3).strip(), "weight": m.group(4)} if m else None

def money(text, label):
    m = re.search(rf"{re.escape(label)}\s*\n\s*(?:From\s*)?(\$[\d.,]+)", text or "")
    return m.group(1) if m else None

def main():
    runs = {}
    for q in sorted((HERE / "runs").glob("*/quote.json")):
        d = json.loads(q.read_text())
        bare, asm = d.get("bare_pcb_text", ""), d.get("assembly_page_text", "")
        runs[q.parent.name] = {
            "config": d["config"], "error": d.get("error"), "detected": d.get("detected"),
            "panel_tool_inputs": d.get("panel_tool_inputs"),
            "dimensions_after_assembly": d.get("dimensions_after_assembly"),
            "bare_pcb": {"charges": d.get("bare_pcb_charges"), "calculated_web": money(bare, "Calculated Price\n\nAdditional charges may apply for special cases\n\n") or None,
                          "shipping": ship(bare)},
            "with_assembly_selected": {"charges": d.get("assembly_page_charges"), "shipping": ship(asm),
                                        "form": d.get("assembly_form")},
            "warnings": d.get("warnings"),
        }
    return runs

if __name__ == "__main__":
    runs = main()
    print(json.dumps(runs, indent=1)[:20000])
