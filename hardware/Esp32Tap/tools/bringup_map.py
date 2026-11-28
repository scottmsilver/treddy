#!/usr/bin/env python3
"""Draw labelled bench maps of the Esp32Tap Rev E board for bring-up.

The board's silk does not name the test pads or most parts, so this renders the
top of the board from the KiCad file and draws callouts on it: one map for the
test pads, connectors, buttons and LEDs, one for the parts to inspect and
touch-check. Positions come from the PCB file itself, not typed in.

    python3 tools/bringup_map.py            # -> evidence/bringup/map-*.png

Needs kicad-cli and KiCad's pcbnew Python module, plus Pillow and numpy.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import pcbnew
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
PCB = ROOT / "kicad" / "Esp32Tap.kicad_pcb"
OUT = ROOT / "evidence" / "bringup"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

TP_COLOUR = (196, 120, 0)
POWER_COLOUR = (190, 30, 30)
GND_COLOUR = (40, 40, 40)
CONN_COLOUR = (20, 90, 190)
UI_COLOUR = (120, 50, 160)
PART_COLOUR = (20, 110, 70)
HOT_COLOUR = (230, 90, 0)

# (ref, label lines, label centre in board mm, colour). The label sits where
# given; a leader runs from it to the part. Placement is by hand so labels do
# not cover each other.
TEST_PADS = [
    ("TP3", ["TP3", "+3V3"], (113.0, 156.5), POWER_COLOUR),
    ("TP4", ["TP4", "GND"], (124.0, 160.0), GND_COLOUR),
    ("TP5", ["TP5", "VIN"], None, POWER_COLOUR),
    ("TP6", ["TP6", "+5V_RLY"], None, POWER_COLOUR),
    ("TP7", ["TP7", "TREAD_OK"], None, TP_COLOUR),
    ("TP8", ["TP8", "RELAY_GATE"], None, TP_COLOUR),
    ("TP9", ["TP9", "RELAY_SW"], None, TP_COLOUR),
    ("TP10", ["TP10", "TX_GATE"], None, TP_COLOUR),
    ("TP11", ["TP11", "TX_DRV"], None, TP_COLOUR),
    ("TP12", ["TP12", "NC feedback"], None, TP_COLOUR),
    ("TP13", ["TP13", "NO feedback"], None, TP_COLOUR),
    ("TP1", ["TP1", "UART TX"], (204.0, 121.0), TP_COLOUR),
    ("TP2", ["TP2", "UART RX"], (204.0, 131.0), TP_COLOUR),
    ("J1", ["J1  CONSOLE", "RJ45"], (108.0, 117.0), CONN_COLOUR),
    ("J2", ["J2  MOTOR", "RJ45"], (190.0, 143.5), CONN_COLOUR),
    ("J3", ["J3  USB-C", "data only"], (196.0, 160.0), CONN_COLOUR),
    ("SW1", ["SW1  RESET"], (131.0, 92.5), UI_COLOUR),
    ("SW2", ["SW2  BOOT"], (204.0, 113.0), UI_COLOUR),
    ("LED1", ["LED1 green", "status"], (204.0, 103.0), UI_COLOUR),
    ("LED2", ["LED2 red", "power"], (140.0, 160.0), UI_COLOUR),
]

INSPECT = [
    ("F1", ["F1 fuse"], (113.0, 160.0), PART_COLOUR),
    ("D1", ["D1 SS34", "band on RIGHT", "touch: warm"], (124.0, 162.5), HOT_COLOUR),
    ("D3", ["D3 SMBJ10A", "band on LEFT"], (138.0, 162.0), PART_COLOUR),
    ("LED2", ["LED2 red", "K on LEFT"], (149.0, 162.0), PART_COLOUR),
    ("C1", ["C1"], (147.5, 156.5), PART_COLOUR),
    ("U2", ["U2 buck", "touch: warm"], (158.0, 162.0), HOT_COLOUR),
    ("L1", ["L1 inductor", "touch: warm"], (168.5, 162.0), HOT_COLOUR),
    ("U3", ["U3 USB ESD"], (178.0, 160.5), PART_COLOUR),
    ("Q2", ["Q2"], (172.0, 157.0), PART_COLOUR),
    ("J3", ["J3 USB-C", "check pins"], (190.0, 162.5), PART_COLOUR),
    ("U4", ["U4 supervisor"], (139.5, 137.0), PART_COLOUR),
    ("K1", ["K1 relay", "pin-1 mark"], (110.0, 113.5), PART_COLOUR),
    ("D4", ["D4"], (121.0, 108.5), PART_COLOUR),
    ("Q1", ["Q1", "touch: warm"], (133.0, 93.5), HOT_COLOUR),
    ("U5", ["U5 relay LDO", "touch: warm"], (126.0, 134.3), HOT_COLOUR),
    ("D8", ["D8"], (144.0, 93.5), PART_COLOUR),
    ("Q3", ["Q3"], (152.0, 93.5), PART_COLOUR),
    ("U6", ["U6 AND gate SSOP-8", "check for bridges"], (148.0, 131.0), PART_COLOUR),
    ("U7", ["U7 TX buffer"], (162.0, 131.0), PART_COLOUR),
    ("U1", ["U1 ESP32-S3 module", "check castellations"], (170.0, 93.5), PART_COLOUR),
    ("LED1", ["LED1 green", "K on RIGHT"], (204.0, 105.0), PART_COLOUR),
]


def render(path: Path) -> None:
    subprocess.run(
        ["kicad-cli", "pcb", "render", "-o", str(path), "-w", "3200", "-h", "2000",
         "--side", "top", "--background", "opaque", "--quality", "high", str(PCB)],
        check=True, capture_output=True,
    )


def board_pixels(img: Image.Image) -> tuple[int, int, int, int]:
    """Bounding box of the solder mask, which is exactly the board outline."""
    a = np.asarray(img.convert("RGB")).astype(int)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    ys, xs = np.where((g > r + 15) & (g > b + 5) & (g < 120))
    return xs.min(), ys.min(), xs.max(), ys.max()


def part_boxes(board) -> dict[str, tuple[float, float, float, float]]:
    """Each part's pad extent in mm: the leader points at the pads, not the courtyard."""
    boxes = {}
    for fp in board.GetFootprints():
        xs, ys = [], []
        for pad in fp.Pads():
            bb = pad.GetBoundingBox()
            xs += [pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetRight())]
            ys += [pcbnew.ToMM(bb.GetTop()), pcbnew.ToMM(bb.GetBottom())]
        if xs:
            boxes[fp.GetReference()] = (min(xs), min(ys), max(xs), max(ys))
    return boxes


