from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


FIRMWARE_DIR = Path(__file__).resolve().parents[1] / "firmware"
sys.path.insert(0, str(FIRMWARE_DIR))

from safety_model import (  # noqa: E402
    ConnectionIdentity,
    Controller,
    Feedback,
    Mode,
    Transport,
)
import build_safety_manifest as manifest_builder  # noqa: E402


def identity(
    transport: Transport = Transport.WSS,
    handle: str | int = "socket-a",
    generation: int = 1,
) -> ConnectionIdentity:
    return ConnectionIdentity(transport, handle, generation)


def connected_controller(owner: ConnectionIdentity) -> Controller:
    controller = Controller()
    controller.observe_relay_feedback(
        nc_high=False,
        no_high=True,
        now=0.0,
    )
    assert controller.connect(owner)
    assert controller.acquire(owner, now=0.0)
    return controller


def enter_emulate(
    controller: Controller,
    owner: ConnectionIdentity,
    *,
    now: float = 0.0,
) -> None:
    controller.observe_console_bytes(b"[hmph:0000]", now=now)
    assert controller.request_emulate(owner, now=now, uart_idle_low=True)
    assert controller.mode is Mode.ENTRY_WAIT_GAP
    assert controller.observe_interframe_gap(now=now + 0.1)
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=now + 0.105,
    )
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=now + 0.106,
    )
    assert controller.mode is Mode.EMULATING


@pytest.mark.parametrize(
    ("transport", "handle"),
    ((Transport.WSS, "wss-object-17"), (Transport.BLE, 42)),
)
def test_lease_uses_transport_handle_and_generation(
    transport: Transport,
    handle: str | int,
) -> None:
    owner = identity(transport, handle, 7)
    controller = connected_controller(owner)

    assert controller.owner == owner
    assert not controller.command_motion(
        identity(transport, handle, 6),
        speed_tenths=20,
        incline_half_percent=2,
        now=1.0,
    )
    assert not controller.command_motion(
        identity(transport, handle, 8),
        speed_tenths=20,
        incline_half_percent=2,
        now=1.0,
    )
    assert controller.speed_tenths == 0
    assert controller.incline_half_percent == 0


def test_only_owner_mutates_or_renews_the_single_four_second_lease() -> None:
    owner = identity()
    other = identity(handle="socket-b")
    controller = connected_controller(owner)
    assert controller.connect(other)

    assert controller.command_motion(
        owner,
        speed_tenths=30,
        incline_half_percent=4,
        now=1.0,
    )
    assert controller.lease_expires_at == pytest.approx(5.0)
    assert not controller.command_motion(
        other,
        speed_tenths=90,
        incline_half_percent=8,
        now=2.0,
    )
    assert not controller.heartbeat(other, now=3.9)
    assert controller.lease_expires_at == pytest.approx(5.0)
    assert controller.heartbeat(owner, now=4.0)
    assert controller.lease_expires_at == pytest.approx(8.0)

    controller.tick(now=7.999)
    assert controller.owner == owner
    controller.tick(now=8.0)
    assert controller.owner is None
    assert controller.mode is Mode.PROXY
    assert controller.speed_tenths == 0
    assert controller.incline_half_percent == 0
    assert not controller.relay_cmd


def test_manual_lease_cannot_be_renewed_at_or_after_its_deadline() -> None:
    owner = identity()
    controller = connected_controller(owner)

    assert not controller.heartbeat(owner, now=4.0)
    assert controller.owner is None
    assert controller.lease_expires_at is None
    assert controller.mode is Mode.PROXY
    assert controller.events[-1] == "emergency:lease_expired"


def test_unrelated_transport_drop_still_enforces_exact_lease_deadline() -> None:
    owner = identity(Transport.BLE, 23, 1)
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    for now in (1.4, 2.8, 3.9):
        controller.observe_console_bytes(b"[loop:5550]", now=now)

    assert not controller.disconnect_transport(Transport.WSS, now=4.0)
    # H4: the lease expiry still fires at the exact deadline, but the belt is
    # HELD at zero in emulate rather than handed to the console's stale
    # setpoint.
    assert controller.mode is Mode.EMULATING
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert controller.relay_cmd
    assert "hold_zero:lease_expired" in controller.events


def test_wss_owner_requires_the_same_concrete_handle_object() -> None:
    class EqualHandle:
        def __eq__(self, other: object) -> bool:
            return isinstance(other, EqualHandle)

    concrete_handle = EqualHandle()
    equal_but_distinct = EqualHandle()
    owner = identity(Transport.WSS, concrete_handle, 3)
    impostor = identity(Transport.WSS, equal_but_distinct, 3)
    controller = connected_controller(owner)

    assert concrete_handle == equal_but_distinct
    assert concrete_handle is not equal_but_distinct
    assert not controller.command_motion(
        impostor,
        speed_tenths=20,
        incline_half_percent=2,
        now=1.0,
    )
    assert not controller.disconnect(impostor, now=1.1)
    assert controller.owner is owner


def test_owner_disconnect_is_immediate_but_non_owner_disconnect_is_ignored() -> None:
    owner = identity()
    other = identity(handle="socket-b")
    controller = connected_controller(owner)
    assert controller.connect(other)
    enter_emulate(controller, owner)
    assert controller.command_motion(
        owner,
        speed_tenths=30,
        incline_half_percent=4,
        now=0.2,
    )

    assert not controller.disconnect(other, now=0.5)
    assert controller.mode is Mode.EMULATING
    assert controller.owner == owner
    assert controller.speed_tenths == 30
    assert controller.incline_half_percent == 4
    assert controller.disconnect(owner, now=0.6)
    # H4: immediate zero and ownership release, but K1 stays closed: the belt
    # is held at zero until a console press hands it back.
    assert controller.mode is Mode.EMULATING
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert controller.incline_half_percent == 0
    assert controller.relay_cmd
    assert controller.tx_enable
    assert controller.events[-1] == "hold_zero:owner_disconnect"


def test_reconnect_and_handle_reuse_cannot_inherit_an_old_lease() -> None:
    old = identity(Transport.BLE, 23, 10)
    controller = connected_controller(old)
    assert controller.disconnect(old, now=0.1)

    assert not controller.connect(old)
    reused = identity(Transport.BLE, 23, 11)
    assert controller.connect(reused)
    assert controller.owner is None
    assert not controller.command_motion(
        reused,
        speed_tenths=10,
        incline_half_percent=0,
        now=0.2,
    )
    assert controller.acquire(reused, now=0.3)
    assert controller.owner == reused
    assert not controller.heartbeat(old, now=0.4)


def test_new_generation_invalidates_and_safely_stops_superseded_owner() -> None:
    old = identity(Transport.BLE, 23, 10)
    controller = connected_controller(old)
    enter_emulate(controller, old)

    fresh = identity(Transport.BLE, 23, 11)
    assert controller.connect(fresh)
    assert controller.mode is Mode.EMULATING
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert controller.relay_cmd
    assert controller.tx_enable
    assert "hold_zero:owner_superseded" in controller.events
    assert not controller.acquire(old, now=0.2)
    assert controller.acquire(fresh, now=0.2)


def test_executor_owns_locally_and_network_loss_does_not_renew_or_end_it() -> None:
    executor = identity(Transport.EXECUTOR, "program-17", 3)
    wss = identity()
    controller = connected_controller(executor)
    assert controller.connect(wss)
    enter_emulate(controller, executor)

    assert controller.lease_expires_at is None
    assert not controller.heartbeat(wss, now=0.5)
    assert not controller.disconnect(wss, now=0.6)
    controller.observe_console_bytes(b"[loop:5550]", now=0.7)
    controller.tick(now=0.8)
    assert controller.owner == executor
    assert controller.mode is Mode.EMULATING


