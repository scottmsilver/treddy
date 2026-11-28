#!/usr/bin/env python3
"""Bench bring-up tests for an assembled Esp32Tap Rev E board.

The board runs `firmware/esp32_rs/experiments/board_bringup`, an instrument
that takes one-line commands on its USB port and replies with raw readings.
This script holds the test plan and the limits: it sends the commands, asks
you for the few things only a person at the bench can do or read, judges every
reading, prints a table and writes a JSON record.

    python3 tools/bringup.py --port /dev/ttyACM0            # everything
    python3 tools/bringup.py --port /dev/ttyACM0 --unattended  # no questions
    python3 tools/bringup.py --list                         # the stages

BENCH ONLY. The board must be on a current-limited bench supply and must not
be connected to a treadmill: these tests close the relay and drive the motor
serial line. Needs `pyserial`. Exit status is non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Every limit, in one place, with where it comes from.
FLASH_BYTES = 8 * 1024 * 1024  # ESP32-S3-WROOM-1-N8
CHIP_MODEL_ESP32S3 = 9  # esp_chip_model_t
RESET_BROWNOUT = 9  # esp_reset_reason_t ESP_RST_BROWNOUT
# The product firmware pulses for 30 ms, commands the relay, then allows 10 ms
# for the feedback to show it closed (safety_core/src/liveness.rs,
# PRECHARGE_EDGES). The same 10 ms window applies when it lets go.
PRECHARGE_MS = 30
FEEDBACK_WINDOW_US = 10_000
# With the relay already commanded, time for the pump to charge and close it.
# The circuit simulation gives 5 to 35 ms.
PUMP_PICKUP_US = (1_000, 60_000)
# After the pulses stop the relay must let go by itself. Simulation: 184 to
# 204 ms; board 1 measured 88.5 ms. It must be longer than a flash sector
# erase (tens of ms) and short enough that a hung processor frees the console
# quickly.
PULSE_RELEASE_US = (60_000, 400_000)
# Pumping before that release is timed. Released the moment it closes, the
# gate holds less charge and lets go in about a third of the time (board 1:
# 31.5 ms after 0 ms, 84 ms after 20 ms, a steady 88.5 ms from 50 ms on). The
# product holds the relay for minutes, so the steady figure is the one to judge.
PUMP_SETTLE_MS = 200
# TPS3700 window on VIN, measured at TP5: 0.4 V threshold through 150k/10k
# with 1M hysteresis, and through 255k/10k.
UV_FALLING_V = (5.6, 6.2)
UV_RISING_V = (6.1, 6.7)
OV_RISING_V = (10.2, 11.0)
OV_DO_NOT_EXCEED_V = 11.0  # the SMBJ10A input clamp starts to conduct at 11.1 V
RAIL_3V3_V = (3.20, 3.40)
RAIL_5V_RELAY_V = (4.85, 5.15)
IDLE_CURRENT_MA = (8.0, 90.0)  # at 8 V, radio off
UART_BYTES = 256
UART_STRAY_MAX = 8  # a dead path returns noise, never the pattern
WIFI_RSSI_MIN_DBM = -80
FLASH_CYCLES = 20
HOLD_MS = 10_000
WATCH_MS = 120_000  # how long a person gets to turn the supply to a trip point
WATCH_GRACE_S = 5.0


class BoardError(RuntimeError):
    pass


class BoardRestarted(BoardError):
    pass


# The firmware switches its outputs off after 30 s without a command. While a
# person is reading a meter the script keeps talking to it at this interval.
KEEPALIVE_S = 8.0


class Link:
    """One command out, one `OK`/`ERR` line back. Other lines are ignored."""

    off_timeout = 5.0
    settle = 0.3  # for a `watch` to notice it was interrupted and reply

    def __init__(self, port) -> None:
        self.port = port
        self.reboots = 0
        self.lock = threading.Lock()

    def command(self, text: str, timeout: float = 5.0, on_event=None) -> dict[str, str]:
        with self.lock:
            return self._command(text, timeout, on_event)

    def _command(self, text: str, timeout: float, on_event) -> dict[str, str]:
        self.port.write((text + "\n").encode())
        deadline = time.monotonic() + timeout
        stopping = False
        while time.monotonic() < deadline:
            line = self.port.readline().decode(errors="replace").strip()
            if not line:
                continue
            if line.startswith("OK ready fw="):
                # The boot banner: the board restarted, and the command that
                # was running died with it.
                self.reboots += 1
                raise BoardRestarted(f"{text!r}: the board restarted")
            if line.startswith("EVT "):
                if on_event and not stopping and on_event(parse_fields(line[4:])):
                    stopping = True
                    self.port.write(b"\n")  # any input ends `watch` early
                continue
            if line.startswith("ERR"):
                raise BoardError(f"{text!r}: {line[3:].strip()}")
            if line.startswith("OK"):
                return parse_fields(line[2:])
        raise BoardError(f"{text!r}: no reply in {timeout:.0f} s")

    def all_off(self) -> dict[str, str]:
        """Switch everything off, whatever the board was in the middle of.

        A bare newline ends a `watch` that is still running (it would
        otherwise swallow the start of the next command) and is ignored by an
        idle board.
        """
        with self.lock:
            self.port.write(b"\n")
            time.sleep(self.settle)
            while self.port.readline():
                pass
            return self._command("off", self.off_timeout, None)

    def keepalive(self):
        return _Keepalive(self)


class _Keepalive:
    def __init__(self, link: Link) -> None:
        self.link = link
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        while not self.stop.wait(KEEPALIVE_S):
            try:
                self.link.command("in")
            except (BoardError, OSError):
                return

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()
        self.thread.join()


def parse_fields(text: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in text.split() if "=" in part)


@dataclass
class Check:
    stage: str
    name: str
    status: str  # PASS, FAIL, INFO, SKIP
    measured: str = ""
    limit: str = ""
    note: str = ""


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    board: dict[str, str] = field(default_factory=dict)

    def add(self, stage: str, name: str, ok: bool | None, measured="", limit="", note="") -> bool:
        status = "INFO" if ok is None else ("PASS" if ok else "FAIL")
        self.checks.append(Check(stage, name, status, str(measured), str(limit), note))
        return bool(ok)

    def skip(self, stage: str, name: str, note: str) -> None:
        self.checks.append(Check(stage, name, "SKIP", note=note))

    @property
    def failed(self) -> list[Check]:
        return [check for check in self.checks if check.status == "FAIL"]


class Operator:
    """The person at the bench. `Unattended` answers nothing."""

    def say(self, text: str) -> None:
        print(text, flush=True)

    def confirm(self, question: str) -> bool | None:
        answer = input(f"{question} [y/n/s=skip] ").strip().lower()
        return None if answer.startswith("s") or not answer else answer.startswith("y")

    def number(self, question: str) -> float | None:
        answer = input(f"{question} (number, or Enter to skip) ").strip()
        try:
            return float(answer)
        except ValueError:
            return None


class Unattended(Operator):
    def confirm(self, question: str) -> bool | None:
        return None

    def number(self, question: str) -> float | None:
        return None


class KeptAlive(Operator):
    """An operator whose questions do not let the board time its outputs off."""

    def __init__(self, operator: Operator, link: Link) -> None:
        self.operator, self.link = operator, link

    def say(self, text: str) -> None:
        self.operator.say(text)

    def confirm(self, question: str) -> bool | None:
        with self.link.keepalive():
            return self.operator.confirm(question)

    def number(self, question: str) -> float | None:
        with self.link.keepalive():
            return self.operator.number(question)


def within(value: float, bounds: tuple[float, float]) -> bool:
    return bounds[0] <= value <= bounds[1]


def span(bounds: tuple[float, float], unit: str) -> str:
    return f"{bounds[0]:g} to {bounds[1]:g} {unit}"


def rest(link: Link) -> dict[str, str]:
    return link.command("off")


def settled(link: Link, command: str) -> dict[str, str]:
    """A `pickup` or `release`, with the contacts read again once they have stopped.

    The firmware reports the contacts the instant the second one first moves.
    A slow release bounces, and on board 1 that snapshot caught it mid-bounce
    (nc=1 no=1) three times in ten. The timings stay the firmware's; the state
    is the one the contacts settle in, read by the next command.
    """
    reply = link.command(command)
    now = link.command("in")
    return {**reply, "nc": now.get("nc"), "no": now.get("no")}


def energise(link: Link) -> dict[str, str]:
    """The product's own sequence: pulses for the precharge time, then the command."""
    rest(link)
    return settled(link, f"pickup first=pulse lead_ms={PRECHARGE_MS}")