def upright_tag(canvas: Image.Image, text: str, cx: float, bottom: float, colour) -> None:
    """A label standing on its pad, read bottom to top, for pads too close for leaders."""
    bold = ImageFont.truetype(FONT_BOLD, 26)
    head, _, rest = text.partition(" ")
    d0 = ImageDraw.Draw(canvas)
    hw = d0.textlength(head + " ", font=bold)
    font = ImageFont.truetype(FONT, 26)
    tw = int(hw + d0.textlength(rest, font=font)) + 20
    tag = Image.new("RGB", (tw, 40), (255, 255, 255))
    d = ImageDraw.Draw(tag)
    d.rectangle([0, 0, tw - 1, 39], outline=colour, width=3)
    d.text((10, 5), head, font=bold, fill=colour)
    d.text((10 + hw, 5), rest, font=font, fill=(30, 30, 30))
    tag = tag.rotate(90, expand=True)
    canvas.paste(tag, (int(cx - tag.width / 2), int(bottom - tag.height)))


def draw_map(base: Image.Image, mm_to_px, boxes, items) -> Image.Image:
    canvas = base.copy()
    d = ImageDraw.Draw(canvas)
    font = ImageFont.truetype(FONT, 26)
    bold = ImageFont.truetype(FONT_BOLD, 28)
    # Leaders first, so every label box sits on top of every line.
    placed = []
    for ref, lines, at, colour in items:
        x0, y0, x1, y1 = boxes[ref]
        (px0, py0), (px1, py1) = mm_to_px(x0, y0), mm_to_px(x1, y1)
        cx, cy = (px0 + px1) / 2, (py0 + py1) / 2
        d.rectangle([px0 - 6, py0 - 6, px1 + 6, py1 + 6], outline=colour, width=5)
        if at is None:
            upright_tag(canvas, " ".join(lines), cx, py0 - 12, colour)
            continue
        lx, ly = mm_to_px(*at)
        d.line([(lx, ly), (cx, cy)], fill=colour, width=4)
        placed.append((lines, lx, ly, colour))
    for lines, lx, ly, colour in placed:
        sizes = [d.textbbox((0, 0), t, font=bold if i == 0 else font) for i, t in enumerate(lines)]
        tw = max(s[2] - s[0] for s in sizes)
        th = sum(s[3] - s[1] + 8 for s in sizes)
        bx0, by0 = lx - tw / 2 - 12, ly - th / 2 - 8
        d.rounded_rectangle([bx0, by0, bx0 + tw + 24, by0 + th + 12], radius=8, fill=(255, 255, 255),
                            outline=colour, width=4)
        y = by0 + 8
        for i, (t, s) in enumerate(zip(lines, sizes)):
            d.text((lx - (s[2] - s[0]) / 2, y), t, font=bold if i == 0 else font,
                   fill=colour if i == 0 else (30, 30, 30))
            y += s[3] - s[1] + 8
    return canvas


