"""The field supervisor restarts a wedged tier only with the belt idle (gap #35).

`QT sup_wedge <tier>` makes a tier look as if it stopped stamping
`tasks::supervisor::STALE` ago; the decision that follows is the firmware's
own. The two halves are the contract:

* idle (Proxy, belt at 0, no program): the device restarts;
* the same wedge with a program driving the belt: it does NOT restart, it
  says why, and the belt keeps running;
* the same wedge in Proxy with the stock console commanding a moving belt
  (no program, nothing commanded by the firmware): it does NOT restart either.

Waits are on the guest (log lines, its 5 s heartbeat), never on host time.
"""

# BLE twin of `test_supervisor.py`, all three, plus Review focus 3. The app is
# a Treddy GATT peer on CONN. No NIC, no HTTP: `blec.boot(qemu)`; `QT
# sup_wedge` is not net-gated.
#
# Mapping: /api/program/start is a staged program committed with Start. GET
# /api/program is the ProgJson bulk read, GET /api/status is STATE_NOTIFY plus
# QTSTATE. "Server up" after a restart is the NIC-less boot's own fact
# (`app_main` returned) and the controller back in Proxy. The original held a
# /ws open across the moving-belt wedge (so the app deadman could not end the
# run under the supervisor); here that is a Treddy HEARTBEAT about once a
# second, kept up through every wait of that test.
#
# Guest time: where the original waits `wait_guest_uptime_delta` (the guest's
# own 5 s heartbeat log) with nothing else to do, the port does the same;
# where it must also heartbeat, it waits on QTSTATE `t_us` (`hold_guest`).
#
# A guest that reboots must not be fed console bytes across the reset (they
# share UART0 with the bootloader under `qemu-test`; see the original's third
# test), so every scenario that expects a restart either never starts the
# console (`armed=False`) or stops it, in Proxy, before the restart.

from __future__ import annotations

import itertools
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
import synth  # noqa: E402
from blec import (  # noqa: E402
    BOOT_BANNER,
    BOOT_DONE,
    FLAG_RELAY,
    FLAG_RUNNING,
    FLAG_TREAD_OK,
    MODE_EMULATE,
    MODE_PROXY,
    OP_PROXY_HANDBACK,
    OP_STOP,
    PACER_INTERVAL,
    assert_driving_now,
    beat,
    boot,
    boots,
    frame,
    hold_guest,
    log_line_since,
    read_log_json,
    read_prog,
    stage_and_start_program,
    stop_op,
    wait_beating,
    wait_guest_time_delta,
    wire_wait,
)

#: The Treddy tablet (the app).
CONN = 1

BOOTED = BOOT_BANNER
RESTARTING = r"supervisor: ble quiet for \d+ s with the belt idle; restarting"
REFUSED = r"supervisor: ble quiet for \d+ s; NOT restarting: "
WIRE_3 = b"[hmph:12C]"  # 3.00 mph
PROGRAM_NAME = b"Supervised"
PROGRAM = [(600, 30, 0, b"A")]
# SETTLE (10 s) plus the 1 s check, twice over: a supervisor without the guard
# would have restarted well inside this much guest time.
NO_RESTART_WINDOW_S = 25
# SETTLE (10 s) plus the 1 s check, with margin: the guest-clock watch after a
# Stop, before the hand-back. A supervisor that began its settlement countdown
# at Stop would restart inside it.
SETTLE_WATCH_S = 15

_req = itertools.count(1)


def prog(s) -> dict:
    return read_prog(s, CONN, next(_req) & 0xFF)


def test_a_wedged_ble_with_the_belt_idle_restarts_the_device(qemu):
    s = boot(qemu, armed=False)
    assert boots(s) == 1
    mark = s.line_count()
    s.cmd_ok("QT sup_wedge ble")
    s.wait_log(RESTARTING, timeout=120, since_line=mark)
    s.wait_log(BOOTED, timeout=120, since_line=mark)
    assert boots(s) == 2
    # And it comes back as itself: Proxy, server up.
    s.wait_log(BOOT_DONE, timeout=180, since_line=mark)
    assert s.state()["mode"] == "PROXY"