def is_energised(reply: dict[str, str]) -> bool:
    return reply.get("nc") == "1" and reply.get("no") == "0"


def is_at_rest(reply: dict[str, str]) -> bool:
    return reply.get("nc") == "0" and reply.get("no") == "1"


# ---- stages ---------------------------------------------------------------

def stage_identity(link: Link, operator: Operator, report: Report) -> None:
    stage = "identity"
    board = link.command("id")
    report.board = board
    report.add(stage, "processor is an ESP32-S3", board.get("model") == str(CHIP_MODEL_ESP32S3), board.get("model"), CHIP_MODEL_ESP32S3)
    report.add(stage, "flash size", board.get("flash_bytes") == str(FLASH_BYTES), board.get("flash_bytes"), FLASH_BYTES,
               "the product image is built for 8 MB")
    report.add(stage, "last reset was not a brownout", board.get("reset") not in (None, str(RESET_BROWNOUT)), board.get("reset"),
               f"not {RESET_BROWNOUT}", "a brownout reset means the 3.3 V rail dipped")
    report.add(stage, "USB data pair", True, "commands answered", note="this conversation runs over D+/D-")


def stage_power(link: Link, operator: Operator, report: Report) -> None:
    stage = "power"
    rest(link)
    for name, question, bounds, unit in (
        ("3.3 V rail at TP3", "Voltage from TP4 (GND) to TP3 (+3V3), in volts?", RAIL_3V3_V, "V"),
        ("supply current, idle", "Bench supply current now, in mA?", IDLE_CURRENT_MA, "mA"),
    ):
        value = operator.number(question)
        if value is None:
            report.skip(stage, name, "no reading given")
        else:
            report.add(stage, name, within(value, bounds), f"{value:g} {unit}", span(bounds, unit))
    value = operator.number("Voltage from TP4 to TP6 (+5V_RLY) with the relay off, in volts?")
    if value is None:
        report.skip(stage, "relay supply off at rest", "no reading given")
    else:
        report.add(stage, "relay supply off at rest", value < 0.3, f"{value:g} V", "under 0.3 V")
    energise(link)
    value = operator.number("The relay is now on. Voltage from TP4 to TP6 (+5V_RLY), in volts?")
    if value is None:
        report.skip(stage, "relay supply when on", "no reading given")
    else:
        report.add(stage, "relay supply when on", within(value, RAIL_5V_RELAY_V), f"{value:g} V", span(RAIL_5V_RELAY_V, "V"))
    rest(link)


