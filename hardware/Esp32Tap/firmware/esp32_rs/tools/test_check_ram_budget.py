"""check_ram_budget: the boot heap's start, read from a synthetic ELF."""

from __future__ import annotations

import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_ram_budget as rb  # noqa: E402


def elf(sections: dict[str, tuple[int, int]]) -> bytes:
    """A minimal ELF32 LE: a header, a string table and these sections."""
    names = b"\0" + b"".join(n.encode() + b"\0" for n in [*sections, ".shstrtab"])
    shoff = 52 + len(names)
    headers = [struct.pack("<10I", *([0] * 10))]
    off = 1
    for name, (addr, size) in sections.items():
        headers.append(struct.pack("<10I", off, 1, 3, addr, 0, size, 0, 0, 4, 0))
        off += len(name) + 1
    headers.append(struct.pack("<10I", off, 3, 0, 0, 52, len(names), 0, 0, 1, 0))
    head = bytearray(52)
    head[:6] = b"\x7fELF\x01\x01"
    struct.pack_into("<H", head, 0x12, 94)  # EM_XTENSA
    struct.pack_into("<I", head, 0x20, shoff)
    struct.pack_into("<HHH", head, 0x2E, 40, len(headers), len(headers) - 1)
    return bytes(head) + names + b"".join(headers)


def image(heap_start: int) -> bytes:
    return elf(
        {
            ".dram0.dummy": (rb.DRAM_LOW, 72448),
            ".dram0.data": (rb.DRAM_LOW + 72448, 65000),
            ".dram0.bss": (rb.DRAM_LOW + 137448, 42320),
            rb.HEAP_START: (heap_start, 0),
        }
    )


def run(tmp_path, blob: bytes, *extra: str) -> int:
    path = tmp_path / "app.elf"
    path.write_bytes(blob)
    return rb.main([str(path), *extra])


def test_the_last_image_proven_on_board_1_is_exactly_the_budget(tmp_path):
    # 95d25dc: heap_start 0x3FCB3E38 - 0x3FC88000 = 179,768 B.
    assert run(tmp_path, image(rb.DRAM_LOW + rb.STATIC_DRAM_BUDGET)) == 0


def test_the_integration_image_that_could_not_advertise_fails(tmp_path, capsys):
    # b210129: 194,848 B, 15,080 over. Board 1 refused the advertisement.
    assert run(tmp_path, image(rb.DRAM_LOW + 194_848)) == 1
    assert "OVER BUDGET" in capsys.readouterr().out


def test_one_byte_over_fails(tmp_path):
    assert run(tmp_path, image(rb.DRAM_LOW + rb.STATIC_DRAM_BUDGET + 1)) == 1


def test_an_image_without_the_heap_marker_is_an_error_not_a_pass(tmp_path):
    blob = elf({".dram0.data": (rb.DRAM_LOW, 10)})
    assert run(tmp_path, blob) == 2


def test_a_marker_outside_internal_dram_is_an_error(tmp_path):
    assert run(tmp_path, image(0x3FD00000)) == 2


def test_not_an_elf_is_an_error(tmp_path):
    assert run(tmp_path, b"nope" * 20) == 2


def test_a_truncated_header_is_an_error_not_a_crash(tmp_path):
    assert run(tmp_path, b"\x7fELF\x01") == 2


def test_a_section_name_running_off_the_string_table_is_an_error(tmp_path):
    blob = bytearray(image(rb.DRAM_LOW + 1000))
    # Point the last section header's name past the end of the file.
    (shoff,) = struct.unpack_from("<I", blob, 0x20)
    (shnum,) = struct.unpack_from("<H", blob, 0x30)
    struct.pack_into("<I", blob, shoff + (shnum - 2) * 40, 0xFFFF)
    assert run(tmp_path, bytes(blob)) == 2


def test_an_elf_for_another_machine_is_an_error(tmp_path):
    blob = bytearray(image(rb.DRAM_LOW + 1000))
    struct.pack_into("<H", blob, 0x12, 40)  # EM_ARM
    assert run(tmp_path, bytes(blob)) == 2
