"""tools/route/autoroute.py without Freerouting, pcbnew or kicad-cli.

Each external step is replaced by a stub, so these check only the wrapper's
own rules: the input board survives a failed or partial route, the cached
router is hashed before every run, every step has a timeout, and a DRC
failure exits cleanly.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

AUTOROUTE = Path(__file__).resolve().parents[1] / "tools" / "route" / "autoroute.py"
ORIGINAL = "(kicad_pcb original)\n"
ROUTED = "(kicad_pcb routed)\n"


def load(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("autoroute_under_test", AUTOROUTE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ar(monkeypatch):
    return load(monkeypatch)


@pytest.fixture
def stubbed(ar, tmp_path, monkeypatch):
    """Freerouting, the pcbnew steps and DRC all stubbed; `left` sets the unrouted count."""
    board = tmp_path / "board.kicad_pcb"
    board.write_text(ORIGINAL)
    state = {"left": 0, "calls": []}
    monkeypatch.setattr(ar, "fetch_tool", lambda: tmp_path / "fake-router")

    def run_step(step, *args):
        state["calls"].append((step, *args))
        if step == "_import":
            Path(args[2]).write_text(ROUTED)
        return 0

    def router(command, **kwargs):
        Path(command[command.index("-do") + 1]).write_text("(session)")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(ar, "run_step", run_step)
    monkeypatch.setattr(ar.subprocess, "run", router)
    monkeypatch.setattr(ar, "unrouted", lambda pcb: state["left"])
    state["board"] = board
    return state


def run_main(ar, monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["autoroute.py", *map(str, argv)])
    with pytest.raises(SystemExit) as exit_info:
        ar.main()
    return exit_info.value.code


def test_incomplete_route_leaves_the_input_board_untouched(ar, stubbed, monkeypatch):
    stubbed["left"] = 3
    assert run_main(ar, monkeypatch, stubbed["board"]) == 1
    assert stubbed["board"].read_text() == ORIGINAL


def test_incomplete_route_does_not_write_a_separate_out_either(ar, stubbed, monkeypatch, tmp_path):
    stubbed["left"] = 3
    out = tmp_path / "routed.kicad_pcb"
    assert run_main(ar, monkeypatch, stubbed["board"], "-o", out) == 1
    assert not out.exists()


def test_keep_partial_writes_the_partial_board(ar, stubbed, monkeypatch, tmp_path):
    stubbed["left"] = 3
    out = tmp_path / "routed.kicad_pcb"
    assert run_main(ar, monkeypatch, stubbed["board"], "-o", out, "--keep-partial") == 1
    assert out.read_text() == ROUTED and stubbed["board"].read_text() == ORIGINAL


def test_complete_route_replaces_out(ar, stubbed, monkeypatch):
    assert run_main(ar, monkeypatch, stubbed["board"]) in (0, None)
    assert stubbed["board"].read_text() == ROUTED
    imported = [call for call in stubbed["calls"] if call[0] == "_import"]
    assert imported and Path(imported[0][3]) != stubbed["board"]  # routed into a candidate


def test_drc_failure_leaves_the_board_and_exits_cleanly(ar, stubbed, monkeypatch):
    def broken(pcb):
        raise SystemExit("kicad-cli DRC failed")
    monkeypatch.setattr(ar, "unrouted", broken)
    code = run_main(ar, monkeypatch, stubbed["board"])
    assert code and code != 0
    assert stubbed["board"].read_text() == ORIGINAL


@pytest.mark.parametrize("failure", ["called", "json", "timeout"])
def test_unrouted_turns_drc_errors_into_a_clean_exit(ar, monkeypatch, tmp_path, failure):
    def run(command, **kwargs):
        if failure == "called":
            raise subprocess.CalledProcessError(3, command, stderr=b"boom")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
        Path(command[command.index("-o") + 1]).write_text("{not json")
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(ar.subprocess, "run", run)
    with pytest.raises(SystemExit) as exit_info:
        ar.unrouted(str(tmp_path / "b.kicad_pcb"))
    assert isinstance(exit_info.value.code, str) and "DRC" in exit_info.value.code


def test_unrouted_counts_and_uses_the_kicad_cli_constant_with_a_timeout(monkeypatch, tmp_path):
    ar = load(monkeypatch, KICAD_CLI="/opt/kicad/bin/kicad-cli")
    seen = {}

    def run(command, **kwargs):
        seen.update(command=command, kwargs=kwargs)
        Path(command[command.index("-o") + 1]).write_text(json.dumps({"unconnected_items": [1, 2]}))
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(ar.subprocess, "run", run)
    assert ar.unrouted(str(tmp_path / "b.kicad_pcb")) == 2
    assert seen["command"][0] == ar.KICAD_CLI == "/opt/kicad/bin/kicad-cli"
    assert seen["kwargs"]["timeout"] == ar.DRC_TIMEOUT > 0


def test_kicad_cli_defaults_to_the_path_lookup(monkeypatch):
    monkeypatch.delenv("KICAD_CLI", raising=False)
    assert load(monkeypatch).KICAD_CLI == "kicad-cli"


def test_pcbnew_steps_have_a_timeout(ar, monkeypatch):
    seen = {}

    def run(command, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(ar.subprocess, "run", run)
    assert ar.run_step("_export", "a", "b") == 0
    assert seen["timeout"] == ar.STEP_TIMEOUT > 0


def test_a_hung_pcbnew_step_exits_cleanly(ar, monkeypatch):
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    monkeypatch.setattr(ar.subprocess, "run", run)
    with pytest.raises(SystemExit) as exit_info:
        ar.run_step("_export", "a", "b")
    assert "timed out" in str(exit_info.value.code)


def test_the_pinned_router_hash_is_the_verified_one(ar):
    assert ar.FR_EXE_SHA256 == "b2f9227b9fca5f63b0f48b678fc269b86fb8fd36ccc35e538e16ba069f6d3e65"


def test_a_tampered_cached_router_is_refused(ar, monkeypatch, tmp_path):
    monkeypatch.setattr(ar, "CACHE", tmp_path)
    (tmp_path / f"freerouting-cli-{ar.FR_VERSION}").write_bytes(b"not the router")
    with pytest.raises(SystemExit) as exit_info:
        ar.fetch_tool()
    assert "sha256" in str(exit_info.value.code)


def test_a_cached_router_with_the_pinned_hash_is_used(ar, monkeypatch, tmp_path):
    exe = tmp_path / f"freerouting-cli-{ar.FR_VERSION}"
    exe.write_bytes(b"pretend router")
    monkeypatch.setattr(ar, "CACHE", tmp_path)
    monkeypatch.setattr(ar, "FR_EXE_SHA256", hashlib.sha256(b"pretend router").hexdigest())
    assert ar.fetch_tool() == exe


def test_the_router_is_hashed_on_every_run_not_only_the_first(ar, monkeypatch, tmp_path):
    exe = tmp_path / f"freerouting-cli-{ar.FR_VERSION}"
    exe.write_bytes(b"pretend router")
    monkeypatch.setattr(ar, "CACHE", tmp_path)
    monkeypatch.setattr(ar, "FR_EXE_SHA256", hashlib.sha256(b"pretend router").hexdigest())
    ar.fetch_tool()
    exe.write_bytes(b"swapped later")
    with pytest.raises(SystemExit):
        ar.fetch_tool()


def test_gen_pcb_asks_for_the_partial_board_it_repairs():
    # gen_pcb's repair rounds read the routed board even when connections remain.
    source = (AUTOROUTE.parents[1] / "gen_pcb.py").read_text(encoding="utf-8")
    assert '"--keep-partial"' in source


def test_the_project_saved_with_the_candidate_moves_with_it(ar, stubbed, monkeypatch, tmp_path):
    def run_step(step, *args):
        if step == "_import":  # pcbnew.SaveBoard writes a .kicad_pro beside the board
            Path(args[2]).write_text(ROUTED)
            Path(args[2]).with_suffix(".kicad_pro").write_text("{}")
        return 0
    monkeypatch.setattr(ar, "run_step", run_step)
    out = tmp_path / "routed.kicad_pcb"
    assert run_main(ar, monkeypatch, stubbed["board"], "-o", out) in (0, None)
    assert out.read_text() == ROUTED and out.with_suffix(".kicad_pro").read_text() == "{}"


def test_a_missing_pcbnew_python_exits_cleanly(ar, monkeypatch):
    def run(command, **kwargs):
        raise FileNotFoundError(2, "No such file", command[0])
    monkeypatch.setattr(ar.subprocess, "run", run)
    with pytest.raises(SystemExit) as exit_info:
        ar.run_step("_export", "a", "b")
    assert isinstance(exit_info.value.code, str) and "pcbnew" in exit_info.value.code


def test_an_existing_project_beside_out_is_never_replaced(ar, stubbed, monkeypatch):
    def run_step(step, *args):
        if step == "_import":
            Path(args[2]).write_text(ROUTED)
            Path(args[2]).with_suffix(".kicad_pro").write_text("{stub}")
        return 0
    monkeypatch.setattr(ar, "run_step", run_step)
    project = stubbed["board"].with_suffix(".kicad_pro")
    project.write_text("{the user's rules}")
    assert run_main(ar, monkeypatch, stubbed["board"]) in (0, None)
    assert stubbed["board"].read_text() == ROUTED and project.read_text() == "{the user's rules}"