def stage_inputs(link: Link, operator: Operator, report: Report) -> None:
    stage = "inputs at rest"
    reply = rest(link)
    report.add(stage, "supply-in-window signal (TREAD_OK) is high", reply.get("tread_ok") == "1", reply.get("tread_ok"), 1,
               "needs 6.7 to 10 V on the supply")
    report.add(stage, "USB-present signal is low", reply.get("vbus_n") == "0", reply.get("vbus_n"), 0, "the USB cable is in")
    report.add(stage, "relay feedback reads at-rest", is_at_rest(reply), f"nc={reply.get('nc')} no={reply.get('no')}", "nc=0 no=1")
    report.add(stage, "BOOT button line is high", reply.get("boot") == "1", reply.get("boot"), 1)
    link.command("out led=1")
    seen = operator.confirm("Is the green status LED (LED1) lit?")
    link.command("out led=0")
    if seen is None:
        report.skip(stage, "status LED lights", "not confirmed by a person")
    else:
        report.add(stage, "status LED lights", seen, "seen" if seen else "not seen", "seen")


def stage_interlocks(link: Link, operator: Operator, report: Report) -> None:
    """The relay must need the command AND live pulses."""
    stage = "relay interlocks"
    rest(link)
    link.command("out cmd=1")
    reply = link.command("hold ms=2000", timeout=6)
    quiet = reply.get("nc_edges") == "0" and reply.get("no_edges") == "0" and is_at_rest(reply)
    report.add(stage, "command without pulses does not close the relay", quiet,
               f"edges nc={reply.get('nc_edges')} no={reply.get('no_edges')}", "no movement")
    rest(link)
    link.command("out pulse=1")
    reply = link.command("hold ms=2000", timeout=6)
    quiet = reply.get("nc_edges") == "0" and reply.get("no_edges") == "0" and is_at_rest(reply)
    report.add(stage, "pulses without command do not close the relay", quiet,
               f"edges nc={reply.get('nc_edges')} no={reply.get('no_edges')}", "no movement")
    rest(link)
    for edges in (1, 3, 10):
        link.command("out cmd=1")
        reply = link.command(f"edges n={edges}")
        moved = reply.get("nc_edges") != "0" or reply.get("no_edges") != "0" or not is_at_rest(reply)
        rest(link)
        measured = f"edges nc={reply.get('nc_edges')} no={reply.get('no_edges')}, nc={reply.get('nc')} no={reply.get('no')}"
        if edges == 1:
            report.add(stage, "one stray edge does not close the relay", not moved, measured, "no movement")
        else:
            report.add(stage, f"{edges} stray edges", None, measured,
                       note="for the record; the simulation says about 3 edges can reach a low-threshold transistor")


