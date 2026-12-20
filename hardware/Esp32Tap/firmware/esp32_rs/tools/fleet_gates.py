#!/usr/bin/env python3
"""fleet_gates.py: run a selectable set of Esp32Tap firmware gates on any Linux
Docker host (a fleet worker, a Hetzner overflow worker, or this machine) and
write machine-readable results.

    python3 hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates.py \
        --gates host,test_ws.py,test_records.py

It runs the same gate commands as tools/sweep.sh, selected by name:

  1. prerequisites: Docker reachable, CPUs, memory, free disk, Python, cargo
  2. toolchain image esp32tap-rust:build: reused if present, else built from
     the Dockerfile on a PINNED base digest (see BASE_IMAGE)
  3. firmware images the selection needs (tools/build.sh ONLY=<image>)
  4. the gates, each with its own log and JUnit file

Results go to --out (default <repo>/artifacts/fleet-gates, which a fleet job
returns to the controller): summary.json, junit.xml (all gates merged),
junit/<gate>.xml, logs/<gate>.log, images/<build dir>/ (the built firmware).
Exit status is 0 only if every prerequisite, build step and gate passed. A
pytest gate that passes no test at all (everything skipped) is a failure: the
harness skips silently when an image or Docker is missing.

`--list` prints every gate and group. `--shard K/N` runs the Kth of N
deterministic, duration-balanced slices of the selection, for parallel
workers (see fleet_gates_dispatch.py).
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import platform
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ESP = HERE.parent  # firmware/esp32_rs
BOARD = ESP.parents[1]  # hardware/Esp32Tap
REPO = ESP.parents[3]

TOOLCHAIN_TAG = "esp32tap-rust:build"
BASE_TAG = "espressif/idf:release-v5.5"
# espressif/idf:release-v5.5 FLOATS (it tracks the release branch). This is the
# digest sukkot's esp32tap-rust:build was built from (pulled 2026-07-23). A
# fresh worker pulls exactly this and tags it, so a cloud-built toolchain and
# the QEMU binary inside it match the one every local gate run uses. Bump it
# deliberately, together with a local rebuild.
BASE_IMAGE = "espressif/idf@sha256:6b04d3fcc57c342f485bb07286f78d23ec5f2373993b135ca719af8b39296d6b"
ATTEST = ESP / "tools" / "build_image.sh"  # present on refs with toolchain provenance
# jsonschema: firmware/build_safety_manifest.py, imported by the boardtests safety-model tests.
PYTEST_PINS = ["pytest==8.4.2", "pytest-xdist==3.8.0", "jsonschema==4.26.0"]
LABEL_DOCKERFILE = "org.precor.esp32tap.dockerfile-sha256"
LABEL_BASE = "org.precor.esp32tap.base-image"
OUTPUT_MARKER = ".fleet-gates-output"

BUILD_DIRS = {"prod": "build", "qemu": "build_qemu_test", "hw": "build_hw", "hwproxy": "build_hw_proxy"}
IMAGE_FILES = ["esp32tap.bin", "bootloader.bin", "partition-table.bin", "flash_args", "sdkconfig"]


@dataclass
class Gate:
    name: str
    kind: str  # host | docker
    cwd: Path
    argv: list[str]  # "{py}" is replaced by the pytest interpreter
    pytest: bool = False
    needs: tuple[str, ...] = ()  # firmware images (keys of BUILD_DIRS)
    weight: int = 60  # rough seconds on an 8-core worker, for shard balancing
    env: dict[str, str] = field(default_factory=dict)
    # Docker gate that runs the BASE image's own QEMU (the read-only C++ smoke
    # gate). Every other docker gate runs the Rust toolchain image, whose QEMU
    # is pinned: the base image's floating QEMU crashes the host (l012).
    base_qemu: bool = False


def _cargo(name: str, crate: str, weight: int) -> Gate:
    return Gate(name, "host", ESP, ["cargo", "test", "--manifest-path", f"{crate}/Cargo.toml", "-q"], weight=weight)


def _scenario(name: str, file: str, n: int = 1, k: str | None = None, weight: int = 60, cwd: Path | None = None,
              needs: tuple[str, ...] = ("qemu",)) -> Gate:
    argv = ["{py}", "-m", "pytest", file, "-q"]
    if n > 1:
        argv += ["-n", str(n)]
    if k:
        argv += ["-k", k]
    return Gate(name, "docker", cwd or HERE / "qemu_scenarios", argv, pytest=True, needs=needs, weight=weight)


# Same commands, -n and -k as tools/sweep.sh (keep the two in step).
GATES: dict[str, Gate] = {g.name: g for g in [
    Gate("harnesslock", "host", ESP, [sys.executable, "tools/verify_harness_copy.py"], weight=2),
    _cargo("safety", "safety_core", 40),
    _cargo("reqbudget", "reqbudget", 20),
    _cargo("progcore", "program_core", 30),
    _cargo("coachcore", "coach_core", 30),
    _cargo("blecore", "ble_core", 30),
    Gate("logring", "host", ESP, ["bash", "tools/logring_host_test.sh"], weight=5),
    _cargo("difftest", "difftest", 60),
    Gate("cpphost", "host", ESP.parent / "esp32" / "host", ["make", "test"], weight=40),
    # The firmware-facing part of hardware/Esp32Tap/tests. The rest of that
    # directory is the PCB/enclosure suite (KiCad pcbnew, trimesh): "boardall".
    Gate("boardtests", "host", BOARD, ["{py}", "-m", "pytest", "-q", "tests/test_firmware_pins.py",
         "tests/test_firmware_safety_model.py", "tests/test_flash_pace.py", "tests/test_ble_beacon_contract.py",
         "tests/test_provision_wifi.py", "tests/test_bringup.py", "tests/test_ota_tools.py"], pytest=True,
         weight=15, env={"PYTHONPATH": str(REPO)}),
    Gate("boardall", "host", BOARD, ["{py}", "-m", "pytest", "-q", "tests"], pytest=True, weight=120,
         env={"PYTHONPATH": str(REPO)}),
    Gate("logcontr", "docker", ESP, ["bash", "tools/check_log_contract.sh"], needs=("prod", "qemu"), weight=5),
    Gate("smoke", "docker", ESP, ["bash", "tools/qemu_smoke.sh"], needs=("prod",), weight=30, base_qemu=True),
    _scenario("harness", "test_scenarios.py", 4, weight=240, cwd=HERE / "qemu_harness", needs=("prod", "qemu")),
    _scenario("normalexit", "test_normal_exit.py", weight=60),
    _scenario("httpentry", "test_http_entry.py", weight=40),
    _scenario("routetable", "test_route_table.py", 2, weight=30),
    _scenario("profiles", "test_profiles.py", 4, weight=60),
    _scenario("program", "test_program.py", 4, weight=150),
    _scenario("reviewer", "test_reviewer_attacks.py", 3, weight=200),
    _scenario("stoplease", "test_stop_and_lease.py", 3, weight=120),
    _scenario("handback", "test_handback_hold.py", 2, weight=60),
    _scenario("sockreap", "test_socket_reaping.py", 2, weight=90),
    _scenario("sesslife", "test_session_lifecycle.py", 3, weight=90),
    _scenario("debugsurf", "test_debug_surface.py", 3, weight=90),
    _scenario("busobs", "test_bus_observe.py", 2, weight=40),
    _scenario("voice", "test_voice.py", 3, weight=90),
    _scenario("gpx", "test_gpx.py", 3, weight=60),
    _scenario("bleident", "test_ble_identity.py", 3, weight=90),
    _scenario("recparity", "test_records_parity.py", 3, weight=90),
    _scenario("profmulti", "test_profiles_multi.py", 3, weight=90),
    _scenario("supervisor", "test_supervisor.py", 2, weight=90),
    _scenario("sockbudget", "test_socket_budget.py", weight=90),
    _scenario("freshprobe", "test_fresh_probes.py", weight=90),
    _scenario("slowhs", "test_slow_handshake.py", 3, weight=40),
    _scenario("progmotion", "test_program_motion.py", 3, weight=90),
    _scenario("deadman", "test_deadman.py", 3, weight=120),
    _scenario("records", "test_records.py", 4, weight=150),
    _scenario("storepers", "test_store_persistence.py", weight=40),
    _scenario("storetorn", "test_store_power_loss.py", 4, weight=90),
    _scenario("otabackup", "test_ota_backup.py", 4, weight=240),
    _scenario("wspush", "test_ws.py", 3, weight=90),
    _scenario("wslive", "test_ws_liveness.py", 2, weight=150),
    _scenario("wsslowack", "test_ws_slow_ack.py", weight=60),
    _scenario("memreview", "test_mem_review.py", 4, k="not storm and not rejected", weight=150),
    _scenario("coach", "test_coach.py", 4, weight=180),
    _scenario("coachrev", "test_coach_review.py", 2, weight=60),
    _scenario("tls", "test_tls.py", weight=60),
    _scenario("tlspersist", "test_tls_persistence.py", weight=40),
    _scenario("blebeacon", "test_ble_beacon.py", weight=60),
    _scenario("bledegrade", "test_ble_degraded.py", 3, weight=90),
    _scenario("blecp", "test_ble_control_point.py", 4, weight=120),
    # DEEP=1 extras in sweep.sh.
    _scenario("adversar", "test_adversarial.py", weight=300),
    _scenario("memheap", "test_mem_review.py", 2, k="storm or rejected", weight=300),
]}

HOST = ["harnesslock", "safety", "reqbudget", "progcore", "coachcore", "blecore", "logring", "difftest", "cpphost", "boardtests"]
QEMU = ["logcontr", "normalexit", "httpentry", "routetable", "profiles", "program", "progmotion", "deadman",
        "reviewer", "stoplease", "handback", "sockreap", "sesslife", "debugsurf", "busobs", "voice", "gpx", "bleident",
        "recparity", "profmulti", "supervisor", "sockbudget", "freshprobe", "slowhs", "records", "storepers", "storetorn", "otabackup", "wspush", "wslive", "wsslowack",
        "memreview", "coach", "coachrev", "tls", "tlspersist", "blebeacon", "bledegrade", "blecp", "smoke", "harness"]
DEEP = ["adversar", "memheap"]
GROUPS = {
    "host": HOST,
    "qemu": QEMU,
    # Exactly tools/sweep.sh's per-commit set (it has no cpphost/boardtests).
    "sweep": ["harnesslock", "safety", "reqbudget", "progcore", "coachcore", "blecore", "logring", "difftest"] + QEMU,
    "deep": DEEP,
    "all": HOST + QEMU + DEEP,
    "none": [],  # build only (with --images)
}
# A scenario FILE name selects its per-commit gate.
FILE_ALIASES = {"test_mem_review.py": "memreview", "test_scenarios.py": "harness"}
for _g in GATES.values():
    if _g.pytest and _g.argv[3].startswith("test_"):
        FILE_ALIASES.setdefault(_g.argv[3], _g.name)


def resolve(spec: str) -> list[str]:
    """'host,test_ws.py,records' -> ordered, de-duplicated gate names."""
    names: list[str] = []
    for item in filter(None, (s.strip() for s in spec.split(","))):
        if item in GROUPS:
            names += GROUPS[item]
        elif item in GATES:
            names.append(item)
        elif item in FILE_ALIASES:
            names.append(FILE_ALIASES[item])
        elif re.fullmatch(r"test_\w+\.py", item) and (HERE / "qemu_scenarios" / item).is_file():
            GATES[item] = _scenario(item, item)  # an unregistered scenario file, run serially
            names.append(item)
        else:
            raise SystemExit(f"fleet_gates: unknown gate or group {item!r} (see --list)")
    return list(dict.fromkeys(names))


def shard(names: list[str], k: int, n: int) -> list[str]:
    """Longest-processing-time split; deterministic, so N workers given the
    same selection agree on the partition without talking to each other."""
    bins: list[list[str]] = [[] for _ in range(n)]
    loads = [0] * n
    for name in sorted(names, key=lambda x: (-GATES[x].weight, x)):
        i = loads.index(min(loads))
        bins[i].append(name)
        loads[i] += GATES[name].weight
    keep = set(bins[k - 1])
    return [x for x in names if x in keep]


# ------------------------------------------------------------------ helpers

class Runner:
    def __init__(self, out: Path):
        self.out = out
        self.log_file = (out / "runner.log").open("a", buffering=1)

    def say(self, msg: str) -> None:
        line = f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        self.log_file.write(line + "\n")

    def run(self, argv, *, cwd=None, log: Path | None = None, env=None, timeout=None) -> tuple[int, float]:
        """Run argv in its own process group, teeing output to stdout and `log`.
        On timeout: SIGINT first (pytest then tears its QEMU containers down),
        SIGKILL 60 s later. Deadlines are checked on every pass, output or not.
        After the leader exits, the pipe is drained for at most 5 s and the
        group's leftovers are killed, so a straggler can neither hang the runner
        nor outlive the gate."""
        t0 = time.monotonic()
        with (log.open("ab") if log else open(os.devnull, "wb")) as sink:
            proc = subprocess.Popen(argv, cwd=cwd, env=child_env(env), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            deadline = None if timeout is None else t0 + timeout
            kill_at = drain_until = None
            timed_out = eof = False

            def emit(data: bytes) -> None:
                sink.write(data)
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()

            try:
                while True:
                    if not eof:
                        ready, _, _ = select.select([fd], [], [], 0.2)
                        if ready:
                            data = os.read(fd, 65536)
                            if data:
                                emit(data)
                            else:
                                eof = True
                    else:
                        time.sleep(0.2)
                    now = time.monotonic()
                    if proc.poll() is not None:
                        if eof:
                            break
                        drain_until = drain_until or now + 5
                        if now > drain_until:
                            break
                    if deadline and now > deadline and not timed_out:
                        timed_out = True
                        kill_at = now + 60
                        emit(f"\nfleet_gates: TIMEOUT after {timeout:.0f}s, interrupting\n".encode())
                        _signal_group(proc, signal.SIGINT)
                    elif kill_at and now > kill_at:
                        kill_at = None
                        _signal_group(proc, signal.SIGKILL)
            finally:
                if proc.poll() is None:
                    _signal_group(proc, signal.SIGKILL)
                rc = proc.wait()
                _signal_group(proc, signal.SIGKILL)  # stragglers still in the group
                proc.stdout.close()
        return (124 if timed_out else rc), time.monotonic() - t0

    def capture(self, argv, **kw) -> str:
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=kw.pop("timeout", 60), **kw).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""


# Gates and their logs return to the controller (and test output can echo its
# environment), so credentials never reach a child unless explicitly passed.
_SECRET_ENV = re.compile(r"TOKEN|SECRET|PASSW|CREDENTIAL|API_?KEY|AUTH|_KEY$|^GEMINI|^COACH_LIVE", re.I)
PASS_ENV: set[str] = set()


def child_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k in PASS_ENV or not _SECRET_ENV.search(k)}
    env.update(extra or {})
    return env


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def free_gib(path: Path) -> float:
    while not path.exists():
        path = path.parent
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize / 2**30


def mem_available_gib() -> float:
    try:
        text = Path("/proc/meminfo").read_text()
        return int(re.search(r"^MemAvailable:\s+(\d+)", text, re.M).group(1)) / 2**20
    except (OSError, AttributeError):
        return 0.0


def parse_junit(path: Path) -> dict:
    counts = dict(tests=0, failures=0, errors=0, skipped=0)
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return {}
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    for s in suites:
        for key in counts:
            counts[key] += int(s.get(key, 0) or 0)
    counts["passed"] = counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"]
    return counts


def log_counts(log: Path) -> dict | None:
    """Real test counts from cargo ("test result: ok. N passed; M failed;
    K ignored") and doctest ("test cases: T | P passed | F failed | S skipped")."""
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return None
    p = f = sk = 0
    found = False
    for m in re.finditer(r"test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored", text):
        found = True
        p, f, sk = p + int(m[1]), f + int(m[2]), sk + int(m[3])
    for m in re.finditer(r"test cases:\s*\d+ \|\s*(\d+) passed \|\s*(\d+) failed \|\s*(\d+) skipped", text):
        found = True
        p, f, sk = p + int(m[1]), f + int(m[2]), sk + int(m[3])
    return dict(tests=p + f + sk, passed=p, failures=f, errors=0, skipped=sk) if found else None


def synth_junit(path: Path, name: str, rc: int, seconds: float, log: Path) -> None:
    suite = ET.Element("testsuite", name=name, tests="1", failures="0" if rc == 0 else "1", errors="0",
                       skipped="0", time=f"{seconds:.3f}")
    case = ET.SubElement(suite, "testcase", classname=f"fleet_gates.{name}", name=name, time=f"{seconds:.3f}")
    if rc != 0:
        tail = log.read_text(errors="replace").splitlines()[-60:] if log.exists() else []
        fail = ET.SubElement(case, "failure", message=f"exit status {rc}")
        fail.text = "\n".join(tail)
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


# ------------------------------------------------------------------ phases

def _has_pins(py: str) -> bool:
    probe = ("import importlib.metadata as m, sys; pins = dict(x.split('==') for x in sys.argv[1:]); "
             "sys.exit(0 if all(m.version(k) == v for k, v in pins.items()) else 1)")
    try:
        return subprocess.run([py, "-c", probe, *PYTEST_PINS], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_pytest(r: Runner, cache: Path) -> str:
    """An interpreter with exactly the pinned pytest, xdist and jsonschema:
    system python if it has those versions, else a cached venv (uv when
    present, else stdlib venv), created under a lock so concurrent shards on
    one host neither race nor use a half-installed environment."""
    if _has_pins(sys.executable):
        return sys.executable
    cache = cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    tag = hashlib.sha256((sys.version + " ".join(PYTEST_PINS)).encode()).hexdigest()[:12]
    venv = cache / f"venv-{tag}"
    py = venv / "bin" / "python"
    with (cache / f"venv-{tag}.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if py.exists() and _has_pins(str(py)):
            return str(py)
        shutil.rmtree(venv, ignore_errors=True)
        log = r.out / "logs" / "python-env.log"
        if shutil.which("uv"):
            steps = [["uv", "venv", "-q", "--python", sys.executable, str(venv)],
                     ["uv", "pip", "install", "-q", "--python", str(py), *PYTEST_PINS]]
        else:
            steps = [[sys.executable, "-m", "venv", str(venv)],
                     [str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", *PYTEST_PINS]]
        for argv in steps:
            rc, _ = r.run(argv, log=log, timeout=600)
            if rc:
                raise PrereqError(f"could not create the pytest environment ({' '.join(argv[:3])} exit {rc}); "
                                  f"see {log}")
        if not _has_pins(str(py)):
            raise PrereqError(f"the pytest environment at {venv} does not have {PYTEST_PINS}")
    return str(py)


class PrereqError(RuntimeError):
    pass


def check_prereqs(r: Runner, args, gates: list[Gate], images: list[str], will_build_toolchain: bool) -> dict:
    needs_docker = bool(images) or any(g.kind == "docker" for g in gates)
    info: dict = dict(hostname=socket.gethostname(), platform=platform.platform(), cpus=os.cpu_count() or 0,
                      mem_available_gib=round(mem_available_gib(), 1), python=platform.python_version(),
                      repo_free_gib=round(free_gib(REPO), 1), load1=round(os.getloadavg()[0], 2))
    problems: list[str] = []
    if sys.version_info < (3, 10):
        problems.append(f"python >= 3.10 required (have {platform.python_version()})")
    if info["cpus"] < args.min_cpus:
        problems.append(f"{info['cpus']} CPUs < --min-cpus {args.min_cpus}")
    if info["mem_available_gib"] < args.min_mem_gib:
        problems.append(f"{info['mem_available_gib']} GiB available memory < --min-mem-gib {args.min_mem_gib}")
    if needs_docker:
        if not shutil.which("docker"):
            problems.append("docker CLI not found")
        else:
            fmt = "{{.ServerVersion}}|{{.DockerRootDir}}|{{.NCPU}}|{{.MemTotal}}"
            out = r.capture(["docker", "info", "--format", fmt], timeout=30)
            if not out or "|" not in out:
                problems.append("docker daemon unreachable for this user (docker info failed: daemon down or no "
                                "docker-group access)")
            else:
                ver, root, _ncpu, _mem = out.split("|")
                info["docker_server"] = ver
                info["docker_root_free_gib"] = round(free_gib(Path(root)), 1)
        need = args.min_disk_gib + (35 if will_build_toolchain else 0)
        have = min(info["repo_free_gib"], info.get("docker_root_free_gib", info["repo_free_gib"]))
        if have < need:
            problems.append(f"{have} GiB free < {need} GiB needed"
                            + (" (includes 35 GiB to build the toolchain image)" if will_build_toolchain else ""))
    if any(g.argv and g.argv[0] == "cargo" for g in gates) and not shutil.which("cargo"):
        problems.append("cargo not found (host Rust gates selected)")
    if any(g.argv[:1] == ["make"] for g in gates):
        for tool in ("make", os.environ.get("CXX", "g++")):
            if not shutil.which(tool):
                problems.append(f"{tool} not found (cpphost selected)")
    info["problems"] = problems
    return info


def image_info(r: Runner, ref: str) -> dict | None:
    out = r.capture(["docker", "image", "inspect", ref, "--format", "{{json .}}"], timeout=30)
    if not out:
        return None
    data = json.loads(out)
    labels = (data.get("Config") or {}).get("Labels") or {}
    return dict(id=data.get("Id"), created=data.get("Created"), size_gib=round(data.get("Size", 0) / 2**30, 2),
                repo_digests=data.get("RepoDigests") or [], labels={k: v for k, v in labels.items()
                                                                     if k.startswith("org.precor.")})


def toolchain_plan(r: Runner, policy: str) -> str:
    """'reuse' or 'build'. auto reuses a local image unless its label proves it
    was built from a different Dockerfile; an unlabeled image (built by hand
    or by tools/ outside this runner) is reused and reported as unverified."""
    if policy == "build":
        return "build"
    have = image_info(r, TOOLCHAIN_TAG)
    if have is None:
        return "reuse-missing" if policy == "reuse" else "build"
    if policy == "auto" and ATTEST.exists():
        # This ref's build refuses any image tools/build_image.sh did not
        # attest for its exact recipe, so that check, not our label, decides.
        rc, _ = r.run([str(ATTEST), "--check", "--kind", "qemu-test"], log=r.out / "logs" / "toolchain.log",
                      env={"RUST_IMAGE": TOOLCHAIN_TAG}, timeout=120)
        return "reuse" if rc == 0 else "build"
    label = have["labels"].get(LABEL_DOCKERFILE)
    if policy == "auto" and label is not None and label != sha256(ESP / "Dockerfile"):
        return "build"
    return "reuse"


def obtain_toolchain(r: Runner, args, need_toolchain: bool) -> dict:
    """Reuse or build esp32tap-rust:build (see toolchain_plan), make sure the
    espressif/idf:release-v5.5 tag exists (the pinned digest on a fresh
    worker; the toolchain builds FROM it and the C++ smoke gate runs it), and
    return the exact image IDs the build and the QEMU gates are then pinned to. The decision and its cost go in the summary."""
    dockerfile = ESP / "Dockerfile"
    want = sha256(dockerfile)
    result: dict = dict(tag=TOOLCHAIN_TAG, dockerfile_sha256=want, policy=args.toolchain, pinned_base=BASE_IMAGE)
    if not need_toolchain:
        result["source"] = "not needed"
        return result
    log = r.out / "logs" / "toolchain.log"
    pinned = BASE_IMAGE.split("@", 1)[1]
    base = image_info(r, BASE_TAG)
    if base is None:
        r.say(f"toolchain: pulling pinned base {BASE_IMAGE}")
        rc, secs = r.run(["docker", "pull", "-q", BASE_IMAGE], log=log, timeout=1800)
        if rc:
            raise PrereqError(f"docker pull of the pinned base failed (exit {rc}); see {log}")
        result["base_pull_s"] = round(secs, 1)
        if r.run(["docker", "tag", BASE_IMAGE, BASE_TAG], log=log, timeout=60)[0]:
            raise PrereqError("docker tag of the pinned base failed")
        base = image_info(r, BASE_TAG)
        result["base_source"] = "pulled pinned digest"
    else:
        result["base_source"] = "local tag"
    result["base_image"] = base
    result["base_is_pinned"] = any(d.endswith(pinned) for d in (base or {}).get("repo_digests", []))
    if not result["base_is_pinned"]:
        r.say(f"toolchain: WARNING local {BASE_TAG} is not the pinned digest {pinned[:19]}...; the QEMU gates run on it")

    plan = toolchain_plan(r, args.toolchain)
    if plan == "reuse-missing":
        raise PrereqError(f"{TOOLCHAIN_TAG} is not present and --toolchain reuse forbids building it")
    if plan == "reuse":
        have = image_info(r, TOOLCHAIN_TAG)
        label = have["labels"].get(LABEL_DOCKERFILE)
        result.update(source="reused", image=have, build_s=0.0,
                      matches_dockerfile=None if label is None else label == want)
        if label is None:
            r.say(f"toolchain: reusing local {TOOLCHAIN_TAG} {have['id'][:19]} (built outside this runner; cannot "
                  f"prove it matches the Dockerfile at this ref)")
        elif label != want:
            r.say(f"toolchain: WARNING reusing {TOOLCHAIN_TAG} built from a different Dockerfile (--toolchain reuse)")
        return result

    t0 = time.monotonic()
    if ATTEST.exists():
        # Refs with build provenance: only an image built and labelled by
        # tools/build_image.sh passes build.sh. It builds FROM the
        # espressif/idf:release-v5.5 tag, which now points at the pinned digest.
        if not result["base_is_pinned"]:
            r.say(f"toolchain: WARNING building on a local {BASE_TAG} that is not the pinned digest")
        r.say(f"toolchain: building {TOOLCHAIN_TAG} with tools/build_image.sh; log {log}")
        rc, secs = r.run([str(ATTEST)], log=log, env={"RUST_IMAGE": TOOLCHAIN_TAG},
                         timeout=args.toolchain_timeout)
        if rc:
            raise PrereqError(f"tools/build_image.sh failed (exit {rc}); see {log}")
        result.update(source="built (build_image.sh, attested)", image=image_info(r, TOOLCHAIN_TAG),
                      build_s=round(time.monotonic() - t0, 1), docker_build_s=round(secs, 1), matches_dockerfile=True)
        return result
    buildkit = bool(r.capture(["docker", "buildx", "version"]))
    with tempfile.TemporaryDirectory(prefix="esp32tap-ctx-") as ctx:  # the Dockerfile COPYs nothing
        shutil.copy(dockerfile, Path(ctx) / "Dockerfile")
        argv = ["docker", "build", "-t", TOOLCHAIN_TAG, "--label", f"{LABEL_DOCKERFILE}={want}",
                "--label", f"{LABEL_BASE}={BASE_IMAGE}"]
        if buildkit:
            # Resolve the Dockerfile's floating FROM to the pinned digest, whatever
            # the local espressif/idf:release-v5.5 tag points at.
            argv += ["--progress=plain", "--build-context", f"{BASE_TAG}=docker-image://{BASE_IMAGE}"]
        elif not result["base_is_pinned"]:
            raise PrereqError(f"cannot pin the base without BuildKit and the local {BASE_TAG} is not {pinned[:19]}...")
        r.say(f"toolchain: building {TOOLCHAIN_TAG} on {BASE_IMAGE} (BuildKit={int(buildkit)}); log {log}")
        rc, secs = r.run(argv + [ctx], log=log, env={"DOCKER_BUILDKIT": "1" if buildkit else "0"},
                         timeout=args.toolchain_timeout)
    if rc:
        raise PrereqError(f"docker build of {TOOLCHAIN_TAG} failed (exit {rc}); see {log}")
    result.update(source="built", image=image_info(r, TOOLCHAIN_TAG), build_s=round(time.monotonic() - t0, 1),
                  docker_build_s=round(secs, 1), matches_dockerfile=True)
    return result


def reclaim(r: Runner, args, d: Path, log: Path) -> None:
    """build.sh recreates the output dir as root inside the container, and
    build*/ is TRACKED in git: left root-owned, the next forced checkout of the
    checkout cannot replace those files. Hand the directory back to this user."""
    if not d.exists() or d.stat().st_uid == os.getuid():
        return
    rc, _ = r.run(["docker", "run", "--rm", "--entrypoint", "chown", "-v", f"{d}:/out", args.rust_image_id,
                   "-R", f"{os.getuid()}:{os.getgid()}", "/out"], log=log, timeout=300)
    if rc:
        r.say(f"build: WARNING could not hand {d.name}/ back to uid {os.getuid()} (exit {rc})")


def build_firmware(r: Runner, args, images: list[str]) -> tuple[list[dict], dict]:
    steps, firmware = [], {}
    for image in images:
        log = r.out / "logs" / f"build-{image}.log"
        r.say(f"build: tools/build.sh ONLY={image}")
        env = {"ONLY": image, "RUST_IMAGE": args.rust_image_id}
        if args.cargo_cache:
            env["CARGO_CACHE"] = args.cargo_cache
        rc, secs = r.run(["bash", str(HERE / "build.sh")], cwd=ESP, log=log, env=env, timeout=args.build_timeout)
        steps.append(dict(name=f"build-{image}", kind="build", status="pass" if rc == 0 else "fail",
                          exit_code=rc, duration_s=round(secs, 1), log=str(log.relative_to(r.out))))
        synth_junit(r.out / "junit" / f"build-{image}.xml", f"build-{image}", rc, secs, log)
        d = ESP / BUILD_DIRS[image]
        reclaim(r, args, d, log)
        if rc:
            continue
        dest = r.out / "images" / BUILD_DIRS[image]
        dest.mkdir(parents=True, exist_ok=True)
        files = {}
        for name in IMAGE_FILES:
            if (d / name).is_file():
                files[name] = sha256(d / name)
                shutil.copy(d / name, dest / name)
        firmware[image] = dict(dir=BUILD_DIRS[image], sha256=files,
                               size_bytes=(d / "esp32tap.bin").stat().st_size if (d / "esp32tap.bin").exists() else 0)
    return steps, firmware


def run_gate(r: Runner, gate: Gate, py: str, args) -> dict:
    log = r.out / "logs" / f"{gate.name}.log"
    junit = r.out / "junit" / f"{gate.name}.xml"
    argv = [py if a == "{py}" else a for a in gate.argv]
    if gate.pytest:
        argv += ["-p", "no:cacheprovider", f"--junitxml={junit}", "-o", "junit_family=xunit2"]
        if args.xdist is not None:
            argv = [a for i, a in enumerate(argv) if not (a == "-n" or (i and argv[i - 1] == "-n"))]
            argv += ["-n", str(args.xdist) if args.xdist > 1 else "0"]
    r.say(f"gate {gate.name}: {' '.join(argv)}  (cwd {gate.cwd.relative_to(REPO)})")
    env = dict(gate.env, PYTHONDONTWRITEBYTECODE="1")
    qemu_image = args.idf_image_id if gate.base_qemu else args.rust_image_id
    if qemu_image:
        env["IDF_IMAGE"] = qemu_image
    if args.rust_image_id:
        # The harness re-derives the toolchain facts with build_image.sh
        # --check, and those facts record the image reference verbatim: the
        # gates must name the image exactly as the firmware build did.
        env["RUST_IMAGE"] = args.rust_image_id
    rc, secs = r.run(argv, cwd=gate.cwd, log=log, env=env, timeout=args.gate_timeout)
    rec = dict(name=gate.name, kind=gate.kind, command=argv, cwd=str(gate.cwd.relative_to(REPO)), exit_code=rc,
               duration_s=round(secs, 1), log=str(log.relative_to(r.out)), junit=str(junit.relative_to(r.out)))
    counts = parse_junit(junit) if gate.pytest else {}
    if gate.pytest and not counts:
        synth_junit(junit, gate.name, rc or 1, secs, log)
        counts = dict(tests=1, failures=1, errors=0, skipped=0, passed=0)
        rec["note"] = "pytest wrote no JUnit report"
        rc = rc or 1
    elif not gate.pytest:
        synth_junit(junit, gate.name, rc, secs, log)
        counts = log_counts(log) or dict(tests=1, failures=int(rc != 0), errors=0, skipped=0, passed=int(rc == 0))
    rec.update(counts)
    status = "pass" if rc == 0 else ("timeout" if rc == 124 else "fail")
    if status == "pass" and (counts.get("failures", 0) or counts.get("errors", 0)):
        status, rec["note"] = "fail", "exit status 0 but the report records failures"
    elif status == "pass" and gate.pytest and counts.get("passed", 0) == 0:
        status, rec["note"] = "fail", "no test passed (all skipped): a gate that runs nothing is not green"
    if status != "pass" and gate.pytest and not (counts.get("failures", 0) or counts.get("errors", 0)):
        # Keep junit.xml consistent with the verdict (an all-skipped or timed-out run).
        synth_junit(junit, gate.name, rc or 1, secs, log)
    rec["status"] = status
    r.say(f"gate {gate.name}: {status.upper()} in {secs:.0f}s "
          f"({counts.get('passed', 0)} passed, {counts.get('failures', 0)} failed, {counts.get('errors', 0)} errors, "
          f"{counts.get('skipped', 0)} skipped)")
    return rec


def merge_junit(out: Path, names: list[str]) -> None:
    root = ET.Element("testsuites", name="esp32tap-fleet-gates")
    for name in names:
        path = out / "junit" / f"{name}.xml"
        try:
            node = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        for suite in ([node] if node.tag == "testsuite" else node.findall("testsuite")):
            suite.set("name", f"{name}:{suite.get('name', name)}")
            root.append(suite)
    ET.ElementTree(root).write(out / "junit.xml", encoding="utf-8", xml_declaration=True)


def git_info() -> dict:
    def g(*a):
        try:
            return subprocess.run(["git", "-C", str(REPO), *a], capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    status = g("status", "--porcelain", "--untracked-files=no")
    return dict(commit=g("rev-parse", "HEAD"), describe=g("describe", "--always", "--dirty"),
                subject=g("log", "-1", "--format=%s"), tracked_changes=bool(status))


OUTPUT_ENTRIES = ("logs", "junit", "images", "summary.json", "junit.xml", "runner.log", ".gitignore", OUTPUT_MARKER)


def prepare_out(out: Path) -> None:
    """Never follows a symlink and only ever removes this runner's own entries."""
    if out.is_symlink() or any(p.is_symlink() for p in out.parents if p.exists() and p != Path("/") and
                               p.is_relative_to(REPO)):
        raise SystemExit(f"fleet_gates: refusing a symlinked --out {out}")
    if out.exists():
        entries = list(out.iterdir())
        if entries and not (out / OUTPUT_MARKER).is_file():
            raise SystemExit(f"fleet_gates: {out} is not empty and is not a previous fleet_gates output; refusing")
        for entry in entries:
            if entry.name not in OUTPUT_ENTRIES:
                raise SystemExit(f"fleet_gates: {out} holds {entry.name!r}, which this runner did not write; refusing")
        for entry in entries:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
    for sub in ("logs", "junit", "images"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    (out / OUTPUT_MARKER).write_text("written by tools/fleet_gates.py; replaced on the next run\n")
    (out / ".gitignore").write_text("*\n")  # a local run leaves no untracked noise


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gates", default="sweep", help="comma list of gates, groups and scenario files (default sweep)")
    ap.add_argument("--images", help="firmware images to build: comma list of prod,qemu,hw,hwproxy, or none "
                    "(default: what the selected gates need)")
    ap.add_argument("--shard", default="1/1", help="K/N: run the Kth of N duration-balanced slices")
    ap.add_argument("--toolchain", choices=["auto", "reuse", "build"], default="auto",
                    help="auto: reuse a local esp32tap-rust:build, else build; build: always rebuild")
    ap.add_argument("--xdist", type=int, help="override every pytest gate's -n (1 = serial)")
    ap.add_argument("--keep-going", action=argparse.BooleanOptionalAction, default=True,
                    help="run the remaining gates after a failure (default on)")
    ap.add_argument("--out", type=Path, default=REPO / "artifacts" / "fleet-gates")
    ap.add_argument("--cache", type=Path, default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
                    / "esp32tap-fleet-gates", help="pytest venv cache (outside the repo)")
    ap.add_argument("--cargo-cache", help="CARGO_CACHE for tools/build.sh (its default: /tmp/rustcargo)")
    ap.add_argument("--min-cpus", type=int, default=2)
    ap.add_argument("--min-mem-gib", type=float, default=4.0)
    ap.add_argument("--min-disk-gib", type=float, default=10.0)
    ap.add_argument("--gate-timeout", type=float, default=2400)
    ap.add_argument("--build-timeout", type=float, default=3600)
    ap.add_argument("--toolchain-timeout", type=float, default=3600)
    ap.add_argument("--list", action="store_true", help="print gates and groups, then exit")
    ap.add_argument("--plan", action="store_true", help="print this shard's gates and images as JSON, then exit")
    ap.add_argument("--pass-env", action="append", default=[], metavar="NAME",
                    help="let a credential-looking variable reach the gates (they are scrubbed by default)")
    args = ap.parse_args(argv)
    args.rust_image_id = TOOLCHAIN_TAG
    args.idf_image_id = None

    if args.list:
        for name, g in GATES.items():
            needs = f" needs={'+'.join(g.needs)}" if g.needs else ""
            print(f"{name:12} {g.kind:6} ~{g.weight:>3}s{needs}  {' '.join(g.argv)}")
        for name, members in GROUPS.items():
            print(f"group {name}: {','.join(members)}")
        return 0

    if args.xdist is not None and args.xdist < 0:
        raise SystemExit("fleet_gates: --xdist must be >= 0")
    PASS_ENV.update(args.pass_env)
    m = re.fullmatch(r"(\d+)/(\d+)", args.shard)
    if not m or not 1 <= int(m[1]) <= int(m[2]):
        raise SystemExit("fleet_gates: --shard must be K/N with 1 <= K <= N")
    k, n = int(m[1]), int(m[2])
    selected = resolve(args.gates)
    names = shard(selected, k, n) if n > 1 else selected
    gates = [GATES[x] for x in names]
    if args.images is not None:
        images = [] if args.images in ("", "none") else [i.strip() for i in args.images.split(",") if i.strip()]
        bad = [i for i in images if i not in BUILD_DIRS]
        if bad:
            raise SystemExit(f"fleet_gates: unknown image(s) {bad}; choose from {list(BUILD_DIRS)}")
    else:
        images = [i for i in BUILD_DIRS if any(i in g.needs for g in gates)]
    if not selected and args.images is None:
        raise SystemExit("fleet_gates: empty selection (use --gates none --images ... for a build-only run)")
    if args.plan:
        print(json.dumps(dict(shard=args.shard, gates=names, images=images)))
        return 0

    out = Path(os.path.abspath(args.out))
    prepare_out(out)
    r = Runner(out)
    started = time.time()
    t0 = time.monotonic()
    summary: dict = dict(schema="esp32tap-fleet-gates/1", started_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                         git=git_info(), selection=dict(spec=args.gates, shard=args.shard, gates=names,
                                                        images=images), phases={}, steps=[], gates=[])
    r.say(f"fleet_gates {args.shard}: gates={','.join(names) or '-'} images={','.join(images) or '-'} "
          f"commit={summary['git']['commit'][:12]}")
    exit_code = 0
    try:
        tp = time.monotonic()
        need_toolchain = bool(images)
        will_build = need_toolchain and shutil.which("docker") is not None and \
            toolchain_plan(r, args.toolchain) == "build"
        host = check_prereqs(r, args, gates, images, will_build_toolchain=will_build)
        summary["host"] = host
        if host["problems"]:
            raise PrereqError("; ".join(host["problems"]))
        py = ensure_pytest(r, args.cache) if any(g.pytest for g in gates) else sys.executable
        summary["pytest_python"] = py
        summary["phases"]["prereq_s"] = round(time.monotonic() - tp, 1)
        r.say(f"prereqs ok: {host['cpus']} CPUs, {host['mem_available_gib']} GiB free memory, "
              f"{host.get('docker_root_free_gib', host['repo_free_gib'])} GiB free disk, docker "
              f"{host.get('docker_server', '-')}")

        tp = time.monotonic()
        summary["toolchain"] = tc = obtain_toolchain(r, args, need_toolchain)
        args.rust_image_id = (tc.get("image") or {}).get("id") or TOOLCHAIN_TAG
        args.idf_image_id = (tc.get("base_image") or {}).get("id")
        summary["phases"]["toolchain_s"] = round(time.monotonic() - tp, 1)

        tp = time.monotonic()
        steps, summary["firmware"] = build_firmware(r, args, images)
        summary["steps"] = steps
        summary["phases"]["build_s"] = round(time.monotonic() - tp, 1)
        built = {s["name"][len("build-"):] for s in steps if s["status"] == "pass"}

        tp = time.monotonic()
        stop = False
        for gate in gates:
            missing = [i for i in gate.needs if i not in built]
            if stop or missing:
                why = "stopped after an earlier failure (--no-keep-going)" if stop else \
                    f"firmware image(s) {missing} not built"
                summary["gates"].append(dict(name=gate.name, kind=gate.kind, status="not-run", note=why,
                                             duration_s=0, tests=0, passed=0, failures=0, errors=0, skipped=0))
                r.say(f"gate {gate.name}: NOT RUN ({why})")
                continue
            rec = run_gate(r, gate, py, args)
            summary["gates"].append(rec)
            if rec["status"] != "pass" and not args.keep_going:
                stop = True
        summary["phases"]["gates_s"] = round(time.monotonic() - tp, 1)
    except BaseException as exc:  # noqa: BLE001 — recorded, then the verdict below is FAIL
        summary["error"] = f"{type(exc).__name__}: {exc}"
        r.say(f"ERROR: {summary['error']}")
        (r.out / "logs" / "runner-error.log").write_text(summary["error"] + "\n")
        synth_junit(r.out / "junit" / "runner.xml", "runner", 3, time.monotonic() - t0, r.out / "logs" / "runner-error.log")
        summary["steps"].append(dict(name="runner", kind="runner", status="fail", exit_code=3, duration_s=0,
                                     log="logs/runner-error.log"))
        exit_code = 3
        if not isinstance(exc, (PrereqError, Exception)):
            raise
    finally:
        summary["totals"] = dict(
            gates=len(summary["gates"]),
            gates_passed=sum(g["status"] == "pass" for g in summary["gates"]),
            gates_failed=sum(g["status"] != "pass" for g in summary["gates"]),
            build_steps_failed=sum(s["status"] != "pass" for s in summary["steps"]),
            **{key: sum(g.get(key, 0) for g in summary["gates"])
               for key in ("tests", "passed", "failures", "errors", "skipped")})
        if exit_code == 0 and (summary["totals"]["gates_failed"] or summary["totals"]["build_steps_failed"]):
            exit_code = 1
        summary["ok"] = exit_code == 0
        summary["exit_code"] = exit_code
        summary["wall_s"] = round(time.monotonic() - t0, 1)
        summary["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        merge_junit(out, [s["name"] for s in summary["steps"]] + [g["name"] for g in summary["gates"]
                                                                   if g["status"] != "not-run"])
        (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        t = summary["totals"]
        r.say(f"RESULT: {'PASS' if summary['ok'] else 'FAIL'}  gates {t['gates_passed']}/{t['gates']}  tests "
              f"{t['passed']} passed {t['failures']} failed {t['errors']} errors {t['skipped']} skipped  "
              f"wall {summary['wall_s']:.0f}s (started {time.strftime('%H:%M:%S', time.localtime(started))})")
        r.say(f"results: {out}/summary.json")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
