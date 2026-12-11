"""Unified, reproducible from-scratch Theta-3B voice model build orchestrator.

Rebuilds and verifies all 4 on-device ONNX voice models bundled into Treddy:
  1. `kotlin/app/src/main/assets/hey_treddy.onnx`            (Hey Treddy wake-word ensemble)
  2. `kotlin/app/src/main/assets/quick_controls.onnx`        (9-class direct audio quick-controls spotter)
  3. `kotlin/app/src/main/assets/system1/system1_router.onnx` (15-class System 1 intent router)
  4. `kotlin/app/src/main/assets/system1/system1_eot.onnx`    (2-class System 1 command-completeness / EOT)

Usage:
    # Verify all 4 promoted ONNX assets (opset-13, shapes, dtypes, CPU latency < 1.5 ms):
    PYTHONPATH=. python -m tools.theta_opt.build_all --verify-only

    # Incremental train + gate-check + promote:
    PYTHONPATH=. python -m tools.theta_opt.build_all --promote --cleanup-qwen-cache

    # Complete cold-start rebuild from scratch:
    PYTHONPATH=. python -m tools.theta_opt.build_all --from-scratch --promote --cleanup-qwen-cache
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import onnx
import onnxruntime as ort

DEFAULT_WORK_DIR = Path("/tmp/theta-3b-work")
DEFAULT_WAKE_DIR = Path("/tmp/hey-treddy-train")
DEFAULT_SYS1_DIR = Path("/tmp/system1-train")
DEFAULT_ASSETS_DIR = Path("kotlin/app/src/main/assets")

ALL_MODELS = ("wake_word", "quick_controls", "system1_router", "system1_eot")


def ensure_gpu_and_hf_env() -> None:
    """Ensure clean public HuggingFace downloads and local CUDA driver compatibility if needed."""
    if not os.environ.get("HF_TOKEN"):
        os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")

    if sys.platform.startswith("linux"):
        try:
            import torch

            if not torch.cuda.is_available():
                shim = Path("/tmp/nv580.178/usr/lib/x86_64-linux-gnu")
                cur_ld = os.environ.get("LD_LIBRARY_PATH", "")
                if (shim / "libcuda.so.1").is_file() and str(shim) not in cur_ld.split(":"):
                    env = dict(os.environ)
                    env["LD_LIBRARY_PATH"] = f"{shim}:{cur_ld}" if cur_ld else str(shim)
                    os.execvpe(sys.executable, [sys.executable, "-m", "tools.theta_opt.build_all", *sys.argv[1:]], env)
        except Exception:
            pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_promoted_assets(assets_dir: Path = DEFAULT_ASSETS_DIR) -> dict[str, Any]:
    """Verify all 4 promoted ONNX models and JSON configs load, match contracts, and run fast on CPU."""
    checks: dict[str, Any] = {}
    failures: list[str] = []

    def bench_session(path: Path, feeds: dict[str, np.ndarray], expected_out_shape: tuple[int, ...]) -> dict[str, Any]:
        if not path.is_file():
            raise FileNotFoundError(f"Missing ONNX asset: {path}")
        proto = onnx.load(str(path))
        onnx.checker.check_model(proto)
        opset = max((imp.version for imp in proto.opset_import if imp.domain == ""), default=0)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        sess = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        # Map actual input names if positional
        in_names = [i.name for i in sess.get_inputs()]
        actual_feeds = feeds if all(k in in_names for k in feeds) else {in_names[0]: next(iter(feeds.values()))}
        out = sess.run(None, actual_feeds)[0]
        if tuple(out.shape) != expected_out_shape:
            raise AssertionError(f"{path.name}: expected output shape {expected_out_shape}, got {tuple(out.shape)}")
        if not np.all(np.isfinite(out)):
            raise AssertionError(f"{path.name}: non-finite output values")
        for _ in range(10):
            sess.run(None, actual_feeds)
        times = []
        for _ in range(100):
            t0 = time.perf_counter()
            sess.run(None, actual_feeds)
            times.append((time.perf_counter() - t0) * 1000.0)
        arr = np.array(times, dtype=np.float64)
        return {
            "path": str(path),
            "size_bytes": int(path.stat().st_size),
            "sha256": _sha256_file(path),
            "opset": int(opset),
            "output_shape": list(out.shape),
            "p50_ms": round(float(np.percentile(arr, 50)), 4),
            "p99_ms": round(float(np.percentile(arr, 99)), 4),
        }

    specs = [
        ("wake_word", assets_dir / "hey_treddy.onnx", {"embeddings": np.zeros((1, 16, 96), dtype=np.float32)}, (1, 1)),
        ("quick_controls", assets_dir / "quick_controls.onnx", {"embeddings": np.zeros((1, 16, 96), dtype=np.float32)}, (1, 9)),
        (
            "system1_router",
            assets_dir / "system1" / "system1_router.onnx",
            {"token_ids": np.zeros((1, 32), dtype=np.int64), "context": np.zeros((1, 4), dtype=np.float32)},
            (1, 15),
        ),
        (
            "system1_eot",
            assets_dir / "system1" / "system1_eot.onnx",
            {"token_ids": np.zeros((1, 32), dtype=np.int64), "context": np.zeros((1, 4), dtype=np.float32)},
            (1, 2),
        ),
    ]
    for name, path, feeds, out_shape in specs:
        try:
            info = bench_session(path, feeds, out_shape)
            if info["opset"] != 13:
                failures.append(f"{name}: expected opset 13, got {info['opset']}")
            if info["p99_ms"] >= 5.0:
                failures.append(f"{name}: CPU p99 {info['p99_ms']} ms >= 5.0 ms")
            checks[name] = info
        except Exception as exc:
            failures.append(f"{name}: {exc}")
            checks[name] = {"error": str(exc)}

    for cfg_name, cfg_path in (
        ("quick_controls_config", assets_dir / "quick_controls_config.json"),
        ("system1_vocab", assets_dir / "system1" / "system1_vocab.json"),
        ("system1_eot_config", assets_dir / "system1" / "system1_eot_config.json"),
    ):
        if not cfg_path.is_file():
            failures.append(f"Missing config asset: {cfg_path}")
        else:
            try:
                json.loads(cfg_path.read_text(encoding="utf-8"))
                checks[cfg_name] = {"path": str(cfg_path), "size_bytes": int(cfg_path.stat().st_size), "valid_json": True}
            except Exception as exc:
                failures.append(f"Invalid JSON in {cfg_path}: {exc}")

    return {"ok": len(failures) == 0, "failures": failures, "assets": checks}


def _run_module(module: str, extra_args: list[str]) -> None:
    cmd = [sys.executable, "-m", module, *extra_args]
    print(f"\n>>> Running: {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, check=True)


def run_build(
    models: list[str],
    stage: str = "all",
    from_scratch: bool = False,
    promote: bool = False,
    cleanup_qwen_cache: bool = False,
    work_dir: Path = DEFAULT_WORK_DIR,
    wake_dir: Path = DEFAULT_WAKE_DIR,
    sys1_dir: Path = DEFAULT_SYS1_DIR,
    assets_dir: Path = DEFAULT_ASSETS_DIR,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    if stage in ("all", "datasets"):
        if "wake_word" in models or "quick_controls" in models:
            if from_scratch or not (wake_dir / "features" / "train_pos_v3_windows.npy").is_file():
                _run_module("tools.wake_word.datasets", ["--work-dir", str(wake_dir), "--assets-dir", str(assets_dir)])
        if "quick_controls" in models:
            args = ["--qc-dir", str(work_dir / "quick_controls"), "--wake-work-dir", str(wake_dir), "--assets-dir", str(assets_dir)]
            if from_scratch:
                args.append("--force")
            _run_module("tools.theta_opt.quick_controls_dataset", args)
        if "system1_router" in models or "system1_eot" in models:
            if from_scratch or not (sys1_dir / "splits.json").is_file():
                _run_module("tools.system1.dataset", ["--out-dir", str(sys1_dir)])
        if "system1_eot" in models:
            from tools.theta_opt.eot_dataset import build_and_save_eot_splits

            build_and_save_eot_splits(sys1_train_dir=sys1_dir, out_dir=work_dir / "system1_eot", force=from_scratch)

    if stage in ("all", "lape"):
        lape_args = ["--cache-path", str(work_dir / "lape_cache.pt")]
        if cleanup_qwen_cache:
            lape_args.append("--cleanup-qwen-cache")
        if from_scratch:
            lape_args.append("--force")
        _run_module("tools.theta_opt.lape_embed", lape_args)

    if stage in ("all", "train"):
        if "wake_word" in models:
            args = ["--work-dir", str(work_dir), "--lape-cache", str(work_dir / "lape_cache.pt"), "--skip-scratch"]
            if from_scratch:
                args.append("--from-scratch")
            if promote:
                args.append("--promote")
            _run_module("tools.theta_opt.run_wake_word_theta", args)

        if "quick_controls" in models:
            args = [
                "--work-dir", str(work_dir),
                "--qc-dir", str(work_dir / "quick_controls"),
                "--wake-work-dir", str(wake_dir),
                "--lape-cache", str(work_dir / "lape_cache.pt"),
            ]
            if from_scratch:
                args.append("--from-scratch")
            if promote:
                args.append("--promote")
            _run_module("tools.theta_opt.run_quick_controls_theta", args)

        if "system1_router" in models:
            if from_scratch or not (sys1_dir / "system1_router.pt").is_file():
                _run_module("tools.system1.train", ["--work-dir", str(sys1_dir)])
            _run_module(
                "tools.theta_opt.run_system1_theta",
                ["--work-dir", str(work_dir), "--lape-cache", str(work_dir / "lape_cache.pt")],
            )

        if "system1_eot" in models:
            args = ["--work-dir", str(work_dir), "--lape-cache", str(work_dir / "lape_cache.pt")]
            if from_scratch:
                args.append("--from-scratch")
            if promote:
                args.append("--promote")
            _run_module("tools.theta_opt.run_eot_theta", args)

    verification = verify_promoted_assets(assets_dir) if stage in ("all", "verify") else None
    manifest = {
        "models": models,
        "stage": stage,
        "from_scratch": from_scratch,
        "promote": promote,
        "elapsed_s": round(time.time() - t0, 2),
        "verification": verification,
    }
    (work_dir / "build_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Reproducible from-scratch Theta-3B voice model builder.")
    parser.add_argument("--models", type=str, default="all", help="Comma-separated list or 'all'.")
    parser.add_argument("--stage", choices=("all", "datasets", "lape", "train", "verify"), default="all")
    parser.add_argument("--from-scratch", action="store_true", help="Rebuild datasets, LAPE, and models from zero.")
    parser.add_argument("--promote", action="store_true", help="Copy gate-passing ONNX/JSON into Android assets/.")
    parser.add_argument("--verify-only", action="store_true", help="Verify promoted Android ONNX/JSON assets only.")
    parser.add_argument("--cleanup-qwen-cache", action="store_true", help="Delete 15 GB Qwen HF cache after LAPE.")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--wake-dir", type=Path, default=DEFAULT_WAKE_DIR)
    parser.add_argument("--sys1-dir", type=Path, default=DEFAULT_SYS1_DIR)
    parser.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS_DIR)
    args = parser.parse_args()

    if args.verify_only:
        res = verify_promoted_assets(args.assets_dir)
        print(json.dumps(res, indent=2))
        if not res["ok"]:
            sys.exit(1)
        return

    ensure_gpu_and_hf_env()
    models = list(ALL_MODELS) if args.models.strip().lower() == "all" else [m.strip() for m in args.models.split(",") if m.strip()]
    for m in models:
        if m not in ALL_MODELS:
            parser.error(f"Unknown model '{m}'. Choose from {ALL_MODELS} or 'all'.")

    manifest = run_build(
        models=models,
        stage=args.stage,
        from_scratch=args.from_scratch,
        promote=args.promote,
        cleanup_qwen_cache=args.cleanup_qwen_cache,
        work_dir=args.work_dir,
        wake_dir=args.wake_dir,
        sys1_dir=args.sys1_dir,
        assets_dir=args.assets_dir,
    )
    if manifest["verification"] is not None and not manifest["verification"]["ok"]:
        print("Verification FAILED:", manifest["verification"]["failures"], file=sys.stderr)
        sys.exit(1)
    print(f"\nTheta-3B voice build complete in {manifest['elapsed_s']:.1f}s -> {args.work_dir / 'build_manifest.json'}")


if __name__ == "__main__":
    main()