def stage_timing(link: Link, operator: Operator, report: Report) -> None:
    stage = "relay timing"
    rest(link)
    reply = settled(link, "pickup first=cmd lead_ms=200")
    closed = int(reply["no_us"])
    report.add(stage, "pump closes the relay", is_energised(reply) and within(closed, PUMP_PICKUP_US),
               f"{closed} us", span(PUMP_PICKUP_US, "us"), "command first, then pulses")
    report.add(stage, "contacts break before they make (closing)", 0 <= int(reply["nc_us"]) <= closed,
               f"nc {reply['nc_us']} us, no {reply['no_us']} us", "nc first")
    if not is_energised(reply):
        report.add(stage, "relay stays closed", False, f"nc={reply['nc']} no={reply['no']}", "nc=1 no=0")
        rest(link)
        return
    reply = link.command(f"hold ms={PUMP_SETTLE_MS}")
    steady = reply.get("nc_edges") == "0" and reply.get("no_edges") == "0" and is_energised(reply)
    report.add(stage, "relay stays closed while the pump settles", steady,
               f"edges nc={reply.get('nc_edges')} no={reply.get('no_edges')}, nc={reply.get('nc')} no={reply.get('no')}",
               "no movement", f"{PUMP_SETTLE_MS} ms of pulses before the release is timed")
    if not steady:
        rest(link)
        return
    reply = settled(link, "release by=pulse")
    opened = int(reply["nc_us"])
    report.add(stage, "relay lets go when the pulses stop", is_at_rest(reply) and within(opened, PULSE_RELEASE_US),
               f"{opened} us", span(PULSE_RELEASE_US, "us"), "this is what frees the console if the processor hangs")
    report.add(stage, "contacts break before they make (opening)", 0 <= int(reply["no_us"]) <= opened,
               f"no {reply['no_us']} us, nc {reply['nc_us']} us", "no first")

    reply = energise(link)
    closed = int(reply["no_us"])
    report.add(stage, "product entry: relay reports closed inside the firmware's window",
               is_energised(reply) and 0 <= closed <= FEEDBACK_WINDOW_US,
               f"{closed} us (nc at {reply['nc_us']} us; ends nc={reply['nc']} no={reply['no']})", f"0 to {FEEDBACK_WINDOW_US} us",
               f"{PRECHARGE_MS} ms of pulses, then the command, as the product does")
    name = "product exit: relay reports open inside the firmware's window"
    if is_energised(reply):
        reply = settled(link, "release by=cmd")
        opened = int(reply["nc_us"])
        report.add(stage, name, is_at_rest(reply) and 0 <= opened <= FEEDBACK_WINDOW_US, f"{opened} us",
                   f"0 to {FEEDBACK_WINDOW_US} us")
    else:
        report.add(stage, name, False, "relay was not closed", f"0 to {FEEDBACK_WINDOW_US} us")
    rest(link)