def test_the_absent_httpd_tier_cannot_be_wedged_on_a_ble_only_image(qemu):
    """The `/ws` push tier (`httpd`) is never started without the network
    tier. `QT sup_wedge httpd` must be refused, not mark a task that does not
    exist as stale and restart an idle device for it (Task 7 review #9)."""
    s = boot(qemu, armed=False)
    assert boots(s) == 1
    mark = s.line_count()
    s.cmd("QT sup_wedge httpd")
    line = s.wait_log(r"QT(?:OK|ERR) sup_wedge", timeout=30, since_line=mark)
    assert line.startswith("QTERR sup_wedge tier_absent"), line
    wait_guest_time_delta(s, NO_RESTART_WINDOW_S * 1_000_000, timeout=180)
    assert log_line_since(s, r"supervisor: .*restarting", mark) is None
    assert boots(s) == 1


def test_a_wedged_ble_with_the_belt_moving_does_not_restart(qemu):
    s = boot(qemu)
    beat(s, CONN)  # the app's /ws hello
    # The hello's `connected: True` (ruling R16: FLAG_TREAD_OK).
    assert frame(s, CONN)["flags"] & FLAG_TREAD_OK, "not connected at the start"
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60)

    mark = s.line_count()
    s.cmd_ok("QT sup_wedge ble")
    # The supervisor saw the stale tier and refused, and said why.
    line = wait_beating(
        s, CONN, lambda: log_line_since(s, REFUSED, mark), "the supervisor's refusal", timeout=60
    )
    assert "emulating" in line or "program is running" in line, line
    hold_guest(s, CONN, NO_RESTART_WINDOW_S, timeout=180)

    assert boots(s) == 1, "the device restarted with the belt moving"
    # "belt idle; restarting", not "restarting": the refusal line says "NOT restarting".
    assert not [ln for ln in s.lines()[mark:] if "with the belt idle; restarting" in ln]
    p = prog(s)
    assert p["running"] is True, p
    beat(s, CONN)
    assert_driving_now(s, CONN, 30, "the belt after the wedge")
    s.stop_pacer()