@pytest.mark.parametrize(
    ("source", "failure", "owner_lost"),
    (
        (Transport.WSS, "silence", True),
        (Transport.WSS, "wss_drop", True),
        (Transport.WSS, "ble_drop", False),
        (Transport.BLE, "silence", True),
        (Transport.BLE, "wss_drop", False),
        (Transport.BLE, "ble_drop", True),
        (Transport.EXECUTOR, "silence", False),
        (Transport.EXECUTOR, "wss_drop", False),
        (Transport.EXECUTOR, "ble_drop", False),
    ),
)
def test_network_failure_matrix(
    source: Transport,
    failure: str,
    owner_lost: bool,
) -> None:
    handle: str | int = 17 if source is Transport.BLE else f"{source.value}-17"
    owner = identity(source, handle)
    controller = connected_controller(owner)
    enter_emulate(controller, owner)

    if failure == "silence":
        for now in (1.4, 2.8, 3.9):
            controller.observe_console_bytes(b"[loop:5550]", now=now)
        controller.tick(now=4.0)
    elif failure == "wss_drop":
        controller.disconnect_transport(Transport.WSS, now=1.0)
    else:
        controller.disconnect_transport(Transport.BLE, now=1.0)

    # H4: losing the owner never hands the belt back. Either way K1 stays
    # closed; a lost owner leaves the belt held at zero with no lease.
    assert controller.mode is Mode.EMULATING
    assert controller.relay_cmd
    assert (controller.owner is None) is owner_lost
    if owner_lost:
        assert controller.speed_tenths == 0
        assert controller.incline_half_percent == 0


@pytest.mark.parametrize("source", tuple(Transport))
@pytest.mark.parametrize("failure", ("reset", "watchdog"))
def test_reset_and_watchdog_matrix_always_returns_hardware_to_proxy(
    source: Transport,
    failure: str,
) -> None:
    handle: str | int = 17 if source is Transport.BLE else source.value
    owner = identity(source, handle)
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.command_motion(
        owner,
        speed_tenths=30,
        incline_half_percent=4,
        now=0.5,
    )

    if failure == "reset":
        controller.reset(now=1.0, reason="brownout")
    else:
        controller.watchdog_stall(now=1.0)

    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert controller.incline_half_percent == 0
    assert not controller.relay_cmd
    assert not controller.tx_enable


@pytest.mark.parametrize("failure", ("reset", "watchdog"))
def test_reset_class_failures_invalidate_pre_reset_connections(
    failure: str,
) -> None:
    handle = object()
    old = identity(Transport.WSS, handle, 1)
    controller = connected_controller(old)
    if failure == "reset":
        controller.reset(now=1.0)
    else:
        controller.watchdog_stall(now=1.0)

    assert not controller.acquire(old, now=1.1)
    assert not controller.connect(old)
    fresh = identity(Transport.WSS, handle, 2)
    assert controller.connect(fresh)
    assert controller.acquire(fresh, now=1.2)
    assert controller.owner is fresh


def test_console_source_is_hardware_bridge_and_network_failures_do_nothing() -> None:
    controller = Controller()
    controller.disconnect_transport(Transport.WSS, now=1.0)
    controller.disconnect_transport(Transport.BLE, now=2.0)
    controller.tick(now=100.0)
    assert controller.mode is Mode.PROXY
    assert controller.feedback is Feedback.UNKNOWN
    assert not controller.relay_cmd


def test_console_freshness_requires_a_complete_valid_frame() -> None:
    controller = Controller()

    controller.observe_console_bytes(b"[hmph:0000", now=0.0)
    assert controller.last_complete_console_frame_at is None
    controller.observe_console_bytes(b"]", now=0.25)
    assert controller.last_complete_console_frame_at == pytest.approx(0.25)

    controller.observe_console_bytes(b"\xff[bad frame]\x00", now=0.5)
    assert controller.last_complete_console_frame_at == pytest.approx(0.25)
    controller.observe_console_bytes(b"[inc:0000]", now=1.0)
    assert controller.last_complete_console_frame_at == pytest.approx(1.0)


def test_late_console_frame_cannot_overwrite_missed_freshness_deadline() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)

    assert controller.observe_console_bytes(b"[loop:5550]", now=1.5) == 0
    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert controller.last_complete_console_frame_at == pytest.approx(0.0)
    assert controller.events[-1] == "emergency:console_stale"


@pytest.mark.parametrize("age", (1.500001, 20.0))
def test_stale_console_forces_immediate_zero_and_bypass(age: float) -> None:
    owner = (
        identity()
        if age < Controller.MANUAL_LEASE_SECONDS
        else identity(Transport.EXECUTOR, "program-stale", 1)
    )
    controller = connected_controller(owner)
    enter_emulate(controller, owner, now=0.0)

    controller.tick(now=age)
    assert controller.mode is Mode.PROXY
    assert controller.events[-1] == "emergency:console_stale"


def test_exactly_one_point_five_seconds_is_stale() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner, now=0.0)

    controller.tick(now=1.499999)
    assert controller.mode is Mode.EMULATING
    controller.tick(now=1.5)
    assert controller.mode is Mode.PROXY


def test_motion_command_at_console_deadline_cannot_refresh_or_mutate() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)

    assert not controller.command_motion(
        owner,
        speed_tenths=60,
        incline_half_percent=10,
        now=1.5,
    )
    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert controller.incline_half_percent == 0
    assert controller.events[-1] == "emergency:console_stale"


def test_entry_order_and_first_zero_frame_follow_settled_transfer() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)

    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.events[-5:] == [
        "command_zero",
        "configure_inverted_uart",
        "verify_physical_idle_low",
        "tx_enable_on",
        "wait_entry_gap",
    ]
    assert not controller.relay_cmd
    assert controller.observe_interframe_gap(now=0.2)
    assert controller.events[-1] == "relay_cmd_on"
    assert "send_first_complete_zero_frame" not in controller.events

    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.205,
    )
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.206,
    )
    assert controller.events[-2:] == [
        "feedback_emulate_stable",
        "send_first_complete_zero_frame",
    ]


@pytest.mark.parametrize(
    ("setup", "event"),
    (
        ("tread_not_ok", "entry_rejected:tread_not_ok"),
        ("feedback_not_bypass", "entry_rejected:feedback_not_bypass"),
        ("console_unknown", "entry_rejected:console_not_fresh"),
        ("console_stale", "entry_rejected:console_not_fresh"),
        ("latched_fault", "entry_rejected:fault_latched"),
        ("idle_not_low", "entry_rejected:uart_not_idle_low"),
    ),
)
def test_entry_preconditions(setup: str, event: str) -> None:
    owner = identity()
    controller = connected_controller(owner)
    if setup != "console_unknown":
        controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    if setup == "tread_not_ok":
        controller.tread_ok = False
    elif setup == "feedback_not_bypass":
        controller.feedback = Feedback.BOTH_OPEN
    elif setup == "console_stale":
        pass
    elif setup == "latched_fault":
        controller.fault_latched = True

    now = 2.0 if setup == "console_stale" else 0.5
    assert not controller.request_emulate(
        owner,
        now=now,
        uart_idle_low=setup != "idle_not_low",
    )
    assert controller.events[-1] == event
    assert not controller.relay_cmd


def test_entry_gap_timeout_aborts_without_moving_relay() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)

    controller.tick(now=1.0)
    assert controller.mode is Mode.PROXY
    assert not controller.relay_cmd
    assert "relay_cmd_on" not in controller.events
    assert controller.events[-1] == "entry_abort:no_gap"


def test_gap_event_at_entry_deadline_cannot_leave_tx_enabled() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    controller.observe_console_bytes(b"[loop:5550]", now=0.99)

    assert not controller.observe_interframe_gap(now=1.0)
    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert not controller.relay_cmd
    assert not controller.tx_enable


def test_reentrant_entry_request_cannot_rewind_an_active_transfer() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.1)
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    assert controller.relay_cmd

    assert not controller.request_emulate(
        owner,
        now=0.105,
        uart_idle_low=True,
    )
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    controller.tick(now=0.110)
    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert not controller.relay_cmd
    assert not controller.tx_enable


def test_reentrant_entry_request_enforces_feedback_deadline_first() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.1)

    assert not controller.request_emulate(
        owner,
        now=0.110,
        uart_idle_low=True,
    )
    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert controller.fault_latched
    assert not controller.relay_cmd
    assert not controller.tx_enable
    assert controller.events[-1] == "emergency:entry_feedback_timeout"