def stage_hold(link: Link, operator: Operator, report: Report) -> None:
    stage = "relay hold"
    reply = energise(link)
    if not is_energised(reply):
        report.add(stage, "relay closes", False, f"nc={reply['nc']} no={reply['no']}", "nc=1 no=0")
        rest(link)
        return
    reply = link.command(f"hold ms={HOLD_MS}", timeout=HOLD_MS / 1000 + 5)
    steady = reply.get("nc_edges") == "0" and reply.get("no_edges") == "0" and is_energised(reply)
    report.add(stage, f"relay stays closed for {HOLD_MS // 1000} s", steady,
               f"edges nc={reply.get('nc_edges')} no={reply.get('no_edges')}", "no movement",
               f"longest pulse gap {reply.get('tick_gap_max_us')} us")
    rest(link)


def stage_flash(link: Link, operator: Operator, report: Report) -> None:
    """Does a flash write, as a workout checkpoint does, drop the relay? (bd precor-9_3x-dh2)"""
    stage = "relay during flash writes"
    for radio in (False, True):
        label = "radio on" if radio else "radio off"
        if radio:
            link.command("ap v=1", timeout=15)
        reply = energise(link)
        if not is_energised(reply):
            report.add(stage, f"relay closes ({label})", False, f"nc={reply['nc']} no={reply['no']}", "nc=1 no=0")
        else:
            reply = link.command(f"flash n={FLASH_CYCLES}", timeout=60)
            steady = reply.get("nc_edges") == "0" and reply.get("no_edges") == "0" and is_energised(reply)
            report.add(stage, f"relay stays closed through {FLASH_CYCLES} sector writes ({label})",
                       steady and reply.get("errors") == "0",
                       f"edges nc={reply.get('nc_edges')} no={reply.get('no_edges')}", "no movement",
                       f"longest erase {reply.get('erase_max_us')} us, longest pulse gap {reply.get('tick_gap_max_us')} us")
        rest(link)
        if radio:
            link.command("ap v=0", timeout=15)


def stage_serial(link: Link, operator: Operator, report: Report) -> None:
    stage = "serial paths"
    fitted = operator.confirm(
        "Is the loopback fitted? (MOTOR jack pin 6 wired to MOTOR pin 3 and to CONSOLE jack pin 6)")
    if not fitted:
        report.skip(stage, "all serial checks", "loopback not fitted" if fitted is False else "not confirmed by a person")
        return
    energise(link)
    link.command("out txen=1")
    reply = link.command(f"uart n={UART_BYTES}", timeout=10)
    for key, name in (("pin3_ok", "transmit reaches the pin-3 tap"), ("cons_ok", "transmit reaches the console tap")):
        report.add(stage, name, reply.get(key) == str(UART_BYTES), f"{reply.get(key)} of {UART_BYTES} bytes", "all",
                   "9600 baud, inverted, through the relay's closed contact")
    link.command("out txen=0")
    reply = link.command(f"uart n={UART_BYTES}", timeout=10)
    stray = max(int(reply["pin3_ok"]), int(reply["cons_ok"]))
    report.add(stage, "transmitter is silent when disabled", stray <= UART_STRAY_MAX, f"{stray} bytes", f"at most {UART_STRAY_MAX}")
    rest(link)
    link.command("out txen=1")
    reply = link.command(f"uart n={UART_BYTES}", timeout=10)
    stray = max(int(reply["pin3_ok"]), int(reply["cons_ok"]))
    report.add(stage, "relay at rest isolates the transmitter from the motor line", stray <= UART_STRAY_MAX,
               f"{stray} bytes", f"at most {UART_STRAY_MAX}")
    rest(link)


