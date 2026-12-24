#!/usr/bin/env python3
"""Simulated Annealing (SA) PCB placer & two-tier parallel Oracle funnel.

Replaces deterministic greedy packing when shrinking board lengths on the
Treddy Pareto frontier. Precomputes exact KiCad 10 courtyards, pads, TH holes,
and pin offsets once per run so the pure-Python incremental SA loop runs at
~15k-50k+ moves/sec per core, then screens top diverse candidates in parallel
via fast-fail Freerouting and promotes survivors to full KiCad DRC + thermal
verification.

Usage:
    /usr/bin/python3 hardware/pareto/sa_placer.py \\
        --variant qfn_s3_ssr_flush --length 62 --width 21.5 --out /tmp/sa_test
    /usr/bin/python3 hardware/pareto/sa_placer.py \\
        --variant qfn_s3_ssr_flush --shrink --start-length 64 --min-length 54 --width 21.5
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from functools import lru_cache
import json
import math
import multiprocessing as mp
from pathlib import Path
import random
import shutil
import sys
import tempfile
import time
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import packer  # noqa: E402
import variants  # noqa: E402

try:
    import pcbnew  # type: ignore  # noqa: E402
except ImportError:  # pragma: no cover - pytest venv helper imports
    pcbnew = None  # type: ignore

EDGE_CLEARANCE = 0.30
PLANE_NETS = frozenset({"GND", "+3V3", "+8V_RAW"})
CRITICAL_NET_WEIGHTS = {
    "XTAL_P": 3.0,
    "XTAL_N": 3.0,
    "RF_ANT": 3.0,
    "RF_UFL": 3.0,
    "USB_DP": 2.5,
    "USB_DN": 2.5,
    "USB_DP_R": 2.5,
    "USB_DN_R": 2.5,
    "SW_NODE": 2.5,
    "BST": 2.0,
}

GeomEntry = tuple[
    tuple[float, float, float, float],  # crtyd_bbox (x0, y0, x1, y1)
    list[tuple[float, float, float, float]],  # smd_pad_bboxes
    list[tuple[float, float, float, float]],  # th_pad_bboxes
    dict[str, tuple[float, float]],  # pin_xy_map
]


def _mm(v: int) -> float:
    return pcbnew.ToMM(v)


def _shift_box(
    box: tuple[float, float, float, float], x: float, y: float, pad: float = 0.0
) -> tuple[float, float, float, float]:
    return (box[0] + x - pad, box[1] + y - pad, box[2] + x + pad, box[3] + y + pad)


def _rect_ovl_area(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    ox = min(a[2], b[2]) - max(a[0], b[0])
    if ox <= 1e-6:
        return 0.0
    oy = min(a[3], b[3]) - max(a[1], b[1])
    if oy <= 1e-6:
        return 0.0
    return ox * oy


def _boxes_overlap(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> bool:
    return (
        a[0] < b[2] - 1e-6
        and b[0] < a[2] - 1e-6
        and a[1] < b[3] - 1e-6
        and b[1] < a[3] - 1e-6
    )


@lru_cache(maxsize=1024)
def footprint_geom(lib: str, name: str, rot_deg: float, side: str) -> GeomEntry:
    """Measure true KiCad 10 transformed courtyard, pads, and pin centers at (0, 0).

    Matches ``oracle.py`` flip/rotation order using a temporary ``pcbnew.BOARD()``
    so ``Flip(...)`` populates ``B_CrtYd`` accurately without segfaulting.
    """
    if pcbnew is None:
        raise RuntimeError("pcbnew is required; run under /usr/bin/python3")
    fp = pcbnew.FootprintLoad(str(variants.footprint_dir(lib, name)), name)
    if fp is None:
        raise ValueError(f"cannot load {lib}:{name}")
    board = pcbnew.BOARD()
    fp.SetPosition(pcbnew.VECTOR2I(0, 0))
    board.Add(fp)
    if side == "B":
        fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
    fp.SetOrientationDegrees(float(rot_deg))

    c_layer = pcbnew.B_CrtYd if side == "B" else pcbnew.F_CrtYd
    bb = fp.GetCourtyard(c_layer).BBox()
    if bb.GetWidth() <= 0 or bb.GetHeight() <= 0:
        bb = fp.GetBoundingBox(False)
    crtyd = (_mm(bb.GetLeft()), _mm(bb.GetTop()), _mm(bb.GetRight()), _mm(bb.GetBottom()))

    smd_pads: list[tuple[float, float, float, float]] = []
    th_pads: list[tuple[float, float, float, float]] = []
    pin_acc: dict[str, list[tuple[float, float]]] = {}
    for pad in fp.Pads():
        pb = pad.GetBoundingBox()
        rbox = (_mm(pb.GetLeft()), _mm(pb.GetTop()), _mm(pb.GetRight()), _mm(pb.GetBottom()))
        if pad.GetDrillSize().x > 0:
            th_pads.append(rbox)
        else:
            smd_pads.append(rbox)
        pnum = str(pad.GetNumber())
        if pnum:
            cx = (rbox[0] + rbox[2]) * 0.5
            cy = (rbox[1] + rbox[3]) * 0.5
            pin_acc.setdefault(pnum, []).append((cx, cy))

    pin_xy = {
        pnum: (
            sum(pt[0] for pt in pts) / len(pts),
            sum(pt[1] for pt in pts) / len(pts),
        )
        for pnum, pts in pin_acc.items()
    }
    return crtyd, smd_pads, th_pads, pin_xy


def save_placement(place_res: packer.PlacementResult, path: Path) -> None:
    """Persist a ``PlacementResult`` to JSON for reproducibility & test verification."""
    payload = {
        "ok": place_res.ok,
        "board_l": place_res.board_l,
        "board_w": place_res.board_w,
        "utilization": place_res.utilization,
        "fail_reason": place_res.fail_reason,
        "place": {k: [float(v[0]), float(v[1]), float(v[2]), str(v[3])] for k, v in place_res.place.items()},
        "fiducials": {k: [float(v[0]), float(v[1]), str(v[2])] for k, v in place_res.fiducials.items()},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_placement(path: Path) -> packer.PlacementResult:
    """Load a saved JSON placement into a ``packer.PlacementResult``."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return packer.PlacementResult(
        ok=bool(data["ok"]),
        place={k: (float(v[0]), float(v[1]), float(v[2]), str(v[3])) for k, v in data["place"].items()},
        fiducials={k: (float(v[0]), float(v[1]), str(v[2])) for k, v in data["fiducials"].items()},
        fail_reason=str(data.get("fail_reason", "")),
        utilization=float(data.get("utilization", 0.0)),
        board_l=float(data.get("board_l", 0.0)),
        board_w=float(data.get("board_w", 0.0)),
    )


@dataclass
class SAMetrics:
    variant: str
    board_l: float
    board_w: float
    seed: int
    steps: int
    elapsed_s: float
    moves_per_sec: float
    legal_ok: bool
    fail_reason: str
    hpwl: float
    congestion: float
    escape_pen: float
    energy: float
    utilization: float


@dataclass
class _PartModel:
    ref: str
    lib: str
    fp_name: str
    npins: int
    is_j3: bool
    is_u1: bool
    is_multi_ic: bool
    escape_halo: float
    # Each state: (rot, side_idx, side_str, crtyd_local, th_local_padded, pin_xy_local)
    states: list[tuple[float, int, str, tuple[float, float, float, float], list[tuple[float, float, float, float]], dict[str, tuple[float, float]]]]
    hard_halo: float = 0.0
    is_fid: bool = False
    is_th_mov: bool = False


@dataclass
class _FixedEnv:
    board_l: float
    board_w: float
    base_gap: float
    jack_x: float
    yc: float
    j3_y: float
    fixed_place: dict[str, tuple[float, float, float, str]]
    # Same-side gap boxes for J1/J2 courtyards (already pre-expanded by half_gap)
    j12_gap_f: list[tuple[float, float, float, float]]
    # J1/J2 raw courtyards for area/TP accounting
    j12_raw_f: list[tuple[float, float, float, float]]
    # B-side pinned courtyards (pre-expanded by half_gap / escape pad) and raw courtyards
    j12_gap_b: list[tuple[float, float, float, float]]
    j12_raw_b: list[tuple[float, float, float, float]]
    # F-side J1/J2 SMD pad keepouts (already pre-padded +0.08)
    j12_pad_f: list[tuple[float, float, float, float]]
    # Both-side TH / pass-through via keepouts (+0.35 / +-0.70)
    thru_both: list[tuple[float, float, float, float]]
    # B-side 4L spine/feeder keepouts & multi-pin shield corner exclusions
    b_keepouts_4l: list[tuple[float, float, float, float]]
    b_ic_corners: list[tuple[float, float, float, float]]
    # Shared North +8V_RAW 2A bus strip (protected from U1/IC antipads on ALL 4L and 6L boards)
    raw_bus_box: tuple[float, float, float, float]
    # Caller-specified both-layer exclusion zones (e.g., edge-mounted RF chip antenna keepout)
    extra_keepouts: list[tuple[float, float, float, float]]
    # Caller-specified test-pad exclusion zones (e.g., keep B.Cu TPs outside U1 thermal EP)
    tp_keepouts: list[tuple[float, float, float, float]]


def _build_fixed_env(
    design: variants.DesignData,
    board_l: float,
    board_w: float,
    pinned_parts: dict[str, tuple[float, float, float, str]] | None = None,
    extra_keepouts: list[tuple[float, float, float, float]] | None = None,
    tp_keepouts: list[tuple[float, float, float, float]] | None = None,
) -> _FixedEnv:
    spec = design.spec
    comps = design.components
    yc = float(pinned_parts["J1"][1]) if (pinned_parts and "J1" in pinned_parts) else (board_w * 0.5)
    base_gap = 0.02 if spec.pofv else 0.06
    half_gap = base_gap * 0.5
    jack_x = round(9.42 - spec.jack_overhang, 3)
    j1_x = jack_x
    j2_x = round(board_l - jack_x, 3)
    j3_y = round(board_w - 3.675 + spec.usbc_overhang, 3)

    fixed_place = {
        "J1": (j1_x, yc, 270.0, "F"),
        "J2": (j2_x, yc, 90.0, "F"),
    }

    j12_gap_f: list[tuple[float, float, float, float]] = []
    j12_raw_f: list[tuple[float, float, float, float]] = []
    j12_gap_b: list[tuple[float, float, float, float]] = []
    j12_raw_b: list[tuple[float, float, float, float]] = []
    j12_pad_f: list[tuple[float, float, float, float]] = []
    thru_both: list[tuple[float, float, float, float]] = []

    for ref_j, jx, jrot in (("J1", j1_x, 270.0), ("J2", j2_x, 90.0)):
        c_loc, smd_loc, th_loc, _ = footprint_geom(comps[ref_j][1], comps[ref_j][2], jrot, "F")
        j12_raw_f.append(_shift_box(c_loc, jx, yc, 0.0))
        j12_gap_f.append(_shift_box(c_loc, jx, yc, half_gap))
        for tb in th_loc:
            thru_both.append(_shift_box(tb, jx, yc, 0.35))
        for sb in smd_loc:
            rbox = _shift_box(sb, jx, yc, 0.0)
            inward_r = rbox[2] + (0.30 if ref_j == "J1" else 0.25)
            inward_l = rbox[0] - (0.30 if ref_j == "J2" else 0.25)
            pb = (inward_l, rbox[1] - 0.25, inward_r, rbox[3] + 0.25)
            j12_pad_f.append((pb[0] - 0.08, pb[1] - 0.08, pb[2] + 0.08, pb[3] + 0.08))

    j1_via_x = round(jack_x + 1.63, 3)
    j2_via_x = round(j2_x - 1.63, 3)
    for vx in (j1_via_x, j2_via_x):
        thru_both.append((vx - 0.70, yc - 4.20, vx + 0.70, yc + 4.20))

    b_keepouts_4l: list[tuple[float, float, float, float]] = []
    if spec.copper_layers == 4:
        b_keepouts_4l.append((max(1.0, j1_via_x - 0.6), 0.0, min(board_l - 1.0, j2_via_x + 0.6), 2.40))
        b_keepouts_4l.append((j1_via_x - 0.55, 0.40, j1_via_x + 1.85, yc + 3.20))
        b_keepouts_4l.append((j2_via_x - 1.85, 0.40, j2_via_x + 0.55, yc + 3.20))

    b_ic_corners = [
        (0.0, 0.0, 8.5, 3.8),
        (board_l - 8.5, 0.0, board_l, 3.8),
        (0.0, board_w - 3.8, 8.5, board_w),
        (board_l - 8.5, board_w - 3.8, board_l, board_w),
    ]
    raw_bus_box = (max(1.0, j1_via_x - 0.6), 0.30, min(board_l - 1.0, j2_via_x + 0.6), 2.35)

    for ref_p, (px, py, prot, pside) in (pinned_parts or {}).items():
        if ref_p in ("J1", "J2"):
            continue
        fixed_place[ref_p] = (px, py, prot, pside)
        lib_p, fp_p = variants.base_layout.FIDUCIAL if ref_p.startswith("FID") else (comps[ref_p][1], comps[ref_p][2])
        c_loc, smd_loc, th_loc, _ = footprint_geom(lib_p, fp_p, prot, pside)
        if pside == "F":
            j12_raw_f.append(_shift_box(c_loc, px, py, 0.0))
            pad_g = max(half_gap, 0.90) if ref_p == "U1" else half_gap
            j12_gap_f.append(_shift_box(c_loc, px, py, pad_g))
            if ref_p == "J3" and smd_loc:
                smd_j3 = (
                    min(b[0] for b in smd_loc) - 0.30,
                    min(b[1] for b in smd_loc) - 0.30,
                    max(b[2] for b in smd_loc) + 0.30,
                    max(b[3] for b in smd_loc) + 0.30,
                )
                j12_pad_f.append(_shift_box(smd_j3, px, py, 0.0))
        else:
            j12_raw_b.append(_shift_box(c_loc, px, py, 0.0))
            pad_g = max(half_gap, 0.35) if ref_p == "U1" else half_gap
            j12_gap_b.append(_shift_box(c_loc, px, py, pad_g))
        for tb in th_loc:
            thru_both.append(_shift_box(tb, px, py, 0.35))

    return _FixedEnv(
        board_l=board_l,
        board_w=board_w,
        base_gap=base_gap,
        jack_x=jack_x,
        yc=yc,
        j3_y=j3_y,
        fixed_place=fixed_place,
        j12_gap_f=j12_gap_f,
        j12_raw_f=j12_raw_f,
        j12_gap_b=j12_gap_b,
        j12_raw_b=j12_raw_b,
        j12_pad_f=j12_pad_f,
        thru_both=thru_both,
        b_keepouts_4l=b_keepouts_4l,
        b_ic_corners=b_ic_corners,
        raw_bus_box=raw_bus_box,
        extra_keepouts=[tuple(map(float, r)) for r in (extra_keepouts or ())],
        tp_keepouts=[tuple(map(float, r)) for r in (tp_keepouts or ())],
    )


