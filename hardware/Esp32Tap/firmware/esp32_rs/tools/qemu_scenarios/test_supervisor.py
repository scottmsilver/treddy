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

from __future__ import annotations

import json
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

BOOTED = r"esp32tap phase-1 safety core started"
RESTARTING = r"supervisor: ble quiet for \d+ s with the belt idle; restarting"
REFUSED = r"supervisor: ble quiet for \d+ s; NOT restarting: "
PACER_INTERVAL = 0.10
WIRE_3 = b"[hmph:12C]"  # 3.00 mph
PROGRAM = {
    "name": "Supervised",
    "intervals": [{"name": "A", "duration": 600, "speed": 3.0, "incline": 0}],
}
# SETTLE (10 s) plus the 1 s check, twice over: a supervisor without the guard
# would have restarted well inside this much guest time.
NO_RESTART_WINDOW_S = 25


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def boots(s):
    return sum(1 for ln in s.lines() if "esp32tap phase-1 safety core started" in ln)


def test_a_wedged_ble_with_the_belt_idle_restarts_the_device(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    assert boots(s) == 1
    mark = s.line_count()
    s.cmd_ok("QT sup_wedge ble")
    s.wait_log(RESTARTING, timeout=120, since_line=mark)
    s.wait_log(BOOTED, timeout=120, since_line=mark)
    assert boots(s) == 2
    # And it comes back as itself: Proxy, server up.
    s.wait_log(r"https server up on :8000", timeout=180, since_line=mark)


def test_a_wedged_ble_with_the_belt_moving_does_not_restart(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    ws = wsc.WsClient(s).__enter__()
    assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
    s._app_ws = ws
    st, body = http(s, "POST", "/api/program/start", PROGRAM)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    mark = s.line_count()
    s.cmd_ok("QT sup_wedge ble")
    # The supervisor saw the stale tier and refused, and said why.
    line = s.wait_log(REFUSED, timeout=60, since_line=mark)
    assert "emulating" in line or "program is running" in line, line
    s.wait_guest_uptime_delta(NO_RESTART_WINDOW_S, timeout=180)

    assert boots(s) == 1, "the device restarted with the belt moving"
    # "belt idle; restarting", not "restarting": the refusal line says "NOT restarting".
    assert not [ln for ln in s.lines()[mark:] if "with the belt idle; restarting" in ln]
    st, prog = http(s, "GET", "/api/program")
    assert st == 200 and prog["running"] is True, prog
    st, status = http(s, "GET", "/api/status")
    assert st == 200 and status["speed"] > 0, status
    s.stop_pacer()


def test_a_wedged_ble_while_the_console_drives_the_belt_does_not_restart(qemu):
    """Proxy, firmware speed 0, no program: everything the firmware commands
    says idle, but the console is running the belt (3.0 mph on its wire)."""
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.start_pacer(synth.console_cycle_bytes(30, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    st, status = http(s, "GET", "/api/status")
    assert st == 200 and status["mode"] == "proxy", status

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