def test_entry_feedback_timeout_releases_and_latches_fault() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.2)

    controller.tick(now=0.210)
    assert controller.mode is Mode.PROXY
    assert controller.fault_latched
    assert not controller.relay_cmd
    assert controller.events[-1] == "emergency:entry_feedback_timeout"


@pytest.mark.parametrize(
    ("nc_high", "no_high"),
    ((False, True), (True, True)),
)
def test_entry_feedback_mismatch_releases_and_latches_fault(
    nc_high: bool,
    no_high: bool,
) -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.2)

    controller.observe_relay_feedback(
        nc_high=nc_high,
        no_high=no_high,
        now=0.205,
    )
    controller.tick(now=0.210)
    assert controller.mode is Mode.PROXY
    assert controller.fault_latched
    assert not controller.relay_cmd
    assert controller.events[-1] == "emergency:entry_feedback_timeout"


def test_complete_normal_exit_order() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)

    assert controller.request_normal_exit(owner, now=0.5)
    assert controller.events[-2:] == [
        "send_and_finish_complete_zero_frame",
        "wait_exit_gap",
    ]
    assert controller.relay_cmd
    assert controller.observe_interframe_gap(now=0.7)
    assert controller.events[-1] == "relay_cmd_off"
    assert controller.tx_enable

    controller.observe_relay_feedback(
        nc_high=False,
        no_high=True,
        now=0.705,
    )
    assert controller.mode is Mode.EXIT_WAIT_FEEDBACK
    controller.observe_relay_feedback(
        nc_high=False,
        no_high=True,
        now=0.706,
    )
    assert controller.events[-3:] == [
        "feedback_bypass_stable",
        "tx_enable_off",
        "lease_released",
    ]
    assert controller.mode is Mode.PROXY
    assert controller.owner is None


def test_normal_exit_gap_timeout_bypasses_immediately_then_checks_feedback() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.request_normal_exit(owner, now=0.5)
    controller.observe_console_bytes(b"[loop:5550]", now=1.49)

    controller.tick(now=1.5)
    assert not controller.relay_cmd
    assert controller.mode is Mode.EXIT_WAIT_FEEDBACK
    assert controller.events[-2:] == ["exit_gap_timeout", "relay_cmd_off"]


def test_gap_event_at_exit_deadline_cannot_leave_relay_energized() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.request_normal_exit(owner, now=0.5)
    controller.observe_console_bytes(b"[loop:5550]", now=1.49)

    assert not controller.observe_interframe_gap(now=1.5)
    assert controller.mode is Mode.EXIT_WAIT_FEEDBACK
    assert not controller.relay_cmd
    assert controller.tx_enable


@pytest.mark.parametrize(
    ("nc_high", "no_high"),
    ((True, False), (True, True)),
)
def test_exit_feedback_mismatch_releases_and_latches_fault(
    nc_high: bool,
    no_high: bool,
) -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.request_normal_exit(owner, now=0.5)
    assert controller.observe_interframe_gap(now=0.7)

    controller.observe_relay_feedback(
        nc_high=nc_high,
        no_high=no_high,
        now=0.705,
    )
    controller.tick(now=0.710)
    assert controller.mode is Mode.PROXY
    assert controller.fault_latched
    assert not controller.relay_cmd
    assert controller.events[-1] == "emergency:exit_feedback_timeout"


def test_exit_feedback_timeout_latches_fault() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.request_normal_exit(owner, now=0.5)
    assert controller.observe_interframe_gap(now=0.7)

    controller.tick(now=0.710)
    assert controller.mode is Mode.PROXY
    assert controller.fault_latched
    assert controller.events[-1] == "emergency:exit_feedback_timeout"


@pytest.mark.parametrize(
    "mode",
    (
        Mode.ENTRY_WAIT_GAP,
        Mode.ENTRY_WAIT_FEEDBACK,
        Mode.EXIT_WAIT_GAP,
        Mode.EXIT_WAIT_FEEDBACK,
    ),
)
def test_console_staleness_never_waits_for_a_transition_deadline(
    mode: Mode,
) -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    entry_mode = mode in {Mode.ENTRY_WAIT_GAP, Mode.ENTRY_WAIT_FEEDBACK}
    entry_time = 1.49 if entry_mode else 0.0
    assert controller.request_emulate(
        owner,
        now=entry_time,
        uart_idle_low=True,
    )
    if mode is Mode.ENTRY_WAIT_FEEDBACK:
        assert controller.observe_interframe_gap(now=1.495)
    if mode in {Mode.EXIT_WAIT_GAP, Mode.EXIT_WAIT_FEEDBACK}:
        assert controller.observe_interframe_gap(now=0.1)
        controller.observe_relay_feedback(
            nc_high=True,
            no_high=False,
            now=0.105,
        )
        controller.observe_relay_feedback(
            nc_high=True,
            no_high=False,
            now=0.106,
        )
        assert controller.request_normal_exit(owner, now=0.6)
    if mode is Mode.EXIT_WAIT_FEEDBACK:
        assert controller.observe_interframe_gap(now=1.495)
    assert controller.mode is mode

    controller.tick(now=1.5)
    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert not controller.relay_cmd
    assert not controller.tx_enable
    assert controller.events[-1] == "emergency:console_stale"


def test_stale_console_cannot_be_raced_by_a_gap_observation() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=1.49, uart_idle_low=True)

    assert not controller.observe_interframe_gap(now=1.5)
    assert controller.mode is Mode.PROXY
    assert not controller.relay_cmd
    assert not controller.tx_enable
    assert controller.events[-1] == "emergency:console_stale"


def test_matching_feedback_requires_temporal_stability() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.1)

    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.101,
    )
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    assert "send_first_complete_zero_frame" not in controller.events
    controller.tick(now=0.101999)
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    controller.tick(now=0.102)
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.102,
    )
    assert controller.mode is Mode.EMULATING
    assert controller.events[-2:] == [
        "feedback_emulate_stable",
        "send_first_complete_zero_frame",
    ]


def test_transition_feedback_may_pass_through_both_open_before_settling() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.1)

    controller.observe_relay_feedback(
        nc_high=True,
        no_high=True,
        now=0.101,
    )
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    assert not controller.fault_latched
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.105,
    )
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.106,
    )
    assert controller.mode is Mode.EMULATING
    assert not controller.fault_latched


def test_both_closed_feedback_faults_immediately_during_transfer() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.1)

    controller.observe_relay_feedback(
        nc_high=False,
        no_high=False,
        now=0.101,
    )

    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert controller.fault_latched
    assert not controller.relay_cmd
    assert not controller.tx_enable
    assert controller.events[-1] == "emergency:relay_feedback_both_closed"


def test_feedback_qualification_requires_a_sample_at_stability_time() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.1)
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.105,
    )

    controller.tick(now=0.106)
    assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.106,
    )
    assert controller.mode is Mode.EMULATING


@pytest.mark.parametrize("deadline_method", ("tick", "feedback"))
def test_feedback_at_exact_deadline_always_fails_closed(
    deadline_method: str,
) -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.observe_interframe_gap(now=0.1)
    controller.observe_relay_feedback(
        nc_high=True,
        no_high=False,
        now=0.108,
    )

    if deadline_method == "tick":
        controller.tick(now=0.110)
    else:
        controller.observe_relay_feedback(
            nc_high=True,
            no_high=False,
            now=0.110,
        )

    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert controller.fault_latched
    assert not controller.relay_cmd
    assert not controller.tx_enable


@pytest.mark.parametrize("failure", ("brownout", "watchdog"))
def test_console_bridge_failure_matrix_remains_hardware_proxy(
    failure: str,
) -> None:
    controller = Controller()
    if failure == "brownout":
        controller.reset(now=1.0, reason="brownout")
    else:
        controller.watchdog_stall(now=1.0)

    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert not controller.relay_cmd
    assert not controller.tx_enable


@pytest.mark.parametrize(
    "reason",
    (
        "tread_not_ok",
        "console_stale",
        "lease_expired",
        "explicit_emergency_stop",
        "brownout",
        "reset",
        "watchdog",
    ),
)
def test_emergency_paths_never_wait_for_a_gap(reason: str) -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.command_motion(
        owner,
        speed_tenths=30,
        incline_half_percent=4,
        now=0.2,
    )
    before = len(controller.events)

    controller.emergency_stop(reason=reason, now=0.5)

    assert controller.mode is Mode.PROXY
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert controller.incline_half_percent == 0
    assert not controller.relay_cmd
    assert not controller.tx_enable
    assert not any(
        "wait" in event for event in controller.events[before:]
    )