def _prepare_parts_and_nets(
    design: variants.DesignData,
    fenv: _FixedEnv,
    halo_scale: float = 1.0,
    pair_attractions: list[tuple[str, str, str, str, float]] | None = None,
) -> tuple[list[_PartModel], dict[str, int], list[tuple[str, float, list[tuple[int, float, float]], list[tuple[float, float]]]], list[list[int]], str]:
    """Build compact integer-indexed part models and signal nets for fast SA."""
    spec = design.spec
    comps = design.components
    tp_set = set(design.tp_refs)
    board_l, board_w = fenv.board_l, fenv.board_w

    # Sanity check RJ45 width first
    j1_c = fenv.j12_raw_f[0]
    if (j1_c[3] - j1_c[1]) + 0.1 > board_w:
        return [], {}, [], [], f"board_w {board_w} < jack height {j1_c[3] - j1_c[1]:.2f}"

    mov_refs = [
        ref for ref, part in comps.items()
        if ref not in fenv.fixed_place and ref not in tp_set and ref not in design.dnp and (part[3] or ref == "J_PROG")
    ]
    # Order J3/J_PROG, K1/K2, U1, then largest area first
    def _sort_key(r: str) -> tuple[int, float, str]:
        if r in ("J3", "J_PROG"):
            return (0, 0.0, r)
        if r in ("K1", "K2", "U1"):
            return (1, -len(comps[r][7]), r)
        c, _, _, _ = footprint_geom(comps[r][1], comps[r][2], 0.0, "F")
        return (2, -(c[2] - c[0]) * (c[3] - c[1]), r)

    mov_refs.sort(key=_sort_key)

    sides_allowed = ("F", "B") if spec.sides == "FB" else ("F",)
    side_to_idx = {"F": 0, "B": 1}

    models: list[_PartModel] = []
    ref_to_idx: dict[str, int] = {}

    for ref in mov_refs:
        _val, lib, fp_name = comps[ref][:3]
        npins = len(comps[ref][7])
        is_j3 = (ref == "J3") and (not spec.usbc_vertical)
        is_th_mov = ref in ("J3", "J_PROG")
        is_u1 = ref == "U1"
        is_multi_ic = npins >= 4 and not is_th_mov
        if is_u1:
            hard_halo = (0.30 if spec.pofv else 0.42) * halo_scale
            halo = (0.50 if spec.pofv else 0.75) * halo_scale
        elif npins >= 5 and not is_th_mov:
            hard_halo = (0.16 if spec.pofv else 0.24) * halo_scale
            halo = (0.30 if spec.pofv else 0.45) * halo_scale
        else:
            hard_halo = 0.0
            halo = 0.0

        valid_states = []
        if is_j3:
            rot_cands: tuple[float, ...] = (0.0,)
            side_cands: tuple[str, ...] = ("F",)
        elif is_th_mov:
            rot_cands = (0.0, 90.0, 180.0, 270.0)
            side_cands = ("F",)
        else:
            rot_cands = (0.0, 90.0, 180.0, 270.0)
            side_cands = sides_allowed

        for s in side_cands:
            for r in rot_cands:
                crtyd, _smd, th, pxy = footprint_geom(lib, fp_name, r, s)
                w = crtyd[2] - crtyd[0]
                h = crtyd[3] - crtyd[1]
                if is_j3:
                    max_x_w = board_l + 0.10 + 2.0 * spec.jack_overhang
                    if w > max_x_w:
                        continue
                else:
                    if w + 2.0 * EDGE_CLEARANCE > board_l + 1e-6:
                        continue
                    if h + 2.0 * EDGE_CLEARANCE > board_w + 1e-6:
                        continue
                th_padded = [
                    (tb[0] - 0.35, tb[1] - 0.35, tb[2] + 0.35, tb[3] + 0.35)
                    for tb in th
                ]
                valid_states.append((r, side_to_idx[s], s, crtyd, th_padded, pxy))

        if not valid_states:
            return [], {}, [], [], f"no legal orientation fits {ref} ({fp_name}) at {board_l}x{board_w}"

        ref_to_idx[ref] = len(models)
        models.append(
            _PartModel(
                ref=ref,
                lib=lib,
                fp_name=fp_name,
                npins=npins,
                is_j3=is_j3,
                is_u1=is_u1,
                is_multi_ic=is_multi_ic,
                escape_halo=halo,
                hard_halo=hard_halo,
                states=valid_states,
                is_th_mov=is_th_mov,
            )
        )

    # Also include FID1..FID3 directly inside SA (unless caller pinned them) so tiny boards never starve fiducials
    fid_lib, fid_name = variants.base_layout.FIDUCIAL
    for fidx in (1, 2, 3):
        fref = f"FID{fidx}"
        if fref in fenv.fixed_place:
            continue
        f_sides = ("F", "B") if (spec.sides == "FB" and fidx == 3) else ("F",)
        f_states = []
        for fs in f_sides:
            crtyd, _smd, th, pxy = footprint_geom(fid_lib, fid_name, 0.0, fs)
            f_states.append((0.0, side_to_idx[fs], fs, crtyd, [], pxy))
        ref_to_idx[fref] = len(models)
        models.append(
            _PartModel(
                ref=fref,
                lib=fid_lib,
                fp_name=fid_name,
                npins=0,
                is_j3=False,
                is_u1=False,
                is_multi_ic=False,
                escape_halo=0.0,
                states=f_states,
                is_fid=True,
            )
        )

    # Fixed pin lookup for J1, J2, and any caller-pinned parts
    fixed_pins: dict[tuple[str, str], tuple[float, float]] = {}
    for fj in fenv.fixed_place:
        if fj.startswith("FID"):
            continue
        fx, fy, frot, fs = fenv.fixed_place[fj]
        _, _, _, pxy = footprint_geom(comps[fj][1], comps[fj][2], frot, fs)
        for pnum, (dx, dy) in pxy.items():
            fixed_pins[(fj, pnum)] = (fx + dx, fy + dy)

    # Precompute signal nets (excluding GND/+3V3/+8V_RAW and TPs)
    nets_list: list[tuple[str, float, list[tuple[int, float, float]], list[tuple[float, float]]]] = []
    part_nets: list[list[int]] = [[] for _ in models]
    # Also map (part_idx, pin_num) via dynamic state pin_xy later; keep pin_num string in net spec!
    # We'll return separate raw pin references for fast lookup in SA state!
    raw_nets_out: list[tuple[str, float, list[tuple[int, str]], list[tuple[float, float]]]] = []
    for net_name, members in design.nets.items():
        if net_name in PLANE_NETS:
            continue
        mov_mems: list[tuple[int, str]] = []
        fix_pts: list[tuple[float, float]] = []
        for r, pnum in members:
            if r in ref_to_idx:
                mov_mems.append((ref_to_idx[r], str(pnum)))
            elif (r, str(pnum)) in fixed_pins:
                fix_pts.append(fixed_pins[(r, str(pnum))])
        if len(mov_mems) + len(fix_pts) < 2 or not mov_mems:
            continue
        w_net = CRITICAL_NET_WEIGHTS.get(net_name, 1.0)
        n_idx = len(raw_nets_out)
        raw_nets_out.append((net_name, w_net, mov_mems, fix_pts))
        seen_p = set()
        for pidx, _pnum in mov_mems:
            if pidx not in seen_p:
                seen_p.add(pidx)
                part_nets[pidx].append(n_idx)

    for r1, p1, r2, p2, w_pair in (pair_attractions or ()):
        mov_mems_p: list[tuple[int, str]] = []
        fix_pts_p: list[tuple[float, float]] = []
        for r, pnum in ((r1, str(p1)), (r2, str(p2))):
            if r in ref_to_idx:
                mov_mems_p.append((ref_to_idx[r], pnum))
            elif (r, pnum) in fixed_pins:
                fix_pts_p.append(fixed_pins[(r, pnum)])
        if len(mov_mems_p) + len(fix_pts_p) < 2 or not mov_mems_p:
            continue
        n_idx = len(raw_nets_out)
        raw_nets_out.append((f"_PAIR_{r1}_{r2}", float(w_pair), mov_mems_p, fix_pts_p))
        for pidx in {p for p, _ in mov_mems_p}:
            part_nets[pidx].append(n_idx)

    return models, ref_to_idx, raw_nets_out, part_nets, ""


