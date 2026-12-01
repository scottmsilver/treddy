"""The device with NO WORKING RADIO is still a treadmill.

WHAT THIS FILE IS, AND WHAT IT IS NOT
=====================================

It is NOT proof that Bluetooth works. **QEMU has no BLE radio**, so nothing in
this repository can advertise, connect, pair, notify or indicate, and no test
here pretends to. Bead `precor-9_3x-l0h` names every item that stays unproven
until a board exists.

It IS proof of the property that actually keeps a treadmill safe when the radio
is not there — and that property was NOT free. MEASURED, on the first
BLE-enabled image:

    I (15990) BLE_INIT: BT controller compile version [b7de11e]
    I (15991) BLE_INIT: Using main XTAL as clock source
    assert failed: 0x4206ea5c <cached disabled>:1753
    Backtrace: ...
    Rebooting...

`nimble_port_init` does not return an error when the controller cannot come up.
It `assert()`s inside the closed-source BT blob, which is a panic, which under
this firmware's PLAN-normative `CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT` is an
immediate reset — **and a reset drops the relay mid-run**. The device
reboot-looped forever: every 1.8 seconds it booted, served HTTPS for a moment,
and died. So "the radio failing is survivable" could not be written as a
`match` on a return code; it had to become a guard in FRONT of the call
(`ble::identity_address`, which refuses to hand the controller a part whose
eFuse identity address is not a factory unicast MAC).

Everything below is what that guard buys, asserted rather than asserted-to.

A NOTE ON WHERE THE REAL COVERAGE IS
====================================

The BLE feature is carried by the WHOLE qemu-test image (`tools/build.sh`
builds it `--features qemu-test,net,ble`), so every one of the ~20 scenarios in
this directory already runs against a device whose radio failed to come up. If
the failing radio disturbed the belt, the store, TLS, mDNS or `/ws`, they would
all go red together. This file states the property explicitly and pins the
things that would otherwise only be implied.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10

# The EXACT line `ble::run` prints when bring-up is refused or fails. Matched
# as a whole so a future edit that quietly drops the "unaffected" promise from
# the message has to come through here.
UNAVAILABLE = re.compile(r"ble: unavailable \(err -?\d+\) — HTTPS, /ws, the belt and the console are unaffected")
# The line it prints when the host DOES come up. Under QEMU it never should;
# if it ever does, this suite is no longer testing what it says it is and must
# fail loudly rather than pass quietly.
HOST_STARTED = re.compile(r"ble: nimble host started")


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def served(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    return s


def armed(qemu):
    """A device that is being fed console frames, so the belt can be commanded."""
    s = served(qemu)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


# ---------------------------------------------------------------------------
# The radio really is absent, and the device really did survive it
# ---------------------------------------------------------------------------


def test_the_radio_is_refused_and_the_device_does_not_reboot(qemu):
    s = served(qemu)
    # The refusal is reported. Waiting on it also proves `ble::run` ran at all:
    # the task is spawned last, after the HTTPS banner, on purpose.
    s.wait_log(UNAVAILABLE.pattern, timeout=60)

    # Give it well past the point where a reboot loop would show itself. The
    # measured loop period was ~1.8 s, so 12 s is ~6 iterations of it.
    time.sleep(12)
    log = "\n".join(s.lines())

    # THE HEADLINE ASSERTION. One boot, not many. `Rebooting...` is what the
    # panic handler prints on its way to the reset that drops the relay.
    assert "Rebooting..." not in log, "the device rebooted — the BLE guard did not hold"
    assert "assert failed:" not in log, "an assert() fired — the controller was entered"
    assert "Guru Meditation" not in log
    boots = log.count("main_task: Calling app_main()")
    assert boots == 1, f"expected a single boot, saw {boots}"

    # And the guard's reason is the honest one, not a silent skip.
    assert "ble: eFuse identity address is not a factory unicast MAC" in log

    # If NimBLE ever DOES come up under QEMU, this file is no longer testing
    # degradation and must say so rather than pass.
    assert not HOST_STARTED.search(log), (
        "the NimBLE host started under QEMU — this suite asserts the DEGRADED "
        "path and is now vacuous; re-read what it claims to prove"
    )


def test_the_https_tier_is_untouched(qemu):
    s = served(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)

    # The banner, over a real TLS handshake, AFTER the radio failed.
    st, body = http(s, "GET", "/")
    assert st == 200, st
    assert body == {"service": "precor-treadmill", "api": "/api", "ws": "/ws"}, body

    st, body = http(s, "GET", "/api/status")
    assert st == 200, st
    # The status frame still carries every field the app requires — including
    # the three heart-rate ones, which a radioless device answers rather than
    # omits.
    for k in (
        "proxy",
        "emulate",
        "emu_speed",
        "emu_speed_mph",
        "emu_incline",
        "treadmill_connected",
        "heart_rate",
        "hrm_connected",
        "hrm_device",
    ):
        assert k in body, f"/api/status lost {k}: {body}"
    assert body["heart_rate"] == 0
    assert body["hrm_connected"] is False


def test_the_ws_push_is_untouched(qemu):
    s = armed(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)
    with wsc.WsClient(s) as ws:
        frames = ws.collect(4.0)
    kinds = {f.get("type") for f in frames}
    # The three the Running screen is fed from, plus the hr frame this slice
    # added. A device with no radio still sends `hr` — otherwise the last live
    # bpm would freeze on screen forever after a strap walked away.
    assert "status" in kinds, kinds
    assert "session" in kinds, kinds
    assert "hr" in kinds, kinds

    hr = [f for f in frames if f.get("type") == "hr"][-1]
    # `bpm` is non-nullable with NO kotlinx default in `HRMessage`, so its
    # absence throws MissingFieldException in the client and kills the frame.
    assert "bpm" in hr and isinstance(hr["bpm"], int), hr
    assert hr["bpm"] == 0
    assert hr["connected"] is False


def test_the_belt_still_moves(qemu):
    """The point of the whole device, with the radio dead."""
    s = armed(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)

    st, body = http(s, "POST", "/api/speed", {"value": 3.0})
    assert st == 200, (st, body)
    assert body.get("ok") is True, body
    assert body["emu_speed"] == 30, body

    # THE MODE IS ASSERTED AS "NOT PROXY", NOT AS "emulate". `emulate` is
    # `mode == Emulating`, and the entry choreography passes through
    # EntryWaitGap/EntryWaitFeedback first — so whether the reply to the POST
    # already says `emulate` depends on where in the emulate cycle the request
    # landed. This test caught itself on that: it passed standalone and failed
    # inside the sweep, which is the shape of an intermittent, and the fix is
    # the mechanism rather than a sleep. What this file is entitled to assert
    # is that the command REACHED THE BELT with the radio dead; the timing of
    # the transfer is `test_http_entry.py`'s subject and is asserted there.
    assert body["mode"] in ("entering", "emulate"), body

    st, body = http(s, "GET", "/api/status")
    assert st == 200
    assert body["emu_speed"] == 30, body

    # And it stops.
    st, body = http(s, "POST", "/api/speed", {"value": 0})
    assert st == 200, (st, body)
    assert body["emu_speed"] == 0, body


# ---------------------------------------------------------------------------
# `/api/hrm*` answers WITHOUT a radio — the Pi's contract with hrm-daemon down
# ---------------------------------------------------------------------------


def test_hrm_routes_answer_rather_than_404(qemu):
    s = served(qemu)
    st, body = http(s, "GET", "/api/hrm")
    assert st == 200, st
    # `HrmStatusResponse` in ApiModels.kt.
    assert body["heart_rate"] == 0, body
    assert body["connected"] is False, body
    assert body["device"] == "", body
    assert body["available_devices"] == [], body

    # The three the picker calls. A 404 on any of them is a dead settings
    # screen, which is what "no radio" must NOT look like to a client.
    for path in ("/api/hrm/forget", "/api/hrm/scan"):
        st, body = http(s, "POST", path)
        assert st == 200, (path, st, body)
        assert body.get("ok") is True, (path, body)

    # `select` refuses an address the device has never seen advertise, rather
    # than guessing an address type and connecting to a stranger.
    st, body = http(s, "POST", "/api/hrm/select", {"address": "AA:BB:CC:DD:EE:FF"})
    assert st == 404, (st, body)
    assert body.get("ok") is False, body


def test_a_malformed_address_is_rejected_and_nothing_wedges(qemu):
    """`POST /api/hrm/select` takes a string off the LAN. It must be total."""
    s = served(qemu)
    for bad in [
        {},
        {"address": ""},
        {"address": "AA:BB:CC:DD:EE"},
        {"address": "ZZ:BB:CC:DD:EE:FF"},
        {"address": "A" * 400},
        {"address": '"},{"x":1'},
        {"notaddress": "AA:BB:CC:DD:EE:FF"},
    ]:
        st, _ = http(s, "POST", "/api/hrm/select", bad)
        assert st in (400, 404, 413), (bad, st)

    # The surface is still alive afterwards — a rejected request costs nothing
    # permanent, which is the same claim `test_mem_review.py` makes of the
    # other endpoints.
    st, body = http(s, "GET", "/api/hrm")
    assert st == 200, st
    assert body["connected"] is False


# ---------------------------------------------------------------------------
# Memory — reported, not asserted at a made-up threshold
# ---------------------------------------------------------------------------


def test_heap_is_reported_and_does_not_drift_while_the_ble_task_runs(qemu):
    """The BLE task ticks forever after a refused bring-up. It must cost nothing.

    NO THRESHOLD IS INVENTED HERE for the size of the heap: what the flashed
    device has is a hardware fact and this suite is not the place to legislate
    it. What IS asserted is the property this slice could break — that the
    parked BLE task, and the `hr`/`status` renderers that now run once a second
    with it, do not leak. The absolute figures are PRINTED so the README's
    numbers come off a running image rather than an estimate.
    """
    s = served(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)

    def heap():
        line = s.cmd_ok("QT heap")
        m = re.search(r"free=(\d+) minfree=(\d+) largest=(\d+)", line)
        assert m, line
        return tuple(int(x) for x in m.groups())

    first = heap()
    # Exercise the paths the BLE tier added, repeatedly.
    for _ in range(30):
        http(s, "GET", "/api/hrm")
        http(s, "GET", "/api/status")
    time.sleep(6)  # several BLE task ticks
    second = heap()

    print(f"heap after boot:      free={first[0]} minfree={first[1]} largest={first[2]}")
    print(f"heap after 60 reqs:   free={second[0]} minfree={second[1]} largest={second[2]}")

    # Converged, not merely non-fatal. A per-request or per-tick leak shows up
    # as a monotone slide; a few hundred bytes of allocator noise does not.
    assert second[0] >= first[0] - 4096, (first, second)


# ---------------------------------------------------------------------------
# The HRM picker and the remembered strap (Pi-parity gaps #44, #45, #30)
#
# No radio, so the packets come from the `QT hrm_*` verbs (qemu_test/ext/ble.rs)
# and reach the SAME `hr` state and `central::note_command` the radio path
# does. What is NOT proven here is the NimBLE side: that a real scan response
# arrives as an event, and that a real connect follows the persisted address.
# ---------------------------------------------------------------------------

STRAP_A = "AA:BB:CC:DD:EE:01"
STRAP_B = "AA:BB:CC:DD:EE:02"


def scan(s, *packets):
    """One scan: begin, each packet as (addr, rssi, 'hr'|'nohr', name), done."""
    s.cmd_ok("QT hrm_scan_begin")
    for addr, rssi, flag, name in packets:
        s.cmd_ok(f"QT hrm_scan {addr} {rssi} {flag} {name}".rstrip())
    s.cmd_ok("QT hrm_scan_done")


def test_scan_result_frame_is_pushed_once_with_names_merged_across_packets(qemu):
    """#44 + #45. The picker waits for a `scan_result` frame on /ws; the name
    of a strap whose advertisement carried only the Heart Rate UUID arrives in
    a second packet (scan response), and the reverse order too."""
    s = served(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)
    with wsc.WsClient(s) as ws:
        ws.collect(1.5)  # drain the first status frames
        scan(
            s,
            (STRAP_A, -60, "hr", ""),  # advert: UUID, no name
            (STRAP_A, -61, "nohr", "Polar H10"),  # scan response: name only
            (STRAP_B, -70, "nohr", "Wahoo TICKR"),  # name BEFORE the UUID
            (STRAP_B, -69, "hr", ""),
        )
        frames = ws.collect(4.0)
        later = ws.collect(3.0)

    got = [f for f in frames if f.get("type") == "scan_result"]
    assert len(got) == 1, f"expected exactly one scan_result, got {got}"
    devs = {d["address"]: d for d in got[0]["devices"]}
    assert set(devs) == {STRAP_A, STRAP_B}, devs
    assert devs[STRAP_A]["name"] == "Polar H10", devs
    assert devs[STRAP_A]["rssi"] == -61, devs
    assert devs[STRAP_B]["name"] == "Wahoo TICKR", devs
    # An EVENT, not state: not repeated every second.
    assert not [f for f in later if f.get("type") == "scan_result"], later

    # A late client reads the same list from GET /api/hrm.
    st, body = http(s, "GET", "/api/hrm")
    assert st == 200 and body["scanning"] is False, body
    assert {d["address"]: d["name"] for d in body["available_devices"]} == {
        STRAP_A: "Polar H10",
        STRAP_B: "Wahoo TICKR",
    }, body


def test_a_scan_that_finishes_with_nobody_listening_is_delivered_to_the_next_client(qemu):
    s = served(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)
    scan(s, (STRAP_A, -60, "hr", "Polar H10"))
    time.sleep(2)  # nobody connected: push_frames returns early
    with wsc.WsClient(s) as ws:
        frames = ws.collect(4.0)
    assert [f for f in frames if f.get("type") == "scan_result"], frames


def test_an_uncollected_result_is_superseded_by_the_next_scan_not_replayed_partial(qemu):
    """codex review: a finished scan nobody collected stays owed only until the
    next scan begins; it must not be rendered from that scan's partial list."""
    s = served(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)
    scan(s, (STRAP_A, -60, "hr", "Polar H10"))
    s.cmd_ok("QT hrm_scan_begin")  # a second scan starts, nobody connected yet
    s.cmd_ok(f"QT hrm_scan {STRAP_B} -70 hr Wahoo TICKR")
    with wsc.WsClient(s) as ws:
        mid = ws.collect(3.0)
        s.cmd_ok("QT hrm_scan_done")
        end = ws.collect(4.0)
    assert not [f for f in mid if f.get("type") == "scan_result"], mid
    got = [f for f in end if f.get("type") == "scan_result"]
    assert len(got) == 1, end
    assert [d["address"] for d in got[0]["devices"]] == [STRAP_B], got


