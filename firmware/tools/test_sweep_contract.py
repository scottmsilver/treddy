#!/usr/bin/env python3
"""Freeze the ordered release-sweep commands without executing the sweep."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from pathlib import Path


TOOLS_DIR = Path(__file__).resolve().parent
SWEEP_PATH = TOOLS_DIR / "sweep.sh"
FIXTURE_PATH = TOOLS_DIR / "fixtures" / "sweep_contract_base.json"


def read_sweep_source() -> str:
    return SWEEP_PATH.read_bytes().decode("utf-8")


def parse_contract(source: str) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    normal: list[dict[str, object]] = []
    deep: list[dict[str, object]] = []
    in_deep_block = False

    for line in source.splitlines():
        if line == 'if [ -n "${DEEP:-}" ]; then':
            in_deep_block = True
            continue
        if in_deep_block and line == "fi":
            in_deep_block = False
            continue
        if not re.match(r"^\s*run\s+", line):
            continue

        words = shlex.split(line)
        entry = {"name": words[1], "argv": words[2:]}
        (deep if in_deep_block else normal).append(entry)

    return normal, deep


def aggregate_contract_bytes(source: str) -> bytes:
    lines = source.splitlines(keepends=True)
    run_function_start = next(
        i for i, line in enumerate(lines) if line.startswith("run() {")
    )
    run_function_end = next(
        i
        for i in range(run_function_start, len(lines))
        if re.search(r"\bfi;\s*}\s*$", lines[i].rstrip("\r\n"))
    )
    deep_start = next(
        i
        for i, line in enumerate(lines)
        if line.rstrip("\r\n") == 'if [ -n "${DEEP:-}" ]; then'
    )
    deep_end = next(
        i
        for i in range(deep_start + 1, len(lines))
        if lines[i].rstrip("\r\n") == "fi"
    )

    run_function = "".join(lines[run_function_start : run_function_end + 1])
    post_deep_tail = "".join(lines[deep_end + 1 :])
    return (
        b"run_function\0"
        + run_function.encode("utf-8")
        + b"\0post_deep_tail\0"
        + post_deep_tail.encode("utf-8")
    )


def aggregate_contract_sha256(source: str) -> str:
    return hashlib.sha256(aggregate_contract_bytes(source)).hexdigest()


def sweep_sha256(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def matches_base_sweep_contract(source: str) -> bool:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return (
        fixture["aggregates_failures"] is True
        and aggregate_contract_sha256(source)
        == fixture["aggregate_contract_sha256"]
        and sweep_sha256(source) == fixture["sweep_sha256"]
    )


def test_release_sweep_contract() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    source = read_sweep_source()
    normal, deep = parse_contract(source)

    assert normal == fixture["normal"]
    assert deep == fixture["deep"]
    assert fixture["aggregates_failures"] is True
    assert (
        aggregate_contract_sha256(source)
        == fixture["aggregate_contract_sha256"]
    )
    assert sweep_sha256(source) == fixture["sweep_sha256"]


def test_aggregation_rejects_failure_reset_before_summary() -> None:
    source = read_sweep_source()
    mutated = source.replace(
        '\necho "SWEEP:',
        '\nfail=0\necho "SWEEP:',
        1,
    )

    assert mutated != source
    assert not matches_base_sweep_contract(mutated)


def test_aggregation_rejects_summary_before_run_commands() -> None:
    lines = read_sweep_source().splitlines(keepends=True)
    summary_index = next(
        i for i, line in enumerate(lines) if line.startswith('echo "SWEEP:')
    )
    final_lines = lines[summary_index : summary_index + 2]
    del lines[summary_index : summary_index + 2]
    first_run_index = next(
        i for i, line in enumerate(lines) if line.startswith("run ")
    )
    lines[first_run_index:first_run_index] = final_lines

    assert not matches_base_sweep_contract("".join(lines))


def test_aggregation_rejects_run_wrapper_that_ignores_argv() -> None:
    source = read_sweep_source()
    mutated = source.replace(
        'if "$@" >/tmp/sweep_$n.log 2>&1; then',
        "if true; then",
        1,
    )

    assert mutated != source
    assert not matches_base_sweep_contract(mutated)


def test_aggregation_rejects_early_return_from_run_wrapper() -> None:
    source = read_sweep_source()
    mutated = source.replace(
        'run() { local n="$1"; shift\n',
        'run() { local n="$1"; shift\n  return 0\n',
        1,
    )

    assert mutated != source
    assert not matches_base_sweep_contract(mutated)


def test_aggregation_rejects_early_exit_before_summary() -> None:
    source = read_sweep_source()
    mutated = source.replace(
        '\necho "SWEEP:',
        '\nexit 0\necho "SWEEP:',
        1,
    )

    assert mutated != source
    assert not matches_base_sweep_contract(mutated)


def test_aggregation_rejects_changed_accumulator_initialization() -> None:
    source = read_sweep_source()
    mutated = source.replace("\nfail=0\n", "\nfail=7\n", 1)

    assert mutated != source
    assert not matches_base_sweep_contract(mutated)


def test_aggregation_rejects_removed_accumulator_initialization() -> None:
    source = read_sweep_source()
    mutated = source.replace("\nfail=0\n", "\n", 1)

    assert mutated != source
    assert not matches_base_sweep_contract(mutated)


def test_aggregation_rejects_early_exit_before_deep_block() -> None:
    source = read_sweep_source()
    mutated = source.replace(
        '\nif [ -n "${DEEP:-}" ]; then',
        '\nexit 0\nif [ -n "${DEEP:-}" ]; then',
        1,
    )

    assert mutated != source
    assert not matches_base_sweep_contract(mutated)


def test_the_logring_host_tests_are_a_sweep_and_fleet_gate() -> None:
    """logring.rs's own tests (bounded eviction, tail limit, escaping) are
    the only tests of LogJson's retention bound, and they live in a crate
    that builds only for the ESP32. A test nothing runs is not a test: the
    sweep and the fleet's sweep group both run the same script."""
    import sys

    sys.path.insert(0, str(TOOLS_DIR))
    import fleet_gates

    normal, _ = parse_contract(read_sweep_source())
    want = ["bash", "tools/logring_host_test.sh"]
    assert {"name": "logring", "argv": want} in normal
    gate = fleet_gates.GATES["logring"]
    assert gate.argv == want and gate.cwd == fleet_gates.ESP
    assert "logring" in fleet_gates.GROUPS["sweep"] and "logring" in fleet_gates.GROUPS["host"]


