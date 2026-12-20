#!/usr/bin/env python3
"""fleet_gates_dispatch.py: run tools/fleet_gates.py for a COMMITTED ref on the
private compute fleet (local workers, or a temporary Hetzner Cloud worker),
optionally as several shards in parallel, wait, and print one summary.

    tools/fleet_gates_dispatch.py --ref HEAD --gates test_ble_program.py,test_ble_attacks.py --kind cloud
    tools/fleet_gates_dispatch.py --ref main --gates sweep --lanes fleet,here   # 2 shards in parallel

It commits nothing and never touches the source checkout. A job receives only
committed history, so uncommitted edits are NOT tested (a warning says so).

Lanes, one per shard:
  fleet  a `fleet.py run` job. --kind cloud forces a Hetzner worker; --kind any
         lets the dispatcher prefer a local Linux worker.
  here   this machine, in a persistent cache checkout
         (~/.cache/esp32tap-fleet-gates/checkout-N) moved to the ref with a forced
         checkout. Ignored build caches (target/, build_*/) survive, so firmware
         builds there are incremental.

At most --max-fleet-parallel fleet lanes run at once (default 1: the owner
authorized one cloud worker at a time, and a fleet lane may land on cloud).
Each shard's results land in the fleet run directory (fleet lanes) or under
~/.cache/esp32tap-fleet-gates/results/ (here lanes); paths are printed.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
RUNNER_REL = "hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates.py"
FLEET_CLI = Path(os.environ.get("FLEET_CLI", "/home/ssilver/development/coder/scripts/fleet.py"))
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "esp32tap-fleet-gates"
# 8 vCPU / 32 GiB makes the fleet's cheapest-match quote pick a DEDICATED-vCPU
# Hetzner type (ccx33, ~USD 0.27/h) over a shared one: QEMU timing gates are
# wall-clock sensitive and the image build is CPU bound.
DEFAULT_CPUS = 8
DEFAULT_MEMORY_GIB = 32
_print_lock = threading.Lock()


def say(msg: str) -> None:
    with _print_lock:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# Inherited repository overrides would redirect `git -C` (and the forced
# checkout/clean below) at some other repository.
_GIT_ENV = {k: v for k, v in os.environ.items()
            if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")}


def git(*args: str, cwd: Path = REPO) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=_GIT_ENV).stdout.strip()


def fleet_ledger(run_id: str) -> dict:
    try:
        out = subprocess.run([sys.executable, str(FLEET_CLI), "status"], capture_output=True, text=True,
                             timeout=120).stdout
        return next((r for r in json.loads(out) if r.get("id") == run_id), {})
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def runner_args(args, k: int, n: int) -> list[str]:
    extra = ["--gates", args.gates, "--shard", f"{k}/{n}"]
    if args.images is not None:
        extra += ["--images", args.images]
    if args.toolchain:
        extra += ["--toolchain", args.toolchain]
    if args.xdist is not None:
        extra += ["--xdist", str(args.xdist)]
    return extra


def run_fleet(args, commit: str, k: int, n: int, logdir: Path) -> dict:
    cmd = [sys.executable, str(FLEET_CLI), "run", "--repo", str(REPO), "--ref", commit, "--platform", "linux",
           "--kind", args.kind, "--cpus", str(args.cpus), "--memory-gib", str(args.memory_gib),
           "--timeout", str(args.timeout), "--queue-timeout", str(args.queue_timeout),
           "--", "python3", RUNNER_REL, *runner_args(args, k, n)]
    log = logdir / f"shard-{k}-of-{n}.fleet.log"
    say(f"shard {k}/{n}: submitting fleet job (kind={args.kind}, {args.cpus} CPU, {args.memory_gib} GiB); "
        f"controller log {log}")
    t0 = time.time()
    with log.open("w") as sink:
        rc = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
    wall = time.time() - t0
    text = log.read_text(errors="replace")
    # The dispatcher prints this line after the job's own output, so the LAST
    # well-formed match whose directory is a real fleet run directory is it.
    runs_root = (FLEET_CLI.parents[1] / ".state" / "fleet" / "runs").resolve()
    m = None
    for cand in re.finditer(r"^Run ([0-9a-f]{24}) on (fleet-[0-9a-f]{24}|[\w.-]+); results: (.+)$", text, re.M):
        if Path(cand.group(3)).resolve() == runs_root / cand.group(1):
            m = cand
    res = dict(shard=f"{k}/{n}", lane="fleet", rc=rc, wall_s=round(wall, 1), controller_log=str(log))
    if not m:
        tail = "\n".join(text.splitlines()[-15:])
        res["error"] = "fleet job did not start or report a run directory:\n" + tail
        return res
    run_id, workspace, results = m.group(1), m.group(2), Path(m.group(3))
    res.update(run_id=run_id, workspace=workspace, results=str(results))
    res["artifacts"] = str(results / "artifacts" / "fleet-gates")
    placement = _load(results / "placement.json")
    res["placement_kind"] = placement.get("kind")
    if placement.get("error"):
        res["fleet_error"] = placement["error"]
    ledger = fleet_ledger(run_id)
    if ledger.get("hourly_usd") and ledger.get("created") and ledger.get("updated"):
        hours = max(0.0, ledger["updated"] - ledger["created"]) / 3600
        res["hourly_usd"] = ledger["hourly_usd"]
        res["worker_hours"] = round(hours, 3)
        res["cost_usd_prorated"] = round(hours * ledger["hourly_usd"], 4)
    res["summary"] = _load(Path(res["artifacts"]) / "summary.json")
    return res


def run_here(args, commit: str, k: int, n: int, slot: int, logdir: Path) -> dict:
    """A persistent checkout per slot, locked so two launchers cannot share it."""
    co = CACHE / f"checkout-{slot}"
    co.parent.mkdir(parents=True, exist_ok=True)
    lock = (CACHE / f"checkout-{slot}.lock").open("a+")
    say(f"shard {k}/{n}: waiting for local checkout slot {slot}")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        if co.is_symlink() or (co / ".git").is_symlink() or (co / ".git").is_file():
            raise SystemExit(f"{co} is a symlink or a linked worktree; refusing to force-checkout it")
        if not (co / ".git").exists():
            subprocess.run(["git", "clone", "-q", "--no-checkout", str(REPO), str(co)], check=True, env=_GIT_ENV)
        if Path(git("rev-parse", "--show-toplevel", cwd=co)).resolve() != co.resolve() or \
                Path(git("rev-parse", "--absolute-git-dir", cwd=co)).resolve() != (co / ".git").resolve():
            raise SystemExit(f"{co} does not resolve to its own repository; refusing to force-checkout it")
        git("fetch", "-q", str(REPO), commit, cwd=co)
        git("checkout", "-q", "--detach", "-f", commit, cwd=co)
        git("clean", "-fdq", cwd=co)  # untracked, NOT ignored: target/ and build_*/ caches survive
        out = CACHE / "results" / f"{time.strftime('%Y%m%d-%H%M%S')}-{commit[:12]}-shard{k}of{n}"
        log = logdir / f"shard-{k}-of-{n}.here.log"
        say(f"shard {k}/{n}: running on this machine in {co}; log {log}")
        t0 = time.time()
        with log.open("w") as sink:
            rc = subprocess.run([sys.executable, str(co / RUNNER_REL), *runner_args(args, k, n), "--out", str(out)],
                                cwd=co, stdout=sink, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env=_GIT_ENV).returncode
        return dict(shard=f"{k}/{n}", lane="here", rc=rc, wall_s=round(time.time() - t0, 1), controller_log=str(log),
                    workspace="this machine", artifacts=str(out), summary=_load(out / "summary.json"))
    finally:
        lock.close()


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def verify(r: dict, commit: str, plan: dict) -> list[str]:
    """A shard is green only if it ran the commit and the gates it was sent."""
    s = r.get("summary") or {}
    problems = []
    if s and s.get("git", {}).get("commit") != commit:
        problems.append(f"ran commit {s.get('git', {}).get('commit')!r}, expected {commit}")
    ran = (s.get("selection") or {}).get("gates")
    if s and ran != plan["gates"]:
        problems.append(f"ran gates {ran}, planned {plan['gates']}")
    return problems


def report(results: list[dict], wall: float) -> int:
    ok = True
    print()
    for r in sorted(results, key=lambda x: x["shard"]):
        s = r.get("summary") or {}
        state = "PASS" if (r["rc"] == 0 and s.get("ok") and not r.get("mismatch")) else "FAIL"
        ok &= state == "PASS"
        where = r.get("workspace", "?") + (f" ({r['placement_kind']})" if r.get("placement_kind") else "")
        cost = f", ~USD {r['cost_usd_prorated']:.3f} at {r['hourly_usd']}/h" if r.get("cost_usd_prorated") else ""
        print(f"== shard {r['shard']} [{r['lane']}] {state} on {where}: wall {r['wall_s']:.0f}s{cost}")
        if r.get("error"):
            print("   " + r["error"].replace("\n", "\n   "))
        if r.get("fleet_error"):
            print(f"   fleet: {r['fleet_error']}")
        for problem in r.get("mismatch", []):
            print(f"   MISMATCH {problem}")
        if not s:
            print(f"   no summary.json; see {r['controller_log']}")
            continue
        tc = s.get("toolchain", {})
        ph = s.get("phases", {})
        print(f"   commit {s.get('git', {}).get('commit', '?')[:12]}  toolchain {tc.get('source', '?')}"
              f"{' in %.0fs' % tc['build_s'] if tc.get('build_s') else ''}  phases "
              + " ".join(f"{k[:-2]}={v:.0f}s" for k, v in ph.items()))
        if s.get("error"):
            print(f"   ERROR {s['error']}")
        for step in s.get("steps", []):
            print(f"   {step['name']:14} {step['status'].upper():8} {step['duration_s']:6.0f}s")
        for g in s.get("gates", []):
            counts = f"{g.get('passed', 0)}p {g.get('failures', 0)}f {g.get('errors', 0)}e {g.get('skipped', 0)}s"
            note = f"  ({g['note']})" if g.get("note") else ""
            print(f"   {g['name']:14} {g['status'].upper():8} {g.get('duration_s', 0):6.0f}s  {counts}{note}")
        for name, fw in (s.get("firmware") or {}).items():
            print(f"   image {name:8} esp32tap.bin sha256 {fw['sha256'].get('esp32tap.bin', '?')}")
        print(f"   artifacts: {r['artifacts']}")
    total_cost = sum(r.get("cost_usd_prorated", 0) for r in results)
    print(f"\nOVERALL {'PASS' if ok else 'FAIL'}: {len(results)} shard(s), wall {wall:.0f}s"
          + (f", cloud ~USD {total_cost:.3f} prorated (Hetzner may bill whole hours)" if total_cost else ""))
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", required=True, help="committed ref to test (resolved to a commit here)")
    ap.add_argument("--gates", default="sweep", help="fleet_gates.py selection (see fleet_gates.py --list)")
    ap.add_argument("--images", help="passed to fleet_gates.py --images")
    ap.add_argument("--toolchain", choices=["auto", "reuse", "build"], help="passed to fleet_gates.py")
    ap.add_argument("--xdist", type=int, help="passed to fleet_gates.py")
    ap.add_argument("--lanes", default="fleet", help="comma list, one lane per shard: fleet|here (default fleet)")
    ap.add_argument("--shards", type=int, help="shorthand for --lanes fleet,fleet,... (N fleet shards)")
    ap.add_argument("--kind", choices=["any", "cloud"], default="any", help="fleet placement (cloud = Hetzner only)")
    ap.add_argument("--cpus", type=float, default=DEFAULT_CPUS)
    ap.add_argument("--memory-gib", type=float, default=DEFAULT_MEMORY_GIB)
    ap.add_argument("--timeout", type=float, default=5400, help="per-job command timeout, seconds")
    ap.add_argument("--queue-timeout", type=float, default=1800, help="how long a job may wait for capacity")
    ap.add_argument("--max-fleet-parallel", type=int, default=1,
                    help="fleet lanes running at once (default 1 = at most one cloud worker)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    args = ap.parse_args(argv)

    lanes = ["fleet"] * args.shards if args.shards else [x.strip() for x in args.lanes.split(",") if x.strip()]
    if not lanes or any(x not in ("fleet", "here") for x in lanes):
        raise SystemExit("--lanes must be a comma list of fleet|here")
    commit = git("rev-parse", "--verify", args.ref + "^{commit}")
    if git("status", "--porcelain", "--untracked-files=no") and args.ref in ("HEAD", git("rev-parse", "--abbrev-ref",
                                                                                          "HEAD")):
        say("WARNING: the checkout has uncommitted changes; only the committed ref is tested")
    if "fleet" in lanes and not FLEET_CLI.exists():
        raise SystemExit(f"fleet CLI not found at {FLEET_CLI} (set FLEET_CLI)")
    n = len(lanes)
    # The worker's own selection logic, run here first: a typo fails before a
    # worker boots, and the plan shows exactly what each shard will run.
    plans = []
    for k in range(1, n + 1):
        p = subprocess.run([sys.executable, str(HERE / "fleet_gates.py"), *runner_args(args, k, n), "--plan"],
                           capture_output=True, text=True)
        if p.returncode:
            raise SystemExit(p.stderr.strip() or p.stdout.strip())
        plans.append(json.loads(p.stdout))
    say(f"ref {args.ref} = {commit[:12]} ({git('log', '-1', '--format=%s', commit)})")
    say(f"plan: {n} shard(s) on lanes {','.join(lanes)}; gates {args.gates}")
    for k, (lane, plan) in enumerate(zip(lanes, plans), 1):
        say(f"  shard {k}/{n} [{lane}]: gates {','.join(plan['gates']) or '-'}; images {','.join(plan['images']) or '-'}")
    if args.dry_run:
        return 0
    logdir = CACHE / "dispatch" / f"{time.strftime('%Y%m%d-%H%M%S')}-{commit[:12]}-{os.getpid()}"
    logdir.mkdir(parents=True, exist_ok=False)
    fleet_gate = threading.Semaphore(max(1, args.max_fleet_parallel))

    def one(k: int, lane: str) -> dict:
        if lane == "here":
            slot = sum(1 for x in lanes[:k] if x == "here")
            return run_here(args, commit, k, n, slot, logdir)
        with fleet_gate:
            return run_fleet(args, commit, k, n, logdir)

    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(one, k, lane) for k, lane in enumerate(lanes, 1)]
        results = []
        for f in cf.as_completed(futures):
            r = f.result()
            r["mismatch"] = verify(r, commit, plans[int(r["shard"].split("/")[0]) - 1])
            say(f"shard {r['shard']} [{r['lane']}] finished rc={r['rc']} in {r['wall_s']:.0f}s")
            results.append(r)
    rc = report(results, time.time() - t0)
    (logdir / "dispatch.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"dispatch record: {logdir / 'dispatch.json'}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
