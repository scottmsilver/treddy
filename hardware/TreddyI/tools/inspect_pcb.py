#!/usr/bin/python3
"""Print the facts tests and export_fab.py need from a KiCad board, as JSON.

Needs pcbnew, so run it with the KiCad python:
    /usr/bin/python3 tools/inspect_pcb.py kicad/Treddy.kicad_pcb
"""

from __future__ import annotations

import json
import sys

import pcbnew
from pcbnew import ToMM

COPPER = {
    "F.Cu": pcbnew.F_Cu,
    "In1.Cu": pcbnew.In1_Cu,
    "In2.Cu": pcbnew.In2_Cu,
    "In3.Cu": pcbnew.In3_Cu,
    "In4.Cu": pcbnew.In4_Cu,
    "B.Cu": pcbnew.B_Cu,
}


def box(item) -> list[float]:
    b = item.GetBoundingBox()
    return [round(ToMM(v), 4) for v in (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())]


def pad_corner_radius(pad) -> float:
    shape = pad.GetShape()
    if shape == pcbnew.PAD_SHAPE_ROUNDRECT:
        return round(ToMM(pad.GetRoundRectCornerRadius()), 4)
    if shape in (pcbnew.PAD_SHAPE_CIRCLE, pcbnew.PAD_SHAPE_OVAL):
        b = pad.GetBoundingBox()
        return round(min(ToMM(b.GetWidth()), ToMM(b.GetHeight())) / 2, 4)
    return 0.0