@pytest.mark.parametrize(
    ("nc_high", "no_high", "feedback"),
    (
        (False, True, Feedback.BYPASS),
        (True, False, Feedback.EMULATE),
        (False, False, Feedback.BOTH_CLOSED),
        (True, True, Feedback.BOTH_OPEN),
    ),
)
def test_all_four_relay_feedback_states_are_decoded(
    nc_high: bool,
    no_high: bool,
    feedback: Feedback,
) -> None:
    assert Feedback.from_gpio(nc_high, no_high) is feedback


@pytest.mark.parametrize(
    ("nc_high", "no_high"),
    ((False, True), (False, False), (True, True)),
)
def test_any_non_emulate_feedback_while_emulating_is_a_fault(
    nc_high: bool,
    no_high: bool,
) -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)

    controller.observe_relay_feedback(
        nc_high=nc_high,
        no_high=no_high,
        now=0.5,
    )
    assert controller.mode is Mode.PROXY
    assert controller.fault_latched


def test_tread_ok_loss_is_hardware_permission_loss_and_immediate() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)

    controller.set_tread_ok(False, now=0.5)
    assert controller.mode is Mode.PROXY
    assert not controller.relay_cmd
    assert controller.events[-1] == "emergency:tread_not_ok"


def test_native_usb_attach_is_active_low_and_defaults_detached() -> None:
    controller = Controller()
    assert not controller.usb_pullup_enabled

    controller.set_vbus_present_n(True)
    assert not controller.usb_pullup_enabled
    controller.set_vbus_present_n(False)
    assert controller.usb_pullup_enabled
    controller.set_vbus_present_n(True)
    assert not controller.usb_pullup_enabled


def test_reset_requires_an_actual_bypass_feedback_sample_before_entry() -> None:
    old = identity()
    controller = connected_controller(old)
    enter_emulate(controller, old)
    controller.reset(now=0.5)

    assert controller.feedback is Feedback.UNKNOWN
    fresh = identity(generation=2)
    assert controller.connect(fresh)
    assert controller.acquire(fresh, now=0.6)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.6)
    assert not controller.request_emulate(
        fresh,
        now=0.6,
        uart_idle_low=True,
    )
    controller.observe_relay_feedback(
        nc_high=False,
        no_high=True,
        now=0.7,
    )
    assert controller.request_emulate(
        fresh,
        now=0.7,
        uart_idle_low=True,
    )


def _feedback(controller: Controller, nc: bool, no: bool, now: float):
    return controller.observe_relay_feedback(nc_high=nc, no_high=no, now=now)


# Measured on the real treadmill (Rev E board 1): a stop with K1 energised (a
# lease expiry then; since H4 a lease expiry holds the belt, and the console
# takeover is the stop that releases K1) de-asserts RELAY_CMD correctly, but
# the contacts take ~1 ms to release, so the next feedback sample still reads
# EMULATE. Before the settle window that sample latched proxy_feedback_invalid,
# permanently disabling emulate.
def test_relay_release_settle_does_not_latch_a_lingering_contact() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    for t in (1.0, 2.0, 3.0, 3.9):
        controller.observe_console_bytes(b"[loop:5550]", now=t)

    assert controller.console_takeover(now=3.95)  # a console button press
    assert controller.events[-1] == "emergency:console_takeover"
    assert controller.mode is Mode.PROXY
    assert not controller.relay_cmd

    # The contacts have not physically released yet.
    assert _feedback(controller, True, False, 3.95) is Feedback.EMULATE
    assert not controller.fault_latched
    assert controller.events[-1] == "proxy_feedback_settling"
    assert _feedback(controller, True, True, 3.9505) is Feedback.BOTH_OPEN
    assert not controller.fault_latched
    assert controller.events[-1] == "proxy_feedback_settling"
    assert _feedback(controller, False, True, 3.951) is Feedback.BYPASS
    assert not controller.fault_latched

    # Emulate is still available to the user.
    assert controller.acquire(owner, now=4.2)
    assert controller.request_emulate(owner, now=4.2, uart_idle_low=True)


def test_relay_release_settle_deadline_latches_a_welded_contact() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    controller.emergency_stop(reason="explicit_emergency_stop", now=0.5)
    settle = Controller.RELAY_RELEASE_SETTLE_SECONDS

    _feedback(controller, True, False, 0.5 + settle - 0.000001)
    assert not controller.fault_latched
    assert controller.events[-1] == "proxy_feedback_settling"
    # The exact settle deadline LOSES (N7): a contact still reading EMULATE
    # 50 ms after de-assertion is welded.
    _feedback(controller, True, False, 0.5 + settle)
    assert controller.fault_latched
    assert controller.events[-1] == "proxy_feedback_invalid"

    # No de-assertion, no window: an emergency stop that found the relay
    # already released does not excuse a non-bypass contact.
    other = connected_controller(owner)
    other.emergency_stop(reason="explicit_emergency_stop", now=0.5)
    _feedback(other, True, False, 0.5)
    assert other.fault_latched
    assert other.events[-1] == "proxy_feedback_invalid"


def test_clear_fault_refuses_until_proxy_bypass_and_settled() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    settle = Controller.RELAY_RELEASE_SETTLE_SECONDS

    assert not controller.clear_fault(now=0.2, uart_idle_low=True)
    assert controller.events[-1] == "fault_clear_refused:not_proxy"
    assert controller.mode is Mode.EMULATING

    _feedback(controller, False, False, 0.3)  # BOTH_CLOSED: latch + release
    assert controller.fault_latched
    assert not controller.clear_fault(now=0.31, uart_idle_low=True)
    assert controller.events[-1] == "fault_clear_refused:feedback_not_bypass"
    _feedback(controller, False, True, 0.32)
    assert not controller.clear_fault(now=0.3 + settle - 0.000001, uart_idle_low=True)
    assert controller.events[-1] == "fault_clear_refused:settling"
    assert controller.fault_latched

    # A welded contact keeps the latch.
    _feedback(controller, True, False, 0.4)
    assert not controller.clear_fault(now=0.45, uart_idle_low=True)
    assert controller.events[-1] == "fault_clear_refused:feedback_not_bypass"
    assert controller.fault_latched

    # After a reset-class stop the feedback is UNKNOWN until sampled.
    controller.reset(now=0.5)
    assert not controller.clear_fault(now=0.6, uart_idle_low=True)
    assert controller.events[-1] == "fault_clear_refused:feedback_not_bypass"
    assert controller.fault_latched

    # A BYPASS sample from BEFORE the release proves nothing: here the entry
    # feedback times out with no sample at all after K1 was energised.
    stale = connected_controller(owner)  # BYPASS sampled at t=0
    stale.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert stale.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert stale.observe_interframe_gap(now=0.1)
    stale.tick(now=0.11)  # entry_feedback_timeout: latch + release at 110 ms
    assert stale.fault_latched
    assert stale.feedback is Feedback.BYPASS  # the stale t=0 sample
    assert not stale.clear_fault(now=0.11 + settle, uart_idle_low=True)
    assert stale.events[-1] == "fault_clear_refused:settling"
    assert stale.fault_latched


def test_clear_fault_after_settled_bypass_restores_emulate_entry() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    _feedback(controller, False, False, 0.3)  # BOTH_CLOSED
    _feedback(controller, False, True, 0.301)
    assert controller.fault_latched

    # A bypass sample inside the settle window is not yet proof of release.
    assert not controller.clear_fault(now=0.36, uart_idle_low=True)
    assert controller.events[-1] == "fault_clear_refused:settling"
    # A sample AT the settle deadline is (the deadline is outside the window).
    deadline = 0.3 + Controller.RELAY_RELEASE_SETTLE_SECONDS
    _feedback(controller, False, True, deadline)
    assert controller.clear_fault(now=deadline, uart_idle_low=True)
    assert controller.events[-1] == "fault_cleared"
    assert not controller.fault_latched
    assert not controller.clear_fault(now=0.36, uart_idle_low=True)
    assert controller.events[-1] == "fault_clear_refused:not_latched"

    assert controller.acquire(owner, now=0.4)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.4)
    assert controller.request_emulate(owner, now=0.4, uart_idle_low=True)