def hrm_state(s) -> dict:
    line = s.cmd_ok("QT hrm_state")
    return dict(tok.split("=", 1) for tok in line.split() if "=" in tok)


def test_the_chosen_strap_survives_a_reboot_and_forget_is_remembered_too(qemu):
    """#30. Persisted on an explicit select/forget, read back after a real SoC
    reset (QEMU's flash file outlives it, as in test_tls_persistence)."""
    s = served(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)
    assert hrm_state(s) == {"saved": "-", "persisted": "-"}

    scan(s, (STRAP_A, -60, "hr", "Polar H10"))
    # A scan alone, and the app asking for one, persist NOTHING.
    http(s, "POST", "/api/hrm/scan")
    assert s.cmd_ok("QT hrm_cmd").endswith("scan")
    assert hrm_state(s)["persisted"] == "-"

    st, body = http(s, "POST", "/api/hrm/select", {"address": STRAP_A})
    assert st == 200, (st, body)
    assert s.cmd_ok("QT hrm_cmd").endswith("select")
    assert hrm_state(s) == {"saved": STRAP_A, "persisted": STRAP_A}

    # Choosing the strap flash already holds is not another write.
    mark = s.line_count()
    http(s, "POST", "/api/hrm/select", {"address": STRAP_A})
    s.cmd_ok("QT hrm_cmd")
    time.sleep(1)
    assert not any("strap choice persisted" in ln for ln in s.lines()[mark:])

    mark = s.line_count()
    s.cmd_ok("QT reboot")
    s.wait_log(UNAVAILABLE.pattern, timeout=180, since_line=mark)
    assert hrm_state(s) == {"saved": STRAP_A, "persisted": STRAP_A}

    # Forget is a record too: the next boot has no strap, not the old one.
    http(s, "POST", "/api/hrm/forget")
    assert s.cmd_ok("QT hrm_cmd").endswith("forget")
    assert hrm_state(s) == {"saved": "-", "persisted": "-"}
    mark = s.line_count()
    s.cmd_ok("QT reboot")
    s.wait_log(UNAVAILABLE.pattern, timeout=180, since_line=mark)
    assert hrm_state(s) == {"saved": "-", "persisted": "-"}


