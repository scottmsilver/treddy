#!/usr/bin/env python3
"""Headless Freerouting autorouter for KiCad boards.

usage: autoroute.py in.kicad_pcb [-o out.kicad_pcb] [--passes N] [--timeout S]
                    [--route-layers F.Cu,B.Cu] [--threads N] [--set key=value ...]
                    [--keep-partial]

Pipeline: pcbnew ExportSpecctraDSN -> freerouting-cli -de/-do -> pcbnew
ImportSpecctraSES -> save a candidate board -> verify no unrouted connections
-> replace out (default: the input board) with the candidate.
Exit 0 only when routing succeeded and 0 connections remain unrouted.  Out is
replaced only then, unless --keep-partial asks for the half-routed board too
(gen_pcb.py does, for its repair rounds); the exit status is non-zero either way.
Python-with-pcbnew is /usr/bin/python3; this script re-execs itself for the
pcbnew steps (subcommands _export/_import/_check) so any python can drive it.
"""
import argparse, hashlib, os, shutil, subprocess, sys, tarfile, urllib.request
from pathlib import Path

# ---- pinned tool (single source; mirrored in FREEROUTING.md) ----
FR_VERSION = "2.6.0"
FR_URL_BASE = os.environ.get(
    "FREEROUTING_URL_BASE",
    "https://github.com/freerouting/freerouting/releases/download")
FR_ARCHIVE = f"freerouting-cli-{FR_VERSION}-linux-x64.tar.gz"
FR_URL = f"{FR_URL_BASE}/v{FR_VERSION}/{FR_ARCHIVE}"
FR_SHA256 = "dafccebde17577c6752e755eaba40504a6b37df03842b57be8b1bc9d17132445"
# The extracted executable, checked before every run (the cache is writable).
FR_EXE_SHA256 = "b2f9227b9fca5f63b0f48b678fc269b86fb8fd36ccc35e538e16ba069f6d3e65"
CACHE = Path(os.environ.get("FREEROUTING_CACHE", Path.home() / ".cache/freerouting"))
PCBNEW_PY = os.environ.get("PCBNEW_PYTHON", "/usr/bin/python3")
KICAD_CLI = os.environ.get("KICAD_CLI", "kicad-cli")
DEFAULT_PASSES = 100
DEFAULT_TIMEOUT = 900
STEP_TIMEOUT = 600  # s, one pcbnew DSN export or SES import
DRC_TIMEOUT = 600   # s, the kicad-cli DRC that counts unrouted connections


def verified(exe: Path) -> Path:
    got = hashlib.sha256(exe.read_bytes()).hexdigest()
    if got != FR_EXE_SHA256:
        sys.exit(f"sha256 mismatch for {exe}: {got}, expected {FR_EXE_SHA256}; delete it to re-extract")
    return exe


def fetch_tool() -> Path:
    exe = CACHE / f"freerouting-cli-{FR_VERSION}"
    if exe.exists():
        return verified(exe)
    CACHE.mkdir(parents=True, exist_ok=True)
    arc = CACHE / FR_ARCHIVE
    if not arc.exists():
        print(f"downloading {FR_URL}", file=sys.stderr)
        urllib.request.urlretrieve(FR_URL, arc)
    got = hashlib.sha256(arc.read_bytes()).hexdigest()
    if got != FR_SHA256:
        arc.unlink()
        sys.exit(f"sha256 mismatch for {FR_ARCHIVE}: {got}")
    tmp = CACHE / "extract"
    tmp.mkdir(exist_ok=True)
    with tarfile.open(arc) as t:
        t.extractall(tmp, filter="data")
    (tmp / "freerouting-cli").rename(exe)
    exe.chmod(0o755)
    return verified(exe)


# ---- pcbnew-side steps (run under PCBNEW_PY) ----
def _export(pcb, dsn):
    import pcbnew
    b = pcbnew.LoadBoard(pcb)
    if not pcbnew.ExportSpecctraDSN(b, dsn):
        sys.exit("ExportSpecctraDSN failed")


def _import(pcb, ses, out):
    import pcbnew
    b = pcbnew.LoadBoard(pcb)
    if not pcbnew.ImportSpecctraSES(b, ses):
        sys.exit("ImportSpecctraSES failed")
    pcbnew.SaveBoard(out, b)


def restrict_layers(dsn: Path, route_layers):
    """Tell Freerouting which copper layers it may run tracks on.

    Freerouting treats a "power" layer without a plane as a signal layer, so
    the restriction goes into the DSN as an autoroute_settings scope.  Vias
    still pass through the inactive layers.
    """
    import re
    text = dsn.read_text()
    layers = re.findall(r"^    \(layer (\S+)$", text, re.M)
    unknown = set(route_layers) - set(layers)
    if unknown or not layers:
        sys.exit(f"--route-layers: {sorted(unknown)} not among board layers {layers}")
    rules = "".join(
        f"      (layer_rule {layer} (active {'on' if layer in route_layers else 'off'})"
        f" (preferred_direction {'horizontal' if index % 2 == 0 else 'vertical'})"
        " (preferred_direction_trace_costs 1.0) (against_preferred_direction_trace_costs 1.5))\n"
        for index, layer in enumerate(layers))
    scope = ("    (autoroute_settings\n      (fanout off)\n      (autoroute on)\n      (postroute on)\n"
             "      (vias on)\n      (via_costs 50)\n      (plane_via_costs 5)\n"
             "      (start_ripup_costs 100)\n      (start_pass_no 1)\n" + rules + "    )\n")
    marker = "    (boundary"
    if text.count(marker) != 1:
        sys.exit("unexpected DSN: no single (boundary) scope")
    dsn.write_text(text.replace(marker, scope + marker))


