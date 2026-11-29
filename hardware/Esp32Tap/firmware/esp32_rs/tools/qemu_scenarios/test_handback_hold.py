"""Safety sweep H4 and M5, end to end on the QEMU image.

H4. The console keeps transmitting its own last setpoint while K1 cuts it off
from the motor. Every exit that returned K1 to the copper bridge (Stop, the end
of a program, the 4 s manual-lease deadman) therefore handed the motor that
stale, typically NONZERO, speed: the belt restarted by itself after a Stop.
Owner decision: HOLD the belt at zero in emulate until a console button press
hands control back (Pi parity). These scenarios start the console at a nonzero
setpoint, let the app take the belt, then end the app's ownership each way and
require that K1 stays closed, the wire carries zero, and only a console press
releases K1.

M5. A console press that landed while an emulate ENTRY was still in flight was
silently absorbed as the new baseline, because the takeover check was keyed to
the cycle engine's mode (which only becomes Emulating after the entry
completes and the emulate task arms). The entry then completed and drove the
belt to the app's speed against the console's STOP. The press must abort the
entry.

Every wait is on a guest-observed fact (audit line, wire bytes, state); no
wall-clock sleep decides an outcome.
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
from conftest import *  # noqa: F401,F403,E402
from test_scenarios import assert_boot_proxy, assert_state  # noqa: E402

PACER_INTERVAL = 0.10

# The console's own setpoint for the whole run: 3.0 mph, hmph = 300 = 0x12C.
CONSOLE_TENTHS = 30
# A console button press: speed-up by 0.1 mph (hmph 0x136).
PRESSED_TENTHS = 31


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def hmph(tenths: int) -> bytes:
    """The wire frame for a speed: hmph = mph*100 in uppercase hex."""
    return f"[hmph:{tenths * 10:X}]".encode()


def console_at_speed(qemu):
    """A net image whose console is running the belt at CONSOLE_TENTHS."""
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(CONSOLE_TENTHS, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def wait_for_audit(s, predicate, since: int, timeout: float) -> str:
    """The first audit line at or after `since` that satisfies `predicate`."""
    deadline = time.monotonic() + timeout
    while True:
        for i, t in s.audit_events():
            if i >= since and predicate(t):
                return t
        if time.monotonic() > deadline:
            raise AssertionError(f"no matching audit line since {since}; tail={s.audit_events()[-12:]}")
        time.sleep(0.05)


def assert_held_at_zero(s, since: int) -> None:
    """K1 closed, TX on, belt commanded zero, nothing handed back since `since`."""
    st = assert_state(s, mode="EMULATING", relay=1, tx=1, fault=0, speed=0, incline=0, io_relay=1, io_tx=1)
    s.assert_no_audit(
        lambda t: t.startswith("relay_cmd_off") or t.startswith("emergency:"),
        since=since,
        label="while the belt is held at zero",
    )
    # The wire keeps carrying ZERO, not the owner's last speed. Wait for two
    # fresh zero frames after this point so a frame queued before the hold
    # cannot satisfy it.
    offset = len(s.tx_bytes())
    s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=offset)
    offset = len(s.tx_bytes())
    s.wait_tx_contains(b"[hmph:0]", timeout=30, offset=offset)
    return st


def press_console_and_require_handback(s) -> None:
    n0 = len(s.audit_events())
    s.set_pacer_payload(synth.console_cycle_bytes(PRESSED_TENTHS, 0))
    s.wait_audit("emergency:console_takeover", since=n0, timeout=30)
    # A takeover is not a fault: the console simply has the belt again.
    assert_state(s, mode="PROXY", relay=0, tx=0, fault=0, io_relay=0, io_tx=0)


def test_h4_program_stop_holds_the_belt_against_a_stale_console_setpoint(qemu):
    s = console_at_speed(qemu)
    program = {
        "name": "H4 hold",
        "intervals": [{"name": "Run", "duration": 600, "speed": 4.0, "incline": 0}],
    }
    st, body = http(s, "POST", "/api/program/start", program)
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(hmph(40), timeout=60)

    n0 = len(s.audit_events())
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200 and body["running"] is False, body
    s.wait_audit("hold_zero:owner_disconnect", since=n0, timeout=30)

    # The console is still sending [hmph:12C]. Handing K1 back now would put
    # the belt at 3.0 mph with nobody asking for it.
    assert_held_at_zero(s, n0)
    st, status = http(s, "GET", "/api/status")
    assert st == 200 and status["speed"] == 0.0, status

    press_console_and_require_handback(s)
    s.stop_pacer()


def test_h4_manual_lease_expiry_holds_the_belt_against_a_stale_console_setpoint(qemu):
    s = console_at_speed(qemu)
    n0 = len(s.audit_events())
    # No /ws client is connected, so nothing renews the 4 s manual lease.
    st, body = http(s, "POST", "/api/speed", {"value": 6.0})
    assert st == 200 and body["ok"] is True, body
    s.wait_audit("relay_cmd_on", since=n0, timeout=30)
    s.wait_tx_contains(hmph(60), timeout=60)

    # Whichever way the deadman resolves, it records `...:lease_expired`.
    expired = wait_for_audit(s, lambda t: t.endswith(":lease_expired"), since=n0, timeout=90)
    assert expired == "hold_zero:lease_expired", expired

    assert_held_at_zero(s, n0)
    press_console_and_require_handback(s)
    s.stop_pacer()


def test_m5_console_press_during_the_entry_window_aborts_the_entry(qemu):
    """The press lands while the entry is still waiting for its console gap.

    `QT entry_gap_hold 1` (test image only) withholds the serial engine's
    voluntary gap observation, so the entry stays in ENTRY_WAIT_GAP and the
    press is guaranteed to land inside the window; the controller's own 1 s
    entry deadline is untouched. Releasing the hold then lets an entry that
    ABSORBED the press complete and drive the app's speed against the
    console's STOP, which is the defect.
    """
    s = qemu()
    assert_boot_proxy(s)
    s.start_pacer(synth.console_cycle_bytes(50, 0), PACER_INTERVAL)  # console at 5.0 mph
    s.wait_audit("complete_console_frame", timeout=30)
    line = s.cmd_ok("QT lease")
    assert "connect=1 acquire=1" in line, line
    assert "v=1" in s.cmd_ok("QT entry_gap_hold 1")
    n0 = len(s.audit_events())
    tx0 = len(s.tx_bytes())

    assert "ok=1" in s.cmd_ok("QT emulate")
    assert "ok=1" in s.cmd_ok("QT motion 80 0")  # the app asks for 8.0 mph
    assert_state(s, mode="ENTRY_WAIT_GAP", relay=0)
    pressed = len(s.audit_events())
    s.set_pacer_payload(synth.console_cycle_bytes(0, 0))  # ...and the user presses STOP

    # A full console cycle at the new value has been parsed: the press is in.
    deadline = time.monotonic() + 15
    while s.audit_count("complete_console_frame", since=pressed) < 15:
        assert time.monotonic() < deadline, "the console press never reached the guest"
        time.sleep(0.05)
    # Release the hold. An entry that absorbed the press would now qualify its
    # gap, close K1 and drive the app's 8.0 mph against the console's STOP.
    assert "v=0" in s.cmd_ok("QT entry_gap_hold 0")
    s.wait_guest_uptime_delta(3, timeout=60)

    events = [t for i, t in s.audit_events() if i >= n0 and t != "complete_console_frame"]
    assert "emergency:console_takeover" in events, events
    s.assert_no_audit(
        lambda t: t in ("relay_cmd_on", "feedback_emulate_stable"),
        since=n0,
        label="after a console press during the entry window",
    )
    assert hmph(80) not in s.tx_bytes()[tx0:]
    assert_state(s, mode="PROXY", relay=0, tx=0, fault=0, io_relay=0, io_tx=0)
    s.stop_pacer()
