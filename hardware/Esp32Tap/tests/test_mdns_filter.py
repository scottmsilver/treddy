"""The mDNS RX storm filter (bd precor-9_3x-wxcs) drops foreign LAN storms before
they pin Wi-Fi RX buffers, accepts every query/conflict for our host/service,
and stays wired in via -Wl,--wrap=_mdns_send_rx_action.
"""

from __future__ import annotations

import ctypes
import random
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RS = ROOT / "firmware" / "esp32_rs"
sys.path.insert(0, str(RS / "tools"))

import check_mdns_filter  # noqa: E402


def _name(*labels: str) -> bytes:
    out = b""
    for lab in labels:
        b = lab.encode("ascii")
        out += bytes([len(b)]) + b
    return out + b"\x00"


def _storm_replay_response(rng: random.Random) -> bytes:
    """Exact packet shape emitted by hardware/Esp32Tap/tools/storm_replay.py."""
    inst = "storm-%06x" % rng.getrandbits(24)
    svc = rng.choice(["_googlecast", "_airplay", "_raop", "_spotify-connect", "_hap", "_companion-link"])
    answers = []
    for _ in range(rng.randint(1, 4)):
        rdata = _name(inst + "-" + "x" * rng.randint(0, 40), svc, "_tcp", "local")
        answers.append(_name(svc, "_tcp", "local") + struct.pack(">HHIH", 12, 1, 120, len(rdata)) + rdata)
    txt = b"".join(bytes([n]) + b"k" * n for n in [rng.randint(8, 60) for _ in range(rng.randint(0, 4))]) or b"\x00"
    answers.append(_name(inst, svc, "_tcp", "local") + struct.pack(">HHIH", 16, 0x8001, 4500, len(txt)) + txt)
    header = struct.pack(">HHHHHH", 0, 0x8400, 0, len(answers), 0, 0)
    return header + b"".join(answers)


def _query(qname: bytes, qtype: int = 12, qclass: int = 1) -> bytes:
    return struct.pack("!HHHHHH", 0, 0x0000, 1, 0, 0, 0) + qname + struct.pack("!HH", qtype, qclass)


def _rr(name: bytes, rtype: int, rdata: bytes, rclass: int = 1, ttl: int = 120) -> bytes:
    return name + struct.pack("!HHIH", rtype, rclass, ttl, len(rdata)) + rdata


def _response(*rrs: bytes, flags: int = 0x8400, ns: int = 0, ar: int = 0) -> bytes:
    an = len(rrs) - ns - ar
    return struct.pack("!HHHHHH", 0, flags, 0, an, ns, ar) + b"".join(rrs)


@pytest.fixture(scope="module")
def mdns_filter_lib():
    """Compile components/mdns_filter/mdns_filter.c on the host with strict
    warnings and return its ctypes handle."""
    src = RS / "components" / "mdns_filter" / "mdns_filter.c"
    inc = RS / "components" / "mdns_filter" / "include"
    with tempfile.TemporaryDirectory(prefix="mdns-filter-host-") as td:
        so = Path(td) / "libmdns_filter.so"
        subprocess.run(
            [
                "cc",
                "-shared",
                "-fPIC",
                "-O2",
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{inc}",
                str(src),
                "-o",
                str(so),
            ],
            check=True,
        )
        lib = ctypes.CDLL(str(so))
        lib.mdns_filter_should_accept.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
        lib.mdns_filter_should_accept.restype = ctypes.c_bool
        yield lib


def _accepts(lib, pkt: bytes) -> bool:
    return bool(lib.mdns_filter_should_accept(pkt, len(pkt)))


# --- C wire filter behaviour ------------------------------------------------


def test_drops_all_storm_replay_responses(mdns_filter_lib) -> None:
    rng = random.Random(42)
    for _ in range(200):
        pkt = _storm_replay_response(rng)
        assert not _accepts(mdns_filter_lib, pkt)


def test_accepts_queries_for_our_service_host_and_dnssd_meta(mdns_filter_lib) -> None:
    assert _accepts(mdns_filter_lib, _query(_name("_treadmill", "_tcp", "local"), 12))
    assert _accepts(mdns_filter_lib, _query(_name("Treadmill on esp32tap", "_treadmill", "_tcp", "local"), 33))
    assert _accepts(mdns_filter_lib, _query(_name("esp32tap", "local"), 1))
    assert _accepts(mdns_filter_lib, _query(_name("esp32tap-2", "local"), 255))
    assert _accepts(mdns_filter_lib, _query(_name("_services", "_dns-sd", "_udp", "local"), 12))
    # Case-insensitive and unicast (QU bit 0x8000).
    assert _accepts(mdns_filter_lib, _query(_name("_TREADMILL", "_TCP", "LOCAL"), 12, 0x8001))
    assert _accepts(mdns_filter_lib, _query(_name("Esp32Tap", "LOCAL"), 1, 0x8001))
    assert _accepts(mdns_filter_lib, _query(_name("_Services", "_DNS-SD", "_udp", "local"), 12, 0x8001))


