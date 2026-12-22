#!/usr/bin/env python3
"""Snapshot the vendor DC-bias curves of the buck's MLCCs into bom/MLCC-DC-BIAS.json.

    python3 tools/mlcc_bias.py            # refresh the snapshot (network, read-only)

Samsung Electro-Mechanics publishes a measured capacitance-change-vs-DC-bias
curve on each part's product page (25 C).  This reads that curve for every
capacitor the buck model uses (tools/sim_buck.py BUCK_CAPS), keyed by the
manufacturer part number in the JLC stock snapshot, and stores it so the
simulation and tests run offline.  Nothing here touches JLC or an order.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gen_footprints import coupler_design  # noqa: E402

DESIGN = coupler_design()
SNAPSHOT = DESIGN.ROOT / "bom" / "MLCC-DC-BIAS.json"
SAMSUNG_PRODUCT_URL = os.environ.get("SAMSUNG_MLCC_URL", "https://product.samsungsem.com/mlcc/{part}.do")
USER_AGENT = "CouplerTap-mlcc-audit/1 (read-only)"


def samsung_page_part(model: str) -> str:
    """CL31A476MPHNNNE -> CL31A476MPHNNN: the page drops the packaging letter."""
    return model[:14] if len(model) == 15 else model


def parse_dc_bias(html: str) -> list[list[float]]:
    """The DeltaC (%) vs Vdc points of the page's DCBias chart."""
    start = html.find('"graphType" : "DCBias"')
    if start < 0:
        raise ValueError("no DCBias chart on the page")
    series = html.find('"asixYOption" : "DeltaC"', start)
    end = html.find("]", series)
    points = [[float(x), float(y)] for x, y in re.findall(r'"x" : "([^"]+)",\s*"y" : "([^"]+)"', html[series:end])]
    if len(points) < 10 or points[0][0] != 0.0:
        raise ValueError(f"implausible DC-bias curve ({len(points)} points)")
    return points


def fetch(model: str) -> dict:
    url = SAMSUNG_PRODUCT_URL.format(part=samsung_page_part(model))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        html = response.read().decode("utf-8", "ignore")
    return {"source_url": url, "delta_c_percent_vs_vdc": parse_dc_bias(html)}


def main() -> int:
    import sim_buck

    stock = DESIGN.load_snapshot()["parts"]
    models = sorted({stock[DESIGN.COMPONENTS[ref][3]]["model"] for ref in sim_buck.BUCK_CAPS})
    curves = {}
    for model in models:
        curves[model] = fetch(model)
        print(f"{model}: {len(curves[model]['delta_c_percent_vs_vdc'])} points")
    snapshot = {
        "schema_version": 1,
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "Samsung Electro-Mechanics product pages, DCBias chart (DeltaC %, 25 C)",
        "parts": curves,
    }
    temporary = SNAPSHOT.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, SNAPSHOT)
    print(f"wrote {SNAPSHOT} ({len(curves)} parts)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
