"""The bring-up plan must pass a healthy board and name each fault it is there to catch.

`FakeBoard` answers the bring-up firmware's commands the way a healthy Rev E
board would, with switches for one fault at a time. It stands in for hardware
that does not exist yet; it proves the plan's judgement, not the board.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import bringup  # noqa: E402
import design  # noqa: E402

FIRMWARE = ROOT / "firmware" / "esp32_rs" / "experiments" / "board_bringup" / "main" / "board_bringup.c"


class FakeBoard:
    """A serial port with a simulated board behind it."""

    def __init__(self, **faults) -> None:
        self.faults = faults
        self.cmd = self.pulse = self.txen = False
        self.gate_charged = False  # the pump has had pulses for long enough
        self.pumped_ms = 0  # how long the relay has been held since it closed
        self.vin = 8.0
        self.radio = False
        self.lines: list[bytes] = []
        self.log: list[str] = []
        self.watching = False  # inside a `watch` that has not replied yet

    # -- the board's physics ------------------------------------------------
    def tread_ok(self) -> bool:
        return not self.faults.get("supply_bad") and 6.4 <= self.vin <= 10.6

    def relay_wants(self) -> bool:
        if self.faults.get("relay_dead"):
            return False
        if self.faults.get("liveness_bypassed"):
            return self.cmd and self.tread_ok()
        return self.cmd and self.pulse and self.tread_ok()

    def fields(self) -> str:
        closed = self.relay_wants()
        nc, no = (1, 0) if closed else (0, 1)
        if self.faults.get("feedback_stuck"):
            nc, no = 0, 1
        return f"tread_ok={int(self.tread_ok())} vbus_n=0 nc={nc} no={no} boot=1"

    # -- the serial port ----------------------------------------------------
    def write(self, data: bytes) -> None:
        if self.faults.get("port_dies"):
            raise OSError("device disconnected")
        if self.watching:
            # As the firmware does: the first byte ends the watch and is
            # consumed; the rest of the line is then read as a command.
            self.watching = False
            self.lines.append(b"OK watched_ms=5\n")
            data = data[1:]
        text = data.decode().strip()
        if not text:
            return
        self.log.append(text)
        verb, args = text.split()[0], dict(part.split("=") for part in text.split()[1:])
        self.lines.extend(line.encode() + b"\n" for line in self.answer(verb, args))

    def readline(self) -> bytes:
        return self.lines.pop(0) if self.lines else b""

    def answer(self, verb: str, args: dict[str, str]) -> list[str]:
        fault = self.faults
        if verb == "id":
            flash = fault.get("flash_bytes", bringup.FLASH_BYTES)
            reset = "" if fault.get("no_reset_field") else f" reset={fault.get('reset', 1)}"
            return [f"OK fw=board_bringup-1 model=9 cores=2 rev=2 flash_bytes={flash}{reset} heap=300000 mac=aabbccddeeff idf=v5.5"]
        if verb == "in":
            return ["OK " + self.fields()]
        if verb == "off":
            self.cmd = self.pulse = self.txen = False
            self.pumped_ms = 0
            return ["OK " + self.fields()]
        if verb == "out":
            self.cmd = bool(int(args.get("cmd", self.cmd)))
            self.txen = bool(int(args.get("txen", self.txen)))
            self.pulse = bool(int(args.get("pulse", self.pulse)))
            return ["OK " + self.fields()]
        if verb == "pickup":
            self.cmd = self.pulse = True
            self.pumped_ms = 0  # the gate has only just crossed the threshold
            if not self.relay_wants() or fault.get("feedback_stuck"):
                return ["OK nc_us=-1 no_us=-1 " + self.fields().split(" ", 2)[2].rsplit(" ", 1)[0] + f" tread_ok={int(self.tread_ok())}"]
            took = fault.get("pump_us", 12000) if args["first"] == "cmd" else fault.get("entry_us", 3500)
            return [f"OK nc_us={took - 600} no_us={took} nc=1 no=0 tread_ok=1"]
        if verb == "release":
            if args["by"] == "pulse":
                self.pulse = False
                # Board 1 measured: release after 0 ms of pumping 31.5 ms,
                # after 20 ms 84 ms, after 50 ms or more a steady 88.5 ms.
                settled = self.pumped_ms >= 50
                took = fault.get("release_us", 190000) if settled else 31500
            else:
                self.cmd = False
                took = fault.get("exit_us", 2500)
            if fault.get("liveness_bypassed") and args["by"] == "pulse":
                return ["OK nc_us=-1 no_us=-1 nc=1 no=0 tread_ok=1"]
            # Board 1: a slow release by the pulses stopping bounces, and the
            # reply's snapshot catches it mid-bounce about one time in three.
            snap = "nc=1 no=1" if fault.get("bounce") and args["by"] == "pulse" else "nc=0 no=1"
            return [f"OK nc_us={took} no_us={took - 500} {snap} tread_ok=1"]
        if verb == "hold":
            closed = self.relay_wants()
            if closed:
                self.pumped_ms += int(args["ms"])
            moved = 2 if closed and (fault.get("liveness_bypassed") and not self.pulse) else 0
            moved = moved or (2 if fault.get("chatter") and closed else 0)
            nc, no = (1, 0) if closed else (0, 1)
            return [f"OK nc_edges={moved} no_edges={moved} nc={nc} no={no} tread_ok=1 tick_gap_max_us=620 renew_gap_max_us=5100"]
        if verb == "edges":
            moved = 2 if int(args["n"]) >= fault.get("edges_to_close", 99) else 0
            return [f"OK nc_edges={moved} no_edges={moved} nc=0 no=1"]
        if verb == "flash":
            drop = fault.get("flash_drops_relay") or (fault.get("flash_drops_relay_with_radio") and self.radio)
            moved = 4 if drop else 0
            return [f"OK n={args['n']} errors=0 erase_max_us=45000 write_max_us=9000 tick_gap_max_us=46000 renew_gap_max_us=47000 nc_edges={moved} no_edges={moved} nc=1 no=0"]
        if verb == "uart":
            through = self.relay_wants() and self.txen
            pin3 = 0 if fault.get("pin3_tap_open") else 256
            cons = 0 if fault.get("console_tap_open") else 256
            if fault.get("transmitter_always_on") and self.relay_wants():
                through = True
            if fault.get("relay_contact_shorted") and self.txen:
                through = True
            return [f"OK sent=256 pin3_ok={pin3 if through else 0} cons_ok={cons if through else 0} nc=0 no=1"]
        if verb == "scan":
            if fault.get("reboots_on_radio"):
                self.cmd = self.pulse = self.txen = False
                return ["OK ready fw=board_bringup-1 BENCH ONLY never connect a treadmill"]
            return [f"OK aps={fault.get('aps', 6)} best_rssi={fault.get('rssi', -48)} scan_ms=2100"]
        if verb == "ap":
            self.radio = args.get("v", "1") == "1"
            return [f"OK ap={int(self.radio)}"]
        if verb == "watch":
            # The operator turns the supply; the fake jumps straight to the trip.
            moves = fault.get("watch_moves", [])
            if fault.get("watch_hangs"):
                self.watching = True
                return []
            if not moves:
                return ["EVT t_ms=0 " + self.fields(), "OK watched_ms=120000"]
            self.vin = moves.pop(0)
            return ["EVT t_ms=0 tread_ok=%d vbus_n=0 nc=0 no=1" % (not self.tread_ok()), "EVT t_ms=4000 " + self.fields(), "OK watched_ms=4000"]
        return [f"ERR unknown command {verb}"]


class Bench(bringup.Operator):
    """An operator who reads healthy values and has the loopback fitted."""

    def __init__(self, **answers) -> None:
        self.answers = answers
        self.said: list[str] = []

    def say(self, text: str) -> None:
        self.said.append(text)

    def confirm(self, question: str) -> bool | None:
        for key, value in self.answers.items():
            if key in question:
                return value
        return True

    def number(self, question: str) -> float | None:
        for key, value in self.answers.items():
            if key in question:
                return value
        if "TP3" in question:
            return 3.31
        if "current" in question:
            return 31.0
        if "relay off" in question:
            return 0.02
        if "TP6" in question:
            return 5.01
        return None


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(bringup.Link, "settle", 0.0)
    monkeypatch.setattr(bringup.Link, "off_timeout", 0.05)
    monkeypatch.setattr(bringup, "WATCH_GRACE_S", 0.05)
    monkeypatch.setattr(bringup, "WATCH_MS", 100)


def run(board: FakeBoard, operator: bringup.Operator | None = None, stages=None) -> bringup.Report:
    return bringup.run_plan(bringup.Link(board), operator or Bench(), stages or [s for s in bringup.STAGES if s != "supervisor"])


def failed(report: bringup.Report) -> list[str]:
    return [check.name for check in report.failed]


def test_a_healthy_board_passes_every_check() -> None:
    report = run(FakeBoard())
    assert failed(report) == []
    assert sum(check.status == "PASS" for check in report.checks) >= 25
    assert not any(check.status == "SKIP" for check in report.checks)


@pytest.mark.parametrize(
    "fault, expected",
    [
        ({"flash_bytes": 4 * 1024 * 1024}, "flash size"),
        ({"reset": 9}, "last reset was not a brownout"),
        ({"no_reset_field": True}, "last reset was not a brownout"),
        ({"supply_bad": True}, "supply-in-window signal (TREAD_OK) is high"),
        ({"relay_dead": True}, "pump closes the relay"),
        ({"feedback_stuck": True}, "pump closes the relay"),
        ({"liveness_bypassed": True}, "command without pulses does not close the relay"),
        ({"liveness_bypassed": True}, "relay lets go when the pulses stop"),
        ({"edges_to_close": 1}, "one stray edge does not close the relay"),
        ({"pump_us": 90000}, "pump closes the relay"),
        ({"release_us": 20000}, "relay lets go when the pulses stop"),
        ({"release_us": 900000}, "relay lets go when the pulses stop"),
        ({"entry_us": 14000}, "product entry: relay reports closed inside the firmware's window"),
        ({"exit_us": 30000}, "product exit: relay reports open inside the firmware's window"),
        ({"chatter": True}, "relay stays closed for 10 s"),
        ({"flash_drops_relay": True}, "relay stays closed through 20 sector writes (radio off)"),
        ({"flash_drops_relay_with_radio": True}, "relay stays closed through 20 sector writes (radio on)"),
        ({"pin3_tap_open": True}, "transmit reaches the pin-3 tap"),
        ({"console_tap_open": True}, "transmit reaches the console tap"),
        ({"transmitter_always_on": True}, "transmitter is silent when disabled"),
        ({"relay_contact_shorted": True}, "relay at rest isolates the transmitter from the motor line"),
        ({"aps": 0, "rssi": -127}, "Wi-Fi scan hears a network"),
        ({"reboots_on_radio": True}, "no restart with the radio on"),
    ],
)
def test_each_fault_is_caught_by_the_check_meant_for_it(fault, expected) -> None:
    assert expected in failed(run(FakeBoard(**fault)))


def test_a_fault_fails_only_checks_that_depend_on_it() -> None:
    assert failed(run(FakeBoard(pin3_tap_open=True))) == ["transmit reaches the pin-3 tap"]
    assert failed(run(FakeBoard(flash_drops_relay_with_radio=True))) == [
        "relay stays closed through 20 sector writes (radio on)"
    ]


def test_bench_readings_are_judged() -> None:
    report = run(FakeBoard(), Bench(TP3=2.9), ["power"])
    assert failed(report) == ["3.3 V rail at TP3"]
    report = run(FakeBoard(), Bench(**{"relay off": 4.9}), ["power"])
    assert failed(report) == ["relay supply off at rest"]


def test_unattended_skips_what_needs_a_person_and_fails_nothing() -> None:
    report = run(FakeBoard(), bringup.Unattended(), list(bringup.STAGES))
    assert failed(report) == []
    skipped = {check.name for check in report.checks if check.status == "SKIP"}
    assert {"status LED lights", "all serial checks", "all supply-window checks", "board transmits"} <= skipped
    assert "RESULT: PASS so far" in bringup.render(report)


def test_the_supply_window_stage_judges_the_trip_voltages() -> None:
    operator = Bench(**{"when it changed": 5.9, "over-voltage": False})
    report = run(FakeBoard(watch_moves=[5.8, 6.5]), operator, ["supervisor"])
    assert "relay let go by itself on under-voltage" in [c.name for c in report.checks if c.status == "PASS"]
    # 5.9 V is right for the falling trip and too low for the rising one.
    assert failed(report) == ["under-voltage recovery, rising"]


def test_no_trip_within_the_watch_is_a_failure() -> None:
    report = run(FakeBoard(), Bench(**{"over-voltage": False}), ["supervisor"])
    assert "under-voltage trip, falling" in failed(report)


def test_a_silent_board_fails_the_stage_and_does_not_hang() -> None:
    class Dead:
        def write(self, data: bytes) -> None:
            pass

        def readline(self) -> bytes:
            return b""

    link = bringup.Link(Dead())
    original = link.command
    link.command = lambda text, timeout=5.0, on_event=None: original(text, 0.05, on_event)
    operator = Bench()
    report = bringup.run_plan(link, operator, ["identity"])
    assert set(failed(report)) == {"stage completed", "outputs switched off"}
    assert any("Turn the bench supply off" in line for line in operator.said)


def test_a_dropped_usb_connection_fails_the_stage_and_tells_the_operator() -> None:
    operator = Bench()
    report = run(FakeBoard(port_dies=True), operator, ["identity"])
    assert set(failed(report)) == {"stage completed", "outputs switched off"}
    assert any("Turn the bench supply off" in line for line in operator.said)


def test_a_restart_in_the_middle_of_a_command_is_reported_at_once() -> None:
    link = bringup.Link(FakeBoard(reboots_on_radio=True))
    with pytest.raises(bringup.BoardRestarted):
        link.command("scan", timeout=30)
    assert link.reboots == 1


def test_a_watch_the_host_gave_up_on_does_not_swallow_the_switch_off() -> None:
    """The board is still inside `watch` when the host times out. The first
    byte it then receives ends the watch and is thrown away, so a bare `off`
    would arrive as `ff` and the relay would stay closed."""
    board = FakeBoard(watch_hangs=True)
    report = run(board, Bench(), ["supervisor"])
    assert "stage completed" in failed(report)
    assert not board.cmd and not board.pulse
    assert board.log[-1] == "off"
    assert "ff" not in board.log, "a command reached the board with its first byte eaten"
    assert "outputs switched off" not in failed(report)


def test_ctrl_c_still_switches_the_board_off() -> None:
    class Interrupting(Bench):
        def number(self, question: str):
            if "relay is now on" in question:
                raise KeyboardInterrupt
            return super().number(question)

    board = FakeBoard()
    with pytest.raises(KeyboardInterrupt):
        run(board, Interrupting(), ["power"])
    assert not board.cmd and not board.pulse


def test_the_board_is_kept_awake_while_a_person_answers(monkeypatch) -> None:
    import time

    monkeypatch.setattr(bringup, "KEEPALIVE_S", 0.02)

    class Slow(Bench):
        def number(self, question: str):
            if "relay is now on" in question:
                time.sleep(0.15)
            return super().number(question)

    board = FakeBoard()
    assert failed(run(board, Slow(), ["power"])) == []
    assert board.log.count("in") >= 3


def test_release_time_is_measured_with_the_pump_charged() -> None:
    # Released the moment it closes, the gate holds less charge and lets go in
    # a third of the time (board 1: 31.5 ms against a steady 88.5 ms). The
    # product holds the relay for minutes, so only the steady figure means anything.
    board = FakeBoard()
    report = run(board, stages=["timing"])
    assert "relay lets go when the pulses stop" not in failed(report)
    sent = [line for line in board.log if line != "in"]
    before = sent[sent.index("release by=pulse") - 1]
    assert before == f"hold ms={bringup.PUMP_SETTLE_MS}" and bringup.PUMP_SETTLE_MS >= 50


def test_a_relay_that_chatters_while_the_pump_settles_fails_timing() -> None:
    report = run(FakeBoard(chatter=True), stages=["timing"])
    assert "relay stays closed while the pump settles" in failed(report)


def test_contact_bounce_in_the_reply_is_not_a_failure() -> None:
    # The firmware reports the contacts the instant the second one first moves.
    # The state that counts is the one they settle in.
    report = run(FakeBoard(bounce=True), stages=["timing"])
    assert failed(report) == []


def test_entry_timing_does_not_pass_on_a_relay_that_did_not_close() -> None:
    report = run(FakeBoard(relay_dead=True), stages=["timing"])
    assert "pump closes the relay" in failed(report)
    report = run(FakeBoard(feedback_stuck=True), stages=["hold"])
    assert failed(report) == ["relay closes"]


def test_every_stage_leaves_the_relay_off() -> None:
    board = FakeBoard()
    for stage in bringup.STAGES:
        board.faults["watch_moves"] = [5.8, 6.5, 10.7]
        bringup.run_plan(bringup.Link(board), Bench(), [stage])
        assert not board.cmd and not board.pulse and not board.txen, stage


def test_firmware_pins_match_the_board() -> None:
    text = FIRMWARE.read_text(encoding="utf-8")
    pins = {name: int(value) for name, value in re.findall(r"#define PIN_(\w+) (\d+)", text)}
    nets = {"K1_NC_FB": "K1_NC_FB", "K1_NO_FB": "K1_NO_FB", "TREAD_OK": "TREAD_OK_MCU", "VBUS_PRESENT_N": "VBUS_PRESENT_N",
            "RELAY_PULSE": "RELAY_PULSE", "TX_ENABLE": "TX_ENABLE", "PIN3_RX": "PIN3_RX", "ESP_TX": "ESP_TX",
            "CONS_RX": "CONS_RX", "RELAY_CMD": "RELAY_CMD", "STATUS_LED": "STATUS_LED", "BOOT": "IO0"}
    assert set(pins) == set(nets)
    for name, net in nets.items():
        (pad,) = [pad for ref, pad in design.NETS[net] if ref == "U1"]
        gpio = int(re.search(r"IO(\d+)", design.COMPONENTS["U1"][7][pad]).group(1))
        assert pins[name] == gpio, f"PIN_{name} = {pins[name]}, the board routes {net} to GPIO{gpio}"


def test_firmware_and_plan_use_the_products_timing() -> None:
    liveness = (ROOT / "firmware" / "esp32_rs" / "safety_core" / "src" / "liveness.rs").read_text(encoding="utf-8")
    text = FIRMWARE.read_text(encoding="utf-8")

    def rust(name: str) -> int:
        return int(re.search(rf"pub const {name}: u32 = ([\d_]+);", liveness).group(1).replace("_", ""))

    assert int(re.search(r"#define HALF_PERIOD_US (\d+)", text).group(1)) == rust("PULSE_HALF_PERIOD_US")
    assert int(re.search(r"#define PERMIT_US (\d+)", text).group(1)) == rust("PERMIT_US")
    assert bringup.PRECHARGE_MS * 1000 == rust("PRECHARGE_EDGES") * rust("PULSE_HALF_PERIOD_US")


def test_every_command_the_plan_sends_exists_in_the_firmware() -> None:
    board = FakeBoard(watch_moves=[5.8, 6.5, 10.7])
    bringup.run_plan(bringup.Link(board), Bench(), list(bringup.STAGES))
    verbs = {line.split()[0] for line in board.log}
    handled = set(re.findall(r'strcmp\(verb, "(\w+)"\)', FIRMWARE.read_text(encoding="utf-8")))
    assert verbs <= handled, verbs - handled