def verify_placement_legal(
    design: variants.DesignData,
    place_res: packer.PlacementResult,
    board_l: float,
    board_w: float,
    check_tp_fid: bool = True,
    pinned_parts: dict[str, tuple[float, float, float, str]] | None = None,
    extra_keepouts: list[tuple[float, float, float, float]] | None = None,
    tp_keepouts: list[tuple[float, float, float, float]] | None = None,
) -> list[str]:
    """Verify strict zero-overlap, edge-clearance, TH-keepout, and fiducial/TP legality."""
    if not place_res.ok:
        return [place_res.fail_reason or "place_res.ok is False"]
    violations: list[str] = []
    spec = design.spec
    comps = design.components
    fenv = _build_fixed_env(
        design,
        board_l,
        board_w,
        pinned_parts=pinned_parts,
        extra_keepouts=extra_keepouts,
        tp_keepouts=tp_keepouts,
    )
    half_gap = fenv.base_gap * 0.5
    tp_set = set(design.tp_refs)
    pinned_set = set(pinned_parts or ())

    # Verify J1 and J2 preserved at expected positions
    for jref in ("J1", "J2"):
        if jref not in place_res.place:
            violations.append(f"missing {jref}")
            continue
        exp = fenv.fixed_place[jref]
        got = place_res.place[jref]
        if abs(got[0] - exp[0]) > 0.05 or abs(got[1] - exp[1]) > 0.05 or got[3] != exp[3]:
            violations.append(f"{jref} moved from fixed position {exp}: got {got}")

    gap_boxes_by_side: dict[str, list[tuple[str, tuple[float, float, float, float]]]] = {
        "F": [("J1", fenv.j12_gap_f[0]), ("J2", fenv.j12_gap_f[1])],
        "B": [],
    }
    raw_boxes_by_side: dict[str, list[tuple[str, tuple[float, float, float, float]]]] = {"F": [], "B": []}
    j3_th_boxes: list[tuple[float, float, float, float]] = []

    th_ref = "J3" if "J3" in place_res.place else ("J_PROG" if "J_PROG" in place_res.place else None)
    if th_ref is not None:
        jx, jy, jrot, js = place_res.place[th_ref]
        jc, _, jth, _ = footprint_geom(comps[th_ref][1], comps[th_ref][2], jrot, js)
        j3_th_boxes = [_shift_box(tb, jx, jy, 0.35) for tb in jth]

    for ref, (x, y, rot, side) in place_res.place.items():
        if ref in ("J1", "J2"):
            continue
        if not check_tp_fid and ref in tp_set:
            continue
        if ref not in comps:
            violations.append(f"unknown ref {ref}")
            continue
        _val, lib, fp_name = comps[ref][:3]
        crtyd, _smd, _th, _pxy = footprint_geom(lib, fp_name, rot, side)
        raw_box = _shift_box(crtyd, x, y, 0.0)
        gap_box = _shift_box(crtyd, x, y, half_gap)

        if ref == "J3" and not spec.usbc_vertical:
            if raw_box[0] < -0.05 - spec.jack_overhang or raw_box[2] > board_l + 0.05 + spec.jack_overhang:
                violations.append(f"J3 out of X bounds: {raw_box}")
            if abs(y - fenv.j3_y) > 0.05:
                violations.append(f"J3 Y drifted: {y} != {fenv.j3_y}")
        elif ref not in tp_set:
            if (
                raw_box[0] < EDGE_CLEARANCE - 1e-4
                or raw_box[2] > board_l - EDGE_CLEARANCE + 1e-4
                or raw_box[1] < EDGE_CLEARANCE - 1e-4
                or raw_box[3] > board_w - EDGE_CLEARANCE + 1e-4
            ):
                violations.append(f"{ref} out of bounds: {raw_box}")
            if side == "B" and len(comps[ref][7]) >= 4 and ref not in pinned_set:
                for cb in fenv.b_ic_corners:
                    if _boxes_overlap(raw_box, cb):
                        violations.append(f"{ref} B-side IC overlaps shield corner {cb}")
        else:
            # Test pads edge clearance
            if (
                raw_box[0] < EDGE_CLEARANCE - 1e-4
                or raw_box[2] > board_l - EDGE_CLEARANCE + 1e-4
                or raw_box[1] < EDGE_CLEARANCE - 1e-4
                or raw_box[3] > board_w - EDGE_CLEARANCE + 1e-4
            ):
                violations.append(f"{ref} out of bounds: {raw_box}")

        # Side collision checks
        if side == "F" and ref not in pinned_set:
            for pb in fenv.j12_pad_f:
                if _boxes_overlap(raw_box, pb):
                    violations.append(f"{ref} overlaps J1/J2 F.Cu pad zone")
                    break
        if side == "B" and spec.copper_layers == 4:
            for bk in fenv.b_keepouts_4l:
                if _boxes_overlap(raw_box, bk):
                    violations.append(f"{ref} overlaps 4L B.Cu spine/feeder keepout")
                    break
        if ref == th_ref:
            if ref not in pinned_set:
                for jt in j3_th_boxes:
                    for kb in fenv.thru_both:
                        if _boxes_overlap(jt, kb):
                            violations.append(f"{ref} TH peg overlaps fixed TH/via keepout {jt} vs {kb}")
                            break
        elif ref not in pinned_set:
            for kb in fenv.thru_both:
                if _boxes_overlap(raw_box, kb):
                    violations.append(f"{ref} overlaps J1/J2 TH/via keepout")
                    break
            for jt in j3_th_boxes:
                if _boxes_overlap(raw_box, jt):
                    violations.append(f"{ref} overlaps {th_ref} TH peg keepout")
                    break
        if ref not in pinned_set:
            for kb in fenv.extra_keepouts:
                if _boxes_overlap(gap_box, kb):
                    violations.append(f"{ref} overlaps extra/RF keepout {kb}")
                    break
        if ref in tp_set:
            for kb in fenv.tp_keepouts:
                if _boxes_overlap(gap_box, kb):
                    violations.append(f"{ref} overlaps TP keepout {kb}")
                    break

        for oref, obox in gap_boxes_by_side[side]:
            if _boxes_overlap(gap_box, obox):
                violations.append(f"{ref} ({side}) overlaps {oref}")
        gap_boxes_by_side[side].append((ref, gap_box))
        raw_boxes_by_side[side].append((ref, raw_box))

    if check_tp_fid:
        for i in (1, 2, 3):
            fk = f"FID{i}"
            if fk not in place_res.fiducials:
                violations.append(f"missing {fk}")
                continue
            fx, fy, fs = place_res.fiducials[fk]
            fc, _, _, _ = footprint_geom(variants.base_layout.FIDUCIAL[0], variants.base_layout.FIDUCIAL[1], 0.0, fs)
            f_raw = _shift_box(fc, fx, fy, 0.0)
            f_gap = _shift_box(fc, fx, fy, half_gap)
            if (
                f_raw[0] < EDGE_CLEARANCE - 1e-3
                or f_raw[2] > board_l - EDGE_CLEARANCE + 1e-3
                or f_raw[1] < EDGE_CLEARANCE - 1e-3
                or f_raw[3] > board_w - EDGE_CLEARANCE + 1e-3
            ):
                violations.append(f"{fk} out of bounds")
            for kb in fenv.thru_both + j3_th_boxes:
                if _boxes_overlap(f_raw, kb):
                    violations.append(f"{fk} overlaps TH keepout")
                    break
            if fs == "F":
                for pb in fenv.j12_pad_f:
                    if _boxes_overlap(f_raw, pb):
                        violations.append(f"{fk} overlaps J1/J2 pad")
                        break
            if fs == "B" and spec.copper_layers == 4:
                for bk in fenv.b_keepouts_4l:
                    if _boxes_overlap(f_raw, bk):
                        violations.append(f"{fk} overlaps 4L B.Cu keepout")
                        break
            for oref, obox in gap_boxes_by_side[fs]:
                if _boxes_overlap(f_gap, obox):
                    violations.append(f"{fk} overlaps {oref}")
            for kb in fenv.extra_keepouts:
                if _boxes_overlap(f_gap, kb):
                    violations.append(f"{fk} overlaps extra/RF keepout {kb}")
            gap_boxes_by_side[fs].append((fk, f_gap))

    return violations