# ---------------------------------------------------------------------------
# SCENARIO MEMBERSHIP (Task 7 review #7). The frozen fixture above pins what
# sweep.sh runs today. It cannot notice a scenario file that NOTHING runs:
# when the HTTP scenarios were deleted, most BLE scenario files turned out
# to be in no gate at all. These tests derive membership from the directory.
# ---------------------------------------------------------------------------

QEMU_SCENARIOS = TOOLS_DIR / "qemu_scenarios"
SWEEP_QEMU_PREFIX = ["env", "-C", "tools/qemu_scenarios", "python3", "-m", "pytest"]

#: The fast selector's per-policy QEMU subsets, deliberately SMALLER than the
#: sweep: a change in one area runs that area's scenarios, not all of them.
#: Changing a subset is a decision, so it is spelled out here.
FAST_QEMU_SUBSETS = {
    "program-host": set(),
    "program-control": {"test_ble_program.py", "test_ble_attacks.py"},
    "safety": {"test_normal_exit.py", "test_ble_attacks.py"},
    "ble": {"test_ble_degraded_safety.py", "test_ble_control_point.py"},
    "docs": set(),
    "broad": set(),
}


def discovered_scenarios() -> set[str]:
    return {p.name for p in QEMU_SCENARIOS.glob("test_*.py")}


def sweep_scenarios() -> dict[str, dict[str, object]]:
    normal, deep = parse_contract(read_sweep_source())
    out: dict[str, dict[str, object]] = {}
    for entry in normal + deep:
        argv = entry["argv"]
        if argv[: len(SWEEP_QEMU_PREFIX)] == SWEEP_QEMU_PREFIX:
            file = argv[len(SWEEP_QEMU_PREFIX)]
            assert file not in out, f"{file} is run twice by sweep.sh"
            out[file] = entry
    return out


def test_every_scenario_file_is_a_sweep_gate() -> None:
    found = discovered_scenarios()
    assert any(name.startswith("test_ble_") for name in found)
    swept = set(sweep_scenarios())
    assert found - swept == set(), f"scenario files no sweep gate runs: {sorted(found - swept)}"
    assert swept - found == set(), f"sweep.sh names missing scenario files: {sorted(swept - found)}"


def test_fleet_gates_run_the_same_scenarios_as_the_sweep() -> None:
    import fleet_gates

    swept = sweep_scenarios()
    fleet = {
        g.argv[3]: g
        for g in fleet_gates.GATES.values()
        if g.pytest and Path(g.cwd) == QEMU_SCENARIOS
    }
    assert set(fleet) == set(swept), (
        f"fleet-only: {sorted(set(fleet) - set(swept))}, sweep-only: {sorted(set(swept) - set(fleet))}"
    )
    for file, gate in fleet.items():
        entry = swept[file]
        assert gate.name == entry["name"], (file, gate.name, entry["name"])
        # The same file, -q, -n and -k (fleet_gates: "keep the two in step").
        assert gate.argv[3:] == entry["argv"][len(SWEEP_QEMU_PREFIX):], (file, gate.argv, entry["argv"])
        assert gate.name in fleet_gates.GROUPS["qemu"], gate.name
        assert gate.name in fleet_gates.GROUPS["sweep"], gate.name


def test_fast_selector_targets_exist_and_are_the_explicit_subsets() -> None:
    import fast_select

    swept = set(sweep_scenarios())
    assert set(fast_select._POLICIES) == set(FAST_QEMU_SUBSETS)
    for name, policy in fast_select._POLICIES.items():
        files = set()
        for argv in policy.qemu_argv:
            assert argv[:3] == ("env", "-C", f"{fast_select.RS}/tools/qemu_scenarios"), argv
            file = argv[6]
            assert (QEMU_SCENARIOS / file).is_file(), f"{name}: {file} does not exist"
            assert file in swept, f"{name}: {file} is in no sweep gate"
            files.add(file)
        assert files == FAST_QEMU_SUBSETS[name], (name, sorted(files))
        assert len(files) < len(swept), f"{name} is not a subset of the sweep"


def test_image_info_keeps_the_label_that_detects_a_stale_toolchain() -> None:
    import json

    import fleet_gates

    class Docker:
        def capture(self, *_args, **_kwargs) -> str:
            labels = {fleet_gates.LABEL_DOCKERFILE: "abc", fleet_gates.LABEL_BASE: "base", "other": "x"}
            return json.dumps({"Id": "i", "Config": {"Labels": labels}})

    info = fleet_gates.image_info(Docker(), "ref")
    assert info["labels"] == {fleet_gates.LABEL_DOCKERFILE: "abc", fleet_gates.LABEL_BASE: "base"}