def stage_radio(link: Link, operator: Operator, report: Report) -> None:
    stage = "radio"
    before = link.reboots
    try:
        reply = link.command("scan", timeout=30)
        aps, rssi = int(reply["aps"]), int(reply["best_rssi"])
        report.add(stage, "Wi-Fi scan hears a network", aps >= 1 and rssi >= WIFI_RSSI_MIN_DBM,
                   f"{aps} networks, strongest {rssi} dBm", f"at least 1 at {WIFI_RSSI_MIN_DBM} dBm or better",
                   "needs a Wi-Fi network in the room")
        link.command("ap v=1", timeout=15)
        seen = operator.confirm('Does a phone list the Wi-Fi network "esp32tap-bringup"?')
        link.command("ap v=0", timeout=15)
        if seen is None:
            report.skip(stage, "board transmits", "not confirmed by a person")
        else:
            report.add(stage, "board transmits", seen, "seen" if seen else "not seen", "seen")
    except BoardRestarted:
        pass  # reported just below, with the reset reason
    board = link.command("id")
    report.add(stage, "no restart with the radio on",
               link.reboots == before and board.get("reset") not in (None, str(RESET_BROWNOUT)),
               f"{link.reboots - before} restarts, reset reason {board.get('reset')}", "0 restarts",
               "a restart here means the 3.3 V rail sags under radio current")


def stage_supervisor(link: Link, operator: Operator, report: Report) -> None:
    """The supply window must drop the relay by itself, whatever the processor says."""
    stage = "supply window"
    if operator.confirm("Check the supply window now? You will turn the bench supply down to about 5.5 V and back.") is not True:
        report.skip(stage, "all supply-window checks", "not run")
        return
    reply = energise(link)
    if not is_energised(reply):
        report.add(stage, "relay closes", False, f"nc={reply['nc']} no={reply['no']}", "nc=1 no=0")
        rest(link)
        return

    def run(instruction: str, want_ok: str, question: str, bounds, name: str) -> bool:
        seen: dict[str, str] = {}

        def on_event(event: dict[str, str]) -> bool:
            if event.get("tread_ok") == want_ok:
                seen.update(event)
                return True
            return False

        operator.say(instruction)
        link.command(f"watch ms={WATCH_MS}", timeout=WATCH_MS / 1000 + WATCH_GRACE_S, on_event=on_event)
        if not seen:
            report.add(stage, name, False, f"no change in {WATCH_MS // 1000} s", span(bounds, "V"))
            return False
        operator.say("CHANGED. Stop turning.")
        value = operator.number(question)
        if value is None:
            report.skip(stage, name, "tripped, but no voltage given")
        else:
            report.add(stage, name, within(value, bounds), f"{value:g} V", span(bounds, "V"))
        return True

    if not run("Turn the supply DOWN slowly from 8 V. Watch a meter on TP5 (VIN).", "0",
               "Voltage at TP5 when it changed?", UV_FALLING_V, "under-voltage trip, falling"):
        operator.say("Set the supply back to 8 V.")
        rest(link)
        return
    reply = link.command("in")
    report.add(stage, "relay let go by itself on under-voltage", is_at_rest(reply), f"nc={reply['nc']} no={reply['no']}",
               "nc=0 no=1", "the command and the pulses were still on")
    if not run("Turn the supply UP slowly again.", "1", "Voltage at TP5 when it changed?", UV_RISING_V,
               "under-voltage recovery, rising"):
        operator.say("Set the supply back to 8 V.")
        rest(link)
        return
    time.sleep(0.5)
    reply = link.command("in")
    report.add(stage, "relay closes again when the supply returns", None, f"nc={reply['nc']} no={reply['no']}",
               note="expected with this test firmware: the hardware does not latch (bd precor-9_3x-xvu)")
    if operator.confirm(f"Check over-voltage too? Supply to at most {OV_DO_NOT_EXCEED_V:g} V, current limit 150 mA.") is True:
        # The check means nothing unless the relay is closed going in.
        if not is_energised(energise(link)):
            report.add(stage, "relay closed before the over-voltage check", False, "not closed", "nc=1 no=0")
        elif run(f"Turn the supply UP slowly from 8 V. Do NOT pass {OV_DO_NOT_EXCEED_V:g} V.", "0",
                 "Voltage at TP5 when it changed?", OV_RISING_V, "over-voltage trip, rising"):
            reply = link.command("in")
            report.add(stage, "relay let go by itself on over-voltage", is_at_rest(reply),
                       f"nc={reply['nc']} no={reply['no']}", "nc=0 no=1")
        operator.say("Turn the supply back to 8 V now.")
    else:
        report.skip(stage, "over-voltage trip", "not run")
    rest(link)