def _fb(controller: Controller, nc: bool, no: bool, now: float) -> Feedback:
    return controller.observe_relay_feedback(nc_high=nc, no_high=no, now=now)


def test_clear_fault_needs_a_qualified_bypass_run_and_a_healthy_machine() -> None:
    """The ONE fault-recovery design (precor-9_3x-3yk plus the health gating
    and observed-run qualification of the earlier recovery-entry draft).

    The bypass run must be begun after the last release and SEEN by a later
    sample to hold for the stable interval, and the machine must pass emulate
    entry's own health checks. Clearing never enters emulate.
    """

    owner = identity()
    stable = Controller.RELAY_FEEDBACK_STABLE_SECONDS
    settle = Controller.RELAY_RELEASE_SETTLE_SECONDS

    def latched() -> Controller:
        # Latched by BOTH_CLOSED at 300 ms, which also released K1; console
        # fresh at 400 ms, past the settle deadline.
        controller = connected_controller(owner)
        enter_emulate(controller, owner)
        _fb(controller, False, False, 0.3)
        assert controller.fault_latched
        controller.observe_console_bytes(b"[loop:5550]", now=0.4)
        return controller

    def refused(
        controller: Controller, now: float, idle_low: bool, event: str
    ) -> None:
        assert not controller.clear_fault(now=now, uart_idle_low=idle_low)
        assert controller.events[-1] == event
        assert controller.fault_latched
        assert controller.mode is Mode.PROXY
        assert not controller.relay_cmd
        assert not controller.tx_enable

    def settled_run(controller: Controller) -> None:
        _fb(controller, False, True, 0.4)
        _fb(controller, False, True, 0.401)

    # One settled bypass sample is not a qualified run; nor is 999 us of run;
    # nor does elapsed time alone qualify it. Only a later SAMPLE does.
    single = latched()
    _fb(single, False, True, 0.4)
    refused(single, 0.4, True, "fault_clear_refused:bypass_not_qualified")
    _fb(single, False, True, 0.400_999)
    refused(single, 0.400_999, True, "fault_clear_refused:bypass_not_qualified")
    refused(single, 0.405, True, "fault_clear_refused:bypass_not_qualified")
    _fb(single, False, True, 0.4 + stable)
    assert single.clear_fault(now=0.405, uart_idle_low=True)
    assert single.events[-1] == "fault_cleared"
    assert not single.fault_latched
    assert single.mode is Mode.PROXY
    assert single.owner is None
    assert not single.relay_cmd
    assert not single.tx_enable

    # A BOTH_OPEN sample breaks the run; it is re-observed from the start.
    interrupted = latched()
    _fb(interrupted, False, True, 0.4)
    _fb(interrupted, True, True, 0.401)
    _fb(interrupted, False, True, 0.402)
    refused(interrupted, 0.402, True, "fault_clear_refused:bypass_not_qualified")
    _fb(interrupted, False, True, 0.403)
    assert interrupted.clear_fault(now=0.403, uart_idle_low=True)

    # A relay release breaks the run too, so a run observed BEFORE an entry
    # whose feedback timed out unsampled proves nothing about the release.
    released = connected_controller(owner)  # BYPASS at 0
    _fb(released, False, True, 0.001)  # a qualified pre-entry run
    released.observe_console_bytes(b"[hmph:0000]", now=0.001)
    assert released.request_emulate(owner, now=0.001, uart_idle_low=True)
    assert released.observe_interframe_gap(now=0.1)
    released.tick(now=0.11)  # entry_feedback_timeout: latch + release
    assert released.fault_latched
    settled = 0.11 + settle
    _fb(released, False, True, settled)
    refused(released, settled, True, "fault_clear_refused:bypass_not_qualified")
    _fb(released, False, True, settled + stable)
    assert released.clear_fault(now=settled + stable, uart_idle_low=True)

    # ...and so does a release made by the due-safety pass of the SAME call:
    # the sample supplied with it was read before that release.
    same_call = connected_controller(owner)
    same_call.observe_console_bytes(b"[hmph:0000]", now=0.001)
    assert same_call.request_emulate(owner, now=0.001, uart_idle_low=True)
    assert same_call.observe_interframe_gap(now=0.1)
    _fb(same_call, False, True, 0.11)  # entry_feedback_timeout fires first
    assert same_call.fault_latched
    assert not same_call.relay_cmd
    _fb(same_call, False, True, settled)
    refused(same_call, settled, True, "fault_clear_refused:bypass_not_qualified")
    _fb(same_call, False, True, settled + stable)
    assert same_call.clear_fault(now=settled + stable, uart_idle_low=True)

    # Emulate entry's own health gates the clear: the latch outlives an
    # unhealthy machine, and the same contacts clear once it is healthy.
    tread = latched()
    settled_run(tread)
    tread.set_tread_ok(False, now=0.401)
    refused(tread, 0.401, True, "fault_clear_refused:tread_not_ok")
    tread.set_tread_ok(True, now=0.402)
    assert tread.clear_fault(now=0.402, uart_idle_low=True)

    stale = latched()
    settled_run(stale)
    refused(
        stale,
        0.4 + Controller.CONSOLE_FRESH_SECONDS,
        True,
        "fault_clear_refused:console_not_fresh",
    )
    stale.observe_console_bytes(b"[loop:5550]", now=1.9)
    assert stale.clear_fault(now=1.9, uart_idle_low=True)

    busy = latched()
    settled_run(busy)
    refused(busy, 0.401, False, "fault_clear_refused:uart_not_idle_low")
    assert busy.clear_fault(now=0.401, uart_idle_low=True)

    # TX on without the relay is still not Proxy.
    entering = connected_controller(owner)
    entering.observe_console_bytes(b"[hmph:0000]", now=0.001)
    assert entering.request_emulate(owner, now=0.001, uart_idle_low=True)
    assert entering.tx_enable
    assert not entering.relay_cmd
    assert not entering.clear_fault(now=0.002, uart_idle_low=True)
    assert entering.events[-1] == "fault_clear_refused:not_proxy"

    # Ordered qualification stays fail-closed at a large timestamp where float
    # resolution still distinguishes sub-millisecond samples, and then accepts
    # a very large elapsed interval (the firmware twins use the full int64).
    boundary = connected_controller(owner)  # K1 never energised
    _fb(boundary, True, True, 0.0001)  # BOTH_OPEN in Proxy: latched
    assert boundary.fault_latched
    near_limit = float(2**40)
    _fb(boundary, False, True, near_limit - 0.000_976_562_5)
    _fb(boundary, False, True, near_limit)
    boundary.observe_console_bytes(b"[hmph:0000]", now=near_limit)
    refused(boundary, near_limit, True, "fault_clear_refused:bypass_not_qualified")
    _fb(boundary, True, True, -near_limit)
    _fb(boundary, False, True, -near_limit)
    _fb(boundary, False, True, near_limit)
    assert boundary.clear_fault(now=near_limit, uart_idle_low=True)


# --- Hand-back hold and console takeover (sweep H4/M5, owner decision 3) ---
#
# The console keeps transmitting its own last setpoint while K1 cuts it off
# from the motor, so returning K1 to the copper bridge after the owner goes
# away hands the motor that stale, typically nonzero, speed: the belt restarts
# after a Stop. Losing the owner while EMULATING therefore HOLDS the belt at
# zero in emulate, and only a console button press (a changed console
# hmph/inc value, `console_takeover`) hands it back. Faults and hardware
# permission loss still release K1 at once.