def test_drops_unrelated_queries_from_router_sweep(mdns_filter_lib) -> None:
    for svc in ("_airplay", "_raop", "_googlecast", "_spotify-connect", "_matter", "_ssh", "_sonos", "_hap"):
        assert not _accepts(mdns_filter_lib, _query(_name(svc, "_tcp", "local"), 12))
    assert not _accepts(mdns_filter_lib, _query(_name("otherhost", "local"), 1))
    assert not _accepts(mdns_filter_lib, _query(_name("esp32tap2", "local"), 1))


def test_drops_dnssd_meta_responses_for_foreign_services_but_accepts_treadmill(mdns_filter_lib) -> None:
    # Real router storm responses answer `_services._dns-sd._udp.local PTR <other-svc>`.
    foreign = _response(
        _rr(_name("_services", "_dns-sd", "_udp", "local"), 12, _name("_airplay", "_tcp", "local")),
        _rr(_name("_services", "_dns-sd", "_udp", "local"), 12, _name("_googlecast", "_tcp", "local")),
    )
    assert not _accepts(mdns_filter_lib, foreign)

    ours = _response(
        _rr(_name("_services", "_dns-sd", "_udp", "local"), 12, _name("_treadmill", "_tcp", "local")),
    )
    assert _accepts(mdns_filter_lib, ours)


def test_accepts_conflict_and_duplicate_answer_responses_for_our_names(mdns_filter_lib) -> None:
    # Hostname A conflict.
    assert _accepts(mdns_filter_lib, _response(_rr(_name("esp32tap", "local"), 1, b"\xc0\xa8\x01\x09")))
    # Service SRV/TXT conflict.
    srv_rdata = struct.pack("!HHH", 0, 0, 8000) + _name("otherbox", "local")
    assert _accepts(
        mdns_filter_lib,
        _response(_rr(_name("Treadmill on esp32tap", "_treadmill", "_tcp", "local"), 33, srv_rdata)),
    )
    # SRV pointing at our hostname.
    srv_target_ours = struct.pack("!HHH", 0, 0, 8000) + _name("esp32tap", "local")
    assert _accepts(mdns_filter_lib, _response(_rr(_name("foo", "_http", "_tcp", "local"), 33, srv_target_ours)))
    # Random foreign TXT mentioning "esp32tap" in RDATA must NOT false-match.
    txt_rdata = b"\x08esp32tap"
    assert not _accepts(mdns_filter_lib, _response(_rr(_name("cast", "_googlecast", "_tcp", "local"), 16, txt_rdata)))


def test_handles_compressed_multi_question_packets(mdns_filter_lib) -> None:
    # Q1: _airplay._tcp.local (offset 12; `_tcp.local` starts at 12 + 9 = 21).
    # Q2: _treadmill + pointer to offset 21 (`_tcp.local`).
    q1 = _name("_airplay", "_tcp", "local") + struct.pack("!HH", 12, 1)
    q2 = b"\x0a_treadmill" + struct.pack("!H", 0xC000 | 21) + struct.pack("!HH", 12, 1)
    pkt = struct.pack("!HHHHHH", 0, 0, 2, 0, 0, 0) + q1 + q2
    assert _accepts(mdns_filter_lib, pkt)


def test_rejects_malformed_truncated_and_looping_packets_safely(mdns_filter_lib) -> None:
    assert not _accepts(mdns_filter_lib, b"")
    assert not _accepts(mdns_filter_lib, b"\x00" * 11)
    assert not _accepts(mdns_filter_lib, b"\x00" * 12)  # zero counts
    # Self-referential compression pointer loop at offset 12 -> 0xC00C.
    loop = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0) + b"\xc0\x0c\x00\x0c\x00\x01"
    assert not _accepts(mdns_filter_lib, loop)
    # Truncated label length.
    trunc = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0) + b"\x20abc"
    assert not _accepts(mdns_filter_lib, trunc)
    # Reserved label tag bits 0x40.
    bad_tag = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0) + b"\x40\x00\x00\x0c\x00\x01"
    assert not _accepts(mdns_filter_lib, bad_tag)
    # Truncated RR rdlen claiming 500 bytes when only 2 follow.
    trunc_rr = struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 0) + _name("a", "local") + struct.pack("!HHIH", 16, 1, 60, 500) + b"ab"
    assert not _accepts(mdns_filter_lib, trunc_rr)
    # Malformed PTR whose rdlen ends BEFORE the NUL terminator, followed by
    # trailing bytes containing `_treadmill._tcp.local\0`: PTR walk must NOT
    # cross past rdata + rdlen and false-match.
    trailing_ours = _name("_treadmill", "_tcp", "local")
    ptr_header = _name("_airplay", "_tcp", "local") + struct.pack("!HHIH", 12, 1, 60, 4)
    ptr_unterminated = b"\x03foo"  # 4 bytes, NO NUL terminator!
    bleed_ptr = struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 0) + ptr_header + ptr_unterminated + trailing_ours
    assert not _accepts(mdns_filter_lib, bleed_ptr)
    # Same RDATA boundary check for SRV (rdlen covers prio/weight/port + 4 B unterminated label).
    srv_header = _name("cast", "_airplay", "_tcp", "local") + struct.pack("!HHIH", 33, 1, 60, 10)
    srv_unterminated = struct.pack("!HHH", 0, 0, 8000) + b"\x03foo"
    bleed_srv = struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 0) + srv_header + srv_unterminated + trailing_ours
    assert not _accepts(mdns_filter_lib, bleed_srv)