STAGES = {
    "identity": stage_identity,
    "power": stage_power,
    "inputs": stage_inputs,
    "interlocks": stage_interlocks,
    "timing": stage_timing,
    "hold": stage_hold,
    "flash": stage_flash,
    "serial": stage_serial,
    "radio": stage_radio,
    "supervisor": stage_supervisor,
}


def run_plan(link: Link, operator: Operator, stages: list[str]) -> Report:
    report = Report()
    operator = KeptAlive(operator, link)
    try:
        for name in stages:
            try:
                STAGES[name](link, operator, report)
            except (BoardError, KeyError, ValueError, OSError) as error:
                # A stage that cannot finish is a failure, and the relay must
                # not be left on for the next one.
                report.add(name, "stage completed", False, note=f"{type(error).__name__}: {error}")
                switch_off(link, operator, report, name)
    finally:
        # Also on Ctrl-C. The firmware's own 30 s timeout is the last resort.
        switch_off(link, operator, report, "end")
    return report


def switch_off(link: Link, operator: Operator, report: Report, stage: str) -> None:
    try:
        link.all_off()
    except (BoardError, OSError) as error:
        report.add(stage, "outputs switched off", False, note=f"{type(error).__name__}: {error}")
        operator.say("COULD NOT SWITCH THE BOARD OFF. Turn the bench supply off now.")


def render(report: Report) -> str:
    lines = []
    stage = None
    for check in report.checks:
        if check.stage != stage:
            stage = check.stage
            lines.append(f"\n== {stage} ==")
        detail = check.measured + (f" (limit {check.limit})" if check.limit else "")
        lines.append(f"{check.status:5} {check.name}: {detail}" + (f"  [{check.note}]" if check.note else ""))
    counts = {status: sum(check.status == status for check in report.checks) for status in ("PASS", "FAIL", "SKIP", "INFO")}
    lines.append(f"\n{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped, {counts['INFO']} for the record")
    lines.append("RESULT: " + ("FAIL" if counts["FAIL"] else ("PASS" if not counts["SKIP"] else "PASS so far (some checks skipped)")))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", help="the board's USB serial port, such as /dev/ttyACM0 or COM5")
    parser.add_argument("--stage", action="append", choices=list(STAGES), help="run only this stage (repeatable)")
    parser.add_argument("--unattended", action="store_true", help="ask nothing; checks that need a person are skipped")
    parser.add_argument("--out", type=Path, help="where to write the JSON record")
    parser.add_argument("--list", action="store_true", help="list the stages and exit")
    args = parser.parse_args(argv)
    if args.list:
        for name, function in STAGES.items():
            print(f"{name:11} {(function.__doc__ or '').strip()}")
        return 0
    if not args.port:
        parser.error("--port is required")
    import serial

    # serial_for_url also accepts socket://host:port, which is how the
    # firmware's command loop is exercised in the emulator.
    with serial.serial_for_url(args.port, 115200, timeout=0.2) as port:
        time.sleep(0.5)
        port.reset_input_buffer()
        link = Link(port)
        report = run_plan(link, Unattended() if args.unattended else Operator(), args.stage or list(STAGES))
    print(render(report))
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = args.out or ROOT / "evidence" / "bringup" / f"{report.board.get('mac', 'unknown')}-{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"when": stamp, "board": report.board, "checks": [asdict(c) for c in report.checks]}, indent=2) + "\n")
    print("record:", out)
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