def inspect(path: str) -> dict:
    board = pcbnew.LoadBoard(path)
    all_copper = {
        "F.Cu": pcbnew.F_Cu,
        "In1.Cu": pcbnew.In1_Cu,
        "In2.Cu": pcbnew.In2_Cu,
        "In3.Cu": pcbnew.In3_Cu,
        "In4.Cu": pcbnew.In4_Cu,
        "B.Cu": pcbnew.B_Cu,
    }
    copper = {name: layer for name, layer in all_copper.items() if board.IsLayerEnabled(layer)}
    edge = board.GetBoardEdgesBoundingBox()
    line = max(
        (ToMM(d.GetWidth()) for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts), default=0.0
    )
    footprints, pads = {}, []
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        footprints[ref] = {
            "value": fp.GetValue(),
            "footprint": str(fp.GetFPID().GetLibItemName()),
            "x": round(ToMM(fp.GetPosition().x), 4),
            "y": round(ToMM(fp.GetPosition().y), 4),
            "rotation": round(fp.GetOrientationDegrees(), 3) % 360,
            "side": "B" if fp.IsFlipped() else "F",
            "dnp": fp.IsDNP(),
            "excluded_from_bom": fp.IsExcludedFromBOM(),
            "excluded_from_pos": fp.IsExcludedFromPosFiles(),
            "board_only": fp.IsBoardOnly(),
            "lcsc": fp.GetFieldText("LCSC") if fp.HasField("LCSC") else "",
            "courtyard": [
                round(ToMM(v), 4)
                for b in [fp.GetCourtyard(pcbnew.B_CrtYd if fp.IsFlipped() else pcbnew.F_CrtYd).BBox()]
                for v in (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())
            ],
        }
        for pad in fp.Pads():
            pads.append(
                {
                    "ref": ref,
                    "number": str(pad.GetNumber()),
                    "net": pad.GetNetname(),
                    "rect": box(pad),
                    "corner_radius": pad_corner_radius(pad),
                    "smd": pad.GetDrillSize().x == 0,
                    "drill": round(ToMM(pad.GetDrillSize().x), 4),
                    "npth": pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH,
                    "layers": [name for name, layer in copper.items() if pad.IsOnLayer(layer)],
                }
            )
    vias, tracks, segments = [], {name: 0 for name in copper}, []
    track_length = {name: 0.0 for name in copper}
    min_width = None
    for item in board.GetTracks():
        if item.GetClass() == "PCB_VIA":
            vias.append(
                {
                    "net": item.GetNetname(),
                    "x": round(ToMM(item.GetPosition().x), 4),
                    "y": round(ToMM(item.GetPosition().y), 4),
                    "diameter": round(ToMM(item.GetWidth(pcbnew.F_Cu)), 4),
                    "drill": round(ToMM(item.GetDrill()), 4),
                    "filled": item.GetFillingMode() == pcbnew.FILLING_MODE_FILLED,
                    "capped": item.GetCappingMode() == pcbnew.CAPPING_MODE_CAPPED,
                }
            )
        else:
            name = board.GetLayerName(item.GetLayer())
            tracks[name] += 1
            track_length[name] = round(track_length[name] + ToMM(item.GetLength()), 3)
            width = ToMM(item.GetWidth())
            min_width = width if min_width is None else min(min_width, width)
            start, end = item.GetStart(), item.GetEnd()
            segments.append(
                [item.GetNetname(), name, round(width, 4)]
                + [round(ToMM(v), 4) for v in (start.x, start.y, end.x, end.y)]
            )
    silk_layers = {pcbnew.F_SilkS: "F", pcbnew.B_SilkS: "B"}
    texts, dots, stem = [], [], None
    for item in board.GetDrawings():
        if item.GetLayer() not in silk_layers:
            continue
        if item.GetClass() == "PCB_TEXT":
            shape = item.GetEffectiveTextShape().BBox()
            texts.append(
                {
                    "text": item.GetText(),
                    "side": silk_layers[item.GetLayer()],
                    "font": item.GetFontName(),
                    "bold": item.IsBold(),
                    "size": round(ToMM(item.GetTextSize().y), 4),
                    "angle": round(item.GetTextAngleDegrees(), 1),
                    "mirrored": item.IsMirrored(),
                    "ink": [round(ToMM(v), 4) for v in (shape.GetLeft(), shape.GetTop(), shape.GetRight(), shape.GetBottom())],
                }
            )
            if stem is None:
                # The width of a capital I in the same font and size: the stem width.
                probe = pcbnew.PCB_TEXT(board)
                probe.SetText("I")
                probe.SetTextSize(item.GetTextSize())
                probe.SetFont(item.GetFont())
                probe.SetBold(item.IsBold())
                probe.SetLayer(item.GetLayer())
                ink = probe.GetEffectiveTextShape().BBox()
                stem = {"size": round(ToMM(item.GetTextSize().y), 4), "stem_mm": round(ToMM(ink.GetWidth()), 4),
                        "cap_height_mm": round(ToMM(ink.GetHeight()), 4)}
        elif item.GetClass() == "PCB_SHAPE":
            dots.append({"side": silk_layers[item.GetLayer()], "box": box(item)})
    zones = [
        {
            "net": zone.GetNetname(),
            "layers": [name for name, layer in copper.items() if zone.IsOnLayer(layer)],
            "rule_area": zone.GetIsRuleArea(),
            "filled_area_mm2": round(zone.GetFilledArea() / 1e12, 2) if not zone.GetIsRuleArea() else 0.0,
        }
        for zone in board.Zones()
    ]
    return {
        "copper_layers": board.GetCopperLayerCount(),
        # Edge.Cuts bounding box includes the line width; the outline is its centre line.
        "outline": [
            round(ToMM(edge.GetLeft()) + line / 2, 4),
            round(ToMM(edge.GetTop()) + line / 2, 4),
            round(ToMM(edge.GetRight()) - line / 2, 4),
            round(ToMM(edge.GetBottom()) - line / 2, 4),
        ],
        "footprints": footprints,
        "pads": pads,
        "vias": vias,
        "tracks": tracks,
        "segments": segments,
        "track_length_mm": track_length,
        "min_track_width": min_width,
        "zones": zones,
        "silk_texts": texts,
        "silk_dots": dots,
        "silk_stem": stem,
    }


if __name__ == "__main__":
    json.dump(inspect(sys.argv[1]), sys.stdout)