def _hold_by(
    controller: Controller, owner: ConnectionIdentity, how: str
) -> tuple[str, float]:
    """Lose `owner` while EMULATING the way `how` names.

    Returns the reason and when it happened.
    """

    if how == "silence":
        for now in (1.4, 2.8, 3.9):
            controller.observe_console_bytes(b"[loop:5550]", now=now)
        controller.tick(now=4.2)  # the motion at 0.2 renewed the lease
        return "lease_expired", 4.2
    if how == "disconnect":
        assert controller.disconnect(owner, now=0.4)
        return "owner_disconnect", 0.4
    if how == "transport_drop":
        assert controller.disconnect_transport(owner.transport, now=0.4)
        return f"{owner.transport.value.lower()}_disconnect", 0.4
    fresh = ConnectionIdentity(owner.transport, owner.handle, owner.generation + 1)
    assert controller.connect(fresh)
    return "owner_superseded", 0.4


@pytest.mark.parametrize(
    "how", ("silence", "disconnect", "transport_drop", "superseded")
)
def test_owner_loss_while_emulating_holds_the_belt_at_zero(how: str) -> None:
    owner = identity(Transport.BLE, 23, 1)
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.command_motion(
        owner,
        speed_tenths=30,
        incline_half_percent=4,
        now=0.2,
    )

    reason, lost_at = _hold_by(controller, owner, how)

    assert controller.mode is Mode.EMULATING
    assert controller.relay_cmd
    assert controller.tx_enable
    assert controller.owner is None
    assert controller.lease_expires_at is None
    assert controller.speed_tenths == 0
    assert controller.incline_half_percent == 0
    assert not controller.fault_latched
    assert f"hold_zero:{reason}" in controller.events
    assert not any(event.startswith("emergency:") for event in controller.events)

    # The hold has no deadline of its own: with the console alive it lasts.
    for step in (1.0, 2.0, 3.0, 4.0):
        controller.observe_console_bytes(b"[loop:5550]", now=lost_at + step)
    controller.tick(now=lost_at + 4.5)
    assert controller.mode is Mode.EMULATING
    assert controller.relay_cmd


def test_held_belt_returns_to_the_console_only_on_a_console_takeover() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.disconnect(owner, now=0.5)
    assert controller.mode is Mode.EMULATING

    assert controller.console_takeover(now=0.6)
    assert controller.mode is Mode.PROXY
    assert not controller.relay_cmd
    assert not controller.tx_enable
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert not controller.fault_latched
    assert controller.events[-1] == "emergency:console_takeover"


def test_a_held_belt_still_fails_closed() -> None:
    owner = identity()
    stale = connected_controller(owner)
    enter_emulate(stale, owner)
    assert stale.disconnect(owner, now=0.5)
    stale.tick(now=1.5)  # the last console frame was at 0.0
    assert stale.mode is Mode.PROXY
    assert not stale.relay_cmd
    assert stale.events[-1] == "emergency:console_stale"

    tread = connected_controller(owner)
    enter_emulate(tread, owner)
    assert tread.disconnect(owner, now=0.5)
    tread.set_tread_ok(False, now=0.6)
    assert tread.mode is Mode.PROXY
    assert not tread.relay_cmd
    assert tread.events[-1] == "emergency:tread_not_ok"


def test_a_new_owner_drives_a_held_belt_without_a_relay_transfer() -> None:
    owner = identity()
    controller = connected_controller(owner)
    enter_emulate(controller, owner)
    assert controller.disconnect(owner, now=0.5)

    fresh = identity(handle="socket-b")
    assert controller.connect(fresh)
    assert controller.acquire(fresh, now=0.6)
    assert controller.lease_expires_at == pytest.approx(4.6)
    assert controller.command_motion(
        fresh,
        speed_tenths=20,
        incline_half_percent=2,
        now=0.7,
    )
    assert controller.mode is Mode.EMULATING
    assert controller.relay_cmd
    assert controller.speed_tenths == 20
    assert not controller.request_emulate(fresh, now=0.8, uart_idle_low=True)
    assert controller.events[-1] == "entry_rejected:not_proxy"
    assert not any(e.startswith("relay_cmd_off") for e in controller.events)


@pytest.mark.parametrize(
    "phase", ("entry_gap", "entry_feedback", "emulating", "exit_gap")
)
def test_console_takeover_aborts_any_relay_transfer_in_flight(phase: str) -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    assert controller.request_emulate(owner, now=0.0, uart_idle_low=True)
    assert controller.command_motion(
        owner, speed_tenths=50, incline_half_percent=0, now=0.001
    )
    if phase != "entry_gap":
        assert controller.observe_interframe_gap(now=0.02)
        assert controller.mode is Mode.ENTRY_WAIT_FEEDBACK
    if phase in ("emulating", "exit_gap"):
        _feedback(controller, True, False, 0.025)
        _feedback(controller, True, False, 0.026)
        assert controller.mode is Mode.EMULATING
    if phase == "exit_gap":
        assert controller.request_normal_exit(owner, now=0.027)
        assert controller.mode is Mode.EXIT_WAIT_GAP

    assert controller.console_takeover(now=0.028)

    assert controller.mode is Mode.PROXY
    assert not controller.relay_cmd
    assert not controller.tx_enable
    assert controller.owner is None
    assert controller.speed_tenths == 0
    assert not controller.fault_latched
    assert controller.events[-1] == "emergency:console_takeover"
    if phase == "entry_gap":
        assert "relay_cmd_on" not in controller.events


def test_console_takeover_in_proxy_changes_nothing() -> None:
    owner = identity()
    controller = connected_controller(owner)
    controller.observe_console_bytes(b"[hmph:0000]", now=0.0)
    before = list(controller.events)

    assert not controller.console_takeover(now=0.1)
    assert controller.events == before
    assert controller.mode is Mode.PROXY
    assert controller.owner == owner

    # Like every timed operation it advances due deadlines first.
    assert not controller.console_takeover(now=4.0)
    assert controller.owner is None
    assert controller.events[-1] == "emergency:lease_expired"


def test_model_constants_are_the_normative_deadlines() -> None:
    assert Controller.MANUAL_LEASE_SECONDS == 4.0
    assert Controller.RELAY_RELEASE_SETTLE_SECONDS == 0.050
    assert Controller.CONSOLE_FRESH_SECONDS == 1.5
    assert Controller.TRANSFER_GAP_DEADLINE_SECONDS == 1.0
    assert Controller.RELAY_FEEDBACK_DEADLINE_SECONDS == 0.010
    assert Controller.RELAY_FEEDBACK_STABLE_SECONDS == 0.001
    assert Controller.WDT_SECONDS == 2.0
    assert Controller.TREAD_OK_TO_NC_MAX_SECONDS == 0.010
    assert Controller.SOFTWARE_TO_NC_MAX_SECONDS == 0.250
    assert Controller.WDT_TO_NC_MAX_SECONDS == 2.25
    assert Controller.NORMAL_TRANSITION_ACCEPTANCE_CYCLES == 1_000


def _safe_sdkconfig() -> str:
    return """\
CONFIG_IDF_TARGET="esp32s3"
CONFIG_IDF_TARGET_ARCH_XTENSA=y
CONFIG_IDF_TARGET_ESP32S3=y
CONFIG_ESP_TASK_WDT_EN=y
CONFIG_ESP_TASK_WDT_INIT=y
CONFIG_ESP_TASK_WDT_TIMEOUT_S=2
CONFIG_ESP_TASK_WDT_PANIC=y
CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT=y
CONFIG_ESP_SYSTEM_PANIC_REBOOT_DELAY_SECONDS=0
CONFIG_ESP_BROWNOUT_DET=y
CONFIG_ESP_BROWNOUT_DET_LVL_SEL_3=y
CONFIG_ESP_BROWNOUT_DET_LVL=3
CONFIG_ESP_COREDUMP_ENABLE_TO_NONE=y
CONFIG_APPTRACE_DEST_NONE=y
CONFIG_APPTRACE_DEST_UART_NONE=y
CONFIG_LOG_MAXIMUM_LEVEL=3
# CONFIG_ESP_SYSTEM_PANIC_PRINT_HALT is not set
# CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT is not set
# CONFIG_ESP_SYSTEM_PANIC_GDBSTUB is not set
# CONFIG_ESP_SYSTEM_GDBSTUB_RUNTIME is not set
# CONFIG_ESP_DEBUG_OCDAWARE is not set
# CONFIG_ESP_DEBUG_STUBS_ENABLE is not set
"""


