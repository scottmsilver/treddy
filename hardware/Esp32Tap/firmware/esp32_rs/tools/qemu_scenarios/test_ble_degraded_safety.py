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

# BLE-only twin of the safety half of `test_ble_degraded.py`, plus
# `test_http_entry.py::test_positive_speed_reports_rejected_recovery_truthfully`
# through FTMS. No NIC, no HTTP: `blec.boot(qemu)`; `armed=False` where the
# original booted a bare served device (`served`: no console, no tread).
#
# QEMU has no radio, so a "BLE" command here is the radio-free half of the
# radio path (`QT ble_gatt_w`/`ble_gatt_r`, `QT ble_cp`), the same dispatch a
# GATT write reaches. That is what lets these scenarios say "the belt still
# moves" with the radio refused: the GATT stack never came up, but its
# dispatch, and the belt behind it, did.
#
# Mapping: /api/speed is a Treddy SetSpeed (CONN); GET /api/status is
# STATE_NOTIFY plus QTSTATE (its `emu_speed` is STATE_NOTIFY
# `emu_speed_tenths`; `mode` "entering"/"emulate" is STATE_NOTIFY
# MODE_EMULATE, which covers the entry phases, and QTSTATE not PROXY).
#
# Ported: the radio refused with no reboot, the belt still moves, failed FTMS
# advertising retried with backoff, and the parked BLE task not leaking (a
# leak reboots the device, which drops the relay; its HTTP request load is
# replaced by the BLE reads the app makes).
#
# Not ported (HTTP routes, the /ws push and the HRM picker; not a belt-safety
# property):
#   * test_the_https_tier_is_untouched: the HTTPS banner and /api/status shape.
#   * test_the_ws_push_is_untouched: /ws `status`/`session`/`hr` frames.
#
# Ported to test_ble_hrm.py (ruling R17: HRM ships over BLE), through the BLE
# HRM ops and HrmJson:
#   * test_hrm_routes_answer_rather_than_404 (HrmJson, Forget/Scan accepted,
#     an unseen address refused 0x83)
#   * test_a_malformed_address_is_rejected_and_nothing_wedges (each malformed
#     address refused 0x80; the JSON envelope errors are the empty address)
#   * test_scan_result_frame_is_pushed_once_with_names_merged_across_packets
#   * test_a_scan_that_finishes_with_nobody_listening_is_delivered_to_the_next_client
#   * test_an_uncollected_result_is_superseded_by_the_next_scan_not_replayed_partial
#   * test_the_chosen_strap_survives_a_reboot_and_forget_is_remembered_too
#
# From test_http_entry.py, not ported: test_http_speed_causes_a_real_relay_transfer
# (the HTTP entry path and the app's status JSON shape). The BLE twin of its
# claim is test_ble_program.py::test_starting_a_program_drives_a_real_relay_transfer_and_enters_at_zero.

from __future__ import annotations

import itertools
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
import synth  # noqa: E402
from blec import (  # noqa: E402
    BLE_UNAVAILABLE,
    FLAG_FAULT,
    FLAG_RELAY,
    MODE_EMULATE,
    MODE_FAULT,
    OP_SET_TARGET_SPEED,
    PACER_INTERVAL,
    RESULT_INVALID_PARAM,
    ble_cp,
    boot,
    frame,
    next_audit,
    nonzero_speed_frames,
    read_hrm_json,
    set_speed,
    wait_guest_time_delta,
)

#: The Treddy tablet (the app).
CONN = 1
#: An FTMS Control Point peer: a different device, on its own connection.
FTMS = 2

# The EXACT line `ble::run` prints when bring-up is refused or fails. Matched
# as a whole so a future edit that quietly drops the "unaffected" promise from
# the message has to come through here.
UNAVAILABLE = re.compile(BLE_UNAVAILABLE)
# The line it prints when the host DOES come up. Under QEMU it never should;
# if it ever does, this suite is no longer testing what it says it is and must
# fail loudly rather than pass quietly.
HOST_STARTED = re.compile(r"ble: nimble host started")

#: 2.0 mph = 3.22 km/h = 322 hundredths (0x0142).
KMH_2 = (0x42, 0x01)

_req = itertools.count(1)


def served(qemu):
    return boot(qemu, armed=False)


def armed(qemu):
    """A device that is being fed console frames, so the belt can be commanded."""
    return boot(qemu)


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
    # BLE: 12 s of GUEST time (the loop period is the guest's).
    wait_guest_time_delta(s, 12_000_000, timeout=120)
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


