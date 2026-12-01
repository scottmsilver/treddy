"""The flash-erase pacer (bd precor-9_3x-dh2) stays wired in, and its gate catches it when it is not.

On Rev E board 1, back-to-back sector erases chattered and then opened the
relay, and one 64 KB erase froze the pulses for 94-98 ms. Paced, the same bursts
moved the contacts zero times. The pacer is a link-time --wrap, so the risk is
quiet loss, not a wrong answer: these tests pin each place it is wired in and
prove the ELF gate tells the two images apart.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RS = ROOT / "firmware" / "esp32_rs"
sys.path.insert(0, str(RS / "tools"))

import check_flash_pace  # noqa: E402

# Disassembly in the shape xtensa objdump prints, cut down to what the gate reads.
PACED = """
42009e00 <__wrap_esp_partition_erase_range>:
42009e10:\tcall8\t4200b578 <esp_partition_erase_range>
42009e40:\tcall8\t4200b578 <esp_partition_erase_range>
4200b578 <esp_partition_erase_range>:
4200b580:\tj\t4200b590 <esp_partition_erase_range+0x18>
4200b590:\tcall8\t4200c000 <esp_flash_erase_region>
4200c000 <esp_flash_erase_region>:
4200c010:\tretw.n
42011fbc <_ZN3nvs12NVSPartition11erase_rangeEjj>:
42011fd0:\tcall8\t42009e00 <__wrap_esp_partition_erase_range>
42020000 <littlefs_esp_part_erase>:
42020010:\tcall8\t42009e00 <__wrap_esp_partition_erase_range>
"""

UNPACED = """
4200b4e4 <esp_partition_erase_range>:
4200b500:\tcall8\t4200c000 <esp_flash_erase_region>
4200c000 <esp_flash_erase_region>:
4200c010:\tretw.n
42011fbc <_ZN3nvs12NVSPartition11erase_rangeEjj>:
42011fd0:\tcall8\t4200b4e4 <esp_partition_erase_range>
42020000 <littlefs_esp_part_erase>:
42020010:\tcall8\t4200b4e4 <esp_partition_erase_range>
"""

REAL_AT = 0x4200B578


def problems(disassembly: str, words: dict[int, list[int]] | None = None) -> list[str]:
    return check_flash_pace.check(check_flash_pace.references(disassembly, words or {}))


def add(image: str, function: str, line: str) -> str:
    return image + f"42030000 <{function}>:\n42030010:\t{line}\n"


def test_a_paced_image_passes() -> None:
    # Including esp_partition_erase_range jumping inside its own body.
    assert problems(PACED) == []


def test_an_image_without_the_pacer_fails_and_names_the_unpaced_callers() -> None:
    found = problems(UNPACED)
    assert any("not in the image" in p for p in found)
    unpaced = next(p for p in found if "around the pacer" in p)
    assert "littlefs_esp_part_erase" in unpaced and "NVSPartition" in unpaced


def test_an_image_that_never_erases_flash_passes() -> None:
    # Production without the `net` tier has no flash writer at all, so the
    # linker has nothing to redirect and leaves the unused wrapper out.
    image = "42001000 <app_main>:\n42001010:\tcall8\t42002000 <esp_timer_get_time>\n"
    assert problems(image) == []


def test_one_caller_that_escaped_the_wrap_fails_the_image() -> None:
    found = problems(add(PACED, "esp_ota_begin", "call8\t4200b578 <esp_partition_erase_range>"))
    assert len(found) == 1 and "esp_ota_begin" in found[0]


# Each of these passed the first version of the gate (codex, 2026-11-28).
def test_a_tail_call_is_a_caller() -> None:
    assert problems(add(PACED, "erase_tail", "j\t4200b578 <esp_partition_erase_range>"))


def test_a_jump_into_the_middle_from_unrelated_code_is_reported_not_counted() -> None:
    # Board 1's bring-up image: objdump decodes data inside mbedTLS
    # gcm_gen_table as `j <esp_partition_erase_range+0x36>`.
    suspect: list[str] = []
    image = add(PACED, "gcm_gen_table", "j\t4200b5ae <esp_partition_erase_range+0x36>")
    found = check_flash_pace.references(image, {}, suspect)
    assert check_flash_pace.check(found) == [] and len(suspect) == 1 and "gcm_gen_table" in suspect[0]


def test_an_l32r_whose_value_falls_inside_the_function_is_not_a_reference() -> None:
    image = add(PACED, "table", "l32r\ta9, 42001250 <_stext+0x1230> (4200b590 <esp_partition_erase_range+0x18>)")
    assert problems(image) == []


def test_a_call_into_the_middle_of_the_function_is_a_caller() -> None:
    assert problems(add(PACED, "erase_mid", "call8\t4200b57c <esp_partition_erase_range+0x4>"))


def test_a_mid_function_call_decoded_from_unsymbolled_bytes_is_reported_not_counted() -> None:
    # The safety-integration hw image: the IRAM literal pool between
    # `_iram_text_start` and the first function symbol (`ipc_task`) has no
    # function symbol, so objdump labels it `ipc_task-0xf24` and decodes its
    # words as instructions; one decoded as `call12 <esp_flash_erase_region+0x34>`.
    # A windowed call cannot land past `entry`, and no function owns the bytes.
    suspect: list[str] = []
    windowed = PACED.replace("4200c010:\tretw.n", "4200c000:\tentry\ta1, 80\n4200c010:\tretw.n")
    image = add(windowed, "ipc_task-0xf24", "call12\t4200c034 <esp_flash_erase_region+0x34>")
    found = check_flash_pace.references(image, {}, suspect)
    assert check_flash_pace.check(found) == [] and len(suspect) == 1 and "ipc_task-0xf24" in suspect[0]


def test_an_entry_call_from_unsymbolled_bytes_is_still_a_caller() -> None:
    assert problems(add(PACED, "ipc_task-0xf24", "call8\t4200c000 <esp_flash_erase_region>"))


def test_a_mid_call_from_unsymbolled_bytes_into_a_non_windowed_function_is_a_caller() -> None:
    # PACED's erase function has no `entry`: a call0-ABI body may be entered
    # anywhere a real call lands, so the call counts.
    assert problems(add(PACED, "ipc_task-0xf24", "call0\t4200c010 <esp_flash_erase_region+0x10>"))


def test_a_call_from_unsymbolled_bytes_to_an_alternate_entry_is_still_a_caller() -> None:
    image = PACED.replace("4200c010:\tretw.n", "4200c008:\tentry\ta1, 32\n4200c010:\tretw.n")
    assert problems(add(image, "ipc_task-0xf24", "call8\t4200c008 <esp_flash_erase_region+0x8>"))


def test_a_desynced_windowed_mid_call_inside_a_named_function_is_reported_not_counted() -> None:
    # GCC emits 2-byte `00 00` alignment padding between switch cases (seen in
    # `httpd_resp_send_err` on the offboarded hw ELF), desyncing `objdump -d`
    # into a bogus `call4 <esp_partition_erase_range+0x24>`. A windowed call
    # cannot legally enter a windowed function past `entry`, so it is reported
    # in `suspect`; a non-windowed `call0` or a call to an alternate `entry`
    # from a named function still fails the check.
    suspect: list[str] = []
    windowed = PACED.replace(
        "4200b578 <esp_partition_erase_range>:\n",
        "4200b578 <esp_partition_erase_range>:\n4200b578:\tentry\ta1, 32\n",
    )
    image = add(windowed, "httpd_resp_send_err", "call4\t4200b59c <esp_partition_erase_range+0x24>")
    found = check_flash_pace.references(image, {}, suspect)
    assert check_flash_pace.check(found) == [] and len(suspect) == 1 and "httpd_resp_send_err" in suspect[0]
    assert problems(add(windowed, "sneaky", "call0\t4200b59c <esp_partition_erase_range+0x24>"))
    alt_entry = windowed.replace(
        "4200b580:\tj",
        "4200b580:\tentry\ta1, 32\n4200b583:\tj",
    )
    assert problems(add(alt_entry, "sneaky", "call4\t4200b580 <esp_partition_erase_range+0x8>"))


def test_a_long_call_through_a_literal_is_credited_to_its_loader() -> None:
    image = add(PACED, "erase_long", "l32r\ta8, 42029ff0 <_stext+0x1ff0>\n42030013:\tcallx8\ta8")
    found = problems(image, {REAL_AT: [0x42029FF0]})
    assert len(found) == 1 and "erase_long" in found[0]


def test_an_address_stored_as_data_is_a_caller() -> None:
    found = problems(PACED, {REAL_AT: [0x3FC90010]})
    assert len(found) == 1 and "data at 0x3fc90010" in found[0]


def test_erasing_below_the_partition_layer_fails() -> None:
    assert problems(add(PACED, "raw_eraser", "call8\t4200c000 <esp_flash_erase_region>"))
    chip = PACED + "4200d000 <esp_flash_erase_chip>:\n4200d010:\tretw.n\n"
    assert problems(add(chip, "wipe", "call8\t4200d000 <esp_flash_erase_chip>"))


def test_the_wrap_is_wired_into_both_firmwares_and_gated_in_the_product_build() -> None:
    component = (RS / "components" / "flash_pace" / "CMakeLists.txt").read_text(encoding="utf-8")
    assert '"-Wl,--wrap=esp_partition_erase_range"' in component
    cargo = (RS / "esp32tap" / "Cargo.toml").read_text(encoding="utf-8")
    assert 'component_dirs = ["../components/flash_pace"]' in cargo
    bringup = (RS / "experiments" / "board_bringup" / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "components/flash_pace" in bringup
    build = (RS / "tools" / "build.sh").read_text(encoding="utf-8")
    # The snapshot builder names the ELF by $APP_NAME (esp32tap for every
    # firmware image; only the DevKit bundle differs and is not paced).
    assert 'check_flash_pace.py" "$T/$APP_NAME"' in build
    assert "APP_NAME=esp32tap" in build


def test_the_pause_is_at_least_what_board_1_needed() -> None:
    # Board 1: a 1-tick pause after each erase still chattered; 2 ticks was clean.
    header = (RS / "components" / "flash_pace" / "include" / "flash_pace.h").read_text(encoding="utf-8")
    ticks = int(re.search(r"#define FLASH_PACE_TICKS (\d+)", header).group(1))
    assert ticks >= 2