def run_sa_single(
    variant_name: str,
    board_l: float,
    board_w: float,
    seed: int = 0,
    steps: int = 20000,
    esc_scale: float = 1.0,
    halo_scale: float = 1.0,
    init_mode: str = "random",
    pinned_parts: dict[str, tuple[float, float, float, str]] | None = None,
    extra_keepouts: list[tuple[float, float, float, float]] | None = None,
    tp_keepouts: list[tuple[float, float, float, float]] | None = None,
    pair_attractions: list[tuple[str, str, str, str, float]] | None = None,
) -> tuple[packer.PlacementResult, SAMetrics]:
    """Run one deterministic Simulated Annealing placement + strict legalization pass."""
    t_start_wall = time.monotonic()
    design = variants.build_variant(variant_name)
    spec = design.spec
    fenv = _build_fixed_env(
        design,
        board_l,
        board_w,
        pinned_parts=pinned_parts,
        extra_keepouts=extra_keepouts,
        tp_keepouts=tp_keepouts,
    )
    models, ref_to_idx, raw_nets, part_nets, prep_err = _prepare_parts_and_nets(
        design, fenv, halo_scale=halo_scale, pair_attractions=pair_attractions
    )

    if prep_err:
        dt = time.monotonic() - t_start_wall
        return (
            packer.PlacementResult(False, {}, {}, prep_err, 0.0, board_l, board_w),
            SAMetrics(variant_name, board_l, board_w, seed, 0, dt, 0.0, False, prep_err, 0.0, 0.0, 0.0, 1e9, 0.0),
        )

    rng = random.Random(seed)
    m = len(models)
    half_gap = fenv.base_gap * 0.5
    n_nets = len(raw_nets)
    j3_idx = ref_to_idx.get("J3", -1) if not spec.usbc_vertical else -1
    th_idx = ref_to_idx.get("J3", ref_to_idx.get("J_PROG", -1))
    two_sided = spec.sides == "FB"
    four_layer = spec.copper_layers == 4
    n_slices = 12
    x_span = max(1.0, board_l - 2.0 * EDGE_CLEARANCE)
    slice_w = x_span / n_slices

    # Precompute valid center [x_min, x_max, y_min, y_max] per (part, state)
    state_bounds: list[list[tuple[float, float, float, float]]] = []
    # Precompute net member lookup arrays for ultra-fast inner loop
    # net_mems[n] = [(part_idx, pin_num), ...], net_fix_bbox[n] = (fx0, fy0, fx1, fy1) or None
    net_weights: list[float] = []
    net_mems: list[list[tuple[int, str]]] = []
    net_fix_bbox: list[tuple[float, float, float, float] | None] = []
    for _nname, nw, mov_mems, fix_pts in raw_nets:
        net_weights.append(nw)
        net_mems.append(mov_mems)
        if fix_pts:
            xs_f = [pt[0] for pt in fix_pts]
            ys_f = [pt[1] for pt in fix_pts]
            net_fix_bbox.append((min(xs_f), min(ys_f), max(xs_f), max(ys_f)))
        else:
            net_fix_bbox.append(None)

    for pm in models:
        bs: list[tuple[float, float, float, float]] = []
        for _rot, _sidx, _s, crtyd, _thp, _pxy in pm.states:
            if pm.is_j3:
                x0 = -0.05 - spec.jack_overhang - crtyd[0]
                x1 = board_l + 0.05 + spec.jack_overhang - crtyd[2]
                y0 = fenv.j3_y
                y1 = fenv.j3_y
            else:
                x0 = EDGE_CLEARANCE + 0.002 - crtyd[0]
                x1 = board_l - EDGE_CLEARANCE - 0.002 - crtyd[2]
                y0 = EDGE_CLEARANCE + 0.002 - crtyd[1]
                y1 = board_w - EDGE_CLEARANCE - 0.002 - crtyd[3]
            if x1 < x0:
                x0 = x1 = 0.5 * (x0 + x1)
            if y1 < y0:
                y0 = y1 = 0.5 * (y0 + y1)
            bs.append((x0, x1, y0, y1))
        state_bounds.append(bs)

    # Pre-expanded fixed gap / raw boxes for O(1) slice lookups
    j12_gap_f = fenv.j12_gap_f
    j12_raw_f = fenv.j12_raw_f
    j12_gap_b = fenv.j12_gap_b
    j12_raw_b = fenv.j12_raw_b
    j12_pad_f = fenv.j12_pad_f
    thru_both = fenv.thru_both
    b_keep4l = fenv.b_keepouts_4l
    b_ic_corners = fenv.b_ic_corners
    raw_bus_box = fenv.raw_bus_box
    extra_keepouts = fenv.extra_keepouts
    pinned_set = set(pinned_parts or ())

    # Pre-clamp J3 valid X range against fixed J1/J2/extra keepouts so J3 never overlaps RJ45s or RF keepouts
    if j3_idx >= 0:
        jx0, jx1, jy0, _jy1 = state_bounds[j3_idx][0]
        jcrtyd, _jsmd, jthp, _jpxy = (
            models[j3_idx].states[0][3],
            None,
            models[j3_idx].states[0][4],
            None,
        )
        valid_j3_xs: list[float] = []
        n_steps_j3 = max(1, int(round((jx1 - jx0) / 0.1)) + 1)
        for k in range(n_steps_j3):
            cx = round(jx0 + k * 0.1, 3)
            if cx > jx1:
                cx = jx1
            rb = (jcrtyd[0] + cx, jcrtyd[1] + jy0, jcrtyd[2] + cx, jcrtyd[3] + jy0)
            gb = (rb[0] - half_gap, rb[1] - half_gap, rb[2] + half_gap, rb[3] + half_gap)
            if any(_boxes_overlap(gb, jb) for jb in j12_gap_f):
                continue
            if any(_boxes_overlap(gb, kb) for kb in extra_keepouts):
                continue
            if any(_boxes_overlap(rb, pb) for pb in j12_pad_f):
                continue
            jth_abs = [(tb[0] + cx, tb[1] + jy0, tb[2] + cx, tb[3] + jy0) for tb in jthp]
            if any(_boxes_overlap(jt, kb) for jt in jth_abs for kb in thru_both):
                continue
            valid_j3_xs.append(cx)
        if not valid_j3_xs:
            dt = time.monotonic() - t_start_wall
            return (
                packer.PlacementResult(False, {}, {}, "cannot fit J3 USB-C", 0.0, board_l, board_w),
                SAMetrics(variant_name, board_l, board_w, seed, 0, dt, 0.0, False, "cannot fit J3 USB-C", 0.0, 0.0, 0.0, 1e9, 0.0),
            )
        state_bounds[j3_idx][0] = (min(valid_j3_xs), max(valid_j3_xs), jy0, jy0)
        _, j3_smds, _, _ = footprint_geom(models[j3_idx].lib, models[j3_idx].fp_name, 0.0, "F")
        j3_smd_local: tuple[float, float, float, float] | None = (
            (min(b[0] for b in j3_smds) - 0.30, min(b[1] for b in j3_smds) - 0.30, max(b[2] for b in j3_smds) + 0.30, max(b[3] for b in j3_smds) + 0.30)
            if j3_smds else None
        )
    else:
        j3_smd_local = None

    # Part mutable arrays
    px = [0.0] * m
    py = [0.0] * m
    pst = [0] * m
    pside = [0] * m  # 0=F, 1=B
    pgap = [(0.0, 0.0, 0.0, 0.0)] * m
    praw = [(0.0, 0.0, 0.0, 0.0)] * m
    pesc = [(0.0, 0.0, 0.0, 0.0)] * m
    pj3_th: list[tuple[float, float, float, float]] = []
    pj3_smd: tuple[float, float, float, float] | None = None

    def _compute_part_boxes(i: int, x: float, y: float, st_i: int) -> tuple[int, tuple[float, float, float, float], tuple[float, float, float, float], tuple[float, float, float, float], list[tuple[float, float, float, float]]]:
        pm = models[i]
        _rot, sidx, _s, crtyd, thp, _pxy = pm.states[st_i]
        rx0 = crtyd[0] + x
        ry0 = crtyd[1] + y
        rx1 = crtyd[2] + x
        ry1 = crtyd[3] + y
        raw_b = (rx0, ry0, rx1, ry1)
        g_pad = half_gap if pm.hard_halo <= half_gap else pm.hard_halo
        gap_b = (rx0 - g_pad, ry0 - g_pad, rx1 + g_pad, ry1 + g_pad)
        eh = pm.escape_halo
        esc_b = (rx0 - eh, ry0 - eh, rx1 + eh, ry1 + eh) if eh > 0.0 else raw_b
        th_b = [(tb[0] + x, tb[1] + y, tb[2] + x, tb[3] + y) for tb in thp] if pm.is_th_mov else []
        return sidx, raw_b, gap_b, esc_b, th_b

    # Initialize positions according to init_mode ("warm", "cluster", or "random")
    warm_place: dict[str, tuple[float, float, float, str]] = {}
    warm_fids: dict[str, tuple[float, float, str]] = {}
    warm_src_l = board_l
    used_mode = init_mode

    if init_mode == "warm":
        w_pl = packer.pack_variant(design, board_l, board_w)
        if not w_pl.ok:
            for dl in (6.0, 12.0):
                w_cand = packer.pack_variant(design, board_l + dl, board_w)
                if w_cand.ok:
                    w_pl = w_cand
                    break
        if w_pl.ok:
            warm_place = w_pl.place
            warm_fids = w_pl.fiducials
            warm_src_l = w_pl.board_l
        else:
            used_mode = "cluster"

    def _warm_scale_x(wx: float, x0: float, x1: float) -> float:
        if warm_src_l <= board_l + 1e-3:
            return min(x1, max(x0, wx))
        scale = (board_l - 12.0) / max(1.0, warm_src_l - 12.0)
        return min(x1, max(x0, 6.0 + (wx - 6.0) * scale))

    # Pre-place anchors first so cluster offsets can follow J3 / U1 / K1
    j3_init_x = board_l * 0.5
    u1_init_xy = (board_l * 0.5, board_w * 0.45)
    k1_init_xy = (board_l * 0.5, min(board_w - 1.5, 3.5))

    def _init_part(i: int, pm: _PartModel) -> None:
        nonlocal pj3_th, pj3_smd, j3_init_x, u1_init_xy, k1_init_xy
        st_i = rng.randrange(len(pm.states))
        x0, x1, y0, y1 = state_bounds[i][st_i]
        jitter = 0.0 if (used_mode == "warm" and seed % 3 == 0) else 0.45

        if used_mode == "warm" and (pm.ref in warm_place or pm.ref in warm_fids):
            if pm.ref in warm_place:
                wx, wy, wrot, wside = warm_place[pm.ref]
            else:
                wx, wy, wside = warm_fids[pm.ref]
                wrot = 0.0
            # Pick state matching warm (side, rot) cleanly
            best_si = st_i
            best_d = 1e9
            for si, st in enumerate(pm.states):
                d_s = 0.0 if st[2] == wside else 1000.0
                d_r = min(abs(st[0] - wrot), 360.0 - abs(st[0] - wrot))
                if d_s + d_r < best_d:
                    best_d = d_s + d_r
                    best_si = si
            st_i = best_si
            x0, x1, y0, y1 = state_bounds[i][st_i]
            tx = _warm_scale_x(wx, x0, x1) + (0.0 if pm.is_j3 else rng.uniform(-jitter, jitter))
            ty = wy + (0.0 if pm.is_j3 else rng.uniform(-jitter, jitter))
            x = min(x1, max(x0, tx))
            y = y0 if pm.is_j3 else min(y1, max(y0, ty))
        elif used_mode == "cluster":
            if pm.is_j3:
                x = min(x1, max(x0, 0.5 * (x0 + x1) + rng.uniform(-3.0, 3.0)))
                y = y0
                j3_init_x = x
            elif pm.is_u1:
                pref_s = "B" if two_sided else "F"
                c_states = [si for si, st in enumerate(pm.states) if st[2] == pref_s] or list(range(len(pm.states)))
                st_i = c_states[seed % len(c_states)]
                x0, x1, y0, y1 = state_bounds[i][st_i]
                cr_u = pm.states[st_i][3]
                y_pref = max(y0, min(y1, max(2.45 - cr_u[1], board_w * 0.45)))
                x = min(x1, max(x0, board_l * 0.5 + rng.uniform(-2.5, 2.5)))
                y = min(y1, max(y0, y_pref + rng.uniform(-1.5, 1.5)))
                u1_init_xy = (x, y)
            elif pm.ref in ("K1", "K2"):
                x = min(x1, max(x0, j3_init_x + rng.uniform(-4.0, 4.0)))
                y = min(y1, max(y0, 3.2 + rng.uniform(-1.2, 1.8)))
                k1_init_xy = (x, y)
            else:
                if pm.ref in design.clusters["EAST"]:
                    cx, cy = min(x1, board_l - 18.0), fenv.yc
                elif pm.ref in design.clusters["U1-S"]:
                    cx, cy = u1_init_xy
                elif pm.ref in design.clusters["W-USB"]:
                    cx, cy = j3_init_x, board_w - 4.5
                elif pm.ref in design.clusters["W-RLY"]:
                    cx, cy = k1_init_xy
                elif pm.ref in design.clusters["W-UI"]:
                    cx, cy = max(x0, 17.5), 4.0
                else:
                    cx, cy = board_l * 0.48, fenv.yc
                x = min(x1, max(x0, cx + rng.uniform(-2.5, 2.5)))
                y = min(y1, max(y0, cy + rng.uniform(-2.0, 2.0)))
        else:
            if pm.is_j3:
                if seed % 3 == 0:
                    x = max(x0, min(x1, board_l * 0.5 + rng.uniform(-6.0, 6.0)))
                else:
                    x = rng.uniform(x0, x1)
                y = y0
            else:
                ux0 = max(x0, min(x1, 11.0 - spec.jack_overhang))
                ux1 = min(x1, max(x0, board_l - 11.0 + spec.jack_overhang))
                x = rng.uniform(ux0, ux1) if ux1 > ux0 + 1.0 and rng.random() < 0.75 else rng.uniform(x0, x1)
                y = rng.uniform(y0, y1)

        sidx, raw_b, gap_b, esc_b, th_b = _compute_part_boxes(i, x, y, st_i)
        px[i], py[i], pst[i], pside[i] = x, y, st_i, sidx
        praw[i], pgap[i], pesc[i] = raw_b, gap_b, esc_b
        if pm.is_th_mov:
            pj3_th = th_b
        if pm.is_j3 and j3_smd_local is not None:
            pj3_smd = (j3_smd_local[0] + x, j3_smd_local[1] + y, j3_smd_local[2] + x, j3_smd_local[3] + y)

    init_order = sorted(range(m), key=lambda i: 0 if models[i].is_th_mov else (1 if models[i].is_u1 else (2 if models[i].ref in ("K1", "K2") else 3)))
    for i in init_order:
        _init_part(i, models[i])

    def _fixed_ovl_and_esc_for(
        i: int,
        x: float,
        y: float,
        sidx: int,
        raw_b: tuple[float, float, float, float],
        gap_b: tuple[float, float, float, float],
        esc_b: tuple[float, float, float, float],
        th_b: list[tuple[float, float, float, float]],
    ) -> tuple[float, float]:
        pm = models[i]
        ovl = 0.0
        esc = 0.0
        if sidx == 0:
            for jb in j12_gap_f:
                ovl += _rect_ovl_area(gap_b, jb)
            for pb in j12_pad_f:
                ovl += _rect_ovl_area(raw_b, pb) * 2.0
        else:
            for jb in j12_gap_b:
                ovl += _rect_ovl_area(gap_b, jb)
            if four_layer:
                for bk in b_keep4l:
                    ovl += _rect_ovl_area(raw_b, bk) * 2.0
            if pm.is_multi_ic:
                for cb in b_ic_corners:
                    ovl += _rect_ovl_area(raw_b, cb) * 2.0
                # Cross-side through-via / POFV escape: keep B.Cu U1 and multi-pin ICs off J1/J2 F.Cu SMD pads
                w_pad = 30.0 if pm.is_u1 else 4.0
                for pb in j12_pad_f:
                    esc += _rect_ovl_area(raw_b, pb) * w_pad

        if pm.is_th_mov:
            for jt in th_b:
                for kb in thru_both:
                    ovl += _rect_ovl_area(jt, kb) * 2.0
        else:
            for kb in thru_both:
                ovl += _rect_ovl_area(raw_b, kb) * 2.0
            for jt in pj3_th:
                ovl += _rect_ovl_area(raw_b, jt) * 2.0
        if pm.ref not in pinned_set:
            for kb in extra_keepouts:
                ovl += _rect_ovl_area(gap_b, kb) * 2.0

        if not pm.is_j3 and not pm.is_fid:
            # Protect 2 A North +8V_RAW bus strip (y=0.30..2.35) on ALL stackups from signal/POFV via antipads
            w_bus = 20.0 if pm.is_u1 else (6.0 if pm.is_multi_ic else 1.0)
            esc += _rect_ovl_area(raw_b, raw_bus_box) * w_bus
            if pm.escape_halo > 0.0:
                for jb in j12_raw_f if sidx == 0 else j12_raw_b:
                    esc += _rect_ovl_area(esc_b, jb) * 0.35
                for kb in thru_both:
                    esc += _rect_ovl_area(esc_b, kb) * 0.35
        return ovl, esc

    def _pair_ovl_esc(
        i: int,
        sidx_i: int,
        raw_i: tuple[float, float, float, float],
        gap_i: tuple[float, float, float, float],
        esc_i: tuple[float, float, float, float],
        th_i: list[tuple[float, float, float, float]],
        j3_smd_i: tuple[float, float, float, float] | None,
        j: int,
    ) -> tuple[float, float]:
        ovl = 0.0
        esc = 0.0
        sj = pside[j]
        if sidx_i == sj:
            ovl += _rect_ovl_area(gap_i, pgap[j])
            if models[i].escape_halo > 0.0:
                esc += _rect_ovl_area(esc_i, praw[j]) * 4.0
            elif models[j].escape_halo > 0.0:
                esc += _rect_ovl_area(raw_i, pesc[j]) * 4.0
        else:
            if models[i].is_multi_ic and models[j].is_multi_ic:
                esc += _rect_ovl_area(raw_i, praw[j]) * 2.5
        if models[i].is_th_mov:
            # Dynamic TH pegs (J3 shell / J_PROG alignment holes) must not hit part j
            raw_j = praw[j]
            for jt in th_i:
                ovl += _rect_ovl_area(jt, raw_j) * 2.0
            if j3_smd_i is not None and sj == 1 and models[j].is_multi_ic:
                esc += _rect_ovl_area(j3_smd_i, raw_j) * (25.0 if models[j].is_u1 else 4.0)
        elif models[j].is_th_mov:
            for jt in pj3_th:
                ovl += _rect_ovl_area(raw_i, jt) * 2.0
            if pj3_smd is not None and sidx_i == 1 and models[i].is_multi_ic:
                esc += _rect_ovl_area(raw_i, pj3_smd) * (25.0 if models[i].is_u1 else 4.0)
        return ovl, esc

    # Initialize exact total overlap, escape, HPWL, and net X spans
    total_ovl = 0.0
    total_esc = 0.0
    for i in range(m):
        ti = pj3_th if i == th_idx else []
        si_smd = pj3_smd if i == j3_idx else None
        fo, fe = _fixed_ovl_and_esc_for(i, px[i], py[i], pside[i], praw[i], pgap[i], pesc[i], ti)
        total_ovl += fo
        total_esc += fe
        for j in range(i + 1, m):
            po, pe = _pair_ovl_esc(i, pside[i], praw[i], pgap[i], pesc[i], ti, si_smd, j)
            total_ovl += po
            total_esc += pe

    net_hpwl = [0.0] * n_nets
    net_x0 = [0.0] * n_nets
    net_x1 = [0.0] * n_nets

    def _eval_net(n_idx: int) -> tuple[float, float, float]:
        nw = net_weights[n_idx]
        fbox = net_fix_bbox[n_idx]
        if fbox is not None:
            x0, y0, x1, y1 = fbox
        else:
            x0 = y0 = 1e9
            x1 = y1 = -1e9
        for pidx, pnum in net_mems[n_idx]:
            pxy = models[pidx].states[pst[pidx]][5]
            dx, dy = pxy.get(pnum, (0.0, 0.0))
            vx = px[pidx] + dx
            vy = py[pidx] + dy
            if vx < x0:
                x0 = vx
            if vx > x1:
                x1 = vx
            if vy < y0:
                y0 = vy
            if vy > y1:
                y1 = vy
        return nw * ((x1 - x0) + (y1 - y0)), x0, x1

    total_hpwl = 0.0
    for n_idx in range(n_nets):
        hp, nx0, nx1 = _eval_net(n_idx)
        net_hpwl[n_idx] = hp
        net_x0[n_idx] = nx0
        net_x1[n_idx] = nx1
        total_hpwl += hp

    def _eval_congestion() -> float:
        # Track vertical blockage from large parts (J3, K1, U1, >4 pin ICs) & crossing signal nets per x slice
        net_cnt = [0] * n_slices
        blk_h = [0.0] * n_slices
        inv_sw = 1.0 / slice_w
        for n_idx in range(n_nets):
            b0 = int((net_x0[n_idx] - EDGE_CLEARANCE) * inv_sw)
            b1 = int((net_x1[n_idx] - EDGE_CLEARANCE) * inv_sw)
            if b0 < 0:
                b0 = 0
            if b1 >= n_slices:
                b1 = n_slices - 1
            for b in range(b0, b1 + 1):
                net_cnt[b] += 1
        for i in range(m):
            if models[i].npins >= 4 or models[i].is_j3:
                rb = praw[i]
                b0 = int((rb[0] - EDGE_CLEARANCE) * inv_sw)
                b1 = int((rb[2] - EDGE_CLEARANCE) * inv_sw)
                bh = (rb[3] - rb[1]) * (0.45 if two_sided else 0.85)
                if b0 < 0:
                    b0 = 0
                if b1 >= n_slices:
                    b1 = n_slices - 1
                for b in range(b0, b1 + 1):
                    blk_h[b] += bh
        pen = 0.0
        # Available vertical routing track capacity per slice scaled against net crossings
        track_pitch = 0.28 if spec.pofv else (0.38 if two_sided else 0.52)
        for b in range(n_slices):
            free_h = max(1.0, (board_w - 0.6) - min(board_w - 1.5, blk_h[b]))
            cap = free_h / track_pitch * (2.2 if spec.pofv else (1.5 if two_sided else 1.0))
            excess = net_cnt[b] - cap
            if excess > 0.0:
                pen += excess * excess
        return pen

    total_cong = _eval_congestion()

    # Best state seen across legal phase (minimizing full surrogate objective, not just HPWL)
    best_legal_obj = 1e18
    best_legal_snap: tuple[list[float], list[float], list[int]] | None = None
    best_any_e = 1e18
    best_any_snap: tuple[list[float], list[float], list[int]] | None = None

    t0 = 2.0 if used_mode == "warm" else (10.0 if used_mode == "cluster" else 18.0)
    t1 = 0.05
    log_tr = math.log(t1 / t0)
    w_ovl_start = 400.0 if used_mode == "warm" else (40.0 if used_mode == "cluster" else 12.0)
    w_hpwl = 1.0
    w_cong = 0.12
    w_esc_base = (0.45 if four_layer else 0.40) * esc_scale

    # Index helper lists for swaps (exclude J3/J_PROG and FIDs from circuit swaps)
    non_j3_indices = [i for i in range(m) if i != th_idx and not models[i].is_fid]
    rot_indices = [i for i in non_j3_indices if len(models[i].states) > 1]
    side_indices = [i for i in range(m) if i != th_idx and two_sided and len(models[i].states) > 1] if two_sided else []

    for step in range(steps):
        frac = step / max(1, steps - 1)
        temp = t0 * math.exp(log_tr * frac)
        # Overlap ramps smoothly from soft tunneling -> strict hard penalty
        w_ovl = w_ovl_start + 4200.0 * (frac ** 2.2)
        w_esc = w_esc_base * (0.4 + 0.6 * frac)

        legal_obj = w_hpwl * total_hpwl + w_cong * total_cong + w_esc_base * total_esc
        cur_e = w_ovl * total_ovl + w_hpwl * total_hpwl + w_cong * total_cong + w_esc * total_esc
        if total_ovl <= 1e-6 and legal_obj < best_legal_obj:
            best_legal_obj = legal_obj
            best_legal_snap = (list(px), list(py), list(pst))
        if frac > 0.65 and cur_e < best_any_e:
            best_any_e = cur_e
            best_any_snap = (list(px), list(py), list(pst))

        r_op = rng.random()
        # Move type selection: 62% translate, 14% rotate/flip, 12% net-centroid pull, 12% 2-part swap
        if r_op < 0.88 or len(non_j3_indices) < 2:
            i = rng.randrange(m)
            pm = models[i]
            old_x, old_y, old_st = px[i], py[i], pst[i]
            old_sidx, old_raw, old_gap, old_esc = pside[i], praw[i], pgap[i], pesc[i]
            old_j3_th = pj3_th if pm.is_th_mov else []

            new_st = old_st
            x0, x1, y0, y1 = state_bounds[i][new_st]
            if r_op < 0.62:
                # Translate step scaled by temperature
                scale = 0.25 + 6.5 * (1.0 - frac)
                nx = old_x + rng.uniform(-scale, scale)
                ny = old_y if pm.is_j3 else (old_y + rng.uniform(-scale * 0.6, scale * 0.6))
                if nx < x0:
                    nx = x0
                elif nx > x1:
                    nx = x1
                if ny < y0:
                    ny = y0
                elif ny > y1:
                    ny = y1
            elif r_op < 0.76:
                # Rotate or flip side
                if pm.is_j3 or len(pm.states) <= 1:
                    nx = old_x + rng.uniform(-1.5, 1.5)
                    ny = old_y
                else:
                    if side_indices and rng.random() < 0.45:
                        # Prefer toggling side while keeping rotation close
                        cur_rot = pm.states[old_st][0]
                        cur_sidx = old_sidx
                        cands = [si for si, st in enumerate(pm.states) if st[1] != cur_sidx and st[0] == cur_rot]
                        new_st = rng.choice(cands) if cands else rng.randrange(len(pm.states))
                    else:
                        new_st = rng.randrange(len(pm.states))
                    x0, x1, y0, y1 = state_bounds[i][new_st]
                    nx = min(x1, max(x0, old_x))
                    ny = min(y1, max(y0, old_y))
            else:
                # Net-centroid pull toward connected neighbor pins
                inet = part_nets[i]
                if inet:
                    sx = sy = cnt = 0.0
                    for n_idx in inet:
                        fbox = net_fix_bbox[n_idx]
                        if fbox is not None:
                            sx += 0.5 * (fbox[0] + fbox[2])
                            sy += 0.5 * (fbox[1] + fbox[3])
                            cnt += 1.0
                        for pidx, _pnum in net_mems[n_idx]:
                            if pidx != i:
                                sx += px[pidx]
                                sy += py[pidx]
                                cnt += 1.0
                    if cnt > 0.0:
                        tx = sx / cnt + rng.uniform(-1.2, 1.2)
                        ty = sy / cnt + rng.uniform(-1.0, 1.0)
                        nx = min(x1, max(x0, tx))
                        ny = old_y if pm.is_j3 else min(y1, max(y0, ty))
                    else:
                        nx = rng.uniform(x0, x1)
                        ny = old_y if pm.is_j3 else rng.uniform(y0, y1)
                else:
                    nx = rng.uniform(x0, x1)
                    ny = old_y if pm.is_j3 else rng.uniform(y0, y1)

            if nx < x0:
                nx = x0
            elif nx > x1:
                nx = x1
            if ny < y0:
                ny = y0
            elif ny > y1:
                ny = y1

            new_sidx, new_raw, new_gap, new_esc, new_j3_th = _compute_part_boxes(i, nx, ny, new_st)
            old_j3_smd = pj3_smd
            new_j3_smd = (
                (j3_smd_local[0] + nx, j3_smd_local[1] + ny, j3_smd_local[2] + nx, j3_smd_local[3] + ny)
                if (pm.is_j3 and j3_smd_local is not None) else old_j3_smd
            )

            # Old & new overlap + escape contribution of part i (inlined for speed)
            o_ovl, o_esc = _fixed_ovl_and_esc_for(i, old_x, old_y, old_sidx, old_raw, old_gap, old_esc, old_j3_th)
            n_ovl, n_esc = _fixed_ovl_and_esc_for(i, nx, ny, new_sidx, new_raw, new_gap, new_esc, new_j3_th)
            ogx0, ogy0, ogx1, ogy1 = old_gap
            ngx0, ngy0, ngx1, ngy1 = new_gap
            orx0, ory0, orx1, ory1 = old_raw
            nrx0, nry0, nrx1, nry1 = new_raw
            i_halo = pm.escape_halo > 0.0
            i_j3 = pm.is_j3
            i_thm = pm.is_th_mov
            i_mic = pm.is_multi_ic
            i_u1 = pm.is_u1
            oex0, oey0, oex1, oey1 = old_esc
            nex0, ney0, nex1, ney1 = new_esc
            for j in range(m):
                if j == i:
                    continue
                sj = pside[j]
                jgx0, jgy0, jgx1, jgy1 = pgap[j]
                jrx0, jry0, jrx1, jry1 = praw[j]
                mj = models[j]
                if old_sidx == sj:
                    ox = (ogx1 if ogx1 < jgx1 else jgx1) - (ogx0 if ogx0 > jgx0 else jgx0)
                    if ox > 1e-6:
                        oy = (ogy1 if ogy1 < jgy1 else jgy1) - (ogy0 if ogy0 > jgy0 else jgy0)
                        if oy > 1e-6:
                            o_ovl += ox * oy
                    if i_halo:
                        ex = (oex1 if oex1 < jrx1 else jrx1) - (oex0 if oex0 > jrx0 else jrx0)
                        if ex > 1e-6:
                            ey = (oey1 if oey1 < jry1 else jry1) - (oey0 if oey0 > jry0 else jry0)
                            if ey > 1e-6:
                                o_esc += ex * ey * 4.0
                    elif mj.escape_halo > 0.0:
                        jex0, jey0, jex1, jey1 = pesc[j]
                        ex = (orx1 if orx1 < jex1 else jex1) - (orx0 if orx0 > jex0 else jex0)
                        if ex > 1e-6:
                            ey = (ory1 if ory1 < jey1 else jey1) - (ory0 if ory0 > jey0 else jey0)
                            if ey > 1e-6:
                                o_esc += ex * ey * 4.0
                elif i_mic and mj.is_multi_ic:
                    o_esc += _rect_ovl_area(old_raw, praw[j]) * 2.5
                if new_sidx == sj:
                    nx_ = (ngx1 if ngx1 < jgx1 else jgx1) - (ngx0 if ngx0 > jgx0 else jgx0)
                    if nx_ > 1e-6:
                        ny_ = (ngy1 if ngy1 < jgy1 else jgy1) - (ngy0 if ngy0 > jgy0 else jgy0)
                        if ny_ > 1e-6:
                            n_ovl += nx_ * ny_
                    if i_halo:
                        ex = (nex1 if nex1 < jrx1 else jrx1) - (nex0 if nex0 > jrx0 else jrx0)
                        if ex > 1e-6:
                            ey = (ney1 if ney1 < jry1 else jry1) - (ney0 if ney0 > jry0 else jry0)
                            if ey > 1e-6:
                                n_esc += ex * ey * 4.0
                    elif mj.escape_halo > 0.0:
                        jex0, jey0, jex1, jey1 = pesc[j]
                        ex = (nrx1 if nrx1 < jex1 else jex1) - (nrx0 if nrx0 > jex0 else jex0)
                        if ex > 1e-6:
                            ey = (nry1 if nry1 < jey1 else jey1) - (nry0 if nry0 > jey0 else jey0)
                            if ey > 1e-6:
                                n_esc += ex * ey * 4.0
                elif i_mic and mj.is_multi_ic:
                    n_esc += _rect_ovl_area(new_raw, praw[j]) * 2.5
                if i_thm:
                    for jt in old_j3_th:
                        o_ovl += _rect_ovl_area(jt, praw[j]) * 2.0
                    for jt in new_j3_th:
                        n_ovl += _rect_ovl_area(jt, praw[j]) * 2.0
                    if i_j3 and sj == 1 and mj.is_multi_ic:
                        w_jm = 25.0 if mj.is_u1 else 4.0
                        if old_j3_smd is not None:
                            o_esc += _rect_ovl_area(old_j3_smd, praw[j]) * w_jm
                        if new_j3_smd is not None:
                            n_esc += _rect_ovl_area(new_j3_smd, praw[j]) * w_jm
                elif mj.is_th_mov:
                    for jt in pj3_th:
                        o_ovl += _rect_ovl_area(old_raw, jt) * 2.0
                        n_ovl += _rect_ovl_area(new_raw, jt) * 2.0
                    if mj.is_j3 and pj3_smd is not None and i_mic:
                        w_im = 25.0 if i_u1 else 4.0
                        if old_sidx == 1:
                            o_esc += _rect_ovl_area(old_raw, pj3_smd) * w_im
                        if new_sidx == 1:
                            n_esc += _rect_ovl_area(new_raw, pj3_smd) * w_im

            new_ovl = total_ovl - o_ovl + n_ovl
            new_esc_tot = total_esc - o_esc + n_esc

            # Temporarily commit coords for affected net eval
            px[i], py[i], pst[i], pside[i] = nx, ny, new_st, new_sidx
            praw[i], pgap[i], pesc[i] = new_raw, new_gap, new_esc
            if pm.is_th_mov:
                pj3_th = new_j3_th
            if pm.is_j3:
                pj3_smd = new_j3_smd

            inet = part_nets[i]
            saved_nets = []
            d_hpwl = 0.0
            for n_idx in inet:
                saved_nets.append((n_idx, net_hpwl[n_idx], net_x0[n_idx], net_x1[n_idx]))
                nhp, nx0, nx1 = _eval_net(n_idx)
                d_hpwl += nhp - net_hpwl[n_idx]
                net_hpwl[n_idx] = nhp
                net_x0[n_idx] = nx0
                net_x1[n_idx] = nx1

            new_hpwl = total_hpwl + d_hpwl
            new_cong = _eval_congestion() if (pm.is_th_mov or pm.npins >= 4 or (step & 3) == 0) else total_cong

            new_e = w_ovl * new_ovl + w_hpwl * new_hpwl + w_cong * new_cong + w_esc * new_esc_tot
            de = new_e - cur_e
            if de <= 0.0 or (de / temp < 40.0 and rng.random() < math.exp(-de / temp)):
                total_ovl = new_ovl
                total_esc = new_esc_tot
                total_hpwl = new_hpwl
                total_cong = new_cong
            else:
                # Rollback
                px[i], py[i], pst[i], pside[i] = old_x, old_y, old_st, old_sidx
                praw[i], pgap[i], pesc[i] = old_raw, old_gap, old_esc
                if pm.is_th_mov:
                    pj3_th = old_j3_th
                if pm.is_j3:
                    pj3_smd = old_j3_smd
                for n_idx, ohp, ox0, ox1 in saved_nets:
                    net_hpwl[n_idx] = ohp
                    net_x0[n_idx] = ox0
                    net_x1[n_idx] = ox1
        else:
            # 2-part swap between two non-J3 movable components
            i, j = rng.sample(non_j3_indices, 2)
            ox_i, oy_i, ost_i, osidx_i = px[i], py[i], pst[i], pside[i]
            oraw_i, ogap_i, oesc_i = praw[i], pgap[i], pesc[i]
            ox_j, oy_j, ost_j, osidx_j = px[j], py[j], pst[j], pside[j]
            oraw_j, ogap_j, oesc_j = praw[j], pgap[j], pesc[j]

            # Match swapped sides if states support target side
            nst_i = ost_i
            if two_sided and osidx_j != osidx_i:
                cands_i = [si for si, st in enumerate(models[i].states) if st[1] == osidx_j]
                if cands_i:
                    nst_i = cands_i[0]
            nst_j = ost_j
            if two_sided and osidx_i != osidx_j:
                cands_j = [si for si, st in enumerate(models[j].states) if st[1] == osidx_i]
                if cands_j:
                    nst_j = cands_j[0]

            bxi0, bxi1, byi0, byi1 = state_bounds[i][nst_i]
            bxj0, bxj1, byj0, byj1 = state_bounds[j][nst_j]
            nx_i = min(bxi1, max(bxi0, ox_j))
            ny_i = min(byi1, max(byi0, oy_j))
            nx_j = min(bxj1, max(bxj0, ox_i))
            ny_j = min(byj1, max(byj0, oy_i))

            nsidx_i, nraw_i, ngap_i, nesc_i, _ = _compute_part_boxes(i, nx_i, ny_i, nst_i)
            nsidx_j, nraw_j, ngap_j, nesc_j, _ = _compute_part_boxes(j, nx_j, ny_j, nst_j)

            # Old contribution of {i, j}
            o_ovl, o_esc = _fixed_ovl_and_esc_for(i, ox_i, oy_i, osidx_i, oraw_i, ogap_i, oesc_i, [])
            fo_j, fe_j = _fixed_ovl_and_esc_for(j, ox_j, oy_j, osidx_j, oraw_j, ogap_j, oesc_j, [])
            o_ovl += fo_j
            o_esc += fe_j
            po_ij, pe_ij = _pair_ovl_esc(i, osidx_i, oraw_i, ogap_i, oesc_i, [], None, j)
            o_ovl += po_ij
            o_esc += pe_ij
            for k in range(m):
                if k == i or k == j:
                    continue
                po1, pe1 = _pair_ovl_esc(i, osidx_i, oraw_i, ogap_i, oesc_i, [], None, k)
                po2, pe2 = _pair_ovl_esc(j, osidx_j, oraw_j, ogap_j, oesc_j, [], None, k)
                o_ovl += po1 + po2
                o_esc += pe1 + pe2

            px[i], py[i], pst[i], pside[i] = nx_i, ny_i, nst_i, nsidx_i
            praw[i], pgap[i], pesc[i] = nraw_i, ngap_i, nesc_i
            px[j], py[j], pst[j], pside[j] = nx_j, ny_j, nst_j, nsidx_j
            praw[j], pgap[j], pesc[j] = nraw_j, ngap_j, nesc_j

            n_ovl, n_esc = _fixed_ovl_and_esc_for(i, nx_i, ny_i, nsidx_i, nraw_i, ngap_i, nesc_i, [])
            fn_j, fen_j = _fixed_ovl_and_esc_for(j, nx_j, ny_j, nsidx_j, nraw_j, ngap_j, nesc_j, [])
            n_ovl += fn_j
            n_esc += fen_j
            pn_ij, pen_ij = _pair_ovl_esc(i, nsidx_i, nraw_i, ngap_i, nesc_i, [], None, j)
            n_ovl += pn_ij
            n_esc += pen_ij
            for k in range(m):
                if k == i or k == j:
                    continue
                pn1, pen1 = _pair_ovl_esc(i, nsidx_i, nraw_i, ngap_i, nesc_i, [], None, k)
                pn2, pen2 = _pair_ovl_esc(j, nsidx_j, nraw_j, ngap_j, nesc_j, [], None, k)
                n_ovl += pn1 + pn2
                n_esc += pen1 + pen2

            new_ovl = total_ovl - o_ovl + n_ovl
            new_esc_tot = total_esc - o_esc + n_esc

            affected = set(part_nets[i]) | set(part_nets[j])
            saved_nets = []
            d_hpwl = 0.0
            for n_idx in affected:
                saved_nets.append((n_idx, net_hpwl[n_idx], net_x0[n_idx], net_x1[n_idx]))
                nhp, nx0, nx1 = _eval_net(n_idx)
                d_hpwl += nhp - net_hpwl[n_idx]
                net_hpwl[n_idx] = nhp
                net_x0[n_idx] = nx0
                net_x1[n_idx] = nx1

            new_hpwl = total_hpwl + d_hpwl
            new_cong = _eval_congestion() if (models[i].npins >= 4 or models[j].npins >= 4 or (step & 3) == 0) else total_cong

            new_e = w_ovl * new_ovl + w_hpwl * new_hpwl + w_cong * new_cong + w_esc * new_esc_tot
            de = new_e - cur_e
            if de <= 0.0 or (de / temp < 40.0 and rng.random() < math.exp(-de / temp)):
                total_ovl = new_ovl
                total_esc = new_esc_tot
                total_hpwl = new_hpwl
                total_cong = new_cong
            else:
                px[i], py[i], pst[i], pside[i] = ox_i, oy_i, ost_i, osidx_i
                praw[i], pgap[i], pesc[i] = oraw_i, ogap_i, oesc_i
                px[j], py[j], pst[j], pside[j] = ox_j, oy_j, ost_j, osidx_j
                praw[j], pgap[j], pesc[j] = oraw_j, ogap_j, oesc_j
                for n_idx, ohp, ox0, ox1 in saved_nets:
                    net_hpwl[n_idx] = ohp
                    net_x0[n_idx] = ox0
                    net_x1[n_idx] = ox1

    # Pick best legal snapshot if found, otherwise best penalized snapshot for greedy legalization
    if best_legal_snap is not None:
        px, py, pst = best_legal_snap
    elif best_any_snap is not None:
        px, py, pst = best_any_snap

    # Snap coordinates to 0.05 mm grid
    for i in range(m):
        x0, x1, y0, y1 = state_bounds[i][pst[i]]
        px[i] = round(min(x1, max(x0, round(px[i] * 20.0) / 20.0)), 3)
        py[i] = round(min(y1, max(y0, round(py[i] * 20.0) / 20.0)), 3)
        sidx, raw_b, gap_b, esc_b, th_b = _compute_part_boxes(i, px[i], py[i], pst[i])
        pside[i], praw[i], pgap[i], pesc[i] = sidx, raw_b, gap_b, esc_b
        if models[i].is_th_mov:
            pj3_th = th_b

    # Recompute metrics & run greedy spiral overlap resolution if needed
    def _part_has_conflict(
        idx: int, cand_st: int, cx: float, cy: float, active_set: set[int], relax_halo: bool = False
    ) -> bool:
        sidx, raw_b, gap_b, _esc_b, th_b = _compute_part_boxes(idx, cx, cy, cand_st)
        chk_gap_b = _shift_box(raw_b, 0.0, 0.0, half_gap) if relax_halo else gap_b
        pm = models[idx]
        if sidx == 0:
            for jb in j12_gap_f:
                if _boxes_overlap(chk_gap_b, jb):
                    return True
            for pb in j12_pad_f:
                if _boxes_overlap(raw_b, pb):
                    return True
        else:
            for jb in j12_gap_b:
                if _boxes_overlap(chk_gap_b, jb):
                    return True
            if four_layer:
                for bk in b_keep4l:
                    if _boxes_overlap(raw_b, bk):
                        return True
            if pm.is_multi_ic:
                for cb in b_ic_corners:
                    if _boxes_overlap(raw_b, cb):
                        return True
        if pm.is_th_mov:
            for jt in th_b:
                for kb in thru_both:
                    if _boxes_overlap(jt, kb):
                        return True
        else:
            for kb in thru_both:
                if _boxes_overlap(raw_b, kb):
                    return True
            if th_idx in active_set:
                for jt in pj3_th:
                    if _boxes_overlap(raw_b, jt):
                        return True
        if pm.ref not in pinned_set:
            for kb in extra_keepouts:
                if _boxes_overlap(chk_gap_b, kb):
                    return True
        for oidx in active_set:
            if oidx == idx:
                continue
            if sidx == pside[oidx]:
                other_box = _shift_box(praw[oidx], 0.0, 0.0, half_gap) if relax_halo else pgap[oidx]
                if _boxes_overlap(chk_gap_b, other_box):
                    return True
            if pm.is_th_mov:
                for jt in th_b:
                    if _boxes_overlap(jt, praw[oidx]):
                        return True
        return False

    # Commit pinned parts, J3/J_PROG, macros, FID1..FID3, then small 2-pin passives last so tiny passives never starve anchors/fiducials
    order = sorted(
        range(m),
        key=lambda idx: (
            -1 if models[idx].ref in pinned_set else (0 if models[idx].is_th_mov else (1 if models[idx].npins >= 4 else (2 if models[idx].is_fid else 3))),
            -(praw[idx][2] - praw[idx][0]) * (praw[idx][3] - praw[idx][1]),
        ),
    )
    committed: set[int] = set()
    legal_fail = ""

    for idx in order:
        if not _part_has_conflict(idx, pst[idx], px[idx], py[idx], committed):
            committed.add(idx)
            continue
        pm = models[idx]
        cur_x, cur_y, cur_st = px[idx], py[idx], pst[idx]
        resolved = False
        # Spiral offsets around SA target position (preferred orientation first, then all allowed states)
        st_try_order = [cur_st] + [si for si in range(len(pm.states)) if si != cur_st]
        spiral_dxy = [(0.0, 0.0)]
        for ring in range(1, 24):
            d = ring * 0.25
            for dx in (-d, 0.0, d):
                for dy in (-d, 0.0, d):
                    if dx != 0.0 or dy != 0.0:
                        spiral_dxy.append((dx, dy))
        for st_cand in st_try_order:
            bx0, bx1, by0, by1 = state_bounds[idx][st_cand]
            for dx, dy in spiral_dxy:
                tx = round(min(bx1, max(bx0, cur_x + dx)), 3)
                ty = round(min(by1, max(by0, cur_y + dy)), 3) if not pm.is_j3 else by0
                if not _part_has_conflict(idx, st_cand, tx, ty, committed):
                    px[idx], py[idx], pst[idx] = tx, ty, st_cand
                    sidx, raw_b, gap_b, esc_b, th_b = _compute_part_boxes(idx, tx, ty, st_cand)
                    pside[idx], praw[idx], pgap[idx], pesc[idx] = sidx, raw_b, gap_b, esc_b
                    if pm.is_th_mov:
                        pj3_th = th_b
                    resolved = True
                    break
            if resolved:
                break
        if not resolved:
            # Global fallback grid search: first enforce hard_halo, then relax to strict base_gap if needed
            gstep = 0.20 if (pm.is_fid or pm.is_th_mov) else 0.35
            for relax_h, step_try in ((False, gstep), (True, 0.25)):
                for st_cand in st_try_order:
                    bx0, bx1, by0, by1 = state_bounds[idx][st_cand]
                    gxs = [round(bx0 + k * step_try, 3) for k in range(max(1, int((bx1 - bx0) / step_try) + 1))]
                    gys = [by0] if pm.is_j3 else [round(by0 + k * step_try, 3) for k in range(max(1, int((by1 - by0) / step_try) + 1))]
                    gpts = sorted(((gx, gy) for gx in gxs for gy in gys), key=lambda xy: abs(xy[0] - cur_x) + abs(xy[1] - cur_y))
                    for tx, ty in gpts:
                        if not _part_has_conflict(idx, st_cand, tx, ty, committed, relax_halo=relax_h):
                            px[idx], py[idx], pst[idx] = tx, ty, st_cand
                            sidx, raw_b, gap_b, esc_b, th_b = _compute_part_boxes(idx, tx, ty, st_cand)
                            if relax_h:
                                gap_b = _shift_box(raw_b, 0.0, 0.0, half_gap)
                            pside[idx], praw[idx], pgap[idx], pesc[idx] = sidx, raw_b, gap_b, esc_b
                            if pm.is_th_mov:
                                pj3_th = th_b
                            resolved = True
                            break
                    if resolved:
                        break
                if resolved:
                    break
        if not resolved:
            legal_fail = f"cannot legalize {pm.ref}"
            break
        committed.add(idx)

    # Final HPWL, congestion & escape penalty after legalization
    if j3_idx >= 0 and j3_smd_local is not None:
        pj3_smd = (
            j3_smd_local[0] + px[j3_idx],
            j3_smd_local[1] + py[j3_idx],
            j3_smd_local[2] + px[j3_idx],
            j3_smd_local[3] + py[j3_idx],
        )
    final_hpwl = 0.0
    for n_idx in range(n_nets):
        hp, nx0, nx1 = _eval_net(n_idx)
        net_hpwl[n_idx] = hp
        net_x0[n_idx] = nx0
        net_x1[n_idx] = nx1
        final_hpwl += hp
    final_cong = _eval_congestion()
    final_esc = 0.0
    for i in range(m):
        ti = pj3_th if i == th_idx else []
        si_smd = pj3_smd if i == j3_idx else None
        _fo, fe = _fixed_ovl_and_esc_for(i, px[i], py[i], pside[i], praw[i], pgap[i], pesc[i], ti)
        final_esc += fe
        for j in range(i + 1, m):
            _po, pe = _pair_ovl_esc(i, pside[i], praw[i], pgap[i], pesc[i], ti, si_smd, j)
            final_esc += pe

    if legal_fail:
        dt = time.monotonic() - t_start_wall
        return (
            packer.PlacementResult(False, {}, {}, legal_fail, 0.0, board_l, board_w),
            SAMetrics(variant_name, board_l, board_w, seed, steps, dt, round(steps / max(1e-6, dt), 1), False, legal_fail, round(final_hpwl, 2), round(final_cong, 2), round(final_esc, 2), round(w_hpwl * final_hpwl + w_cong * final_cong + w_esc_base * final_esc, 2), 0.0),
        )

    place_dict: dict[str, tuple[float, float, float, str]] = {
        k: v for k, v in fenv.fixed_place.items() if not k.startswith("FID")
    }
    fiducials: dict[str, tuple[float, float, str]] = {
        k: (v[0], v[1], v[3]) for k, v in fenv.fixed_place.items() if k.startswith("FID")
    }
    for i, pm in enumerate(models):
        rot, _sidx, sname, _cr, _th, _pxy = pm.states[pst[i]]
        if pm.is_fid:
            fiducials[pm.ref] = (px[i], py[i], sname)
        else:
            place_dict[pm.ref] = (px[i], py[i], float(rot), sname)

    # Place TP1..TP13 using exact collision rules on fine 0.25mm grid
    occupied_gap: dict[str, list[tuple[float, float, float, float]]] = {
        "F": list(j12_gap_f),
        "B": [],
    }
    for i in range(m):
        occupied_gap["F" if pside[i] == 0 else "B"].append(pgap[i])

    def _aux_fits(lib: str, name: str, x: float, y: float, side: str) -> tuple[bool, tuple[float, float, float, float]]:
        crtyd, _, _, _ = footprint_geom(lib, name, 0.0, side)
        raw_b = _shift_box(crtyd, x, y, 0.0)
        gap_b = _shift_box(crtyd, x, y, half_gap)
        if (
            raw_b[0] < EDGE_CLEARANCE
            or raw_b[2] > board_l - EDGE_CLEARANCE
            or raw_b[1] < EDGE_CLEARANCE
            or raw_b[3] > board_w - EDGE_CLEARANCE
        ):
            return False, gap_b
        for kb in thru_both + pj3_th:
            if _boxes_overlap(raw_b, kb):
                return False, gap_b
        for kb in extra_keepouts:
            if _boxes_overlap(gap_b, kb):
                return False, gap_b
        for kb in fenv.tp_keepouts:
            if _boxes_overlap(gap_b, kb):
                return False, gap_b
        if side == "F":
            for pb in j12_pad_f:
                if _boxes_overlap(raw_b, pb):
                    return False, gap_b
        elif four_layer:
            for bk in b_keep4l:
                if _boxes_overlap(raw_b, bk):
                    return False, gap_b
        for ob in occupied_gap[side]:
            if _boxes_overlap(gap_b, ob):
                return False, gap_b
        return True, gap_b

    mid_x0 = max(EDGE_CLEARANCE + 0.5, 1.5)
    mid_x1 = min(board_l - EDGE_CLEARANCE - 0.5, board_l - 1.5)
    xs_aux = [round(mid_x0 + k * 0.25, 3) for k in range(max(1, int((mid_x1 - mid_x0) / 0.25) + 1))]
    ys_aux = [round(EDGE_CLEARANCE + 0.35 + k * 0.25, 3) for k in range(max(1, int((board_w - 2.0 * EDGE_CLEARANCE - 0.70) / 0.25) + 1))]
    pts_aux = [(x, y) for x in xs_aux for y in ys_aux]

    if not legal_fail:
        # Place test pads TP1..TP13 near their net's placed components
        tp_side_order = ("B",) if spec.sides == "F" else ("B", "F")
        tp_cands = [xy for xy in pts_aux if 2.6 <= xy[1] <= board_w - 1.2]
        for tp in design.tp_refs:
            _v, tlib, tname = design.components[tp][:3]
            # Find net centroid of neighbors for tp
            nbrs = []
            for nname, members in design.nets.items():
                if nname in PLANE_NETS:
                    continue
                if any(m_r == tp for m_r, _ in members):
                    for m_r, _ in members:
                        if m_r != tp and m_r in place_dict and m_r not in ("J1", "J2"):
                            nbrs.append(m_r)
            if nbrs:
                tx = sum(place_dict[n][0] for n in nbrs) / len(nbrs)
                ty = sum(place_dict[n][1] for n in nbrs) / len(nbrs)
            else:
                tx, ty = board_l * 0.5, board_w * 0.5
            sorted_tp = sorted(tp_cands, key=lambda xy: math.hypot(xy[0] - tx, xy[1] - ty))
            tp_ok = False
            for ts in tp_side_order:
                for x, y in sorted_tp:
                    ok_t, gb_t = _aux_fits(tlib, tname, x, y, ts)
                    if ok_t:
                        occupied_gap[ts].append(gb_t)
                        place_dict[tp] = (x, y, 0.0, ts)
                        tp_ok = True
                        break
                if tp_ok:
                    break
            if not tp_ok:
                legal_fail = f"cannot fit {tp}"
                break

    used_area = sum((b[2] - b[0]) * (b[3] - b[1]) for b in fenv.j12_raw_f)
    for i in range(m):
        rb = praw[i]
        used_area += (rb[2] - rb[0]) * (rb[3] - rb[1])
    total_area = board_l * board_w * (2.0 if two_sided else 1.0)
    util = round(used_area / total_area, 3)

    pl = packer.PlacementResult(
        ok=not bool(legal_fail),
        place=place_dict if not legal_fail else {},
        fiducials=fiducials if not legal_fail else {},
        fail_reason=legal_fail,
        utilization=util if not legal_fail else 0.0,
        board_l=board_l,
        board_w=board_w,
    )
    if pl.ok:
        strict_errs = verify_placement_legal(
            design,
            pl,
            board_l,
            board_w,
            check_tp_fid=True,
            pinned_parts=pinned_parts,
            extra_keepouts=extra_keepouts,
            tp_keepouts=tp_keepouts,
        )
        if strict_errs:
            pl = packer.PlacementResult(False, {}, {}, "; ".join(strict_errs[:3]), 0.0, board_l, board_w)

    dt = time.monotonic() - t_start_wall
    metrics = SAMetrics(
        variant=variant_name,
        board_l=board_l,
        board_w=board_w,
        seed=seed,
        steps=steps,
        elapsed_s=round(dt, 3),
        moves_per_sec=round(steps / max(1e-6, dt), 1),
        legal_ok=pl.ok,
        fail_reason=pl.fail_reason,
        hpwl=round(final_hpwl, 2),
        congestion=round(final_cong, 2),
        escape_pen=round(final_esc, 2),
        energy=round(w_hpwl * final_hpwl + w_cong * final_cong + w_esc_base * final_esc, 2),
        utilization=pl.utilization,
    )
    return pl, metrics