def rj45_pins(img: Image.Image, mm_to_px, board) -> Image.Image:
    """Both jacks' contact leads, close up, each numbered: the meter probes go here."""
    fps = {fp.GetReference(): fp for fp in board.GetFootprints()}
    panels = []
    for ref, name in (("J1", "J1 CONSOLE (left edge)"), ("J2", "J2 MOTOR (right edge)")):
        pads = {p.GetNumber(): p for p in fps[ref].Pads() if p.GetNumber() in "12345678"}
        xs = [pcbnew.ToMM(p.GetPosition().x) for p in pads.values()]
        ys = [pcbnew.ToMM(p.GetPosition().y) for p in pads.values()]
        cx = sum(xs) / len(xs)
        left_side = ref == "J1"
        x0, x1 = (cx - 6, cx + 12) if left_side else (cx - 12, cx + 6)
        (l, t), (r, b) = mm_to_px(x0, min(ys) - 3), mm_to_px(x1, max(ys) + 3)
        crop = img.crop((int(l), int(t), int(r), int(b)))
        z = 3
        crop = crop.resize((crop.width * z, crop.height * z), Image.LANCZOS)
        d = ImageDraw.Draw(crop)
        font = ImageFont.truetype(FONT_BOLD, 40)
        for num, p in pads.items():
            px, py = mm_to_px(pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y))
            px, py = (px - l) * z, (py - t) * z
            net = p.GetNetname()
            text = f"{num}  {net}"
            tx = px + 70 if left_side else px - 70 - d.textlength(text, font=font)
            colour = POWER_COLOUR if "8V" in net else GND_COLOUR if net == "GND" else CONN_COLOUR
            bbox = d.textbbox((tx, py - 22), text, font=font)
            d.rectangle([bbox[0] - 8, bbox[1] - 4, bbox[2] + 8, bbox[3] + 4], fill=(255, 255, 255), outline=colour, width=3)
            d.text((tx, py - 22), text, font=font, fill=colour)
            d.line([(px, py), (tx - 8 if left_side else bbox[2] + 8, py)], fill=colour, width=4)
        head = Image.new("RGB", (crop.width, 70), (245, 245, 242))
        ImageDraw.Draw(head).text((20, 12), name, font=ImageFont.truetype(FONT_BOLD, 42), fill=(20, 20, 20))
        panel = Image.new("RGB", (crop.width, crop.height + 70), (245, 245, 242))
        panel.paste(head, (0, 0))
        panel.paste(crop, (0, 70))
        panels.append(panel)
    w = sum(p.width for p in panels) + 40
    h = max(p.height for p in panels)
    out = Image.new("RGB", (w, h), (245, 245, 242))
    out.paste(panels[0], (0, 0))
    out.paste(panels[1], (panels[0].width + 40, 0))
    return out


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    board = pcbnew.LoadBoard(str(PCB))
    edge = board.GetBoardEdgesBoundingBox()
    ex0, ey0 = pcbnew.ToMM(edge.GetLeft()), pcbnew.ToMM(edge.GetTop())
    ex1, ey1 = pcbnew.ToMM(edge.GetRight()), pcbnew.ToMM(edge.GetBottom())
    with tempfile.TemporaryDirectory() as tmp:
        shot = Path(tmp) / "top.png"
        render(shot)
        img = Image.open(shot).convert("RGB")
    bx0, by0, bx1, by1 = board_pixels(img)
    sx, sy = (bx1 - bx0) / (ex1 - ex0), (by1 - by0) / (ey1 - ey0)
    # The render has square pixels, so the two scales differ only by how well
    # the mask edge was found; a larger gap means the edge was not found.
    if abs(sx - sy) / sx > 0.01:
        print(f"board edge not found cleanly ({sx:.2f} vs {sy:.2f} px/mm); refusing to label it", file=sys.stderr)
        return 1
    scale = (sx + sy) / 2

    def mm_to_px(x: float, y: float) -> tuple[float, float]:
        return bx0 + (x - ex0) * scale, by0 + (y - ey0) * scale

    boxes = part_boxes(board)
    # Crop to the board plus a margin wide enough for the labels.
    left, top = mm_to_px(ex0 - 14, ey0 - 14)
    right, bottom = mm_to_px(ex1 + 18, ey1 + 11)
    view = (int(left), int(top), int(right), int(bottom))
    note = "Top side, as the board sits with CONSOLE on the left and MOTOR on the right. Rendered from kicad/Esp32Tap.kicad_pcb."
    for name, items, title in (
        ("map-test-points.png", TEST_PADS, "Esp32Tap Rev E - test pads, connectors, buttons, LEDs"),
        ("map-inspection.png", INSPECT, "Esp32Tap Rev E - parts to inspect (orange: touch-check after 1 minute at 8 V)"),
    ):
        out = draw_map(img, mm_to_px, boxes, items).crop(view)
        d = ImageDraw.Draw(out)
        d.rectangle([0, 0, out.width, 120], fill=(245, 245, 242))
        d.text((30, 18), title, font=ImageFont.truetype(FONT_BOLD, 40), fill=(20, 20, 20))
        d.text((30, 72), note, font=ImageFont.truetype(FONT, 26), fill=(60, 60, 60))
        out.save(OUT / name)
        print(OUT / name)
    rj45_pins(img, mm_to_px, board).save(OUT / "map-rj45-pins.png")
    print(OUT / "map-rj45-pins.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
