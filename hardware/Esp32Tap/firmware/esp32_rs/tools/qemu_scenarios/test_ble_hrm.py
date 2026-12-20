"""The HRM picker and the remembered strap (Pi-parity gaps #44, #45, #30)

No radio, so the packets come from the `QT hrm_*` verbs (qemu_test/ext/ble.rs)
and reach the SAME `hr` state and `central::note_command` the radio path
does. What is NOT proven here is the NimBLE side: that a real scan response
arrives as an event, and that a real connect follows the persisted address.
"""

# BLE twin of the HRM half of `test_ble_degraded.py` (ruling R17: HRM ships
# over BLE, so this coverage must outlive the HTTP originals). The module
# docstring is that section's header, verbatim. No NIC, no HTTP:
# `blec.boot(qemu, armed=False)`, the original's bare `served` device; the
# app is a Treddy GATT peer on CONN.
#
# Mapping:
#   * GET /api/hrm is the HrmJson bulk read (BULK_STREAM kind 3), rendered
#     from the same `hr::snapshot` as /api/hrm (`ble/treddy.rs`
#     `render_hrm_json`): `scanning` and `available_devices`
#     (address, name, rssi).
#   * POST /api/hrm/scan, /api/hrm/forget and /api/hrm/select are OP_HRM_OP
#     Scan, Forget and Select (`handle_hrm_op`), which post the same
#     `hr::Command`; `QT hrm_cmd` then runs `central::note_command` exactly as
#     in the original.
#   * The /ws `scan_result` frame has no BLE counterpart: `hr::scan_pending`
#     (the "a result is owed" flag) is consumed only by the /ws push. A Treddy
#     app reads the picker list from HrmJson, where `scanning: false` says the
#     list is a finished scan and `scanning: true` a partial one. So each /ws
#     "a frame was (not) pushed" assertion becomes "HrmJson shows a finished
#     (or no finished) result", and the "an EVENT, not state: not repeated"
#     half of the first test has nothing to pin over BLE.
#
# The two refusal tests are the BLE half of `/api/hrm*` answering without a
# radio: GET /api/hrm is HrmJson, the 200 `ok: true` of forget/scan is ATT
# status 0, the 404 for an address never seen advertising is 0x83 (REFUSED),
# and each malformed address is 0x80 (BAD_FORMAT), whether it fails the wire
# parse (empty, over 32 bytes) or the address parse (`hr::Addr::parse`). A
# JSON envelope error (`{}`, a missing key) has no BLE form: it is the empty
# address. The original's 400-byte address stands in as the longest Select
# the test hook can carry: `QT ble_gatt_w` arrives on a 256-byte command line
# (`qemu_test::motor_tap::CMD_MAX`), so one write is at most 119 bytes, the
# Select's address at most 116 (a radio write may carry 244; the wire parse
# refuses anything past 32 either way).
#
# The scan packets themselves come from the existing test-image hooks
# (`QT hrm_scan_begin` / `hrm_scan` / `hrm_scan_done`, `QT hrm_cmd`,
# `QT hrm_state`); no firmware was added.

from __future__ import annotations

import itertools
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
from blec import (  # noqa: E402
    ATT_ERR_BAD_FORMAT,
    ATT_ERR_REFUSED,
    BLE_UNAVAILABLE,
    HRM_OP_FORGET,
    HRM_OP_SCAN,
    HRM_OP_SELECT,
    boot,
    hrm_op,
    read_hrm_json,
    wait_guest_time_delta,
)

#: The Treddy tablet (the app).
CONN = 1

STRAP_A = "AA:BB:CC:DD:EE:01"
STRAP_B = "AA:BB:CC:DD:EE:02"

_req = itertools.count(1)


def served(qemu):
    return boot(qemu, armed=False)


def hrm(s) -> dict:
    """GET /api/hrm: the HrmJson bulk read."""
    return read_hrm_json(s, CONN, next(_req) & 0xFF)


def scan(s, *packets):
    """One scan: begin, each packet as (addr, rssi, 'hr'|'nohr', name), done."""
    s.cmd_ok("QT hrm_scan_begin")
    for addr, rssi, flag, name in packets:
        s.cmd_ok(f"QT hrm_scan {addr} {rssi} {flag} {name}".rstrip())
    s.cmd_ok("QT hrm_scan_done")