def _sa_worker(args: tuple[str, float, float, int, int, float, float, str]) -> tuple[packer.PlacementResult, SAMetrics]:
    return run_sa_single(*args)


def _oracle_worker(args: tuple[str, float, float, int, int, int, packer.PlacementResult, int, Path | None, int | None]) -> tuple[int, Any]:
    import oracle

    vname, board_l, board_w, passes, timeout, threads, pl, cand_idx, cand_out, max_att = args
    res = oracle.evaluate(
        vname,
        board_l,
        board_w,
        out_dir=cand_out,
        passes=passes,
        timeout=timeout,
        threads=threads,
        place_res=pl,
        max_attempts=max_att,
    )
    return cand_idx, asdict(res)


def _topo_sig(pl: packer.PlacementResult) -> tuple[float, ...]:
    vals: list[float] = []
    for ref in ("U1", "J3", "K1"):
        if ref in pl.place:
            x, y, rot, s = pl.place[ref]
            vals.extend((x, y, rot / 30.0, 0.0 if s == "F" else 10.0))
    return tuple(vals)


def _select_diverse(
    cands: list[tuple[packer.PlacementResult, SAMetrics]], top_k: int, min_dist: float = 3.0
) -> list[tuple[packer.PlacementResult, SAMetrics]]:
    ordered = sorted(cands, key=lambda c: c[1].energy)
    chosen: list[tuple[packer.PlacementResult, SAMetrics]] = []
    chosen_sigs: list[tuple[float, ...]] = []
    for cand in ordered:
        sig = _topo_sig(cand[0])
        if all(math.dist(sig, cs) >= min_dist for cs in chosen_sigs if len(cs) == len(sig)):
            chosen.append(cand)
            chosen_sigs.append(sig)
            if len(chosen) >= top_k:
                break
    # Backfill if strict diversity didn't fill top_k
    if len(chosen) < top_k:
        used_seeds = {c[1].seed for c in chosen}
        for cand in ordered:
            if cand[1].seed not in used_seeds:
                chosen.append(cand)
                used_seeds.add(cand[1].seed)
                if len(chosen) >= top_k:
                    break
    return chosen