def test_a_wedged_ble_while_the_console_drives_the_belt_does_not_restart(qemu):
    """Proxy, firmware speed 0, no program: everything the firmware commands
    says idle, but the console is running the belt (3.0 mph on its wire)."""
    # BLE: the original arms tread only (no `k1 auto`), with the console at
    # 3.0 mph from the start.
    s = boot(qemu, armed=False)
    s.cmd_ok("QT tread 1")
    s.start_pacer(synth.console_cycle_bytes(30, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    f = frame(s, CONN)
    assert f["mode"] == MODE_PROXY, f
    assert s.state()["mode"] == "PROXY"

    mark = s.line_count()
    s.cmd_ok("QT sup_wedge ble")
    line = s.wait_log(REFUSED, timeout=60, since_line=mark)
    assert "console" in line, line
    s.wait_guest_uptime_delta(NO_RESTART_WINDOW_S, timeout=180)
    assert boots(s) == 1, "the device restarted while the console drove the belt"

    # The console brings the belt to 0: now the device is idle, and it restarts.
    # The pacer is stopped once a zero frame has landed (the cache keeps the
    # last `hmph`, 0), well inside SETTLE: under `qemu-test` the console bytes
    # share UART0 with the bootloader and the log, and rebooting into that
    # stream hangs the guest before the banner (test_records.py documents the
    # same collision; production wiring keeps the console on UART1).
    s.set_pacer_payload(synth.console_cycle_bytes(0, 0))
    # Two whole 14-key cycles after the switch, so a zero `hmph` has been parsed.
    want = len(s.audit_events()) + 2 * 14 + 1
    deadline = time.monotonic() + 30
    while len(s.audit_events()) < want:
        assert time.monotonic() < deadline, "the console frames stopped arriving"
        time.sleep(0.1)
    s.stop_pacer()
    s.wait_log(RESTARTING, timeout=120, since_line=mark)
    s.wait_log(BOOTED, timeout=120, since_line=mark)


# ---------------------------------------------------------------------------
# Review focus 3 (new): the NimBLE host tier (`ble_hs`, the lock-free stamp
# the host task's 1 s callout keeps) under a running BLE program.
# ---------------------------------------------------------------------------

RESTARTING_HS = r"supervisor: ble_hs quiet for \d+ s with the belt idle; restarting"
REFUSED_HS = r"supervisor: ble_hs quiet for \d+ s; NOT restarting: "


def test_a_wedged_ble_host_restarts_only_when_idle(qemu):
    """A wedged NimBLE host (`QT sup_wedge ble_hs`) while a Treddy program
    drives the belt: the supervisor defers, says why (on the UART and in the
    log the app reads over BULK_STREAM), and the belt keeps running for the
    whole no-restart window. A Treddy Stop alone does not make it idle (the
    belt is held at zero in emulate, relay energised). Only after the Treddy
    hands the belt back to the console (ProxyHandback, op 5) does the device
    restart, seen as a second boot banner."""
    s = boot(qemu)
    beat(s, CONN)
    assert frame(s, CONN)["flags"] & FLAG_TREAD_OK, "not connected at the start"
    stage_and_start_program(s, CONN, PROGRAM_NAME, PROGRAM)
    assert frame(s, CONN)["flags"] & FLAG_RUNNING
    wire_wait(s, CONN, WIRE_3, timeout=60)
    assert boots(s) == 1

    # 1. Wedged with a program running: deferred, and the reason recorded.
    mark = s.line_count()
    s.cmd_ok("QT sup_wedge ble_hs")
    line = wait_beating(
        s, CONN, lambda: log_line_since(s, REFUSED_HS, mark), "the ble_hs deferral", timeout=60
    )
    assert "emulating" in line, line
    # Accepted departure from the brief's "audit shows the deferral" (Task 6
    # concern 4): the supervisor records no audit event, so the deferral is
    # read from the device log ring the app reads over BULK_STREAM (LogJson).
    log = read_log_json(s, CONN, next(_req) & 0xFF, max_lines=50)
    assert [ln for ln in log["lines"] if "ble_hs" in ln and "NOT restarting" in ln], log["lines"]
    hold_guest(s, CONN, NO_RESTART_WINDOW_S, timeout=180)
    assert boots(s) == 1, "the device restarted with the belt moving"
    assert log_line_since(s, RESTARTING_HS, mark) is None
    beat(s, CONN)
    assert_driving_now(s, CONN, 30, "the belt across the deferral")
    assert prog(s)["running"] is True

    # 2. Stop: held at zero in emulate with the relay energised. Still not
    # idle (the supervisor's Proxy gate), so still no restart.
    assert stop_op(s, CONN, OP_STOP) == 0
    held = frame(s, CONN)
    assert held["mode"] == MODE_EMULATE and held["flags"] & FLAG_RELAY, held
    assert held["emu_speed_tenths"] == 0 and not held["flags"] & FLAG_RUNNING, held
    assert boots(s) == 1
    # Watched on the guest clock across the whole settlement window (the app
    # heartbeating): the Stop alone never lets the supervisor restart, and the
    # belt stays held at zero in emulate throughout.
    hold_guest(s, CONN, SETTLE_WATCH_S, timeout=120)
    assert boots(s) == 1, "the device restarted after a Stop alone (held at zero in emulate)"
    assert log_line_since(s, RESTARTING_HS, mark) is None
    held = frame(s, CONN)
    hw = s.state()
    assert held["mode"] == MODE_EMULATE and held["flags"] & FLAG_RELAY, held
    assert held["emu_speed_tenths"] == 0 and not held["flags"] & FLAG_RUNNING, held
    assert hw["mode"] == "EMULATING" and hw["relay"] == 1 and hw["speed"] == 0, hw

    # 3. Hand the belt back to the console (op 5): Proxy, relay released.
    # Then stop the console before SETTLE runs out, so the reset does not
    # land in a console byte stream (see the module note).
    mark2 = s.line_count()
    assert stop_op(s, CONN, OP_PROXY_HANDBACK) == 0
    deadline = time.monotonic() + 30
    while True:
        hw = s.state()
        if hw["mode"] == "PROXY":
            break
        assert time.monotonic() < deadline, f"the hand-back never reached Proxy: {hw}"
        time.sleep(0.1)
    assert hw["relay"] == 0 and hw["speed"] == 0, hw
    assert boots(s) == 1, "the device restarted before the belt was handed back"
    s.stop_pacer()

    s.wait_log(RESTARTING_HS, timeout=120, since_line=mark2)
    s.wait_log(BOOTED, timeout=120, since_line=mark2)
    assert boots(s) == 2
    s.wait_log(BOOT_DONE, timeout=180, since_line=mark2)
    assert s.state()["mode"] == "PROXY"
