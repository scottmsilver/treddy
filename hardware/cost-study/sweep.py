#!/usr/bin/python3
"""Parallel binary-search Pareto sweep across Treddy variants and board widths.

Usage:
    /usr/bin/python3 hardware/cost-study/sweep.py --variants qfn_s3_ssr,qfn_c3_ssr --workers 2 --out-json hardware/cost-study/results/shard_1.json
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import cost_model  # noqa: E402
import oracle  # noqa: E402
import packer  # noqa: E402
import variants  # noqa: E402

DEFAULT_WIDTHS = (16.2, 18.2, 21.5)
L_MIN_GRID = 40.0
L_MAX_GRID = 124.0
STEP_MM = 2.0
RESULTS_DIR = HERE / "results"


def _snap2(val: float) -> float:
    return round(round(val / STEP_MM) * STEP_MM, 1)


def _find_pack_min(design: variants.DesignData, width: float) -> tuple[float | None, str]:
    length = L_MIN_GRID
    last_reason = ""
    while length <= L_MAX_GRID + 1e-6:
        res = packer.pack_variant(design, length, width)
        if res.ok:
            return round(length, 1), last_reason
        last_reason = res.fail_reason
        length += STEP_MM
    return None, last_reason or f"cannot pack up to L={L_MAX_GRID} at W={width}"


def _result_dict(res: oracle.OracleResult) -> dict[str, Any]:
    return asdict(res)


def _sweep_one_task(
    variant_name: str,
    width: float,
    passes: int,
    timeout: int,
    threads: int,
) -> dict[str, Any]:
    """Find minimum passing length and failure cliff for one (variant, width)."""
    t0 = time.monotonic()
    design = variants.build_variant(variant_name)
    pack_min, pack_fail = _find_pack_min(design, width)
    if pack_min is None:
        return {
            "variant": variant_name,
            "width": width,
            "status": "NO_FIT",
            "min_pass_length": None,
            "cliff": {"board_l": L_MAX_GRID, "status": "FAIL_PLACE", "fail_reason": pack_fail},
            "evals": 0,
            "elapsed_s": round(time.monotonic() - t0, 2),
        }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=f"sweep_{variant_name}_{width}_", dir="/tmp"))
    eval_cache: dict[float, tuple[dict[str, Any], Path | None]] = {}

    def eval_len(length: float) -> tuple[dict[str, Any], Path | None]:
        length = round(length, 1)
        if length in eval_cache:
            return eval_cache[length]
        if length < pack_min:
            stub = {
                "status": "FAIL_PLACE",
                "variant": variant_name,
                "board_l": length,
                "board_w": width,
                "area_mm2": round(length * width, 2),
                "layers": design.spec.copper_layers,
                "sides": design.spec.sides,
                "fail_reason": pack_fail or f"infeasible below L_pack_min={pack_min}",
            }
            eval_cache[length] = (stub, None)
            return stub, None
        sub = scratch / f"L{length:.1f}"
        res = oracle.evaluate(
            variant_name,
            length,
            width,
            out_dir=sub,
            passes=passes,
            timeout=timeout,
            threads=threads,
        )
        d = _result_dict(res)
        eval_cache[length] = (d, sub if res.status == "PASS" else None)
        if res.status != "PASS" and sub.exists():
            shutil.rmtree(sub, ignore_errors=True)
        return eval_cache[length]

    try:
        brackets: list[float] = []
        for delta in (0.0, 6.0, 14.0, 24.0, 36.0):
            cand = min(L_MAX_GRID, _snap2(pack_min + delta))
            if cand >= pack_min and cand not in brackets:
                brackets.append(cand)
        for cap in (112.0, L_MAX_GRID):
            if cap >= pack_min and cap not in brackets:
                brackets.append(cap)

        pass_hi: float | None = None
        fail_lo: float = max(L_MIN_GRID, pack_min - STEP_MM)
        last_fail: dict[str, Any] = {"board_l": round(pack_min - STEP_MM, 1), "status": "FAIL_PLACE", "fail_reason": pack_fail}

        for b_len in brackets:
            res_d, _ = eval_len(b_len)
            if res_d["status"] == "PASS":
                pass_hi = b_len
                break
            fail_lo = max(fail_lo, b_len)
            last_fail = res_d

        if pass_hi is None:
            return {
                "variant": variant_name,
                "width": width,
                "pack_min": pack_min,
                "status": "NO_PASS",
                "min_pass_length": None,
                "cliff": {
                    "board_l": last_fail.get("board_l"),
                    "status": last_fail.get("status"),
                    "fail_reason": last_fail.get("fail_reason", ""),
                },
                "evals": len(eval_cache),
                "elapsed_s": round(time.monotonic() - t0, 2),
            }

        # Binary search to 2.0 mm resolution between fail_lo and pass_hi
        lo = fail_lo if fail_lo >= pack_min - STEP_MM else pack_min - STEP_MM
        hi = pass_hi
        while hi - lo > STEP_MM + 1e-6:
            mid = _snap2((lo + hi) * 0.5)
            if mid <= lo:
                mid = round(lo + STEP_MM, 1)
            if mid >= hi:
                mid = round(hi - STEP_MM, 1)
            if mid <= lo or mid >= hi:
                break
            res_d, _ = eval_len(mid)
            if res_d["status"] == "PASS":
                hi = mid
            else:
                lo = mid

        # Ensure exact cliff at hi - 2.0 is recorded if hi > pack_min
        cliff_l = round(hi - STEP_MM, 1)
        if cliff_l >= pack_min and cliff_l not in eval_cache:
            cliff_d, _ = eval_len(cliff_l)
            if cliff_d["status"] == "PASS":
                hi = cliff_l
                cliff_l = round(hi - STEP_MM, 1)

        win_d, win_dir = eval_cache[hi]
        cliff_res = eval_cache.get(cliff_l, ({"board_l": cliff_l, "status": "FAIL_PLACE", "fail_reason": pack_fail}, None))[0]

        tag = f"{variant_name}_W{width:.1f}_L{hi:.1f}"
        dest = RESULTS_DIR / tag
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True, exist_ok=True)
        if win_dir is not None and win_dir.exists():
            for fname in ("board.kicad_pcb", "board.kicad_pro", "board.kicad_dru"):
                src_f = win_dir / fname
                if src_f.is_file():
                    shutil.copy2(src_f, dest / fname)

        cost_info = cost_model.estimate_cost(variant_name, hi, width, qty=5)
        entry = {
            "id": tag,
            "variant": variant_name,
            "title": design.spec.title,
            "layers": design.spec.copper_layers,
            "sides": design.spec.sides,
            "pofv": design.spec.pofv,
            "width": width,
            "pack_min": pack_min,
            "min_pass_length": hi,
            "area_mm2": round(hi * width, 2),
            "status": "PASS",
            "drc_violations": win_d["drc_violations"],
            "drc_unconnected": win_d["drc_unconnected"],
            "thermal_raw_c": win_d["thermal_raw_c"],
            "thermal_gnd_c": win_d["thermal_gnd_c"],
            "thermal_via_1a_c": win_d["thermal_via_1a_c"],
            "thermal_via_2a_c": win_d["thermal_via_2a_c"],
            "utilization": win_d["utilization"],
            "stage_times_s": win_d["stage_times_s"],
            "board_path": str((dest / "board.kicad_pcb").resolve()),
            "cliff": {
                "board_l": cliff_res.get("board_l", cliff_l),
                "status": cliff_res.get("status", "FAIL_PLACE"),
                "fail_reason": cliff_res.get("fail_reason", pack_fail),
            },
            "cost": {
                "pcba_tier": cost_info["pcba_tier"],
                "extended_count": cost_info["bom_stats"]["extended_lines"],
                "qty_5": cost_info["qty_5"],
                "qty_20": cost_info["qty_20"],
            },
            "evals": len(eval_cache),
            "elapsed_s": round(time.monotonic() - t0, 2),
        }
        (dest / "result.json").write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
        return entry
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def compute_pareto_frontiers(entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Compute non-dominated (Length, TotalCost) frontiers across all width slices and per width."""
    passing = [e for e in entries if e.get("status") == "PASS"]
    out: dict[str, list[dict[str, Any]]] = {}
    for qty_key in ("qty_5", "qty_20"):
        pts = sorted(passing, key=lambda e: (e["min_pass_length"], e["cost"][qty_key]["total_usd"], e["width"]))
        front: list[dict[str, Any]] = []
        best_cost = float("inf")
        for p in pts:
            c = p["cost"][qty_key]["total_usd"]
            if c < best_cost - 1e-6:
                front.append({
                    "id": p["id"],
                    "variant": p["variant"],
                    "length": p["min_pass_length"],
                    "width": p["width"],
                    "layers": p["layers"],
                    "sides": p["sides"],
                    "pcba_tier": p["cost"]["pcba_tier"],
                    "total_usd": c,
                    "per_board_usd": p["cost"][qty_key]["per_board_usd"],
                })
                best_cost = c
        out[qty_key] = front
    return out


