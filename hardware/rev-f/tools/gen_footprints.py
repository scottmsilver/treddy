#!/usr/bin/env python3
"""Generate CouplerTap's project footprint libraries under kicad/.

* RF_Module.pretty/ESP32-S3-MINI-1U: KiCad 10.0.5's stock ESP32-S2-MINI-1U,
  renamed.  The S2 and S3 MINI-1U modules share one land pattern; every pad
  was checked against the ESP32-S3-MINI-1 & MINI-1U Datasheet v1.7,
  Section 11.1 "PCB Land Pattern" (Figure 11-2) and Figure 3-1 "Pin Layout",
  and tests/test_design.py re-checks it.  The KiCad source is pinned by digest.
* RJ45_SMD.pretty/RJ45-SMD_441440003: Rev E's pinned Molex 44144-0003
  footprint, copied byte for byte after Rev E's own digest check.

Run:  python3 tools/gen_footprints.py [--check]
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def coupler_design():
    """Load tools/design.py under a name that cannot collide with Rev E's."""
    name = "couplertap_design"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, HERE / "design.py")
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


DESIGN = coupler_design()
PROJECT_FP_DIR = DESIGN.PROJECT_FP_DIR
REV_E_GEN = DESIGN._load("esp32tap_rev_e_gen_footprints", DESIGN.REV_E_ROOT / "tools" / "gen_footprints.py")

MINI_SOURCE = DESIGN.KICAD_STOCK_FP_DIR / "RF_Module.pretty" / "ESP32-S2-MINI-1U.kicad_mod"
MINI_SOURCE_SHA256 = "926f4dfabae36b5645353c55bb48528ec585267845412a1a3bdc439b5ca0f4a8"
MINI_DESCR = (
    "ESP32-S3-MINI-1U (Espressif, 15.4x15.4 mm, external antenna, no keepout). "
    "Land pattern per ESP32-S3-MINI-1 & MINI-1U Datasheet v1.7 Sec. 11.1 Fig. 11-2; "
    "pad numbers per Fig. 3-1 / Table 3-1. Derived from KiCad 10.0.5 "
    "RF_Module:ESP32-S2-MINI-1U (identical land pattern; 3D model is the S2 body). "
    "https://www.espressif.com/sites/default/files/documentation/esp32-s3-mini-1_mini-1u_datasheet_en.pdf"
)


def _verified(path: Path, digest: str) -> str:
    data = path.read_bytes()
    observed = hashlib.sha256(data).hexdigest()
    if observed != digest:
        raise ValueError(f"pinned footprint digest mismatch for {path}: {observed}")
    return data.decode("utf-8")


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"expected exactly one {old!r} in the source footprint")
    return text.replace(old, new)


def render() -> dict[Path, str]:
    mini = _verified(MINI_SOURCE, MINI_SOURCE_SHA256)
    mini = _replace_once(mini, '(footprint "ESP32-S2-MINI-1U"', '(footprint "ESP32-S3-MINI-1U"')
    mini = _replace_once(mini, '(property "Value" "ESP32-S2-MINI-1U"', '(property "Value" "ESP32-S3-MINI-1U"')
    start = mini.index("(descr ")
    end = mini.index("\n", start)
    mini = mini[:start] + f'(descr "{MINI_DESCR}")' + mini[end:]
    outputs = {PROJECT_FP_DIR / "RF_Module.pretty" / "ESP32-S3-MINI-1U.kicad_mod": mini}
    for name, digest in REV_E_GEN.RJ45_FOOTPRINTS.items():
        source = REV_E_GEN.PINNED_SOURCES / f"{name}.kicad_mod"
        outputs[PROJECT_FP_DIR / "RJ45_SMD.pretty" / f"{name}.kicad_mod"] = _verified(source, digest)
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if kicad/ is stale")
    args = parser.parse_args()
    stale = []
    for path, content in render().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == content:
            continue
        if args.check:
            stale.append(path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
        print(f"wrote {path.relative_to(ROOT)}")
    if stale:
        print("stale: " + ", ".join(str(p.relative_to(ROOT)) for p in stale), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
