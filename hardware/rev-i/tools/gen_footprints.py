#!/usr/bin/env python3
"""Generate Treddy's (CouplerTap Rev G) project footprint libraries under kicad/.

* RF_Module.pretty/ESP32-S3-MINI-1U: KiCad 10.0.5's stock ESP32-S2-MINI-1U,
  renamed.  The S2 and S3 MINI-1U modules share one land pattern; every pad
  was checked against the ESP32-S3-MINI-1 & MINI-1U Datasheet v1.7,
  Section 11.1 "PCB Land Pattern" (Figure 11-2) and Figure 3-1 "Pin Layout",
  and tests/test_design.py re-checks it.  The KiCad source is pinned by digest.
* Connector_USB.pretty/USB_C_Receptacle_HRO_TYPE-C-31-M-22: KiCad 10.0.5's
  GCT USB4110 land pattern (pinned by digest), which is the Hroparts
  TYPE-C-31-M-22's, with the four GND end pads 0.05 mm shorter at the peg
  holes.
* RJ45_SMD.pretty/RJ45-SMD_MJ56881-B011: the HanRun/Heling MJ56881-B011
  (C501473) land pattern.  The study's conversion of LCSC's EasyEDA footprint
  (pinned by digest) supplies the pad geometry; this writes it as a current
  KiCad footprint with the two peg holes as NPTH (the conversion had them as
  plated holes with no annulus).  Checked against Heling's drawing
  MJ56881-XX11-HXRN1-X rev A02 (LCSC datasheet for C501473): 8 x 0.70 x
  3.28 mm pads at 1.02 mm pitch, tabs 2.94 x 5.00 mm 9.70 mm apart, pegs
  1.20 mm 11.20 mm apart, 2.80 mm from the pad row and 4.90 mm from the tabs.

Run:  python3 tools/gen_footprints.py [--check]
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def coupler_design():
    """Load tools/design.py under a name that cannot collide with Rev E's."""
    name = "couplertapg_design"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, HERE / "design.py")
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


DESIGN = coupler_design()
PROJECT_FP_DIR = DESIGN.PROJECT_FP_DIR

USB_SOURCE = DESIGN.KICAD_STOCK_FP_DIR / "Connector_USB.pretty" / "USB_C_Receptacle_GCT_USB4110.kicad_mod"
USB_SOURCE_SHA256 = "ef9bb2acbd4b01c8a998c19176bb7a00238ca32f67b5d43e3ffb198c3a792637"
USB_NAME = "USB_C_Receptacle_HRO_TYPE-C-31-M-22"
# The four GND end pads stop 0.175 mm from the peg holes in both vendors'
# land patterns.  They are shortened by this much at the hole end so the
# board's 0.20 mm copper-to-hole rule holds (0.225 mm).
USB_GND_PAD_TRIM = 0.05
MJ_SOURCE = DESIGN.REV_E_ROOT / "study" / "coupler" / "footprints" / "RJ45_SMD.pretty" / "RJ45-SMD_MJ56881-B011-HXRN1-C.kicad_mod"
MJ_SOURCE_SHA256 = "78ef84422cea97e0413e2679cbc1b370d401663de06ab9f3984f05f66c98bf05"
MJ_NAME = "RJ45-SMD_MJ56881-B011"
MJ_BODY = (-7.6, -3.53, 7.6, 9.42)  # the source courtyard: 15.2 x 12.95 mm body, mouth at +Y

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
    outputs[PROJECT_FP_DIR / "RJ45_SMD.pretty" / f"{MJ_NAME}.kicad_mod"] = render_mj56881()
    outputs[PROJECT_FP_DIR / "Connector_USB.pretty" / f"{USB_NAME}.kicad_mod"] = render_usb()
    outputs[PROJECT_FP_DIR / "TestPoint.pretty" / "TestPoint_Pad_0.8x0.8mm.kicad_mod"] = render_testpoint()
    return outputs


def render_testpoint() -> str:
    """Compact 0.8 x 0.8 mm SMD test pad (1.10 x 1.10 mm courtyard) for Rev H."""
    out = [
        '(footprint "TestPoint_Pad_0.8x0.8mm"\n\t(version 20260206)\n\t(generator "treddy_gen_footprints")\n'
        '\t(generator_version "10.0")\n\t(layer "F.Cu")\n'
        '\t(descr "SMD rectangular pad as test Point, square 0.8mm side length")\n'
        '\t(tags "test point SMD pad rectangle square")\n'
        '\t(property "Reference" "REF**" (at 0 -1.0 0) (layer "F.SilkS")\n'
        '\t\t(effects (font (size 1 1) (thickness 0.15))))\n'
        '\t(property "Value" "TestPoint_Pad_0.8x0.8mm" (at 0 1.0 0) (layer "F.Fab")\n'
        '\t\t(effects (font (size 1 1) (thickness 0.15))))\n'
        '\t(attr exclude_from_pos_files exclude_from_bom)\n'
    ]
    c = 0.55
    for a, b in (((-c, -c), (c, -c)), ((c, -c), (c, c)), ((c, c), (-c, c)), ((-c, c), (-c, -c))):
        out.append(_line(*a, *b, "F.CrtYd", 0.05))
    out.append('\t(pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu" "F.Mask"))\n')
    out.append('\t(embedded_fonts no)\n)\n')
    return "".join(out)