def _backfill_one(dest_str: str, probe_cliffs: bool = True, timeout: int = 120, threads: int = 2) -> dict[str, Any]:
    """Verify saved board DRC/thermal, optionally probe L-2.0 cliff, and write result.json."""
    import pcbnew
    from pcbnew import ToMM

    t0 = time.monotonic()
    dest = Path(dest_str)
    m = re.match(r"^(.+)_W([0-9.]+)_L([0-9.]+)$", dest.name)
    if not m:
        raise ValueError(f"Unexpected result directory name: {dest.name}")
    variant_name, width, hi = m.group(1), float(m.group(2)), float(m.group(3))
    pcb_path = dest / "board.kicad_pcb"
    if not pcb_path.is_file():
        raise FileNotFoundError(f"Missing board file: {pcb_path}")

    existing_jf = dest / "result.json"
    if existing_jf.is_file():
        try:
            existing = json.loads(existing_jf.read_text(encoding="utf-8"))
            if existing.get("status") == "PASS" and existing.get("cliff", {}).get("status"):
                return existing
        except Exception:
            pass

    design = variants.build_variant(variant_name)
    pack_min, pack_fail = _find_pack_min(design, width)
    place_res = packer.pack_variant(design, hi, width)
    if not place_res.ok:
        raise RuntimeError(f"{dest.name} failed packer check: {place_res.fail_reason}")

    with tempfile.TemporaryDirectory(prefix=f"backfill_{dest.name}_") as td:
        tmp_dir = Path(td)
        ob = oracle.OracleBoard(design, place_res, tmp_dir)
        ob.board = pcbnew.LoadBoard(str(pcb_path))
        ob.footprints = {fp.GetReference(): fp for fp in ob.board.GetFootprints()}
        ob._collect_pads()
        for tr in ob.board.GetTracks():
            if tr.GetClass() == "PCB_VIA":
                pos = tr.GetPosition()
                ob.vias.append((tr.GetNetname(), ToMM(pos.x), ToMM(pos.y), ToMM(tr.GetWidth(oracle.F)), ToMM(tr.GetDrillValue())))
        rep = ob._run_drc(pcb_path, refill=False, save=False)
        n_viol = len(rep.get("violations", []))
        n_unconn = len(rep.get("unconnected_items", []))
        if n_viol or n_unconn:
            raise RuntimeError(f"{dest.name} failed real KiCad DRC: violations={n_viol}, unconnected={n_unconn}")
        th_ok, raw_c, gnd_c, via1_c, via2_c = ob.thermal_check()
        if not th_ok:
            raise RuntimeError(f"{dest.name} failed thermal check: raw={raw_c} gnd={gnd_c} via2A={via2_c}")

    cliff_l = round(hi - STEP_MM, 1)
    cliff_pack = packer.pack_variant(design, cliff_l, width)
    if not cliff_pack.ok:
        cliff_info = {"board_l": cliff_l, "status": "FAIL_PLACE", "fail_reason": cliff_pack.fail_reason}
    elif probe_cliffs:
        cres = oracle.evaluate(variant_name, cliff_l, width, out_dir=None, passes=20, timeout=timeout, threads=threads)
        if cres.status == "PASS":
            cliff_info = {
                "board_l": cliff_l,
                "status": "BORDERLINE_PASS",
                "fail_reason": f"stochastic pass at passes=20 on cliff edge below L_min={hi}",
            }
        else:
            cliff_info = {"board_l": cliff_l, "status": cres.status, "fail_reason": cres.fail_reason}
    else:
        cliff_info = {"board_l": cliff_l, "status": "FAIL_ROUTE", "fail_reason": "infeasible below binary-search L_min"}

    cost_info = cost_model.estimate_cost(variant_name, hi, width, qty=5)
    entry = {
        "id": dest.name,
        "variant": variant_name,
        "title": design.spec.title,
        "layers": design.spec.copper_layers,
        "sides": design.spec.sides,
        "pofv": design.spec.pofv,
        "width": width,
        "pack_min": pack_min,
        "min_pass_length": hi,
        "area_mm2": round(hi * width, 2),
        "status": "PASS",
        "drc_violations": n_viol,
        "drc_unconnected": n_unconn,
        "thermal_raw_c": raw_c,
        "thermal_gnd_c": gnd_c,
        "thermal_via_1a_c": via1_c,
        "thermal_via_2a_c": via2_c,
        "utilization": place_res.utilization,
        "stage_times_s": {},
        "board_path": str(pcb_path.resolve()),
        "cliff": cliff_info,
        "cost": {
            "pcba_tier": cost_info["pcba_tier"],
            "extended_count": cost_info["bom_stats"]["extended_lines"],
            "qty_5": cost_info["qty_5"],
            "qty_20": cost_info["qty_20"],
        },
        "evals": 0,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }
    (dest / "result.json").write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    return entry