# --- ELF link gate + wiring assertions -------------------------------------

FILTERED = """
42009e00 <__wrap__mdns_send_rx_action>:
42009e20:\tcall8\t4200b578 <_mdns_send_rx_action>
4200b578 <_mdns_send_rx_action>:
4200b580:\tretw.n
42011fbc <_udp_recv>:
42011fd0:\tcall8\t42009e00 <__wrap__mdns_send_rx_action>
"""

UNFILTERED = """
4200b578 <_mdns_send_rx_action>:
4200b580:\tretw.n
42011fbc <_udp_recv>:
42011fd0:\tcall8\t4200b578 <_mdns_send_rx_action>
"""

WRAP_UNUSED = """
42009e00 <__wrap__mdns_send_rx_action>:
42009e20:\tcall8\t4200b578 <_mdns_send_rx_action>
4200b578 <_mdns_send_rx_action>:
4200b580:\tretw.n
"""

WRAP_NO_REAL = """
42009e00 <__wrap__mdns_send_rx_action>:
42009e20:\tretw.n
42011fbc <_udp_recv>:
42011fd0:\tcall8\t42009e00 <__wrap__mdns_send_rx_action>
"""


def test_elf_gate_passes_filtered_image_and_prod_without_mdns() -> None:
    assert check_mdns_filter.check(check_mdns_filter.references(FILTERED, {}), require_filter=True) == []
    prod = "42001000 <app_main>:\n42001010:\tcall8\t42002000 <esp_timer_get_time>\n"
    assert check_mdns_filter.check(check_mdns_filter.references(prod, {}), require_filter=False) == []


def test_elf_gate_fails_unfiltered_and_require_filter_edge_cases() -> None:
    problems = check_mdns_filter.check(check_mdns_filter.references(UNFILTERED, {}), require_filter=True)
    assert any("_udp_recv" in p for p in problems)
    assert any("not in the image" in p for p in problems)
    # Empty reference map (e.g. symbol rename or inlining) must fail under --require-filter.
    prod = "42001000 <app_main>:\n42001010:\tcall8\t42002000 <esp_timer_get_time>\n"
    empty_problems = check_mdns_filter.check(check_mdns_filter.references(prod, {}), require_filter=True)
    assert len(empty_problems) == 2
    # Wrapper exists and calls REAL, but nobody (_udp_recv) calls WRAP.
    unused_problems = check_mdns_filter.check(check_mdns_filter.references(WRAP_UNUSED, {}), require_filter=True)
    assert any("no callers" in p for p in unused_problems)
    # Wrapper called by _udp_recv, but never delegates to REAL.
    no_real_problems = check_mdns_filter.check(check_mdns_filter.references(WRAP_NO_REAL, {}), require_filter=True)
    assert any("exclusively" in p for p in no_real_problems)


def test_mdns_filter_and_storm_tuning_are_wired_in() -> None:
    cmake = (RS / "components" / "mdns_filter" / "CMakeLists.txt").read_text(encoding="utf-8")
    assert '"-Wl,--wrap=_mdns_send_rx_action"' in cmake
    cargo = (RS / "esp32tap" / "Cargo.toml").read_text(encoding="utf-8")
    assert 'component_dirs = ["../components/mdns_filter"]' in cargo
    build = (RS / "tools" / "build.sh").read_text(encoding="utf-8")
    assert 'check_mdns_filter.py" "$T/$APP_NAME" "${mdns_filter_flag[@]}"' in build
    assert "--require-filter" in build
    sdk = (RS / "sdkconfig.defaults").read_text(encoding="utf-8")
    assert "CONFIG_MDNS_ACTION_QUEUE_LEN=8" in sdk
    assert "CONFIG_MDNS_TASK_PRIORITY=3" in sdk
    assert "CONFIG_MDNS_TASK_AFFINITY_CPU1=y" in sdk
    sdk_hw = (RS / "sdkconfig.defaults.hw").read_text(encoding="utf-8")
    assert "CONFIG_ESP_WIFI_STATIC_RX_BUFFER_NUM=6" in sdk_hw