def run_step(*args):
    try:
        return subprocess.run([PCBNEW_PY, os.path.abspath(__file__), *args], timeout=STEP_TIMEOUT).returncode
    except subprocess.TimeoutExpired:
        sys.exit(f"pcbnew step {args[0]} timed out after {STEP_TIMEOUT}s")
    except OSError as e:
        sys.exit(f"cannot run the pcbnew python {PCBNEW_PY} (PCBNEW_PYTHON): {e}")


def unrouted(pcb) -> int:
    """Count unrouted connections via kicad-cli DRC (json report)."""
    import json, tempfile
    with tempfile.TemporaryDirectory() as d:
        rep = Path(d) / "drc.json"
        try:
            subprocess.run([KICAD_CLI, "pcb", "drc", "--format", "json",
                            "--severity-all", "-o", str(rep), pcb],
                           check=True, capture_output=True, timeout=DRC_TIMEOUT)
            data = json.loads(rep.read_text())
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or b"").decode(errors="replace").strip()[-500:]
            sys.exit(f"kicad-cli DRC failed (rc={e.returncode}) on {pcb}: {detail}")
        except subprocess.TimeoutExpired:
            sys.exit(f"kicad-cli DRC timed out after {DRC_TIMEOUT}s on {pcb}")
        except (OSError, ValueError) as e:  # missing kicad-cli or report; JSONDecodeError is a ValueError
            sys.exit(f"kicad-cli DRC gave no readable report for {pcb}: {e}")
    return len(data.get("unconnected_items", []))


def install(candidate: Path, out: str) -> None:
    """Move the candidate board to out, with the project SaveBoard wrote beside it.

    An existing project beside out (its rules and net classes) is never
    replaced by SaveBoard's stub; the stub then stays in the work directory.
    """
    project, target = candidate.with_suffix(".kicad_pro"), Path(out).with_suffix(".kicad_pro")
    if project.exists() and not target.exists():
        shutil.move(project, target)
    shutil.move(candidate, out)


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("_export", "_import"):
        globals()[sys.argv[1]](*sys.argv[2:])
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("pcb")
    ap.add_argument("-o", "--out")
    ap.add_argument("--passes", type=int, default=DEFAULT_PASSES)
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    ap.add_argument("--route-layers", help="comma-separated copper layers the router may use (default: all)")
    ap.add_argument("--threads", type=int, default=1, help="optimizer threads")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="extra Freerouting router setting, passed as --router.KEY=VALUE")
    ap.add_argument("--keep-partial", action="store_true",
                    help="write out even if connections remain unrouted (still exits non-zero)")
    a = ap.parse_args()
    pcb = os.path.abspath(a.pcb)
    out = os.path.abspath(a.out or pcb)
    exe = fetch_tool()
    work = Path(pcb).with_suffix(".route"); work.mkdir(exist_ok=True)
    dsn, ses = work / "board.dsn", work / "board.ses"
    candidate = work / "candidate.kicad_pcb"
    ses.unlink(missing_ok=True)
    candidate.unlink(missing_ok=True)
    candidate.with_suffix(".kicad_pro").unlink(missing_ok=True)
    if run_step("_export", pcb, str(dsn)):
        sys.exit("DSN export failed")
    if a.route_layers:
        restrict_layers(dsn, a.route_layers.split(","))
    try:
        r = subprocess.run([str(exe), "-de", str(dsn), "-do", str(ses),
                            f"--router.autorouter.max_passes={a.passes}",
                            f"--router.max_threads={a.threads}",
                            *[f"--router.{item}" for item in a.set]], timeout=a.timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        sys.exit(f"freerouting timed out after {a.timeout}s")
    if r.returncode or not ses.exists():
        sys.exit(f"freerouting failed (rc={r.returncode}, ses exists={ses.exists()})")
    if run_step("_import", pcb, str(ses), str(candidate)):
        sys.exit("SES import failed")
    try:
        n = unrouted(str(candidate))
    except SystemExit:
        if a.keep_partial:
            install(candidate, out)
        raise
    print(f"unrouted connections: {n}")
    if n == 0 or a.keep_partial:
        install(candidate, out)
    else:
        print(f"left {out} unchanged; the partial board is {candidate}", file=sys.stderr)
    sys.exit(1 if n else 0)


if __name__ == "__main__":
    main()