def _esp_image_payload(label: str) -> bytes:
    return b"\xe9\x01" + (b"\0" * 22) + label.encode("ascii")


def _partition_table_payload() -> bytes:
    return b"\xaa\x50" + (b"\xff" * (0xC00 - 2))


def _manifest_inputs(tmp_path: Path) -> dict[str, Path]:
    paths = {
        "application": tmp_path / "app.bin",
        "bootloader": tmp_path / "bootloader.bin",
        "partition_table": tmp_path / "partition-table.bin",
        "sdkconfig": tmp_path / "sdkconfig",
    }
    for label, path in paths.items():
        payload = {
            "application": _esp_image_payload("application"),
            "bootloader": _esp_image_payload("bootloader"),
            "partition_table": _partition_table_payload(),
            "sdkconfig": _safe_sdkconfig().encode("utf-8"),
        }[label]
        path.write_bytes(payload)
    return paths


def _run_manifest(
    tmp_path: Path,
    paths: dict[str, Path],
    *,
    output_name: str = "safety-manifest.json",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(FIRMWARE_DIR / "build_safety_manifest.py"),
            "--application",
            str(paths["application"]),
            "--bootloader",
            str(paths["bootloader"]),
            "--partition-table",
            str(paths["partition_table"]),
            "--sdkconfig",
            str(paths["sdkconfig"]),
            "--measured-min-3v3",
            "3.05",
            "--brownout-threshold",
            "2.98",
            "--output",
            str(tmp_path / output_name),
        ],
        text=True,
        capture_output=True,
        check=False,
    )


