#!/usr/bin/python3
"""Generate the Treddy (Rev H, 6-layer POFV) assembly panel with KiKit, and its fab package.

    KIKIT_PATH=DIR /usr/bin/python3 tools/panel.py           # write kicad/ panel + fab/panel/
    KIKIT_PATH=DIR /usr/bin/python3 tools/panel.py --check   # fail if they are stale
    /usr/bin/python3 tools/panel.py --tabs                   # print the tab positions only

The board (one jack wide, ~48-51 mm long) is below JLC's 70 x 70 mm
Standard PCBA minimum, so the boards are assembled in a 2 x 3 panel.  KiKit
(https://github.com/yaqwsx/KiKit, KIKIT_VERSION below) builds it from the
finished board; nothing is drawn by hand.  KiKit needs the KiCad python;
install it next to pcbnew with
``/usr/bin/python3 -m pip install --target DIR kikit==1.8.1`` and point
KIKIT_PATH at DIR.

Panel: COLS x ROWS boards, a FRAME_MM frame all round (tooling holes and
fiducials on it), and BACKBONE_MM backbones between the boards, each board
GAP_MM clear of everything (routed slots, never V-cut: copper is 0.3 mm from
the board edge and JLC needs 0.4 mm at a V-cut).

Tabs (mouse bites) are computed from the board, not chosen by eye:

- only on the two long edges (Y=0 and Y=16.2).  The short edges are the
  jack mouths.  The jacks, U1 and J3 exclude their own spans through their
  courtyards;
- a tab sits in a span of the edge where no courtyard (either side) comes
  within TAB_KEEP_CLEAR_MM (0.30 mm, matching EDGE_CLEARANCE) of the edge,
  and no MLCC within MLCC_CLEAR_MM of the tab (board flex at a breaking tab
  cracks MLCCs); long free spans receive multiple tabs spaced by
  TAB_PITCH_MM so every board has at least 3 tabs;
- the bites sit just outside the board edge (offset -0.25 mm), so they
  never cut the board's copper; the break leaves a nub of 0.25 mm or less.

Outputs (all generated): kicad/Treddy-panel.kicad_pcb and, in fab/panel/,
Treddy-panel-gerbers.zip, BOM.csv and CPL.csv (designators REF_N for
board N, placements through export_fab.jlc_placement).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import export_fab  # noqa: E402
import layout  # noqa: E402

design = export_fab.design

KIKIT_VERSION = "1.8.1"
BOARD = ROOT / "kicad" / "Treddy.kicad_pcb"
PANEL = ROOT / "kicad" / "Treddy-panel.kicad_pcb"
FAB_PANEL = ROOT / "fab" / "panel"
PANEL_NAME = "Treddy-panel"
ARCHIVE = FAB_PANEL / f"{PANEL_NAME}-gerbers.zip"
BOM = FAB_PANEL / "BOM.csv"
CPL = FAB_PANEL / "CPL.csv"

COLS, ROWS = 2, 3
GAP_MM = 2.0  # routed slot between a board and its neighbour, backbone or frame
BACKBONE_MM = 3.0
FRAME_MM = 5.0
TAB_WIDTH_MM = 2.0
TAB_PITCH_MM = 8.0
TAB_KEEP_CLEAR_MM = 0.30  # matches EDGE_CLEARANCE; compact 16.2 mm Rev H places bodies at 0.305-0.485 mm
MLCC_CLEAR_MM = 2.5
CORNER_CLEAR_MM = 1.0  # no tab closer than this to a board corner
TAB_EDGES = {"y_max": (0.0, -1.0), "y_min": (0.0, 1.0)}  # edge -> KiKit direction (into the board)
MOUSEBITE = {"drill": "0.5mm", "spacing": "0.8mm", "offset": "-0.25mm", "prolong": "0.5mm"}


# --- Tab positions -------------------------------------------------------------
def _intervals_minus(span: tuple[float, float], blocked: list[tuple[float, float]]) -> list[tuple[float, float]]:
    free = [span]
    for b0, b1 in sorted(blocked):
        nxt = []
        for f0, f1 in free:
            if b1 <= f0 or b0 >= f1:
                nxt.append((f0, f1))
                continue
            if b0 > f0:
                nxt.append((f0, b0))
            if b1 < f1:
                nxt.append((b1, f1))
        free = nxt
    return free


def courtyards(board_path: Path = BOARD) -> dict[str, tuple[str, tuple[float, float, float, float]]]:
    """ref -> (footprint library, courtyard box) for every footprint, either side."""
    import pcbnew

    board = pcbnew.LoadBoard(str(board_path))
    boxes = {}
    for footprint in board.GetFootprints():
        layer = pcbnew.B_CrtYd if footprint.IsFlipped() else pcbnew.F_CrtYd
        box = footprint.GetCourtyard(layer).BBox()
        boxes[footprint.GetReference()] = (
            str(footprint.GetFPID().GetLibNickname()),
            tuple(pcbnew.ToMM(v) for v in (box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom())),
        )
    return boxes


def _board_size(board_path: Path) -> tuple[float, float]:
    import pcbnew

    board = pcbnew.LoadBoard(str(board_path))
    edge = board.GetBoardEdgesBoundingBox()
    line = max(
        (pcbnew.ToMM(d.GetWidth()) for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts),
        default=0.0,
    )
    return round(pcbnew.ToMM(edge.GetWidth()) - line, 3), round(pcbnew.ToMM(edge.GetHeight()) - line, 3)


def tab_positions(boxes=None, width: float | None = None, height: float | None = None) -> dict[str, list[float]]:
    """edge -> tab centres along it (board mm), from the courtyards."""
    boxes = boxes if boxes is not None else courtyards()
    w = layout.BOARD_W if width is None else width
    h = layout.BOARD_H if height is None else height
    result = {}
    for edge in TAB_EDGES:
        length = w
        blocked = []
        for _ref, (lib, (x0, y0, x1, y1)) in boxes.items():
            near, along = (h - y1, (x0, x1)) if edge == "y_max" else (y0, (x0, x1))
            if near < TAB_KEEP_CLEAR_MM:
                blocked.append(along)
            if lib == "Capacitor_SMD" and near < MLCC_CLEAR_MM:
                blocked.append((along[0] - MLCC_CLEAR_MM, along[1] + MLCC_CLEAR_MM))
        free = _intervals_minus((CORNER_CLEAR_MM, length - CORNER_CLEAR_MM), blocked)
        centres = []
        for a, b in free:
            span = b - a
            if span < TAB_WIDTH_MM:
                continue
            count = max(1, int((span - TAB_WIDTH_MM) // TAB_PITCH_MM) + 1)
            if count == 1:
                centres.append(round((a + b) / 2, 3))
            else:
                inset = min(TAB_WIDTH_MM / 2 + 0.5, (span - TAB_WIDTH_MM) / 2)
                lo, hi = a + inset, b - inset
                for idx in range(count):
                    centres.append(round(lo + (hi - lo) * idx / (count - 1), 3))
        result[edge] = centres
    return result


# --- KiKit -----------------------------------------------------------------------
def _kikit():
    path = os.environ.get("KIKIT_PATH")
    if path:
        sys.path.insert(0, path)
    try:
        import kikit
    except ImportError as error:
        raise SystemExit(f"KiKit {KIKIT_VERSION} is not importable ({error}); see the module docstring") from None
    if kikit.__version__ != KIKIT_VERSION:
        raise SystemExit(f"KiKit {kikit.__version__} found, {KIKIT_VERSION} pinned")
    return kikit


def make_tabs_plugin(tabs: dict[str, list[float]]):
    from kikit.annotations import TabAnnotation
    from kikit.plugin import TabsPlugin
    from pcbnew import FromMM

    class CouplerTabs(TabsPlugin):
        def buildTabAnnotations(self, panel) -> None:
            for substrate in panel.substrates:
                minx, miny, maxx, maxy = substrate.bounds()
                for edge, centres in tabs.items():
                    direction = TAB_EDGES[edge]
                    for c in centres:
                        origin = (minx + FromMM(c), maxy) if edge == "y_max" else (minx + FromMM(c), miny)
                        substrate.annotations.append(TabAnnotation(None, origin, direction, FromMM(TAB_WIDTH_MM)))

    return CouplerTabs


def build_panel(output: Path, tabs: dict[str, list[float]], board_path: Path = BOARD) -> None:
    _kikit()
    from kikit import panelize_ui_impl as ki
    from kikit.common import fakeKiCADGui
    from kikit.panelize_ui import doPanelization

    fakeKiCADGui()
    space = f"{GAP_MM}mm"  # KiKit puts this gap on each side of a backbone
    preset = ki.obtainPreset(
        [],
        layout={"type": "grid", "rows": str(ROWS), "cols": str(COLS), "hspace": space, "vspace": space,
                "hbackbone": f"{BACKBONE_MM}mm", "vbackbone": f"{BACKBONE_MM}mm",
                "renameref": "{orig}_{n}", "renamenet": "Board_{n}-{orig}", "baketext": "false",
                # No bites across the backbone crossings: they would sit on top of
                # each other there, and the frame is scrap anyway.
                "hbonecut": "false", "vbonecut": "false"},
        tabs={"type": "none", "fillet": "0mm"},
        cuts={"type": "mousebites", **MOUSEBITE},
        framing={"type": "frame", "width": f"{FRAME_MM}mm", "space": f"{GAP_MM}mm", "cuts": "none"},
        tooling={"type": "4hole", "hoffset": "2.5mm", "voffset": "2.5mm", "size": "1.152mm",
                 "paste": "false", "soldermaskmargin": "0mm"},
        fiducials={"type": "3fid", "hoffset": "10mm", "voffset": "2.5mm", "coppersize": "1mm", "opening": "2mm"},
        text={"type": "simple", "text": f"Treddy Rev {layout.REVISION} panel", "anchor": "mt", "voffset": "2.5mm",
              "hjustify": "center", "vjustify": "center", "thickness": "0.15mm", "width": "1.2mm", "height": "1.2mm"},
        post={"millradius": "1mm", "reconstructarcs": "false", "refillzones": "true"},
        debug={"deterministic": "true"},
    )
    preset["tabs"].update(type="plugin", code=make_tabs_plugin(tabs), arg="")
    doPanelization(str(board_path), str(output), preset)


# --- Panel fab package -----------------------------------------------------------
def panel_instances(facts: dict) -> list[tuple[str, str, dict]]:
    """(panel designator, board designator, footprint facts) for every populated part."""
    out = []
    for name, fp in facts["footprints"].items():
        ref, _, board = name.rpartition("_")
        if ref in design.COMPONENTS and board.isdigit() and export_fab.populated(ref):
            out.append((name, ref, fp))
    return sorted(out, key=lambda item: (item[1], int(item[0].rpartition("_")[2])))


def render_bom(facts: dict) -> str:
    return export_fab.bom_csv([(name, ref) for name, ref, _fp in panel_instances(facts)])


def render_cpl(facts: dict) -> str:
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(export_fab.CPL_HEADER)
    for name, ref, fp in panel_instances(facts):
        x, y, angle = export_fab.jlc_placement(design.COMPONENTS[ref][3], fp["x"], fp["y"], fp["rotation"], fp["side"])
        writer.writerow([name, fp["value"], fp["footprint"], f"{x:.3f}mm", f"{y:.3f}mm", f"{angle:.0f}",
                         "Top" if fp["side"] == "F" else "Bottom"])
    return out.getvalue()


def normalized_project(path: Path) -> bytes:
    """KiKit writes the net-class patterns in set order; sort them so equal panels give equal bytes."""
    project = json.loads(path.read_text(encoding="utf-8"))
    patterns = project.get("net_settings", {}).get("netclass_patterns")
    if patterns:
        patterns.sort(key=lambda item: json.dumps(item, sort_keys=True))
    return (json.dumps(project, indent=2, sort_keys=True) + "\n").encode("utf-8")


def outputs(panel: Path, fab_dir: Path = FAB_PANEL) -> dict[Path, bytes]:
    facts = export_fab.inspect(panel)
    return {
        fab_dir / f"{PANEL_NAME}-gerbers.zip": export_fab.render_archive(panel, PANEL_NAME),
        fab_dir / "BOM.csv": render_bom(facts).encode("utf-8"),
        fab_dir / "CPL.csv": render_cpl(facts).encode("utf-8"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if the panel or fab/panel is stale")
    parser.add_argument("--tabs", action="store_true", help="print the computed tab positions and stop")
    parser.add_argument("--board", type=Path, default=BOARD, help="input .kicad_pcb (default kicad/Treddy.kicad_pcb)")
    parser.add_argument("--out", type=Path, default=None, help="write panel and fab files to this directory instead of kicad/ and fab/panel/")
    args = parser.parse_args()
    board_path = args.board
    width, height = _board_size(board_path) if args.board != BOARD else (layout.BOARD_W, layout.BOARD_H)
    tabs = tab_positions(courtyards(board_path), width=width, height=height)
    if args.tabs:
        print(json.dumps(tabs))
        return 0
    panel_out = (args.out / PANEL.name) if args.out is not None else PANEL
    fab_out = args.out if args.out is not None else FAB_PANEL
    with tempfile.TemporaryDirectory() as directory:
        fresh = Path(directory) / PANEL.name
        build_panel(fresh, tabs, board_path)
        # KiKit carries the board's project rules over; DRC on the panel needs them.
        files = {panel_out: fresh.read_bytes(), **outputs(fresh, fab_out)}
        if fresh.with_suffix(".kicad_dru").exists():
            files[panel_out.with_suffix(".kicad_dru")] = fresh.with_suffix(".kicad_dru").read_bytes()
        files[panel_out.with_suffix(".kicad_pro")] = normalized_project(fresh.with_suffix(".kicad_pro"))
    stale = [path for path, data in files.items() if not path.exists() or path.read_bytes() != data]
    if args.check:
        if stale:
            print("stale: " + ", ".join(str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p) for p in stale), file=sys.stderr)
            return 1
        return 0
    panel_out.parent.mkdir(parents=True, exist_ok=True)
    fab_out.mkdir(parents=True, exist_ok=True)
    for path in stale:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_bytes(files[path])
        os.replace(temporary, path)
        label = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
        print(f"wrote {label}")
    print(f"tabs per board: {json.dumps(tabs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
