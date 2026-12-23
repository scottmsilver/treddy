#!/usr/bin/python3
"""Generate the CouplerTap assembly panel with KiKit, and its fab package.

    KIKIT_PATH=DIR /usr/bin/python3 tools/panel.py           # write kicad/ panel + fab/panel/
    KIKIT_PATH=DIR /usr/bin/python3 tools/panel.py --check   # fail if they are stale
    /usr/bin/python3 tools/panel.py --tabs                   # print the tab positions only

38.4 x 25 mm is below JLC's 70 x 70 mm Standard PCBA minimum, so the
boards are assembled in a panel.  KiKit (https://github.com/yaqwsx/KiKit,
KIKIT_VERSION below) builds it from the finished board; nothing is drawn by
hand.  KiKit needs the KiCad python; install it next to pcbnew with
``/usr/bin/python3 -m pip install --target DIR kikit==1.8.1`` and point
KIKIT_PATH at DIR.

Panel: COLS x ROWS boards, a FRAME_MM frame all round (tooling holes and
fiducials on it), and BACKBONE_MM backbones between the boards, each board
GAP_MM clear of everything (routed slots, never V-cut: copper is 0.3 mm from
the board edge and JLC needs 0.4 mm at a V-cut).

Tabs (mouse bites) are computed from the board, not chosen by eye:

- only on the board's Y=25 long edge and its X=38.4 short edge.  X=0 has
  the J1 mouth 0.07 mm proud and U1's body flush with it; Y=0 has C8 and
  FID6 within 2 mm of its only free span; the J3 mouth is on Y=25 but its
  span is excluded by its own courtyard;
- a tab sits in a span of the edge where no courtyard (either side) comes
  within TAB_KEEP_CLEAR_MM of the edge, and no MLCC within MLCC_CLEAR_MM of
  the tab (board flex at a breaking tab cracks MLCCs);
- the bites sit just outside the board edge (offset -0.25 mm), so they
  never cut the board's copper; the break leaves a nub of 0.25 mm or less.

Outputs (all generated): kicad/CouplerTap-panel.kicad_pcb and, in fab/panel/,
CouplerTap-panel-gerbers.zip, BOM.csv and CPL.csv (designators REF_N for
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
BOARD = ROOT / "kicad" / "CouplerTap.kicad_pcb"
PANEL = ROOT / "kicad" / "CouplerTap-panel.kicad_pcb"
FAB_PANEL = ROOT / "fab" / "panel"
PANEL_NAME = "CouplerTap-panel"
ARCHIVE = FAB_PANEL / f"{PANEL_NAME}-gerbers.zip"
BOM = FAB_PANEL / "BOM.csv"
CPL = FAB_PANEL / "CPL.csv"

COLS, ROWS = 2, 3
GAP_MM = 2.0  # routed slot between a board and its neighbour, backbone or frame
BACKBONE_MM = 3.0
FRAME_MM = 5.0
TAB_WIDTH_MM = 2.0
TAB_KEEP_CLEAR_MM = 0.5
MLCC_CLEAR_MM = 2.5
CORNER_CLEAR_MM = 1.0  # no tab closer than this to a board corner
TAB_EDGES = {"y_max": (0.0, -1.0), "x_max": (-1.0, 0.0)}  # edge -> KiKit direction (into the board)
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


def courtyards() -> dict[str, tuple[str, tuple[float, float, float, float]]]:
    """ref -> (footprint library, courtyard box) for every footprint, either side."""
    import pcbnew

    board = pcbnew.LoadBoard(str(BOARD))
    boxes = {}
    for footprint in board.GetFootprints():
        layer = pcbnew.B_CrtYd if footprint.IsFlipped() else pcbnew.F_CrtYd
        box = footprint.GetCourtyard(layer).BBox()
        boxes[footprint.GetReference()] = (
            str(footprint.GetFPID().GetLibNickname()),
            tuple(pcbnew.ToMM(v) for v in (box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom())),
        )
    return boxes


def tab_positions(boxes=None) -> dict[str, list[float]]:
    """edge -> tab centres along it (board mm), from the courtyards."""
    boxes = boxes if boxes is not None else courtyards()
    w, h = layout.BOARD_W, layout.BOARD_H
    result = {}
    for edge in TAB_EDGES:
        length = w if edge == "y_max" else h
        blocked = []
        for _ref, (lib, (x0, y0, x1, y1)) in boxes.items():
            near, along = (h - y1, (x0, x1)) if edge == "y_max" else (w - x1, (y0, y1))
            if near < TAB_KEEP_CLEAR_MM:
                blocked.append(along)
            if lib == "Capacitor_SMD" and near < MLCC_CLEAR_MM:
                blocked.append((along[0] - MLCC_CLEAR_MM, along[1] + MLCC_CLEAR_MM))
        free = _intervals_minus((CORNER_CLEAR_MM, length - CORNER_CLEAR_MM), blocked)
        result[edge] = [round((a + b) / 2, 3) for a, b in free if b - a >= TAB_WIDTH_MM]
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
                        origin = (minx + FromMM(c), maxy) if edge == "y_max" else (maxx, miny + FromMM(c))
                        substrate.annotations.append(TabAnnotation(None, origin, direction, FromMM(TAB_WIDTH_MM)))

    return CouplerTabs


def build_panel(output: Path, tabs: dict[str, list[float]]) -> None:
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
        text={"type": "simple", "text": "CouplerTap Rev F panel", "anchor": "mt", "voffset": "2.5mm",
              "hjustify": "center", "vjustify": "center", "thickness": "0.15mm", "width": "1.2mm", "height": "1.2mm"},
        post={"millradius": "1mm", "reconstructarcs": "false", "refillzones": "true"},
        debug={"deterministic": "true"},
    )
    preset["tabs"].update(type="plugin", code=make_tabs_plugin(tabs), arg="")
    doPanelization(str(BOARD), str(output), preset)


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


def outputs(panel: Path) -> dict[Path, bytes]:
    facts = export_fab.inspect(panel)
    return {
        ARCHIVE: export_fab.render_archive(panel, PANEL_NAME),
        BOM: render_bom(facts).encode("utf-8"),
        CPL: render_cpl(facts).encode("utf-8"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if the panel or fab/panel is stale")
    parser.add_argument("--tabs", action="store_true", help="print the computed tab positions and stop")
    args = parser.parse_args()
    tabs = tab_positions()
    if args.tabs:
        print(json.dumps(tabs))
        return 0
    with tempfile.TemporaryDirectory() as directory:
        fresh = Path(directory) / PANEL.name
        build_panel(fresh, tabs)
        # KiKit carries the board's project rules over; DRC on the panel needs them.
        files = {PANEL: fresh.read_bytes(), **outputs(fresh)}
        files[PANEL.with_suffix(".kicad_dru")] = fresh.with_suffix(".kicad_dru").read_bytes()
        files[PANEL.with_suffix(".kicad_pro")] = normalized_project(fresh.with_suffix(".kicad_pro"))
    stale = [path for path, data in files.items() if not path.exists() or path.read_bytes() != data]
    if args.check:
        if stale:
            print("stale: " + ", ".join(str(p.relative_to(ROOT)) for p in stale), file=sys.stderr)
            return 1
        return 0
    FAB_PANEL.mkdir(parents=True, exist_ok=True)
    for path in stale:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_bytes(files[path])
        os.replace(temporary, path)
        print(f"wrote {path.relative_to(ROOT)}")
    print(f"tabs per board: {json.dumps(tabs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