# ---------------------------------------------------------------------------
# `/api/hrm*` answers WITHOUT a radio — the Pi's contract with hrm-daemon down
# ---------------------------------------------------------------------------


def test_hrm_routes_answer_rather_than_404(qemu):
    s = served(qemu)
    body = hrm(s)
    # `HrmStatusResponse` in ApiModels.kt.
    assert body["heart_rate"] == 0, body
    assert body["connected"] is False, body
    assert body["device"] == "", body
    assert body["available_devices"] == [], body

    # The three the picker calls. A 404 on any of them is a dead settings
    # screen, which is what "no radio" must NOT look like to a client.
    for sub_op in (HRM_OP_FORGET, HRM_OP_SCAN):
        st = hrm_op(s, CONN, sub_op)
        assert st == 0, (sub_op, f"{st:#x}")

    # `select` refuses an address the device has never seen advertise, rather
    # than guessing an address type and connecting to a stranger.
    st = hrm_op(s, CONN, HRM_OP_SELECT, "AA:BB:CC:DD:EE:FF")
    assert st == ATT_ERR_REFUSED, f"{st:#x}"
    body = hrm(s)
    assert body["connected"] is False and body["device"] == "", body


def test_a_malformed_address_is_rejected_and_nothing_wedges(qemu):
    """`POST /api/hrm/select` takes a string off the LAN. It must be total."""
    s = served(qemu)
    for bad in [
        "",  # {}, {"address": ""}, {"notaddress": ...}: no address at all
        "AA:BB:CC:DD:EE",
        "ZZ:BB:CC:DD:EE:FF",
        "A" * 32,  # fits the wire field, too many hex digits for an address
        "A" * 33,  # one past the wire field (MAX_HRM_ADDR_LEN = 32)
        "A" * 116,  # the longest Select `QT ble_gatt_w` can carry
        '"},{"x":1',
    ]:
        st = hrm_op(s, CONN, HRM_OP_SELECT, bad)
        assert st == ATT_ERR_BAD_FORMAT, (bad, f"{st:#x}")

    # The surface is still alive afterwards — a rejected request costs nothing
    # permanent, which is the same claim `test_mem_review.py` makes of the
    # other endpoints.
    body = hrm(s)
    assert body["connected"] is False, body


def test_scan_result_frame_is_pushed_once_with_names_merged_across_packets(qemu):
    """#44 + #45. The picker waits for a `scan_result` frame on /ws; the name
    of a strap whose advertisement carried only the Heart Rate UUID arrives in
    a second packet (scan response), and the reverse order too."""
    s = served(qemu)
    s.wait_log(BLE_UNAVAILABLE, timeout=60)
    scan(
        s,
        (STRAP_A, -60, "hr", ""),  # advert: UUID, no name
        (STRAP_A, -61, "nohr", "Polar H10"),  # scan response: name only
        (STRAP_B, -70, "nohr", "Wahoo TICKR"),  # name BEFORE the UUID
        (STRAP_B, -69, "hr", ""),
    )
    # BLE: the picker's result is HrmJson with `scanning: false`.
    got = hrm(s)
    assert got["scanning"] is False, got
    devs = {d["address"]: d for d in got["available_devices"]}
    assert set(devs) == {STRAP_A, STRAP_B}, devs
    assert devs[STRAP_A]["name"] == "Polar H10", devs
    assert devs[STRAP_A]["rssi"] == -61, devs
    assert devs[STRAP_B]["name"] == "Wahoo TICKR", devs
    # BLE: "An EVENT, not state: not repeated every second" has no BLE
    # counterpart (there is no scan_result notify to repeat); see the module
    # note.

    # A late client reads the same list from GET /api/hrm.
    body = hrm(s)
    assert body["scanning"] is False, body
    assert {d["address"]: d["name"] for d in body["available_devices"]} == {
        STRAP_A: "Polar H10",
        STRAP_B: "Wahoo TICKR",
    }, body


