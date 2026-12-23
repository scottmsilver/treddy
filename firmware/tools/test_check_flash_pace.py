"""check_flash_pace: what counts as reaching a flash erase around the pacer."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_flash_pace as fp  # noqa: E402

GUARDED = """\
403872c0 <esp_flash_erase_region>:
403872c0:\t00a136        \tentry\ta1, 80
42000000 <esp_partition_erase_range>:
42000000:\t004136        \tentry\ta1, 32
42000003:\t2bcce5        \tcall8\t403872c0 <esp_flash_erase_region>
42000100 <__wrap_esp_partition_erase_range>:
42000100:\t004136        \tentry\ta1, 32
42000103:\t2bcce5        \tcall8\t42000000 <esp_partition_erase_range>
"""


def found(extra: str):
    return fp.check(fp.references(GUARDED + extra, {}, []))


def test_the_paced_chain_alone_passes():
    assert found("") == []


def test_a_direct_call_from_elsewhere_fails():
    extra = """\
42001000 <rogue>:
42001000:\t004136        \tentry\ta1, 32
42001003:\t2bcce5        \tcall8\t403872c0 <esp_flash_erase_region>
"""
    assert found(extra) == ["esp_flash_erase_region is reached around the pacer by: rogue"]


def test_a_call_into_the_middle_is_data_not_a_caller():
    # The hardware image after the R7 TLS glue: a rodata pointer (0x3c126605)
    # in the IRAM literal pool decodes as `call0` into the middle of the erase.
    # A windowed function cannot be entered past its `entry`, so it is the same
    # case as the mid-function jumps already treated as data.
    extra = """\
40374404 <ipc_task-0xf24>:
40374c94:\t126605        \tcall0\t403872f8 <esp_flash_erase_region+0x38>
"""
    suspect: list[str] = []
    refs = fp.references(GUARDED + extra, {}, suspect)
    assert fp.check(refs) == []
    assert suspect and "ipc_task-0xf24" in suspect[0]