def search_length(
    variant_name: str,
    board_l: float,
    board_w: float,
    restarts: int = 24,
    steps: int = 20000,
    top_k: int = 8,
    workers: int = 12,
    out_dir: Path | None = None,
    fast_passes: int = 10,
    fast_timeout: int = 90,
    full_passes: int = 20,
    full_timeout: int = 140,
) -> dict[str, Any]:
    """Two-tier SA + parallel fast-fail Oracle funnel at a fixed ``(board_l, board_w)``."""
    import oracle

    t_all = time.monotonic()
    mode_cycle = ("warm", "cluster", "random")
    param_cycle = ((1.0, 1.0), (1.0, 0.8), (1.5, 1.15))
    sa_tasks = [
        (
            variant_name,
            board_l,
            board_w,
            1000 + r,
            steps,
            *param_cycle[(r // 3) % len(param_cycle)],
            mode_cycle[r % len(mode_cycle)],
        )
        for r in range(restarts)
    ]

    sa_results: list[tuple[packer.PlacementResult, SAMetrics]] = []
    ctx = mp.get_context("spawn")
    with ProcessPoolExecutor(max_workers=min(workers, max(1, restarts)), mp_context=ctx) as pool:
        for res in pool.map(_sa_worker, sa_tasks):
            sa_results.append(res)

    t_sa = round(time.monotonic() - t_all, 2)
    legal = [r for r in sa_results if r[0].ok]
    avg_mps = round(sum(r[1].moves_per_sec for r in sa_results) / max(1, len(sa_results)), 1)

    if not legal:
        reasons = {}
        for _, met in sa_results:
            reasons[met.fail_reason] = reasons.get(met.fail_reason, 0) + 1
        return {
            "status": "FAIL_PLACE",
            "variant": variant_name,
            "board_l": board_l,
            "board_w": board_w,
            "restarts": restarts,
            "legal_count": 0,
            "avg_moves_per_sec": avg_mps,
            "sa_time_s": t_sa,
            "fail_reasons": reasons,
            "total_time_s": round(time.monotonic() - t_all, 2),
        }

    diverse = _select_diverse(legal, top_k=top_k)

    # Tier 2a: parallel fast-fail Oracle screen (<= 8 concurrent Freerouting instances)
    screen_workers = min(8, len(diverse), max(1, workers))
    final_res: dict[str, Any] | None = None
    final_met: SAMetrics | None = None
    best_fail_res: dict[str, Any] | None = None
    screen_outs: list[tuple[int, dict[str, Any]]] = []

    with tempfile.TemporaryDirectory(prefix=f"sa_screen_{variant_name}_") as td:
        screen_tmp = Path(td)
        screen_tasks = [
            (variant_name, board_l, board_w, fast_passes, fast_timeout, 1, pl, idx, screen_tmp / f"cand_{idx}", 1)
            for idx, (pl, _met) in enumerate(diverse)
        ]
        with ProcessPoolExecutor(max_workers=screen_workers, mp_context=ctx) as pool:
            futs = [pool.submit(_oracle_worker, t) for t in screen_tasks]
            for fut in as_completed(futs):
                cand_res = fut.result()
                screen_outs.append(cand_res)
                if cand_res[1]["status"] == "PASS":
                    for f in futs:
                        f.cancel()
                    break

        # Rank candidates: PASS first, then FAIL_DRC with fewest violations, then real FAIL_ROUTE
        def _screen_rank(item: tuple[int, dict[str, Any]]) -> tuple[int, int, float]:
            c_idx, r = item
            st = r["status"]
            if st == "PASS":
                return (0, 0, diverse[c_idx][1].energy)
            if st == "FAIL_DRC":
                return (1, int(r["drc_violations"]) + int(r["drc_unconnected"]), diverse[c_idx][1].energy)
            if st == "FAIL_ROUTE":
                unr = r["unrouted_nets"]
                has_no_out = any(str(u).startswith("autorouter_no_output") for u in unr)
                return (3 if has_no_out else 2, len(unr), diverse[c_idx][1].energy)
            return (4, 999, diverse[c_idx][1].energy)

        screen_outs.sort(key=_screen_rank)

        # Zero-waste promotion: if Tier 2a already achieved verified PASS, keep that board directly!
        top_cidx, top_scr = screen_outs[0]
        if top_scr["status"] == "PASS":
            final_res = dict(top_scr)
            pl, final_met = diverse[top_cidx]
            if out_dir is not None:
                if out_dir.exists():
                    shutil.rmtree(out_dir)
                shutil.copytree(screen_tmp / f"cand_{top_cidx}", out_dir)
                final_res["board_path"] = str(out_dir / "board.kicad_pcb")
                (out_dir / "result.json").write_text(json.dumps(final_res, indent=2) + "\n", encoding="utf-8")
                save_placement(pl, out_dir / "placement.json")
        else:
            # Promote up to top 2 closest survivors (FAIL_DRC or <=5 real unrouted nets) to full verification
            promote_list = [
                (ci, sr)
                for ci, sr in screen_outs[: min(2, len(screen_outs))]
                if sr["status"] == "FAIL_DRC"
                or (
                    sr["status"] == "FAIL_ROUTE"
                    and len(sr["unrouted_nets"]) <= 5
                    and not any(str(u).startswith("autorouter_no_output") for u in sr["unrouted_nets"])
                )
            ]
            if not promote_list:
                promote_list = screen_outs[:1]
            for cand_idx, _scr in promote_list:
                pl, met = diverse[cand_idx]
                cand_out = out_dir if out_dir is not None else None
                full_r = asdict(
                    oracle.evaluate(
                        variant_name,
                        board_l,
                        board_w,
                        out_dir=cand_out,
                        passes=full_passes,
                        timeout=full_timeout,
                        threads=2,
                        place_res=pl,
                    )
                )
                if full_r["status"] == "PASS":
                    final_res = full_r
                    final_met = met
                    if cand_out is not None:
                        save_placement(pl, cand_out / "placement.json")
                    break
                if cand_out is not None and cand_out.exists():
                    shutil.rmtree(cand_out, ignore_errors=True)
                if best_fail_res is None:
                    best_fail_res = full_r

    chosen_out = final_res or best_fail_res or screen_outs[0][1]
    return {
        "status": chosen_out["status"],
        "variant": variant_name,
        "board_l": board_l,
        "board_w": board_w,
        "restarts": restarts,
        "legal_count": len(legal),
        "screened": len(diverse),
        "avg_moves_per_sec": avg_mps,
        "sa_time_s": t_sa,
        "winner_sa": asdict(final_met) if final_met else None,
        "oracle": chosen_out,
        "screen_summary": [
            {
                "cand": ci,
                "status": sr["status"],
                "drc_viol": sr["drc_violations"],
                "unrouted": len(sr["unrouted_nets"]),
                "hpwl": diverse[ci][1].hpwl,
            }
            for ci, sr in screen_outs
        ],
        "total_time_s": round(time.monotonic() - t_all, 2),
    }


def shrink_variant(
    variant_name: str,
    board_w: float,
    start_length: float,
    min_length: float,
    step_mm: float = 2.0,
    restarts: int = 24,
    steps: int = 20000,
    top_k: int = 8,
    workers: int = 12,
    save_prefix: Path | None = None,
) -> dict[str, Any]:
    """Step length down from ``start_length`` toward ``min_length`` saving shortest winner."""
    history: list[dict[str, Any]] = []
    shortest_pass: dict[str, Any] | None = None
    l_cur = start_length
    consecutive_fail = 0

    with tempfile.TemporaryDirectory(prefix=f"sa_shrink_{variant_name}_") as td:
        tmp_root = Path(td)
        while l_cur >= min_length - 1e-6:
            l_val = round(l_cur, 1)
            cand_dir = tmp_root / f"W{board_w:.1f}_L{l_val:.1f}"
            res = search_length(
                variant_name,
                l_val,
                board_w,
                restarts=restarts,
                steps=steps,
                top_k=top_k,
                workers=workers,
                out_dir=cand_dir,
            )
            history.append(
                {
                    "length": l_val,
                    "status": res["status"],
                    "legal_count": res["legal_count"],
                    "total_time_s": res["total_time_s"],
                }
            )
            print(
                f"[SA {variant_name} W={board_w:.1f} L={l_val:.1f}] status={res['status']} "
                f"legal={res['legal_count']}/{restarts} time={res['total_time_s']}s",
                file=sys.stderr,
                flush=True,
            )
            if res["status"] == "PASS":
                shortest_pass = {"length": l_val, "result": res, "tmp_dir": cand_dir}
                consecutive_fail = 0
            else:
                consecutive_fail += 1
                if consecutive_fail >= 2:
                    break
            l_cur -= step_mm

        if shortest_pass is not None and save_prefix is not None:
            win_l = shortest_pass["length"]
            dest = save_prefix / f"{variant_name}_W{board_w:.1f}_L{win_l:.1f}"
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(shortest_pass["tmp_dir"], dest)
            rj = dest / "result.json"
            if rj.is_file():
                rdata = json.loads(rj.read_text(encoding="utf-8"))
                rdata["board_path"] = str(dest / "board.kicad_pcb")
                rj.write_text(json.dumps(rdata, indent=2) + "\n", encoding="utf-8")
                shortest_pass["result"]["oracle"] = rdata
            shortest_pass["saved_dir"] = str(dest)

    out_summary = {
        "variant": variant_name,
        "board_w": board_w,
        "shortest_pass_length": shortest_pass["length"] if shortest_pass else None,
        "saved_dir": shortest_pass.get("saved_dir") if shortest_pass else None,
        "history": history,
    }
    if shortest_pass:
        out_summary["oracle"] = shortest_pass["result"]["oracle"]
    return out_summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Simulated Annealing PCB placer + two-tier Oracle funnel")
    ap.add_argument("--variant", required=True, choices=sorted(variants.VARIANTS))
    ap.add_argument("--length", type=float, default=None, help="Single board length to evaluate (mm)")
    ap.add_argument("--width", type=float, required=True, help="Board width (mm)")
    ap.add_argument("--shrink", action="store_true", help="Step down from --start-length to --min-length")
    ap.add_argument("--start-length", type=float, default=None)
    ap.add_argument("--min-length", type=float, default=40.0)
    ap.add_argument("--step", type=float, default=2.0)
    ap.add_argument("--restarts", type=int, default=24)
    ap.add_argument("--steps", type=int, default=20000)
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--save-root", type=Path, default=HERE / "results", help="Parent results dir for --shrink")
    ap.add_argument("--sa-only", action="store_true", help="Only benchmark/verify SA placement without Freerouting")
    args = ap.parse_args()

    if args.sa_only:
        if args.length is None:
            raise SystemExit("--length is required with --sa-only")
        pl, met = run_sa_single(args.variant, args.length, args.width, seed=42, steps=args.steps)
        if args.out is not None and pl.ok:
            args.out.mkdir(parents=True, exist_ok=True)
            save_placement(pl, args.out / "placement.json")
        print(json.dumps(asdict(met), indent=2))
        return 0 if pl.ok else 1

    if args.shrink:
        start_l = args.start_length if args.start_length is not None else args.length
        if start_l is None:
            raise SystemExit("--start-length (or --length) is required with --shrink")
        res = shrink_variant(
            args.variant,
            args.width,
            start_l,
            args.min_length,
            step_mm=args.step,
            restarts=args.restarts,
            steps=args.steps,
            top_k=args.top_k,
            workers=args.workers,
            save_prefix=args.save_root,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["shortest_pass_length"] is not None else 1

    if args.length is None:
        raise SystemExit("--length is required unless --shrink is used")
    res = search_length(
        args.variant,
        args.length,
        args.width,
        restarts=args.restarts,
        steps=args.steps,
        top_k=args.top_k,
        workers=args.workers,
        out_dir=args.out,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