def test_a_scan_that_finishes_with_nobody_listening_is_delivered_to_the_next_client(qemu):
    s = served(qemu)
    s.wait_log(BLE_UNAVAILABLE, timeout=60)
    scan(s, (STRAP_A, -60, "hr", "Polar H10"))
    # nobody connected: push_frames returns early
    # BLE: the original's 2 s, on the guest clock, with no Treddy read.
    wait_guest_time_delta(s, 2_000_000, timeout=60)
    # The next client connects and reads the picker list.
    body = hrm(s)
    assert body["scanning"] is False, body
    assert [(d["address"], d["name"]) for d in body["available_devices"]] == [
        (STRAP_A, "Polar H10")
    ], body


def test_an_uncollected_result_is_superseded_by_the_next_scan_not_replayed_partial(qemu):
    """codex review: a finished scan nobody collected stays owed only until the
    next scan begins; it must not be rendered from that scan's partial list."""
    s = served(qemu)
    s.wait_log(BLE_UNAVAILABLE, timeout=60)
    scan(s, (STRAP_A, -60, "hr", "Polar H10"))
    s.cmd_ok("QT hrm_scan_begin")  # a second scan starts, nobody connected yet
    s.cmd_ok(f"QT hrm_scan {STRAP_B} -70 hr Wahoo TICKR")
    # BLE: mid-scan, HrmJson must not present a finished result: it says
    # `scanning: true`, and the superseded first result (STRAP_A) is gone
    # rather than replayed.
    mid = hrm(s)
    assert mid["scanning"] is True, mid
    assert STRAP_A not in [d["address"] for d in mid["available_devices"]], mid
    s.cmd_ok("QT hrm_scan_done")
    end = hrm(s)
    assert end["scanning"] is False, end
    assert [d["address"] for d in end["available_devices"]] == [STRAP_B], end


def hrm_state(s) -> dict:
    line = s.cmd_ok("QT hrm_state")
    return dict(tok.split("=", 1) for tok in line.split() if "=" in tok)


def test_the_chosen_strap_survives_a_reboot_and_forget_is_remembered_too(qemu):
    """#30. Persisted on an explicit select/forget, read back after a real SoC
    reset (QEMU's flash file outlives it, as in test_tls_persistence)."""
    s = served(qemu)
    s.wait_log(BLE_UNAVAILABLE, timeout=60)
    assert hrm_state(s) == {"saved": "-", "persisted": "-"}

    scan(s, (STRAP_A, -60, "hr", "Polar H10"))
    # A scan alone, and the app asking for one, persist NOTHING.
    assert hrm_op(s, CONN, HRM_OP_SCAN) == 0
    assert s.cmd_ok("QT hrm_cmd").endswith("scan")
    assert hrm_state(s)["persisted"] == "-"

    st = hrm_op(s, CONN, HRM_OP_SELECT, STRAP_A)
    assert st == 0, f"select of a scanned strap: {st:#x}"
    assert s.cmd_ok("QT hrm_cmd").endswith("select")
    assert hrm_state(s) == {"saved": STRAP_A, "persisted": STRAP_A}

    # Choosing the strap flash already holds is not another write.
    mark = s.line_count()
    assert hrm_op(s, CONN, HRM_OP_SELECT, STRAP_A) == 0
    s.cmd_ok("QT hrm_cmd")
    # BLE: the original's 1 s wall sleep, on the guest clock.
    wait_guest_time_delta(s, 1_000_000, timeout=60)
    assert not any("strap choice persisted" in ln for ln in s.lines()[mark:])

    mark = s.line_count()
    s.cmd_ok("QT reboot")
    s.wait_log(BLE_UNAVAILABLE, timeout=180, since_line=mark)
    assert hrm_state(s) == {"saved": STRAP_A, "persisted": STRAP_A}

    # Forget is a record too: the next boot has no strap, not the old one.
    assert hrm_op(s, CONN, HRM_OP_FORGET) == 0
    assert s.cmd_ok("QT hrm_cmd").endswith("forget")
    assert hrm_state(s) == {"saved": "-", "persisted": "-"}
    mark = s.line_count()
    s.cmd_ok("QT reboot")
    s.wait_log(BLE_UNAVAILABLE, timeout=180, since_line=mark)
    assert hrm_state(s) == {"saved": "-", "persisted": "-"}