def render_usb() -> str:
    """KiCad's GCT USB4110 pattern (the TYPE-C-31-M-22's: same signal pads,
    pegs and shell pads within 0.2 mm), renamed, GND end pads trimmed."""
    usb = _verified(USB_SOURCE, USB_SOURCE_SHA256)
    usb = _replace_once(usb, '(footprint "USB_C_Receptacle_GCT_USB4110"', f'(footprint "{USB_NAME}"')
    usb = _replace_once(usb, '(property "Value" "USB_C_Receptacle_GCT_USB4110"', f'(property "Value" "{USB_NAME}"')
    for pad in ("A1", "A12", "B1", "B12"):
        match = re.search(rf'\(pad "{pad}" smd roundrect\s*\(at (-?3\.2) -3\.68\)\s*\(size 0\.6 1\.15\)', usb)
        if not match:
            raise ValueError(f"USB4110 source: pad {pad} is not where it was")
        new = match.group(0).replace("-3.68)", f"{-3.68 - USB_GND_PAD_TRIM / 2:g})").replace(
            "(size 0.6 1.15)", f"(size 0.6 {1.15 - USB_GND_PAD_TRIM:g})")
        usb = usb.replace(match.group(0), new)
    start = usb.index("(descr ")
    end = usb.index("\n", start)
    descr = ("USB 2.0 Type-C receptacle, 16P, all SMD, Hroparts TYPE-C-31-M-22 (LCSC C530612); GCT USB4110-GF-A "
             "(C5143397) drop-in. KiCad 10.0.5 Connector_USB:USB_C_Receptacle_GCT_USB4110 with the four GND end "
             "pads shortened 0.05 mm at the peg-hole end. Checked against the Hroparts drawing: pegs 2 x 0.65 mm "
             "5.78 mm apart, pads at 2.50/3.50/4.80/6.40 mm spans, shell pads 10.14 mm apart")
    return usb[:start] + f'(descr "{descr}")' + usb[end:]


def _line(x0: float, y0: float, x1: float, y1: float, layer: str, width: float) -> str:
    return (f'\t(fp_line (start {x0:g} {y0:g}) (end {x1:g} {y1:g}) '
            f'(stroke (width {width:g}) (type solid)) (layer "{layer}"))\n')


def render_mj56881() -> str:
    source = _verified(MJ_SOURCE, MJ_SOURCE_SHA256)
    smd = re.findall(r"\(pad (\d+) smd rect \(at ([-\d.]+) ([-\d.]+) [-\d.]+\) \(size ([\d.]+) ([\d.]+)\)", source)
    holes = re.findall(r'\(pad "" thru_hole circle \(at ([-\d.]+) ([-\d.]+)\) \(size ([\d.]+) [\d.]+\) \(drill ([\d.]+)\)', source)
    if len(smd) != 10 or len(holes) != 2:
        raise ValueError(f"MJ56881 source: {len(smd)} SMD pads and {len(holes)} holes")
    x0, y0, x1, y1 = MJ_BODY
    out = [
        f'(footprint "{MJ_NAME}"\n\t(version 20260206)\n\t(generator "treddy_gen_footprints")\n'
        '\t(generator_version "10.0")\n\t(layer "F.Cu")\n'
        '\t(descr "HanRun/Heling MJ56881-B011 SMD RJ45 jack (LCSC C501473), mouth toward +Y. Land pattern per '
        'Heling drawing MJ56881-XX11-HXRN1-X rev A02; pad geometry from LCSC EasyEDA data")\n'
        '\t(tags "RJ45 8P8C SMD")\n'
    ]
    for name, text, y, layer in (("Reference", "REF**", -6.6, "F.SilkS"), ("Value", MJ_NAME, 10.4, "F.Fab")):
        out.append(f'\t(property "{name}" "{text}" (at 0 {y:g} 0) (layer "{layer}")\n'
                   '\t\t(effects (font (size 1 1) (thickness 0.15))))\n')
    out.append('\t(attr smd)\n')
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    for layer, width in (("F.Fab", 0.1), ("F.CrtYd", 0.05)):
        for a, b in zip(corners, corners[1:] + corners[:1]):
            out.append(_line(*a, *b, layer, width))
    for number, x, y, w, h in smd:
        out.append(f'\t(pad "{number}" smd rect (at {float(x):g} {float(y):g}) (size {float(w):g} {float(h):g}) '
                   '(layers "F.Cu" "F.Mask" "F.Paste"))\n')
    for x, y, _size, drill in holes:
        out.append(f'\t(pad "" np_thru_hole circle (at {float(x):g} {float(y):g}) (size {float(drill):g} {float(drill):g}) '
                   f'(drill {float(drill):g}) (layers "*.Cu" "*.Mask"))\n')
    # LCSC's own STEP of the part (kicad/3d/, pictures only): its pegs are at
    # model (+-5.6, 3.975, -6.15), the footprint's at (+-5.6, -1.05) on the board face.
    out.append('\t(model "${KIPRJMOD}/3d/MJ56881-B011.step"\n\t\t(offset (xyz 0 -2.925 6.15))\n'
               '\t\t(scale (xyz 1 1 1))\n\t\t(rotate (xyz 0 0 0))\n\t)\n')
    out.append('\t(embedded_fonts no)\n)\n')
    return "".join(out)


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