def test_the_belt_still_moves(qemu):
    """The point of the whole device, with the radio dead."""
    s = armed(qemu)
    s.wait_log(UNAVAILABLE.pattern, timeout=60)

    assert set_speed(s, CONN, 30) == 0
    f = frame(s, CONN)
    assert f["emu_speed_tenths"] == 30, f

    # THE MODE IS ASSERTED AS "NOT PROXY", NOT AS "emulate". `emulate` is
    # `mode == Emulating`, and the entry choreography passes through
    # EntryWaitGap/EntryWaitFeedback first — so whether the reply to the POST
    # already says `emulate` depends on where in the emulate cycle the request
    # landed. This test caught itself on that: it passed standalone and failed
    # inside the sweep, which is the shape of an intermittent, and the fix is
    # the mechanism rather than a sleep. What this file is entitled to assert
    # is that the command REACHED THE BELT with the radio dead; the timing of
    # the transfer is `test_http_entry.py`'s subject and is asserted there.
    # BLE: STATE_NOTIFY MODE_EMULATE covers the entry phases; QTSTATE names
    # the phase, so it is asserted only as not PROXY.
    assert f["mode"] == MODE_EMULATE, f
    assert s.state()["mode"] != "PROXY"

    f = frame(s, CONN)
    assert f["emu_speed_tenths"] == 30, f

    # And it stops.
    assert set_speed(s, CONN, 0) == 0
    f = frame(s, CONN)
    assert f["emu_speed_tenths"] == 0, f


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
    # BLE: the request load is the app's BLE reads, not HTTP: GET /api/hrm is
    # the HrmJson bulk read and GET /api/status the STATE_NOTIFY read.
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
        read_hrm_json(s, CONN, next(_req) & 0xFF)
        frame(s, CONN)
    # several BLE task ticks (BLE: 6 s of guest time)
    wait_guest_time_delta(s, 6_000_000, timeout=120)
    second = heap()

    print(f"heap after boot:      free={first[0]} minfree={first[1]} largest={first[2]}")
    print(f"heap after 60 reqs:   free={second[0]} minfree={second[1]} largest={second[2]}")

    # Converged, not merely non-fatal. A per-request or per-tick leak shows up
    # as a monotone slide; a few hundred bytes of allocator noise does not.
    assert second[0] >= first[0] - 4096, (first, second)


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


# ---------------------------------------------------------------------------
# From test_http_entry.py, through FTMS.
# ---------------------------------------------------------------------------


def test_positive_speed_reports_rejected_recovery_truthfully(qemu):
    """A fresh positive command may recover a latch only while health is good.

    BOTH_CLOSED is deliberately held active here, so recovery must fail.  The
    accepted motion value cannot be advertised as reachable while the relay
    remains in Proxy.
    """
    # BLE: the command is an FTMS SetTargetSpeed 2.0 mph from its own peer.
    # HTTP 409 is the FTMS mapping of `Reject::Refused`, RESULT_INVALID_PARAM
    # (as test_ble_control_point's twin of this claim asserts). The original's
    # hardware script is kept exactly: tread 1 and the console, no `k1 auto`.
    s = boot(qemu, armed=False)
    s.cmd_ok("QT tread 1")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    s.cmd_ok("QT k1 closed")
    s.wait_audit("emergency:relay_feedback_both_closed", timeout=30)

    tx0 = len(s.tx_bytes())
    op, result = ble_cp(s, FTMS, OP_SET_TARGET_SPEED, *KMH_2)
    assert op == OP_SET_TARGET_SPEED and result == RESULT_INVALID_PARAM, (op, result)

    after = frame(s, CONN)
    hw = s.state()
    # `mode == "proxy"`: QTSTATE PROXY. The BOTH_CLOSED sample latched a
    # fault, so STATE_NOTIFY reads MODE_FAULT with FLAG_FAULT (lesson 13: the
    # BLE flag and the controller's own state).
    assert hw["mode"] == "PROXY", hw
    assert after["mode"] == MODE_FAULT and after["flags"] & FLAG_FAULT, after
    assert hw["fault"] == 1, hw
    # `relay is False`
    assert not after["flags"] & FLAG_RELAY and hw["relay"] == 0, (after, hw)
    # In Proxy `speed` is the MOTOR's report (null: nothing decoded), not the
    # commanded number; the refused 2.0 left nothing commanded.
    # BLE: the motor's report is STATE_NOTIFY `bus_speed_tenths` (-1: nothing
    # decoded); the commanded number is `emu_speed_tenths` and QTSTATE `speed`.
    assert after["bus_speed_tenths"] == -1 and after["emu_speed_tenths"] == 0, after
    assert hw["speed"] == 0, hw
    audit0 = next_audit(s)
    s.wait_audit("complete_console_frame", since=audit0, timeout=5)
    # Lesson 15: no nonzero speed at all, not just not the refused 2.0.
    assert not nonzero_speed_frames(s.tx_bytes()[tx0:]), nonzero_speed_frames(s.tx_bytes()[tx0:])
    s.stop_pacer()