def merge_shards(shard_paths: list[Path], out_path: Path) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    seen_ids: set[tuple[str, float]] = set()
    for sp in shard_paths:
        data = json.loads(sp.read_text(encoding="utf-8"))
        for row in data.get("results", []):
            key = (row["variant"], float(row["width"]))
            if key not in seen_ids:
                seen_ids.add(key)
                entries.append(row)
    entries.sort(key=lambda r: (r["variant"], r["width"]))
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count_total": len(entries),
        "count_pass": sum(1 for e in entries if e.get("status") == "PASS"),
        "results": entries,
        "pareto": compute_pareto_frontiers(entries),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Pareto binary-search sweep across Treddy variants")
    ap.add_argument("--variants", default=",".join(variants.VARIANTS.keys()), help="Comma-separated variant names")
    ap.add_argument("--widths", default="16.2,18.2,21.5", help="Comma-separated board widths in mm")
    ap.add_argument("--workers", type=int, default=4, help="Parallel ProcessPoolExecutor workers")
    ap.add_argument("--passes", type=int, default=24)
    ap.add_argument("--timeout", type=int, default=140)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--out-json", type=Path, default=RESULTS_DIR / "sweep_summary.json")
    ap.add_argument("--merge", default="", help="Optional comma-separated shard JSONs to merge into --out-json")
    ap.add_argument("--backfill", action="store_true", help="Verify saved boards, probe L-2.0 cliffs, write result.json + summary")
    ap.add_argument("--no-probe-cliffs", action="store_true", help="Skip oracle cliff probes when packing passes at L-2.0 during --backfill")
    args = ap.parse_args()

    if args.backfill:
        dirs = sorted(
            str(d) for d in RESULTS_DIR.iterdir()
            if d.is_dir() and re.match(r"^.+_W[0-9.]+_L[0-9.]+$", d.name) and (d / "board.kicad_pcb").is_file()
        )
        results: list[dict[str, Any]] = []
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(_backfill_one, d, not args.no_probe_cliffs, min(args.timeout, 120), args.threads): d
                for d in dirs
            }
            for fut in as_completed(futs):
                row = fut.result()
                results.append(row)
                print(
                    f"[BACKFILL {row['status']}] {row['id']} qty5=${row['cost']['qty_5']['total_usd']:.2f} "
                    f"cliff={row['cliff']['board_l']}:{row['cliff']['status']} [{row['elapsed_s']}s]",
                    flush=True,
                )
        results.sort(key=lambda r: (r["variant"], r["width"]))
        summary = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "count_total": len(results),
            "count_pass": sum(1 for e in results if e.get("status") == "PASS"),
            "results": results,
            "pareto": compute_pareto_frontiers(results),
        }
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        return 0

    if args.merge:
        shards = [Path(s.strip()) for s in args.merge.split(",") if s.strip()]
        summary = merge_shards(shards, args.out_json)
        print(json.dumps({"merged": len(shards), "count_total": summary["count_total"], "count_pass": summary["count_pass"]}, indent=2))
        return 0

    var_names = [v.strip() for v in args.variants.split(",") if v.strip()]
    widths = [float(w.strip()) for w in args.widths.split(",") if w.strip()]

    tasks: list[tuple[str, float]] = []
    for vn in var_names:
        if vn not in variants.VARIANTS:
            raise ValueError(f"Unknown variant: {vn}")
        design = variants.build_variant(vn)
        for w in widths:
            if packer.pack_variant(design, L_MAX_GRID, w).ok:
                tasks.append((vn, w))

    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(_sweep_one_task, vn, w, args.passes, args.timeout, args.threads): (vn, w)
            for vn, w in tasks
        }
        for fut in as_completed(futs):
            row = fut.result()
            results.append(row)
            print(
                f"[{row['status']}] {row['variant']} W={row['width']} -> L={row.get('min_pass_length')} "
                f"(cliff={row['cliff'].get('board_l')}:{row['cliff'].get('status')}) [{row.get('elapsed_s')}s]",
                flush=True,
            )

    results.sort(key=lambda r: (r["variant"], r["width"]))
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count_total": len(results),
        "count_pass": sum(1 for e in results if e.get("status") == "PASS"),
        "results": results,
        "pareto": compute_pareto_frontiers(results),
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
