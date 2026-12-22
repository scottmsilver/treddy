#!/usr/bin/env python3
"""Fast deterministic 2D footprint packer (< 0.2 s) for Treddy Pareto variants.

Measures true KiCad courtyards and SMD pad bounding boxes via ``pcbnew`` and
places macro blocks + small components with open-via routing channels (when
``pofv=False``), test pads, and fiducials.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

PARETO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PARETO_ROOT))
import variants  # noqa: E402

import pcbnew  # noqa: E402


def _mm(v: int) -> float:
    return pcbnew.ToMM(v)


@lru_cache(maxsize=512)
def footprint_metrics(lib: str, name: str, rot_deg: float, side: str) -> tuple[tuple[float, float, float, float], list[tuple[float, float, float, float]]]:
    """Return local-origin (courtyard_bbox, smd_pad_bboxes) relative to (0, 0)."""
    fp = pcbnew.FootprintLoad(str(variants.footprint_dir(lib, name)), name)
    if fp is None:
        raise ValueError(f"cannot load {lib}:{name}")
    fp.SetPosition(pcbnew.VECTOR2I(0, 0))
    if side == "B":
        fp.SetLayerAndFlip(pcbnew.F_Cu)
    fp.SetOrientationDegrees(rot_deg)
    c_layer = pcbnew.B_CrtYd if side == "B" else pcbnew.F_CrtYd
    bb = fp.GetCourtyard(c_layer).BBox()
    if bb.GetWidth() <= 0:
        bb = fp.GetBoundingBox(False)
    crtyd = (_mm(bb.GetLeft()), _mm(bb.GetTop()), _mm(bb.GetRight()), _mm(bb.GetBottom()))
    pads = []
    for pad in fp.Pads():
        if pad.GetDrillSize().x == 0:
            pb = pad.GetBoundingBox()
            pads.append((_mm(pb.GetLeft()), _mm(pb.GetTop()), _mm(pb.GetRight()), _mm(pb.GetBottom())))
    return crtyd, pads


def _shift_box(box: tuple[float, float, float, float], x: float, y: float, pad: float = 0.0) -> tuple[float, float, float, float]:
    return (box[0] + x - pad, box[1] + y - pad, box[2] + x + pad, box[3] + y + pad)


def _overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return a[0] < b[2] - 1e-6 and b[0] < a[2] - 1e-6 and a[1] < b[3] - 1e-6 and b[1] < a[3] - 1e-6


@dataclass
class PlacementResult:
    ok: bool
    place: dict[str, tuple[float, float, float, str]]  # ref -> (x, y, rot_deg, side)
    fiducials: dict[str, tuple[float, float, str]]
    fail_reason: str = ""
    utilization: float = 0.0
    board_l: float = 0.0
    board_w: float = 0.0


def pack_variant(
    design_data: variants.DesignData,
    board_l: float,
    board_w: float,
    margin_extra: float | None = None,
) -> PlacementResult:
    """Attempt zero-overlap placement for ``design_data`` at ``(board_l, board_w)``."""
    spec = design_data.spec
    comps = design_data.components
    yc = board_w / 2.0
    edge = 0.30

    # Pin-aware courtyard margin (KiCad courtyards already include ~0.25 mm around pads).
    base_gap = 0.02 if spec.pofv else 0.06

    def part_escape_gap(ref: str, name: str) -> float:
        if spec.pofv:
            return 0.02
        npins = len(comps[ref][7]) if ref in comps else 2
        if npins >= 20 or ref == "U1":
            return 0.80
        if npins >= 5:
            return 0.35
        return 0.05

    # Check minimum physical width for RJ45 jacks (body height 15.29 mm at 90/270 + pads)
    j1_c, _ = footprint_metrics(comps["J1"][1], comps["J1"][2], 270, "F")
    if (j1_c[3] - j1_c[1]) + 0.1 > board_w:
        return PlacementResult(False, {}, {}, f"board_w {board_w} < jack height {j1_c[3]-j1_c[1]:.2f}", 0.0, board_l, board_w)

    # Occupied courtyard boxes per side
    occ: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    raw_crtyd: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    placed: dict[str, tuple[float, float, float, str]] = {}

    def fits(
        lib: str,
        name: str,
        x: float,
        y: float,
        rot: float,
        side: str,
        check_gap: float,
        strict_occ: bool = True,
    ) -> tuple[bool, tuple[float, float, float, float]]:
        lc, lpads = footprint_metrics(lib, name, rot, side)
        box_raw = _shift_box(lc, x, y, 0.0)
        box_g = _shift_box(lc, x, y, check_gap)
        is_conn = name.startswith("RJ45") or "USB_C" in name
        if not is_conn:
            if box_raw[0] < edge or box_raw[2] > board_l - edge or box_raw[1] < edge or box_raw[3] > board_w - edge:
                return False, box_raw
        else:
            if box_raw[0] < -0.05 - spec.jack_overhang or box_raw[2] > board_l + 0.05 + spec.jack_overhang:
                return False, box_raw
        # Check courtyard collisions: strict pass honors existing inflated escape corridors;
        # tight fallback still strictly enforces base_gap between true courtyards.
        for ox, oy in zip(occ[side], raw_crtyd[side]):
            if strict_occ:
                if _overlaps(box_raw, ox) or _overlaps(box_g, oy):
                    return False, box_raw
            else:
                if _overlaps(box_g, oy):
                    return False, box_raw
        # Protect all thru-hole / NPTH holes on both sides (all layers)
        if not is_conn:
            for hb in thru_hole_boxes:
                if _overlaps(box_raw, hb):
                    return False, box_raw
        # Check against already placed J1/J2 SMD pad zones on F.Cu
        if side == "F" and not name.startswith("RJ45"):
            for pb in j12_pad_boxes:
                if _overlaps(_shift_box(lc, x, y, 0.08), pb):
                    return False, box_raw
        return True, box_raw

    j12_pad_boxes: list[tuple[float, float, float, float]] = []
    thru_hole_boxes: list[tuple[float, float, float, float]] = []

    def commit(ref: str, lib: str, name: str, x: float, y: float, rot: float, side: str, check_gap: float = 0.0):
        lc, _ = footprint_metrics(lib, name, rot, side)
        box_raw = _shift_box(lc, x, y, 0.0)
        is_conn = ref in ("J1", "J2", "J3") or ref.startswith("FID") or ref.startswith("TP")
        halo = 0.0
        if not is_conn and ref in comps:
            npins = len(comps[ref][7])
            if ref == "U1":
                halo = 0.30 if spec.pofv else 0.45
            elif npins >= 5:
                halo = 0.18 if spec.pofv else 0.28
        box_g = _shift_box(lc, x, y, max(check_gap, halo))
        occ[side].append(box_g)
        raw_crtyd[side].append(_shift_box(lc, x, y, halo) if halo > 0.0 else box_raw)
        placed[ref] = (round(x, 3), round(y, 3), float(rot), side)
        return box_raw

    # 1. Fixed J1, J2 on F.Cu
    jack_x = round(9.42 - spec.jack_overhang, 3)
    commit("J1", comps["J1"][1], comps["J1"][2], jack_x, yc, 270, "F")
    commit("J2", comps["J2"][1], comps["J2"][2], round(board_l - jack_x, 3), yc, 90, "F")
    # Protect J1 & J2 SMD pins on F.Cu AND NPTH peg holes on both sides
    for ref_j, jx, jrot in (("J1", jack_x, 270), ("J2", round(board_l - jack_x, 3), 90)):
        fpj = pcbnew.FootprintLoad(str(variants.footprint_dir(comps[ref_j][1], comps[ref_j][2])), comps[ref_j][2])
        fpj.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(jx), pcbnew.FromMM(yc)))
        fpj.SetOrientationDegrees(jrot)
        for p in fpj.Pads():
            pb = p.GetBoundingBox()
            rbox = (_mm(pb.GetLeft()), _mm(pb.GetTop()), _mm(pb.GetRight()), _mm(pb.GetBottom()))
            if p.GetDrillSize().x > 0:
                thru_hole_boxes.append((rbox[0] - 0.35, rbox[1] - 0.35, rbox[2] + 0.35, rbox[3] + 0.35))
            else:
                inward_r = rbox[2] + (0.30 if ref_j == "J1" else 0.25)
                inward_l = rbox[0] - (0.30 if ref_j == "J2" else 0.25)
                j12_pad_boxes.append((inward_l, rbox[1] - 0.25, inward_r, rbox[3] + 0.25))
    if spec.sides == "FB":
        raw_crtyd["B"].extend(thru_hole_boxes)
        occ["B"].extend(thru_hole_boxes)

    # Protect J1/J2 pass-through vias (0.70/0.40 mm) on BOTH sides, plus 4L B.Cu +8V_RAW feeders & North rail on B.Cu
    j1_via_x = round(jack_x + 1.63, 3)
    j2_via_x = round((board_l - jack_x) - 1.63, 3)
    for vx in (j1_via_x, j2_via_x):
        pv_box = (vx - 0.70, yc - 4.20, vx + 0.70, yc + 4.20)
        thru_hole_boxes.append(pv_box)
        occ["B"].append(pv_box)
        raw_crtyd["B"].append(pv_box)
    if spec.copper_layers == 4:
        # 4L B.Cu +8V_RAW spine (Y = 0.0..2.40) and J1/J2 B.Cu feeder bars (exclude TPs and B.Cu parts)
        spine_box = (max(1.0, j1_via_x - 0.6), 0.0, min(board_l - 1.0, j2_via_x + 0.6), 2.40)
        occ["B"].append(spine_box)
        raw_crtyd["B"].append(spine_box)
        for fx0, fx1 in ((j1_via_x - 0.55, j1_via_x + 1.85), (j2_via_x - 1.85, j2_via_x + 0.55)):
            fbox = (fx0, 0.40, fx1, yc + 3.20)
            occ["B"].append(fbox)
            raw_crtyd["B"].append(fbox)

    grid_step = 0.25
    mid_x0 = max(1.0, 11.2 - spec.jack_overhang)
    mid_x1 = min(board_l - 1.0, board_l - 11.2 + spec.jack_overhang)
    xs_mid = [round(mid_x0 + k * grid_step, 3) for k in range(max(1, int((mid_x1 - mid_x0) / grid_step) + 1))]
    ys_mid = [round(0.45 + k * grid_step, 3) for k in range(max(1, int((board_w - 0.90) / grid_step) + 1))]
    pts_mid = [(x, y) for x in xs_mid for y in ys_mid]
    xs_ends = [round(1.5 + k * 0.5, 3) for k in range(max(0, int((mid_x0 - 1.5) / 0.5) + 1))] + [
        round(mid_x1 + 0.5 + k * 0.5, 3) for k in range(max(0, int((board_l - 1.5 - mid_x1) / 0.5) + 1))
    ]
    ys_ends = [round(0.70 + k * 0.5, 3) for k in range(max(1, int((board_w - 1.40) / 0.5) + 1))]
    pts_ends = [(x, y) for x in xs_ends for y in ys_ends]
    pts_all_f = pts_mid if (board_w < 19.5 and spec.sides == "F") else (pts_mid + pts_ends)
    pts_all_b = pts_mid + pts_ends

    # Snapshot base board state before trying multi-anchor macro placements
    base_occ = {k: list(v) for k, v in occ.items()}
    base_raw = {k: list(v) for k, v in raw_crtyd.items()}
    base_placed = dict(placed)
    base_thru = list(thru_hole_boxes)

    has_j3 = "J3" in comps
    j3_y = round(board_w - 3.675 + spec.usbc_overhang, 3)
    if has_j3:
        j3_lib, j3_name = comps["J3"][1], comps["J3"][2]
        anchor_xs = [
            round(16.2 - spec.jack_overhang + 6.95, 3),
            round(board_l * 0.44, 3),
            round(board_l - (16.2 - spec.jack_overhang) - 6.95, 3),
        ]
        # Deduplicate close anchors while preserving order:
        anchors: list[float] = []
        for ax in anchor_xs:
            if all(abs(ax - bx) > 1.0 for bx in anchors):
                anchors.append(ax)
        fp_j3_tpl = pcbnew.FootprintLoad(str(variants.footprint_dir(j3_lib, j3_name)), j3_name)
    else:
        j3_lib = j3_name = ""
        anchors = [round(board_l * 0.5, 3)]
        fp_j3_tpl = None

    fixed_macro = {"J1", "J2", "J3", "K1", "U1"}
    tp_set = set(design_data.tp_refs)
    small_refs = [
        ref for ref, part in comps.items()
        if ref not in fixed_macro and ref not in tp_set and ref not in design_data.dnp and (part[3] or ref == "J_PROG")
    ]

    def part_area(ref: str) -> float:
        c, _ = footprint_metrics(comps[ref][1], comps[ref][2], 0, "F")
        return (c[2] - c[0]) * (c[3] - c[1])

    small_refs.sort(key=lambda r: (-part_area(r), r))
    k1_lib, k1_name = comps["K1"][1], comps["K1"][2]
    k1_rot = 0 if spec.relay_mode == "ssr" else 90
    u1_lib, u1_name = comps["U1"][1], comps["U1"][2]
    u1_side_order = ("B", "F") if spec.sides == "FB" else ("F",)
    u1_rots = (0, 90, 270, 180) if spec.mcu_mode in ("wroom1u", "wroom1") else (0, 90)

    last_fail_reason = "cannot place macros"
    best_result: PlacementResult | None = None

    for j3_target in anchors:
        occ["F"], occ["B"] = list(base_occ["F"]), list(base_occ["B"])
        raw_crtyd["F"], raw_crtyd["B"] = list(base_raw["F"]), list(base_raw["B"])
        placed.clear()
        placed.update(base_placed)
        thru_hole_boxes[:] = list(base_thru)

        # 2a. J3 (USB-C)
        j3_x = j3_target
        if has_j3 and fp_j3_tpl is not None:
            j3_placed = False
            for dx in range(0, int(board_l) + 1):
                for sign in ((1,) if dx == 0 else (1, -1)):
                    cand_x = round(j3_target + sign * dx * 0.5, 3)
                    if fits(j3_lib, j3_name, cand_x, j3_y, 0, "F", 0.15)[0]:
                        j3_x = cand_x
                        j3_placed = True
                        break
                if j3_placed:
                    break
            if not j3_placed:
                last_fail_reason = "cannot fit J3 USB-C"
                continue
            commit("J3", j3_lib, j3_name, j3_x, j3_y, 0, "F", 0.20)
            fp_j3_tpl.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(j3_x), pcbnew.FromMM(j3_y)))
            for p in fp_j3_tpl.Pads():
                if p.GetDrillSize().x > 0:
                    pb = p.GetBoundingBox()
                    rbox = (_mm(pb.GetLeft()) - 0.35, _mm(pb.GetTop()) - 0.35, _mm(pb.GetRight()) + 0.35, _mm(pb.GetBottom()) + 0.35)
                    thru_hole_boxes.append(rbox)
                    if spec.sides == "FB":
                        raw_crtyd["B"].append(rbox)
                        occ["B"].append(rbox)
            j3_top = j3_y + footprint_metrics(j3_lib, j3_name, 0, "F")[0][1]
        else:
            j3_top = board_w - edge

        # 2b. K1 (Relay/SSR): behind J3 if width allows, else beside / B.Cu
        k1_c, _ = footprint_metrics(k1_lib, k1_name, k1_rot, "F")
        k1_h = k1_c[3] - k1_c[1]
        k1_placed = False
        if j3_top - 0.35 - k1_h >= edge:
            ky = round(edge - k1_c[1] + 0.10, 3)
            for dx in range(0, 20):
                for sign in ((1,) if dx == 0 else (-1, 1)):
                    kx = round(j3_x + sign * dx * 0.5, 3)
                    if fits(k1_lib, k1_name, kx, ky, k1_rot, "F", 0.25)[0]:
                        commit("K1", k1_lib, k1_name, kx, ky, k1_rot, "F", 0.25)
                        k1_placed = True
                        break
                if k1_placed:
                    break
        if not k1_placed:
            cand_sides_k = ("F", "B") if spec.sides == "FB" else ("F",)
            for try_kgap in (0.25, base_gap):
                strict_k = try_kgap > base_gap
                for cs in cand_sides_k:
                    for crot in (k1_rot, (k1_rot + 90) % 360):
                        kc, _ = footprint_metrics(k1_lib, k1_name, crot, cs)
                        xs = [round(edge - kc[0] + k * 0.5, 3) for k in range(max(1, int((board_l - (kc[2]-kc[0]) - 2 * edge) / 0.5) + 1))]
                        ys = [round(edge - kc[1] + k * 0.5, 3) for k in range(max(1, int((board_w - (kc[3]-kc[1]) - 2 * edge) / 0.5) + 1))]
                        cands = sorted(((x, y) for x in xs for y in ys), key=lambda xy: abs(xy[0] - j3_x) + 0.3 * xy[1])
                        for x, y in cands:
                            if fits(k1_lib, k1_name, x, y, crot, cs, try_kgap, strict_occ=strict_k)[0]:
                                commit("K1", k1_lib, k1_name, x, y, crot, cs, try_kgap)
                                k1_placed = True
                                break
                        if k1_placed:
                            break
                    if k1_placed:
                        break
                if k1_placed:
                    break
        if not k1_placed:
            last_fail_reason = "cannot fit K1"
            continue

        # 2c. U1 (MCU)
        u1_placed = False
        for u1_side in u1_side_order:
            for try_gap in (0.75, 0.35, base_gap):
                strict = try_gap > base_gap
                for urot in u1_rots:
                    uc, _ = footprint_metrics(u1_lib, u1_name, urot, u1_side)
                    if (uc[3] - uc[1]) + 2 * edge > board_w:
                        continue
                    ys = [round(edge - uc[1] + k * 0.5, 3) for k in range(max(1, int((board_w - (uc[3] - uc[1]) - 2 * edge) / 0.5) + 1))]
                    if spec.copper_layers == 4 and (uc[3] - uc[1]) <= board_w - 4.5:
                        ys.sort(key=lambda y: (0 if y + uc[1] >= 2.75 else 1, abs(y + (uc[1] + uc[3]) * 0.5 - board_w * 0.52)))
                    target_x = (board_l * 0.50) if u1_side == "B" else (board_l - 22.0 if j3_target < board_l * 0.5 else 22.0)
                    x0 = 2.0 if u1_side == "B" else 13.0
                    x1 = (board_l - 2.0) if u1_side == "B" else (board_l - 12.0)
                    xs = sorted(
                        [round(x0 + k * 0.5, 3) for k in range(max(1, int((x1 - x0) / 0.5) + 1))],
                        key=lambda x: abs(x - target_x),
                    )
                    for y in ys:
                        for x in xs:
                            if fits(u1_lib, u1_name, x, y, urot, u1_side, try_gap, strict_occ=strict)[0]:
                                commit("U1", u1_lib, u1_name, x, y, urot, u1_side, try_gap)
                                u1_placed = True
                                break
                        if u1_placed:
                            break
                    if u1_placed:
                        break
                if u1_placed:
                    break
            if u1_placed:
                break
        if not u1_placed:
            last_fail_reason = f"cannot fit U1 ({u1_name}) at W={board_w}"
            continue

        # 2d. Reserve 3 fiducials on F.Cu right after macro placement so small passives never starve F.Cu
        fiducials: dict[str, tuple[float, float, str]] = {}
        fid_lib, fid_name = variants.base_layout.FIDUCIAL
        fid_targets = [(16.2 - spec.jack_overhang, 1.2), (board_l * 0.50, board_w - 1.2), (board_l - 16.2 + spec.jack_overhang, 1.2)]
        fid_ok = True
        for i, (fx_t, fy_t) in enumerate(fid_targets, 1):
            fpts = sorted(pts_all_f, key=lambda xy: math.hypot(xy[0] - fx_t, xy[1] - fy_t))
            found_f = False
            for fside in (("F", "B") if spec.sides == "FB" and i == 3 else ("F",)):
                for x, y in fpts:
                    if fits(fid_lib, fid_name, x, y, 0, fside, 0.12, strict_occ=False)[0]:
                        commit(f"FID{i}", fid_lib, fid_name, x, y, 0, fside, 0.12)
                        fiducials[f"FID{i}"] = (x, y, fside)
                        placed.pop(f"FID{i}", None)
                        found_f = True
                        break
                if found_f:
                    break
            if not found_f:
                fid_ok = False
                break
        if not fid_ok:
            last_fail_reason = "cannot fit fiducials"
            continue

        # 3. Pack remaining components with dynamic signal-net centroid gravity & tight fallback
        plane_nets = {"GND", "+3V3", "+8V_RAW"}
        ref_sig_nets: dict[str, set[str]] = {r: set() for r in comps}
        net_refs: dict[str, set[str]] = {}
        for net_name, pin_list in design_data.nets.items():
            if net_name in plane_nets:
                continue
            rset = {r for r, _pin in pin_list if r in comps}
            net_refs[net_name] = rset
            for r in rset:
                ref_sig_nets[r].add(net_name)

        u1_x, u1_y = placed["U1"][0], placed["U1"][1]
        def fallback_target(ref: str) -> tuple[float, float]:
            if ref in design_data.clusters["EAST"]:
                return (board_l - 20.0, yc)
            if ref in design_data.clusters["U1-S"]:
                return (u1_x, u1_y)
            if ref in design_data.clusters["W-USB"]:
                return (j3_x - 6.0, board_w - 4.0)
            if ref in design_data.clusters["W-RLY"]:
                return (placed["K1"][0] - 6.0, 4.5)
            if ref in design_data.clusters["W-UI"]:
                return (18.0, 4.0)
            return (19.0, yc + 2.5)

        def net_centroid_target(ref: str) -> tuple[float, float]:
            neighbors: set[str] = set()
            for net_name in ref_sig_nets.get(ref, ()):
                for nb in net_refs.get(net_name, ()):
                    if nb != ref and nb in placed:
                        neighbors.add(nb)
            if not neighbors:
                return fallback_target(ref)
            # Exclude J1/J2 if other placed IC/local neighbors exist so local nets pull tightly together
            local = [nb for nb in neighbors if nb not in ("J1", "J2")]
            chosen = local if local else list(neighbors)
            return (
                sum(placed[nb][0] for nb in chosen) / len(chosen),
                sum(placed[nb][1] for nb in chosen) / len(chosen),
            )

        rf_xtal_refs = {r for r in small_refs if r in {"X1", "L2", "J4"} or any(n.startswith(("XTAL_", "RF_")) for n in ref_sig_nets.get(r, ()))}
        macro_small = sorted([r for r in small_refs if part_area(r) >= 4.0], key=lambda r: (0 if r in rf_xtal_refs else 1, -part_area(r)))
        tiny_small = [r for r in small_refs if part_area(r) < 4.0]
        pending_tiny = list(tiny_small)
        tight_board = spec.sides == "FB" and board_l < 60.0
        anchor_failed = False

        def place_one_small(ref: str) -> bool:
            val, lib, fp_name = comps[ref][:3]
            tx, ty = net_centroid_target(ref)
            if spec.sides == "F":
                cand_sides = ("F",)
            elif tight_board or ref in design_data.clusters["EAST"] or ref in design_data.clusters["U1-S"]:
                cand_sides = ("B", "F")
            else:
                cand_sides = ("F", "B")
            rots = (0, 90) if len(comps[ref][7]) == 2 else (0, 90, 180, 270)
            pts_by_side = {
                "F": sorted(pts_all_f, key=lambda xy: abs(xy[0] - tx) + abs(xy[1] - ty)),
                "B": sorted(pts_all_b, key=lambda xy: abs(xy[0] - tx) + abs(xy[1] - ty)) if spec.sides == "FB" else [],
            }
            egap = part_escape_gap(ref, fp_name)
            gaps = (egap, max(base_gap, egap * 0.45), base_gap) if egap > base_gap else (base_gap,)
            for try_gap in gaps:
                strict = try_gap > base_gap
                is_multi_pin_ic = len(comps[ref][7]) >= 4
                for side in cand_sides:
                    for x, y in pts_by_side[side]:
                        if side == "B" and is_multi_pin_ic and (x < 8.5 or x > board_l - 8.5) and (y < 3.8 or y > board_w - 3.8):
                            continue
                        for rot in rots:
                            if fits(lib, fp_name, x, y, rot, side, try_gap, strict_occ=strict)[0]:
                                commit(ref, lib, fp_name, x, y, rot, side, try_gap)
                                return True
            return False

        for ref in macro_small:
            if not place_one_small(ref):
                val, _l, fp_name = comps[ref][:3]
                last_fail_reason = f"cannot pack {ref} ({val}, {fp_name}) at {board_l}x{board_w}"
                anchor_failed = True
                break
        if anchor_failed:
            continue

        while pending_tiny:
            # Greedily pick tiny part with the most already-placed signal neighbors first
            best_idx = max(
                range(len(pending_tiny)),
                key=lambda i: (
                    sum(
                        1
                        for nn in ref_sig_nets.get(pending_tiny[i], ())
                        if any(nb != pending_tiny[i] and nb in placed for nb in net_refs.get(nn, ()))
                    ),
                    part_area(pending_tiny[i]),
                ),
            )
            ref = pending_tiny.pop(best_idx)
            if not place_one_small(ref):
                val, _l, fp_name = comps[ref][:3]
                last_fail_reason = f"cannot pack {ref} ({val}, {fp_name}) at {board_l}x{board_w}"
                anchor_failed = True
                break
        if anchor_failed:
            continue

        # 4. Place test pads TP1..TP13 directly under/near their net's placed components!
        tp_side_order = ("B",) if spec.sides == "F" else ("B", "F")
        tp_pts = [(x, y) for x in xs_mid[::2] + xs_ends for y in ys_mid[::2] if 2.6 <= y <= board_w - 1.2]
        tp_failed = False
        for tp in design_data.tp_refs:
            val, lib, fp_name = comps[tp][:3]
            tx, ty = net_centroid_target(tp)
            sorted_tp_pts = sorted(tp_pts, key=lambda xy: math.hypot(xy[0] - tx, xy[1] - ty))
            tp_ok = False
            for ts in tp_side_order:
                for x, y in sorted_tp_pts:
                    if fits(lib, fp_name, x, y, 0, ts, 0.15, strict_occ=False)[0]:
                        commit(tp, lib, fp_name, x, y, 0, ts, 0.15)
                        tp_ok = True
                        break
                if tp_ok:
                    break
            if not tp_ok:
                last_fail_reason = f"cannot fit {tp}"
                tp_failed = True
                break
        if tp_failed:
            continue

        used_area = sum((b[2] - b[0]) * (b[3] - b[1]) for b in raw_crtyd["F"])
        if spec.sides == "FB":
            used_area += sum((b[2] - b[0]) * (b[3] - b[1]) for b in raw_crtyd["B"])
        total_area = board_l * board_w * (2 if spec.sides == "FB" else 1)
        util = round(used_area / total_area, 3)
        best_result = PlacementResult(True, dict(placed), dict(fiducials), "", util, board_l, board_w)
        break

    if best_result is not None:
        return best_result
    return PlacementResult(False, {}, {}, last_fail_reason, 0.0, board_l, board_w)


if __name__ == "__main__":
    import time
    for vn, L, W in [("rev_i_std", 90.0, 18.2), ("rev_i_std", 45.0, 18.2), ("rev_i_std", 78.0, 18.2), ("qfn_s3_ssr", 62.0, 18.2), ("qfn_s3_ssr_6l", 44.0, 16.2)]:
        t0 = time.monotonic()
        d = variants.build_variant(vn)
        r = pack_variant(d, L, W)
        dt = time.monotonic() - t0
        print(f"{vn:16s} {L:4.1f}x{W:4.1f} -> ok={str(r.ok):5s} util={r.utilization:.2f} {dt*1000:5.0f}ms {r.fail_reason}")
