#!/usr/bin/python3
"""Rewrite the board-derived constants in treddy_case.scad from the board.

    /usr/bin/python3 sync_scad.py [--pcb PATH | --board PATH] [--check]

The case is parametric on the board: its length, width, thickness, J1/J2
positions and overhang, J3's X and mouth Y, the LED, switch and W.FL centres,
and the edge spans free of parts where the base ledges (under the board) and
the lid feet (over it) may sit.  validate_enclosure.py fails when any of them
drifts from the board; this recomputes them with the validator's own board
reader and edge-strip test and writes them into the .scad.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import validate_enclosure as V  # noqa: E402

SCAD = HERE / "treddy_case.scad"
MIN_SPAN = 1.5  # mm: shorter free spans are not worth a ledge or a foot
MAX_SPAN = 13.0  # mm: longer ones are trimmed (print bridges) or subdivided on long boards
END_CLEAR = 0.6  # mm kept from the board's corners
SNAP_FRACTIONS = (0.22, 0.62, 0.82)  # three snap bumps along each 90 mm long wall (clear of J3 & W.FL)


def free_spans(boxes, edge: str, length: float, bw: float, bl: float, depth: float) -> list[tuple[str, float, float]]:
    spans, start = [], None
    steps = int(round(length / 0.1))
    for i in range(steps + 1):
        a = round(i * 0.1, 1)
        ok = END_CLEAR <= a <= length - END_CLEAR and V.strip_free(boxes, edge, a - 0.05, a + 0.05, bw, bl, depth, 0.2)
        if ok and start is None:
            start = a
        if not ok and start is not None:
            spans.append((start, round(a - 0.1, 1)))
            start = None
    if start is not None:
        spans.append((start, round(length - END_CLEAR, 1)))
    out = []
    for a, b in spans:
        if b - a < MIN_SPAN:
            continue
        if b - a > 2 * MAX_SPAN + 8.0:
            # Long continuous edge (e.g. flat single-sided B.Cu): place end + middle ledges
            seg = min(MAX_SPAN, 12.0)
            mid = (a + b) / 2
            out.append((edge, round(a, 1), round(a + seg, 1)))
            out.append((edge, round(mid - seg / 2, 1), round(mid + seg / 2, 1)))
            out.append((edge, round(b - seg, 1), round(b, 1)))
            continue
        if b - a > MAX_SPAN:
            mid = (a + b) / 2
            a, b = round(mid - MAX_SPAN / 2, 1), round(mid + MAX_SPAN / 2, 1)
        out.append((edge, a, b))
    return out


def scad_list(spans) -> str:
    return "[" + ", ".join(f'["{e}", {a:.1f}, {b:.1f}]' for e, a, b in spans) + "]"


def render(board: Path) -> str:
    src = SCAD.read_text()
    bd = V.load_board(board)
    P, L, W = bd["parts"], bd["w"], bd["h"]
    top = [p["box"] for p in P.values() if p["side"] == "top"]
    # Bare unpopulated test pads (TP*) on B.Cu have 0 mm height and do not block ledges.
    bot = [p["box"] for r, p in P.items() if p["side"] == "bot" and not r.startswith("TP")]
    ledge_in, foot_in = V.scad_num(src, "ledge_in"), V.scad_num(src, "foot_in")
    usb_ow = V.scad_num(src, "usb_ow")
    usb_xc = P["J3"]["at"][0]
    # Keep y1 clamp feet clear of the USB-C opening / cable overmold (which rises above z1).
    top_for_feet = top + [[usb_xc - usb_ow / 2, W - foot_in - 0.1, usb_xc + usb_ow / 2, W + 0.1]]
    ledges = (
        free_spans(bot, "y0", L, W, L, ledge_in)
        + free_spans(bot, "y1", L, W, L, ledge_in)
        + free_spans(bot, "x0", W, W, L, ledge_in)
        + free_spans(bot, "x1", W, W, L, ledge_in)
    )
    feet = free_spans(top_for_feet, "y0", L, W, L, foot_in) + free_spans(top_for_feet, "y1", L, W, L, foot_in)
    if len(ledges) < 3 or len(feet) < 2:
        raise SystemExit(f"too few free edge spans: ledges {ledges}, feet {feet}")

    def centre(ref: str) -> str:
        x, y = P[ref]["at"]
        return f"[{x:.2f}, {y:.2f}]"

    wfl = P["U1"].get("wfl")
    if wfl is None:
        raise SystemExit("U1 has no W.FL marker on the fab layer")
    jack_front = P["J1"]["fpbox"][0] + V.LW
    values = {
        "board_l": f"{L:.1f}",
        "board_w": f"{W:.1f}",
        "board_t": f"{bd['t']:.2f}",
        "j1_yc": f"{P['J1']['at'][1]:.2f}",
        "j2_yc": f"{P['J2']['at'][1]:.2f}",
        "jack_front": f"{jack_front:.2f}",
        "usb_xc": f"{usb_xc:.2f}",
        "usb_mouth_y": f"{P['J3']['body'][3]:.2f}",
        "led1": centre("LED1"),
        "led2": centre("LED2"),
        "sw1": centre("SW1"),
        "sw2": centre("SW2"),
        "wfl": f"[{wfl[0]:.2f}, {wfl[1]:.2f}]",
        "ledges": scad_list(ledges),
        "feet": scad_list(feet),
        "snap_x": "[" + ", ".join(f"{L * f:.1f}" for f in SNAP_FRACTIONS) + "]",
    }
    for name, value in values.items():
        src, count = re.subn(rf"(?m)^({name}\s*=\s*)[^;]*;", lambda m: f"{m.group(1)}{value};", src, count=1)
        if count != 1:
            raise SystemExit(f"no assignment of {name} in {SCAD.name}")
    return src


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", "--pcb", dest="board", type=Path, default=V.DEFAULT_PCB)
    parser.add_argument("--check", action="store_true", help="fail if the .scad is stale")
    args = parser.parse_args()
    new = render(args.board)
    if new == SCAD.read_text():
        return 0
    if args.check:
        print(f"stale: {SCAD.name}", file=sys.stderr)
        return 1
    SCAD.write_text(new)
    print(f"wrote {SCAD.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
