"""Tests for ble_safety_torture.py (Suite A, Suite B, PassiveSerialTap, CLI safety gates, Bridge)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import termios
from pathlib import Path
from unittest import mock

import pytest

FIRMWARE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FIRMWARE_DIR / "tools"))

import ble_safety_torture as torture  # noqa: E402
import ble_wifi_bridge as bridge_mod  # noqa: E402
import treddy_ble_proto as proto  # noqa: E402


# ---------------------------------------------------------------------------
# 1. CLI Safety Gates & Latency Math
# ---------------------------------------------------------------------------


def test_cli_refuses_belt_without_confirmation(capsys):
    rc = torture.main(["--mock", "--belt"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "REFUSING" in err
    assert "--i-confirm-belt-clear" in err


def test_cli_refuses_max_mph_above_hard_cap(capsys):
    rc = torture.main(["--mock", "--belt", "--i-confirm-belt-clear", "--max-mph", "2.5"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "REFUSING" in err
    assert "2.0" in err


def test_cli_refuses_zero_or_negative_max_mph(capsys):
    rc = torture.main(["--mock", "--nobelt", "--max-mph", "0.0"])
    assert rc == 2


def test_compute_latency_stats_exact_percentiles():
    samples = [float(i) for i in range(1, 101)]  # 1..100 ms
    stats = torture.compute_latency_stats(samples)
    assert stats["count"] == 100
    assert stats["min_ms"] == 1.0
    assert stats["p50_ms"] == pytest.approx(50.5, abs=0.01)
    assert stats["p95_ms"] == pytest.approx(95.05, abs=0.01)
    assert stats["p99_ms"] == pytest.approx(99.01, abs=0.01)
    assert stats["max_ms"] == 100.0
    assert stats["mean_ms"] == pytest.approx(50.5, abs=0.01)


# ---------------------------------------------------------------------------
# 2. Passive Serial Tap (pure stdlib os.open + termios clearing HUPCL)
# ---------------------------------------------------------------------------


def test_passive_serial_tap_clears_hupcl_and_never_toggles_dtr_rts():
    fake_attrs = [
        termios.ICRNL | termios.IXON,
        termios.OPOST,
        termios.CS8 | termios.HUPCL | termios.PARENB,
        termios.ECHO | termios.ICANON | termios.ISIG,
        termios.B9600,
        termios.B9600,
        [0] * 32,
    ]
    captured: list[list] = []

    def _fake_tcgetattr(fd: int):
        return [list(x) if isinstance(x, list) else x for x in fake_attrs]

    def _fake_tcsetattr(fd: int, when: int, attrs: list):
        assert when == termios.TCSANOW
        captured.append(attrs)

    with (
        mock.patch.object(termios, "tcgetattr", side_effect=_fake_tcgetattr),
        mock.patch.object(termios, "tcsetattr", side_effect=_fake_tcsetattr),
    ):
        torture.PassiveSerialTap._configure_passive_termios(99, 115200)

    assert len(captured) == 1
    cflag = captured[0][2]
    assert (cflag & termios.HUPCL) == 0, "HUPCL must be cleared so closing fd never resets ESP32-S3"
    assert (cflag & termios.CLOCAL) != 0
    assert (cflag & termios.CREAD) != 0


def test_passive_serial_tap_detects_clean_and_fault_lines():
    # Clean stream
    r_fd, w_fd = os.pipe()
    os.set_blocking(r_fd, False)
    tap = torture.PassiveSerialTap(fd=r_fd)
    tap.start()
    try:
        os.write(w_fd, b"I (100) treddy: boot ok\nI (200) treddy: heap free=140000\n")
        os.close(w_fd)
        w_fd = -1
        import time

        time.sleep(0.15)
    finally:
        if w_fd >= 0:
            os.close(w_fd)
        tap.stop()
        os.close(r_fd)

    snap = tap.snapshot()
    assert snap["clean"] is True
    assert snap["line_count"] == 2
    assert snap["panics"] == []
    assert snap["wdt_resets"] == []
    assert snap["below_floor"] == []
    assert snap["ble_hs_enomem"] == []

    # Faulty stream (panic + WDT + BELOW FLOOR + BLE_HS_ENOMEM)
    r_fd2, w_fd2 = os.pipe()
    os.set_blocking(r_fd2, False)
    tap2 = torture.PassiveSerialTap(fd=r_fd2)
    tap2.start()
    try:
        os.write(
            w_fd2,
            (
                b"Guru Meditation Error: Core 0 panic'ed (LoadProhibited)\n"
                b"Task watchdog got triggered.\n"
                b"W (900) heap: BELOW FLOOR 40960\n"
                b"E (910) nimble: BLE_HS_ENOMEM\n"
            ),
        )
        os.close(w_fd2)
        w_fd2 = -1
        import time

        time.sleep(0.15)
    finally:
        if w_fd2 >= 0:
            os.close(w_fd2)
        tap2.stop()
        os.close(r_fd2)

    snap2 = tap2.snapshot()
    assert snap2["clean"] is False
    assert len(snap2["panics"]) == 1
    assert len(snap2["wdt_resets"]) == 1
    assert len(snap2["below_floor"]) == 1
    assert len(snap2["ble_hs_enomem"]) == 1


# ---------------------------------------------------------------------------
# 3. Suite A (--nobelt) End-to-End over MockTransport & CLI --json-out
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_suite_a_full_mock_end_to_end():
    backend = bridge_mod.MockBleBackend(
        enable_periodic_notify=True,
        periodic_notify_interval_s=0.05,
    )
    transport = torture.MockTransport(backend)
    cfg = torture.TortureConfig(
        ftms_window_s=0.35,
        reconnect_pause_s=0.005,
        reconnect_cycles=10,
        stop_bench_count=50,
    )
    report, summary = await torture.run_torture_suite(
        transport,
        run_a=True,
        run_b=False,
        cfg=cfg,
        quiet=True,
    )
    assert summary["verdict"] == "PASS", f"fails={report.fails} results={report.results}"
    assert report.fails == []
    assert report.skips == []

    # Verify A1..A6 metrics and exact latency tables
    assert summary["metrics"]["A1_connect_baseline"]["tread_ok"] is True
    assert summary["metrics"]["A1_connect_baseline"]["ota_confirmed"] is True

    a2 = summary["metrics"]["A2_stop_reaction_benchmark"]
    assert a2["latency"]["count"] == 50
    assert a2["latency"]["p95_ms"] <= 120.0
    assert a2["latency"]["max_ms"] <= 200.0
    assert a2["flight_entries"] > 0

    assert summary["metrics"]["A3_stop_preemption_under_flood"]["estop_ack_ms"] <= 200.0
    assert summary["metrics"]["A4_ftms_coexistence"]["missing_ftms_chars"] == []
    assert summary["metrics"]["A4_ftms_coexistence"]["ftms_2acd_notifies"] >= 1
    assert summary["metrics"]["A4_ftms_coexistence"]["treddy_state_notifies"] >= 1

    a5 = summary["metrics"]["A5_adversarial_fuzz_fail_closed"]["rejections"]
    assert a5["truncated_stop_pause"] == "0x80"
    assert a5["truncated_control"] == "0x80"
    assert a5["bad_crc_prog_commit"] == "0x80"
    assert a5["clamp_speed_25mph"] == "0x83"
    assert a5["clamp_incline_40pct"] == "0x83"
    assert a5["resume_when_idle"] == "0x8A"
    assert a5["forged_ota_begin"] == "0x88"

    assert summary["metrics"]["A6_reconnect_churn"]["cycles_ok"] == 10


def test_cli_mock_nobelt_writes_json_out(tmp_path: Path):
    out_file = tmp_path / "suite_a_summary.json"
    # Use fast periodic interval via monkeypatch so CLI test finishes quickly
    orig_init = bridge_mod.MockBleBackend.__init__

    def _fast_init(self, *args, **kwargs):
        kwargs["periodic_notify_interval_s"] = 0.05
        orig_init(self, *args, **kwargs)

    with (
        mock.patch.object(bridge_mod.MockBleBackend, "__init__", _fast_init),
        mock.patch.object(torture.TortureConfig, "reconnect_pause_s", 0.005),
        mock.patch.object(torture.TortureConfig, "ftms_window_s", 0.4),
    ):
        rc = torture.main(["--mock", "--nobelt", "--json-out", str(out_file)])
    assert rc == 0
    doc = json.loads(out_file.read_text(encoding="utf-8"))
    assert doc["verdict"] == "PASS"
    assert doc["transport"] == "mock"
    assert "A2_stop_reaction_benchmark" in doc["metrics"]


# ---------------------------------------------------------------------------
# 4. Suite B (--belt --i-confirm-belt-clear) Full Mock End-to-End
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_suite_b_full_mock_end_to_end():
    backend = bridge_mod.MockBleBackend(
        deadman_timeout_s=0.35,
        disconnect_deadman_s=0.15,
        enable_periodic_notify=True,
        periodic_notify_interval_s=0.05,
    )
    transport = torture.MockTransport(backend)
    cfg = torture.TortureConfig(
        max_mph=1.5,
        stage_duration_s=1,
        heartbeat_interval_s=0.1,
        hold_zero_s=0.25,
        deadman_min_s=0.25,
        deadman_max_s=0.80,
        disconnect_wait_s=0.25,
        disconnect_deadman_max_s=0.80,
        state_timeout_s=5.0,
    )
    report, summary = await torture.run_torture_suite(
        transport,
        run_a=False,
        run_b=True,
        cfg=cfg,
        quiet=True,
    )
    assert summary["verdict"] == "PASS", f"fails={report.fails} results={report.results}"
    assert report.fails == []

    # Verify B1..B6 + unconditional safety shutdown
    b1 = summary["metrics"]["B1_structured_program_and_ops"]
    assert b1["tot_dur_after"] == b1["tot_dur_before"] + 10

    b2 = summary["metrics"]["B2_moving_pause_resume_and_double_pause"]
    assert b2["double_pause_stayed_paused"] is True
    assert b2["resumed_spd_tenths"] == 14

    b3 = summary["metrics"]["B3_moving_stop_under_flood"]
    assert b3["estop_att_ms"] <= 200.0
    assert b3["server_spd_tenths"] == 0
    assert b3["held_zero"] is True

    b4 = summary["metrics"]["B4_ftms_attack_and_stop_override"]
    assert b4["attack_result_code"] == torture.FTMS_RESULT_FAILED
    assert b4["speed_after_attack_tenths"] == 10
    assert b4["ftms_stop_result_code"] == torture.FTMS_RESULT_SUCCESS

    b5 = summary["metrics"]["B5_frozen_app_deadman"]
    assert b5["deadman_expiries_after"] == b5["deadman_expiries_before"] + 1
    assert b5["server_inhibited"] is True
    assert b5["set_speed_while_inhibited"] == "0x82"
    assert b5["resume_status"] == "0x00"

    b6 = summary["metrics"]["B6_hard_disconnect_deadman"]
    assert b6["server_disc_halt_ms"] is None
    assert b6["reconnect_ms"] >= 0.0
    assert b6["post_reconnect_read_ms"] <= 500.0
    assert b6["already_zero_on_reconnect"] is True
    assert b6["dt_disc_roundtrip_s"] <= cfg.disconnect_deadman_max_s
    assert b6["deadman_expiries_after"] == b6["deadman_expiries_before"] + 1
    assert b6["final_emu_spd"] == 0
    assert b6["final_bus_spd"] <= 0
    assert b6["final_fault"] is False

    shutdown = summary["metrics"]["belt_final_shutdown"]
    assert shutdown["confirmed_client_zero"] is True
    assert shutdown["confirmed_server_zero"] is True
    assert backend.state.emu_spd == 0
    assert backend.state.running is False


def test_passive_serial_tap_first_match_since():
    import re
    import time

    r_fd, w_fd = os.pipe()
    os.set_blocking(r_fd, False)
    tap = torture.PassiveSerialTap(fd=r_fd)
    tap.start()
    try:
        os.write(w_fd, b"W (100) treddy: Treddy BLE peer 1 gone; expiring app deadman\n")
        time.sleep(0.08)
        t_after_old = time.perf_counter()
        assert tap.first_match_since(t_after_old, r"Treddy BLE peer .* gone; expiring app deadman") is None

        os.write(w_fd, b"I (200) treddy: ordinary heartbeat\n")
        os.write(w_fd, b"W (210) treddy: Treddy BLE peer 2 gone; expiring app deadman\n")
        time.sleep(0.08)
        ts_str = tap.first_match_since(
            t_after_old, r"Treddy BLE peer .* gone; expiring app deadman|stopping the belt it commanded"
        )
        ts_rx = tap.first_match_since(t_after_old, re.compile(r"peer 2 gone"))
        assert ts_str is not None and ts_str >= t_after_old
        assert ts_rx is not None and ts_rx == ts_str
        assert tap.first_match_since(t_after_old, r"nonexistent_pattern") is None
        os.close(w_fd)
        w_fd = -1
    finally:
        if w_fd >= 0:
            os.close(w_fd)
        tap.stop()
        os.close(r_fd)


@pytest.mark.asyncio
async def test_suite_b_b6_measures_server_disc_halt_ms_with_serial_tap():
    r_fd, w_fd = os.pipe()
    os.set_blocking(r_fd, False)
    tap = torture.PassiveSerialTap(fd=r_fd)

    backend = bridge_mod.MockBleBackend(
        deadman_timeout_s=0.35,
        disconnect_deadman_s=0.10,
        enable_periodic_notify=True,
        periodic_notify_interval_s=0.05,
    )
    orig_disc = backend.simulate_disconnect

    def _disc_and_log():
        orig_disc()
        os.write(w_fd, b"W (500) ble: Treddy BLE peer 1 gone; expiring app deadman\n")

    backend.simulate_disconnect = _disc_and_log  # type: ignore[method-assign]
    transport = torture.MockTransport(backend)
    cfg = torture.TortureConfig(
        max_mph=1.5,
        stage_duration_s=1,
        heartbeat_interval_s=0.1,
        hold_zero_s=0.2,
        deadman_min_s=0.25,
        deadman_max_s=0.80,
        disconnect_wait_s=0.20,
        disconnect_deadman_max_s=0.80,
        state_timeout_s=5.0,
    )
    try:
        report, summary = await torture.run_torture_suite(
            transport,
            run_a=False,
            run_b=True,
            cfg=cfg,
            serial_tap=tap,
            quiet=True,
        )
        assert summary["verdict"] == "PASS", f"fails={report.fails} results={report.results}"
        b6 = summary["metrics"]["B6_hard_disconnect_deadman"]
        assert b6["server_disc_halt_ms"] is not None
        assert 0.0 <= b6["server_disc_halt_ms"] <= 4000.0
        assert b6["deadman_expiries_after"] == b6["deadman_expiries_before"] + 1
        assert summary["metrics"]["serial_tap"]["clean"] is True
    finally:
        os.close(w_fd)
        os.close(r_fd)


@pytest.mark.asyncio
async def test_suite_b_unconditional_finally_stops_belt_on_mid_run_exception():
    """Even if Suite B aborts mid-run while belt is moving, finally: MUST zero the belt."""
    backend = bridge_mod.MockBleBackend(enable_periodic_notify=True, periodic_notify_interval_s=0.05)
    transport = torture.MockTransport(backend)
    cfg = torture.TortureConfig(max_mph=1.5, stage_duration_s=10, heartbeat_interval_s=0.2)
    report = torture.TortureReport(quiet=True)
    session = torture.TortureSession(transport, cfg)

    await transport.connect()
    session.start_background_rx()
    try:
        # Start belt moving at 1.2 mph, then simulate an unexpected failure inside Suite B
        st, _ = await session.send_control(proto.encode_ctrl_quick_start(session.next_seq(), 12, 0, 5))
        assert st == proto.ATT_OK
        assert backend.state.emu_spd == 12

        # Inject a failure during B1 by mocking upload_and_start_program to raise after belt is already moving
        with mock.patch.object(session, "read_state", side_effect=[
            proto.StateFrame(mode=0, flags=proto.FLAG_TREAD_OK, emu_spd=0, bus_spd=0),
            # Subsequent read_state calls in finally: delegate to real method
        ]):
            pass

        # Directly verify run_suite_b's finally: triggers EmergencyStop + reconnect-Stop
        orig_upload = session.upload_and_start_program

        async def _boom(*args, **kwargs):
            # Start belt first, then raise!
            await session.send_control(proto.encode_ctrl_quick_start(session.next_seq(), 12, 0, 5))
            assert backend.state.emu_spd == 12
            raise RuntimeError("simulated mid-belt crash")

        # Reset to 0 so preflight passes
        await session.send_stop_op(proto.STOP_OP_STOP)
        assert backend.state.emu_spd == 0

        with mock.patch.object(session, "upload_and_start_program", side_effect=_boom):
            await torture.run_suite_b(report, session, None)

        assert "suite_b_exception" in report.fails
        assert "belt_final_safety_shutdown" not in report.fails
        assert report.metrics["belt_final_shutdown"]["confirmed_client_zero"] is True
        assert report.metrics["belt_final_shutdown"]["confirmed_server_zero"] is True
        assert backend.state.emu_spd == 0
        assert backend.state.running is False
    finally:
        await session.stop_background_rx()
        await transport.close()


# ---------------------------------------------------------------------------
# 5. Suite A over Real TRDY-BRIDGE v1 WebSocket (`BleWifiBridge`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_suite_a_over_bridge_websocket():
    backend = bridge_mod.MockBleBackend(enable_periodic_notify=False)
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        url = f"ws://127.0.0.1:{bridge.bound_port}/treddy-ble-bridge"
        transport = torture.BridgeTransport(url)
        cfg = torture.TortureConfig(
            reconnect_pause_s=0.01,
            reconnect_cycles=5,
            stop_bench_count=20,
        )
        report, summary = await torture.run_torture_suite(
            transport,
            run_a=True,
            run_b=False,
            cfg=cfg,
            quiet=True,
        )
        assert summary["verdict"] == "PASS", f"fails={report.fails} results={report.results}"
        assert report.fails == []
        # A4 FTMS is skipped over TRDY-BRIDGE v1 (which only bridges Treddy GATT chars 1..6)
        assert "A4_ftms_coexistence" in report.skips
        assert summary["metrics"]["A2_stop_reaction_benchmark"]["latency"]["count"] == 20
        assert summary["metrics"]["A6_reconnect_churn"]["cycles_ok"] == 5
    finally:
        await bridge.stop()