def test_safety_manifest_is_deterministic_and_hashes_every_artifact(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    first = _run_manifest(tmp_path, paths)
    assert first.returncode == 0, first.stderr
    output = tmp_path / "safety-manifest.json"
    first_bytes = output.read_bytes()
    second = _run_manifest(tmp_path, paths)
    assert second.returncode == 0, second.stderr
    assert output.read_bytes() == first_bytes

    manifest = json.loads(first_bytes)
    assert manifest["schema_version"] == 1
    assert manifest["safety_contract"] == {
        "console_fresh_seconds": 1.5,
        "manual_lease_seconds": 4.0,
        "normal_transition_acceptance_cycles": 1000,
        "relay_feedback_seconds": 0.01,
        "relay_feedback_stable_seconds": 0.001,
        "software_to_nc_max_seconds": 0.25,
        "tread_ok_to_nc_max_seconds": 0.01,
        "transfer_gap_seconds": 1.0,
        "watchdog_seconds": 2.0,
        "watchdog_to_nc_max_seconds": 2.25,
    }
    assert set(manifest["artifacts"]) == {
        "application",
        "bootloader",
        "partition_table",
        "sdkconfig",
        "safety_model",
        "safety_builder",
        "safety_schema",
        "firmware_plan",
    }
    for label, entry in manifest["artifacts"].items():
        artifact = (
            paths[label]
            if label in paths
            else {
                "safety_model": FIRMWARE_DIR / "safety_model.py",
                "safety_builder": FIRMWARE_DIR / "build_safety_manifest.py",
                "safety_schema": FIRMWARE_DIR / "safety_manifest.schema.json",
                "firmware_plan": FIRMWARE_DIR / "PLAN.md",
            }[label]
        )
        assert entry["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
        assert entry["size"] == artifact.stat().st_size
    assert len(manifest["contract_manifest_sha256"]) == 64
    assert len(manifest["bundle_sha256"]) == 64


def test_manifest_accepts_generated_silent_reboot_without_delay_key(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    sdkconfig = paths["sdkconfig"]
    sdkconfig.write_text(
        sdkconfig.read_text(encoding="utf-8").replace(
            "CONFIG_ESP_SYSTEM_PANIC_REBOOT_DELAY_SECONDS=0\n",
            "",
        ),
        encoding="utf-8",
    )

    result = _run_manifest(tmp_path, paths)

    assert result.returncode == 0, result.stderr


def test_bundle_digest_depends_on_every_artifact_record(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    result = _run_manifest(tmp_path, paths)
    assert result.returncode == 0, result.stderr
    manifest = json.loads((tmp_path / "safety-manifest.json").read_bytes())
    baseline = manifest["bundle_sha256"]

    for label in manifest["artifacts"]:
        changed = copy.deepcopy(manifest)
        changed["artifacts"][label]["sha256"] = "0" * 64
        if label in manifest_builder.CONTRACT_ARTIFACTS:
            changed["contract_manifest_sha256"] = manifest_builder._digest(
                manifest_builder._contract_payload(changed)
            )
        assert (
            manifest_builder._digest(
                manifest_builder._bundle_payload(changed)
            )
            != baseline
        ), label


@pytest.mark.parametrize(
    "unsafe_change",
    (
        ("CONFIG_ESP_TASK_WDT_EN=y", "# CONFIG_ESP_TASK_WDT_EN is not set"),
        ("CONFIG_ESP_TASK_WDT_INIT=y", "# CONFIG_ESP_TASK_WDT_INIT is not set"),
        ("CONFIG_ESP_TASK_WDT_TIMEOUT_S=2", "CONFIG_ESP_TASK_WDT_TIMEOUT_S=3"),
        ("CONFIG_ESP_TASK_WDT_PANIC=y", "# CONFIG_ESP_TASK_WDT_PANIC is not set"),
        ("CONFIG_ESP_BROWNOUT_DET=y", "# CONFIG_ESP_BROWNOUT_DET is not set"),
        (
            "CONFIG_ESP_BROWNOUT_DET_LVL_SEL_3=y",
            "CONFIG_ESP_BROWNOUT_DET_LVL_SEL_7=y",
        ),
        (
            "# CONFIG_ESP_SYSTEM_PANIC_PRINT_HALT is not set",
            "CONFIG_ESP_SYSTEM_PANIC_PRINT_HALT=y",
        ),
        (
            "# CONFIG_ESP_SYSTEM_PANIC_GDBSTUB is not set",
            "CONFIG_ESP_SYSTEM_PANIC_GDBSTUB=y",
        ),
        (
            "# CONFIG_ESP_SYSTEM_GDBSTUB_RUNTIME is not set",
            "CONFIG_ESP_SYSTEM_GDBSTUB_RUNTIME=y",
        ),
        (
            "# CONFIG_ESP_DEBUG_OCDAWARE is not set",
            "CONFIG_ESP_DEBUG_OCDAWARE=y",
        ),
        (
            "# CONFIG_ESP_DEBUG_STUBS_ENABLE is not set",
            "CONFIG_ESP_DEBUG_STUBS_ENABLE=y",
        ),
        (
            "CONFIG_ESP_SYSTEM_PANIC_REBOOT_DELAY_SECONDS=0",
            "CONFIG_ESP_SYSTEM_PANIC_REBOOT_DELAY_SECONDS=99",
        ),
        (
            "CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT=y",
            "# CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT is not set",
        ),
        (
            "CONFIG_LOG_MAXIMUM_LEVEL=3",
            "CONFIG_LOG_MAXIMUM_LEVEL=4",
        ),
    ),
)
def test_manifest_rejects_unsafe_sdkconfig(
    tmp_path: Path,
    unsafe_change: tuple[str, str],
) -> None:
    paths = _manifest_inputs(tmp_path)
    sdkconfig = paths["sdkconfig"]
    sdkconfig.write_text(
        sdkconfig.read_text(encoding="utf-8").replace(*unsafe_change),
        encoding="utf-8",
    )

    result = _run_manifest(tmp_path, paths)
    assert result.returncode != 0
    assert not (tmp_path / "safety-manifest.json").exists()


@pytest.mark.parametrize(
    "unsafe_change",
    (
        (
            'CONFIG_IDF_TARGET="esp32s3"',
            'CONFIG_IDF_TARGET="esp32"',
        ),
        (
            "CONFIG_IDF_TARGET_ESP32S3=y",
            "CONFIG_IDF_TARGET_ESP32=y",
        ),
        (
            "CONFIG_ESP_COREDUMP_ENABLE_TO_NONE=y",
            "CONFIG_ESP_COREDUMP_ENABLE_TO_UART=y\n"
            "CONFIG_ESP_COREDUMP_UART_DELAY=5000",
        ),
        (
            "CONFIG_APPTRACE_DEST_NONE=y",
            "CONFIG_APPTRACE_DEST_JTAG=y\n"
            "CONFIG_APPTRACE_ONPANIC_HOST_FLUSH_TMO=-1",
        ),
    ),
)
def test_manifest_rejects_wrong_target_or_delayed_panic_paths(
    tmp_path: Path,
    unsafe_change: tuple[str, str],
) -> None:
    paths = _manifest_inputs(tmp_path)
    sdkconfig = paths["sdkconfig"]
    sdkconfig.write_text(
        sdkconfig.read_text(encoding="utf-8").replace(*unsafe_change),
        encoding="utf-8",
    )

    result = _run_manifest(tmp_path, paths)

    assert result.returncode != 0
    assert not (tmp_path / "safety-manifest.json").exists()


@pytest.mark.parametrize(
    ("label", "wrong_payload"),
    (
        ("application", _partition_table_payload()),
        ("bootloader", _partition_table_payload()),
        ("partition_table", _esp_image_payload("not-a-partition-table")),
    ),
)
def test_manifest_rejects_artifact_with_wrong_binary_role(
    tmp_path: Path,
    label: str,
    wrong_payload: bytes,
) -> None:
    paths = _manifest_inputs(tmp_path)
    paths[label].write_bytes(wrong_payload)

    result = _run_manifest(tmp_path, paths)

    assert result.returncode != 0
    assert not (tmp_path / "safety-manifest.json").exists()


def test_manifest_refuses_hardlinked_input_identities(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    paths["bootloader"].unlink()
    os.link(paths["application"], paths["bootloader"])

    result = _run_manifest(tmp_path, paths)

    assert result.returncode != 0
    assert not (tmp_path / "safety-manifest.json").exists()


@pytest.mark.parametrize(
    "input_label",
    ("application", "bootloader", "partition_table", "sdkconfig"),
)
def test_manifest_refuses_output_aliasing_an_input(
    tmp_path: Path,
    input_label: str,
) -> None:
    paths = _manifest_inputs(tmp_path)
    before = paths[input_label].read_bytes()

    result = _run_manifest(
        tmp_path,
        paths,
        output_name=paths[input_label].name,
    )

    assert result.returncode != 0
    assert paths[input_label].read_bytes() == before


def test_manifest_refuses_output_hardlink_aliasing_an_input(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    output = tmp_path / "safety-manifest.json"
    os.link(paths["application"], output)
    before = paths["application"].read_bytes()

    result = _run_manifest(tmp_path, paths)

    assert result.returncode != 0
    assert paths["application"].read_bytes() == before
    assert output.read_bytes() == before


def test_manifest_snapshots_sdkconfig_once(
    tmp_path: Path,
) -> None:
    class ChangingSdkconfig:
        name = "sdkconfig"

        def __init__(self) -> None:
            self.read_count = 0

        def read_bytes(self) -> bytes:
            self.read_count += 1
            if self.read_count == 1:
                return _safe_sdkconfig().encode("utf-8")
            return _safe_sdkconfig().replace(
                "CONFIG_ESP_TASK_WDT_PANIC=y",
                "# CONFIG_ESP_TASK_WDT_PANIC is not set",
            ).encode("utf-8")

        def __str__(self) -> str:
            return "<changing-sdkconfig>"

    paths = _manifest_inputs(tmp_path)
    sdkconfig = ChangingSdkconfig()
    manifest = manifest_builder.build_manifest(
        application=paths["application"],
        bootloader=paths["bootloader"],
        partition_table=paths["partition_table"],
        sdkconfig=sdkconfig,
        measured_min_3v3=3.05,
        brownout_threshold=2.98,
    )

    assert sdkconfig.read_count == 1
    assert manifest["artifacts"]["sdkconfig"]["sha256"] == hashlib.sha256(
        _safe_sdkconfig().encode("utf-8")
    ).hexdigest()


def test_manifest_snapshots_schema_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_schema = (
        FIRMWARE_DIR / "safety_manifest.schema.json"
    ).read_bytes()

    class ChangingSchema:
        name = "safety_manifest.schema.json"

        def __init__(self) -> None:
            self.read_count = 0

        def read_bytes(self) -> bytes:
            self.read_count += 1
            return original_schema

        def read_text(self, *, encoding: str) -> str:
            assert encoding == "utf-8"
            self.read_count += 1
            return "{}"

        def __str__(self) -> str:
            return "<changing-schema>"

    paths = _manifest_inputs(tmp_path)
    schema = ChangingSchema()
    monkeypatch.setattr(manifest_builder, "SCHEMA_PATH", schema)

    manifest = manifest_builder.build_manifest(
        application=paths["application"],
        bootloader=paths["bootloader"],
        partition_table=paths["partition_table"],
        sdkconfig=paths["sdkconfig"],
        measured_min_3v3=3.05,
        brownout_threshold=2.98,
    )

    assert schema.read_count == 1
    assert manifest["artifacts"]["safety_schema"]["sha256"] == hashlib.sha256(
        original_schema
    ).hexdigest()


def test_manifest_rejects_missing_artifact_and_bad_brownout_evidence(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    paths["application"].unlink()
    result = _run_manifest(tmp_path, paths)
    assert result.returncode != 0
    assert not (tmp_path / "safety-manifest.json").exists()

    paths = _manifest_inputs(tmp_path)
    command = [
        sys.executable,
        str(FIRMWARE_DIR / "build_safety_manifest.py"),
        "--application",
        str(paths["application"]),
        "--bootloader",
        str(paths["bootloader"]),
        "--partition-table",
        str(paths["partition_table"]),
        "--sdkconfig",
        str(paths["sdkconfig"]),
        "--measured-min-3v3",
        "2.75",
        "--brownout-threshold",
        "2.98",
        "--output",
        str(tmp_path / "safety-manifest.json"),
    ]
    result = subprocess.run(
        command,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not (tmp_path / "safety-manifest.json").exists()


def test_manifest_schema_rejects_tampering(tmp_path: Path) -> None:
    paths = _manifest_inputs(tmp_path)
    result = _run_manifest(tmp_path, paths)
    assert result.returncode == 0, result.stderr
    manifest_path = tmp_path / "safety-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["extra"] = "not permitted"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    validate = subprocess.run(
        [
            sys.executable,
            str(FIRMWARE_DIR / "build_safety_manifest.py"),
            "--validate",
            str(manifest_path),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert validate.returncode != 0


def test_manifest_bundle_hash_rejects_metadata_tampering(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    result = _run_manifest(tmp_path, paths)
    assert result.returncode == 0, result.stderr
    manifest_path = tmp_path / "safety-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"]["application"]["size"] += 1
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True),
        encoding="utf-8",
    )

    validate = subprocess.run(
        [
            sys.executable,
            str(FIRMWARE_DIR / "build_safety_manifest.py"),
            "--validate",
            str(manifest_path),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert validate.returncode != 0
    assert "bundle_sha256 does not match" in validate.stderr


def test_manifest_validation_rejects_rehashed_unsafe_power_evidence(
    tmp_path: Path,
) -> None:
    paths = _manifest_inputs(tmp_path)
    result = _run_manifest(tmp_path, paths)
    assert result.returncode == 0, result.stderr
    manifest_path = tmp_path / "safety-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["power_evidence"] = {
        "measured_min_3v3_volts": 2.75,
        "brownout_threshold_volts": 3.30,
        "brownout_selector": "CONFIG_ESP_BROWNOUT_DET_LVL_SEL_1",
    }
    manifest["contract_manifest_sha256"] = manifest_builder._digest(
        manifest_builder._contract_payload(manifest)
    )
    manifest["bundle_sha256"] = manifest_builder._digest(
        manifest_builder._bundle_payload(manifest)
    )
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True),
        encoding="utf-8",
    )

    validate = subprocess.run(
        [
            sys.executable,
            str(FIRMWARE_DIR / "build_safety_manifest.py"),
            "--validate",
            str(manifest_path),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert validate.returncode != 0
    assert "brownout threshold must be below" in validate.stderr