def adv_state(s) -> dict[str, int]:
    line = s.cmd_ok("QT ble_adv_state")
    return {k: int(v) for tok in line.split() if "=" in tok for k, v in [tok.split("=", 1)]}


def test_failed_ftms_advertising_is_retried_with_backoff_and_recovers(qemu):
    """bd precor-9_3x-qwzb: a failed FTMS advertising start (e.g. HCI 0x07,
    rc 519 under heap pressure at boot or after disconnect) must be retried on
    the 1 Hz BLE tick with bounded backoff and rate-limited logging, then stop
    retrying once advertising succeeds or a peer connects."""
    s = served(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)

    # 1. Simulate 3 consecutive HCI 0x07 (rc=519) failures followed by success.
    s.cmd_ok("QT ble_adv_sim 3 519")
    mark = s.line_count()
    s.cmd_ok("QT ble_adv_start")
    st = adv_state(s)
    assert st == {"attempts": 1, "ok": 0, "pending": 1, "failures": 1}, st

    # Tick 1 (1 s after failure #1): retry #1 fires -> fails #2 (waits 2 s).
    s.cmd_ok("QT ble_tick")
    assert adv_state(s) == {"attempts": 2, "ok": 0, "pending": 1, "failures": 2}

    # Tick 2: backing off (no attempt).
    s.cmd_ok("QT ble_tick")
    assert adv_state(s) == {"attempts": 2, "ok": 0, "pending": 1, "failures": 2}

    # Tick 3 (2 s after failure #2): retry #2 fires -> fails #3 (waits 4 s).
    s.cmd_ok("QT ble_tick")
    assert adv_state(s) == {"attempts": 3, "ok": 0, "pending": 1, "failures": 3}

    # Ticks 4, 5, 6: backing off (no attempt).
    for _ in range(3):
        s.cmd_ok("QT ble_tick")
        assert adv_state(s) == {"attempts": 3, "ok": 0, "pending": 1, "failures": 3}

    # Tick 7 (4 s after failure #3): retry #3 fires -> SUCCEEDS and clears retry!
    s.cmd_ok("QT ble_tick")
    assert adv_state(s) == {"attempts": 4, "ok": 1, "pending": 0, "failures": 0}

    # Further ticks do not re-advertise once recovered.
    for _ in range(5):
        s.cmd_ok("QT ble_tick")
    assert adv_state(s) == {"attempts": 4, "ok": 1, "pending": 0, "failures": 0}

    # Verify rate-limited failure logs (attempts 1 and 2 logged; attempt 3 quiet)
    # and explicit recovery log line.
    lines = s.lines()[mark:]
    fail_logs = [ln for ln in lines if "advertising failed to start (519)" in ln]
    assert len(fail_logs) == 2, f"expected 2 rate-limited failure logs (attempts 1 & 2), got: {fail_logs}"
    assert any("recovered after 3 failed attempts" in ln for ln in lines), lines[-10:]

    # 2. Active peer connection cancels any pending retry; no advertising while connected.
    s.cmd_ok("QT ble_adv_sim 5 519")
    s.cmd_ok("QT ble_adv_start")
    assert adv_state(s)["pending"] == 1
    s.cmd_ok("QT ble_link up 1")
    assert adv_state(s) == {"attempts": 1, "ok": 0, "pending": 0, "failures": 0}
    for _ in range(3):
        s.cmd_ok("QT ble_tick")
    assert adv_state(s)["attempts"] == 1, "must not advertise while a peer is connected"
    s.cmd_ok("QT ble_link down")

    # 3. BLE_HS_EALREADY (rc=2) transitions pending 1 -> 0 through the
    #    production mapping without logging a failure.
    s.cmd_ok("QT ble_adv_sim 2 519")
    s.cmd_ok("QT ble_adv_start")
    assert adv_state(s) == {"attempts": 1, "ok": 0, "pending": 1, "failures": 1}
    # Inject BLE_HS_EALREADY (rc=2) for the retry WITHOUT clearing ADV_RETRY.
    s.cmd_ok("QT ble_adv_sim 1 2 keep")
    assert adv_state(s)["pending"] == 1
    mark2 = s.line_count()
    s.cmd_ok("QT ble_tick")
    assert adv_state(s) == {"attempts": 2, "ok": 0, "pending": 0, "failures": 0}
    assert not any("advertising failed to start" in ln for ln in s.lines()[mark2:])
    # Subsequent ticks do not retry once cleared by AlreadyActive.
    s.cmd_ok("QT ble_tick")
    assert adv_state(s) == {"attempts": 2, "ok": 0, "pending": 0, "failures": 0}
