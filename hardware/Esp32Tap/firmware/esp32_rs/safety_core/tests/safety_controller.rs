//! Port of `host/tests/test_safety_controller.cpp` — 68 cases, 1:1 by name.
//!
//! Each case also names its counterpart in
//! `hardware/Esp32Tap/tests/test_firmware_safety_model.py`; the numeric
//! vectors are the same, expressed in integer microseconds (PLAN D4).
//!
//! `tools/check_case_parity.py` asserts the three-way name chain
//! (C++ <-> Rust <-> Python) and fails the build on any drift.

mod common;

use common::*;
use safety_core::safety::constants::*;
use safety_core::safety::controller::{
    feedback_from_gpio, ConnectionIdentity, Feedback, SafeMode, SafetyController, Transport,
};
use safety_core::units::*;

fn fb(c: &mut SafetyController, nc: bool, no: bool, now: Micros) -> Feedback {
    c.observe_relay_feedback(NcHigh(nc), NoHigh(no), now)
}

// ── Lease identity, generation, supersession ────────────────────────

// py: test_lease_uses_transport_handle_and_generation
#[test]
fn lease_uses_transport_handle_and_generation() {
    for t in [Transport::Wss, Transport::Ble] {
        let owner = identity(t, 42, 7);
        let mut c = connected_controller(&owner);
        assert_eq!(c.owner(), Some(owner));
        assert!(!c.command_motion(&identity(t, 42, 6), tenths(20), half(2), us(S)));
        assert!(!c.command_motion(&identity(t, 42, 8), tenths(20), half(2), us(S)));
        assert_eq!(c.speed_tenths(), tenths(0));
        assert_eq!(c.incline_half_percent(), half(0));
    }
}

// py: test_only_owner_mutates_or_renews_the_single_four_second_lease
#[test]
fn only_owner_mutates_or_renews_the_single_4_s_lease() {
    let owner = default_identity();
    let other = identity(Transport::Wss, 101, 1);
    let mut c = connected_controller(&owner);
    assert!(c.connect(&other));

    assert!(c.command_motion(&owner, tenths(30), half(4), us(S)));
    assert_eq!(c.lease_expires_at(), Some(us(5 * S)));
    assert!(!c.command_motion(&other, tenths(90), half(8), us(2 * S)));
    assert!(!c.heartbeat(&other, ms(3_900)));
    assert_eq!(c.lease_expires_at(), Some(us(5 * S)));
    assert!(c.heartbeat(&owner, us(4 * S)));
    assert_eq!(c.lease_expires_at(), Some(us(8 * S)));

    c.tick(ms(7_999));
    assert!(c.owner().is_some());
    c.tick(us(8 * S));
    assert!(c.owner().is_none());
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert_eq!(c.speed_tenths(), tenths(0));
    assert_eq!(c.incline_half_percent(), half(0));
    assert!(!c.relay_cmd().get());
}

// py: test_manual_lease_cannot_be_renewed_at_or_after_its_deadline
#[test]
fn manual_lease_cannot_be_renewed_at_or_after_its_deadline() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);

    assert!(!c.heartbeat(&owner, us(4 * S))); // exact deadline loses
    assert!(c.owner().is_none());
    assert!(c.lease_expires_at().is_none());
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert_eq!(last_event(&c), "emergency:lease_expired");
}

// py: test_unrelated_transport_drop_still_enforces_exact_lease_deadline
#[test]
fn unrelated_transport_drop_still_enforces_exact_lease_deadline() {
    let owner = identity(Transport::Ble, 23, 1);
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    for now in [ms(1_400), ms(2_800), ms(3_900)] {
        c.observe_console_bytes(b"[loop:5550]", now);
    }

    assert!(!c.disconnect_transport(Transport::Wss, us(4 * S)));
    // H4: the expiry fires at the exact deadline but HOLDS the belt at zero.
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert!(c.owner().is_none());
    assert_eq!(c.speed_tenths(), tenths(0));
    assert!(c.relay_cmd().get());
    assert!(has_event(&c, "hold_zero:lease_expired", 0));
}

// py: test_owner_disconnect_is_immediate_but_non_owner_disconnect_is_ignored
#[test]
fn owner_disconnect_immediate_non_owner_disconnect_ignored() {
    let owner = default_identity();
    let other = identity(Transport::Wss, 101, 1);
    let mut c = connected_controller(&owner);
    assert!(c.connect(&other));
    enter_emulate(&mut c, &owner, Micros::ZERO);
    assert!(c.command_motion(&owner, tenths(30), half(4), ms(200)));

    assert!(!c.disconnect(&other, ms(500)));
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert_eq!(c.owner(), Some(owner));
    assert_eq!(c.speed_tenths(), tenths(30));
    assert_eq!(c.incline_half_percent(), half(4));
    assert!(c.disconnect(&owner, ms(600)));
    // H4: immediate zero and release, K1 held closed until a console press.
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert!(c.owner().is_none());
    assert_eq!(c.speed_tenths(), tenths(0));
    assert_eq!(c.incline_half_percent(), half(0));
    assert!(c.relay_cmd().get());
    assert!(c.tx_enable().get());
    assert_eq!(last_event(&c), "hold_zero:owner_disconnect");
}

// py: test_reconnect_and_handle_reuse_cannot_inherit_an_old_lease
#[test]
fn reconnect_and_handle_reuse_cannot_inherit_an_old_lease() {
    let old = identity(Transport::Ble, 23, 10);
    let mut c = connected_controller(&old);
    assert!(c.disconnect(&old, ms(100)));

    assert!(!c.connect(&old)); // stale generation
    let reused = identity(Transport::Ble, 23, 11);
    assert!(c.connect(&reused));
    assert!(c.owner().is_none());
    assert!(!c.command_motion(&reused, tenths(10), half(0), ms(200)));
    assert!(c.acquire(&reused, ms(300)));
    assert_eq!(c.owner(), Some(reused));
    assert!(!c.heartbeat(&old, ms(400)));
}

// py: test_new_generation_invalidates_and_safely_stops_superseded_owner
#[test]
fn new_generation_invalidates_and_safely_stops_superseded_owner() {
    let old = identity(Transport::Ble, 23, 10);
    let mut c = connected_controller(&old);
    enter_emulate(&mut c, &old, Micros::ZERO);

    let fresh = identity(Transport::Ble, 23, 11);
    assert!(c.connect(&fresh));
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert!(c.owner().is_none());
    assert_eq!(c.speed_tenths(), tenths(0));
    assert!(c.relay_cmd().get());
    assert!(c.tx_enable().get());
    assert!(has_event(&c, "hold_zero:owner_superseded", 0));
    assert!(!c.acquire(&old, ms(200)));
    assert!(c.acquire(&fresh, ms(200)));
}

// py: test_executor_owns_locally_and_network_loss_does_not_renew_or_end_it
#[test]
fn executor_owns_locally_network_loss_does_not_renew_or_end_it() {
    let executor = identity(Transport::Executor, 17, 3);
    let wss = default_identity();
    let mut c = connected_controller(&executor);
    assert!(c.connect(&wss));
    enter_emulate(&mut c, &executor, Micros::ZERO);

    assert!(c.lease_expires_at().is_none());
    assert!(!c.heartbeat(&wss, ms(500)));
    assert!(!c.disconnect(&wss, ms(600)));
    c.observe_console_bytes(b"[loop:5550]", ms(700));
    c.tick(ms(800));
    assert_eq!(c.owner(), Some(executor));
    assert_eq!(c.mode(), SafeMode::Emulating);
}

// py: test_network_failure_matrix
#[test]
fn network_failure_matrix() {
    let rows: &[(Transport, &str, bool)] = &[
        (Transport::Wss, "silence", true),
        (Transport::Wss, "wss_drop", true),
        (Transport::Wss, "ble_drop", false),
        (Transport::Ble, "silence", true),
        (Transport::Ble, "wss_drop", false),
        (Transport::Ble, "ble_drop", true),
        (Transport::Executor, "silence", false),
        (Transport::Executor, "wss_drop", false),
        (Transport::Executor, "ble_drop", false),
    ];
    for &(source, failure, owner_lost) in rows {
        let owner = identity(source, 17, 1);
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);

        match failure {
            "silence" => {
                for now in [ms(1_400), ms(2_800), ms(3_900)] {
                    c.observe_console_bytes(b"[loop:5550]", now);
                }
                c.tick(us(4 * S));
            }
            "wss_drop" => {
                c.disconnect_transport(Transport::Wss, us(S));
            }
            _ => {
                c.disconnect_transport(Transport::Ble, us(S));
            }
        }

        // H4: losing the owner never hands the belt back.
        assert_eq!(c.mode(), SafeMode::Emulating, "{source:?}/{failure}");
        assert!(c.relay_cmd().get(), "{source:?}/{failure}");
        assert_eq!(c.owner().is_none(), owner_lost, "{source:?}/{failure}");
        if owner_lost {
            assert_eq!(c.speed_tenths(), tenths(0), "{source:?}/{failure}");
            assert_eq!(c.incline_half_percent(), half(0), "{source:?}/{failure}");
        }
    }
}

// py: test_reset_and_watchdog_matrix_always_returns_hardware_to_proxy
#[test]
fn reset_and_watchdog_matrix_always_returns_hardware_to_proxy() {
    for source in [Transport::Wss, Transport::Ble, Transport::Executor] {
        for watchdog in [false, true] {
            let owner = identity(source, 17, 1);
            let mut c = connected_controller(&owner);
            enter_emulate(&mut c, &owner, Micros::ZERO);
            assert!(c.command_motion(&owner, tenths(30), half(4), ms(500)));

            if watchdog {
                c.watchdog_stall(us(S));
            } else {
                c.reset(us(S), "brownout");
            }

            assert_eq!(c.mode(), SafeMode::Proxy);
            assert!(c.owner().is_none());
            assert_eq!(c.speed_tenths(), tenths(0));
            assert_eq!(c.incline_half_percent(), half(0));
            assert!(!c.relay_cmd().get());
            assert!(!c.tx_enable().get());
        }
    }
}

// py: test_reset_class_failures_invalidate_pre_reset_connections
#[test]
fn reset_class_failures_invalidate_pre_reset_connections() {
    for watchdog in [false, true] {
        let old = identity(Transport::Wss, 7, 1);
        let mut c = connected_controller(&old);
        if watchdog {
            c.watchdog_stall(us(S));
        } else {
            c.reset(us(S), "reset");
        }

        assert!(!c.acquire(&old, ms(1_100)));
        assert!(!c.connect(&old)); // the generation map survives a reset
        let fresh = identity(Transport::Wss, 7, 2);
        assert!(c.connect(&fresh));
        assert!(c.acquire(&fresh, ms(1_200)));
        assert_eq!(c.owner(), Some(fresh));
    }
}

// py: test_console_source_is_hardware_bridge_and_network_failures_do_nothing
#[test]
fn console_bridge_network_failures_do_nothing() {
    let mut c = SafetyController::new();
    c.disconnect_transport(Transport::Wss, us(S));
    c.disconnect_transport(Transport::Ble, us(2 * S));
    c.tick(us(100 * S));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert_eq!(c.feedback(), Feedback::Unknown);
    assert!(!c.relay_cmd().get());
}

// ── Motion clamps ───────────────────────────────────────────────────

// py: (clamps per PLAN; accept 0/120/0/30, reject 121/-1/31)
#[test]
fn motion_clamps_accept_boundary_values_and_reject_outside() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);

    assert!(c.command_motion(&owner, tenths(0), half(0), ms(100)));
    assert!(c.command_motion(&owner, tenths(120), half(30), ms(200)));
    assert_eq!(c.speed_tenths(), tenths(120));
    assert_eq!(c.incline_half_percent(), half(30));

    assert!(!c.command_motion(&owner, tenths(121), half(0), ms(300)));
    assert_eq!(last_event(&c), "motion_rejected:speed_range");
    assert!(!c.command_motion(&owner, tenths(-1), half(0), ms(300)));
    assert!(!c.command_motion(&owner, tenths(0), half(31), ms(300)));
    assert_eq!(last_event(&c), "motion_rejected:incline_range");
    assert!(!c.command_motion(&owner, tenths(0), half(-1), ms(300)));
    // Rejection is WHOLESALE — no partial application.
    assert_eq!(c.speed_tenths(), tenths(120));
    assert_eq!(c.incline_half_percent(), half(30));
}

// ── Console freshness ───────────────────────────────────────────────

// py: test_console_freshness_requires_a_complete_valid_frame
#[test]
fn console_freshness_requires_a_complete_valid_frame() {
    let mut c = SafetyController::new();
    c.observe_console_bytes(b"[hmph:0000", Micros::ZERO);
    assert!(c.last_complete_console_frame_at().is_none());
    c.observe_console_bytes(b"]", ms(250));
    assert_eq!(c.last_complete_console_frame_at(), Some(ms(250)));

    c.observe_console_bytes(b"\xff[bad frame]\x00", ms(500));
    assert_eq!(c.last_complete_console_frame_at(), Some(ms(250)));
    c.observe_console_bytes(b"[inc:0000]", us(S));
    assert_eq!(c.last_complete_console_frame_at(), Some(us(S)));
}

// py: (partial/corrupt/oversized never refresh)
#[test]
fn partial_corrupt_and_oversized_frames_never_refresh() {
    let mut c = SafetyController::new();
    // Corrupt: a non-printable byte clears the candidate.
    c.observe_console_bytes(&[b'[', b'k', b':', 0x01, b']'], Micros::ZERO);
    assert!(c.last_complete_console_frame_at().is_none());
    // The key must start with a letter.
    c.observe_console_bytes(b"[9key:1]", Micros::ZERO);
    assert!(c.last_complete_console_frame_at().is_none());
    // Oversized: a candidate over 100 bytes is discarded.
    let oversized = format!("[k:{}]", "x".repeat(120));
    c.observe_console_bytes(oversized.as_bytes(), Micros::ZERO);
    assert!(c.last_complete_console_frame_at().is_none());
    // A value longer than 64 is rejected by the frame pattern.
    let longval = format!("[k:{}]", "v".repeat(65));
    c.observe_console_bytes(longval.as_bytes(), Micros::ZERO);
    assert!(c.last_complete_console_frame_at().is_none());
    // A valid frame still parses after all that.
    c.observe_console_bytes(b"[hmph:78]", ms(10));
    assert_eq!(c.last_complete_console_frame_at(), Some(ms(10)));
}

// py: test_late_console_frame_cannot_overwrite_missed_freshness_deadline
#[test]
fn late_console_frame_cannot_overwrite_missed_freshness_deadline() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);

    // Returns 0 AND consumes nothing.
    assert_eq!(c.observe_console_bytes(b"[loop:5550]", ms(1_500)), 0);
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.owner().is_none());
    assert_eq!(c.last_complete_console_frame_at(), Some(Micros::ZERO));
    assert_eq!(last_event(&c), "emergency:console_stale");
}

// py: test_stale_console_forces_immediate_zero_and_bypass
#[test]
fn stale_console_forces_immediate_zero_and_bypass() {
    for age in [us(1_500_001), us(20 * S)] {
        // A WSS lease would have expired first at 20 s, so use an EXECUTOR.
        let owner = if age < MANUAL_LEASE_US {
            default_identity()
        } else {
            identity(Transport::Executor, 55, 1)
        };
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);

        c.tick(age);
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert_eq!(last_event(&c), "emergency:console_stale");
    }
}

// py: test_exactly_one_point_five_seconds_is_stale
#[test]
fn exactly_1_5_s_is_stale() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);

    c.tick(us(1_499_999));
    assert_eq!(c.mode(), SafeMode::Emulating);
    c.tick(us(1_500_000));
    assert_eq!(c.mode(), SafeMode::Proxy);
}

// py: test_motion_command_at_console_deadline_cannot_refresh_or_mutate
#[test]
fn motion_command_at_console_deadline_cannot_refresh_or_mutate() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);

    assert!(!c.command_motion(&owner, tenths(60), half(10), ms(1_500)));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.owner().is_none());
    assert_eq!(c.speed_tenths(), tenths(0));
    assert_eq!(c.incline_half_percent(), half(0));
    assert_eq!(last_event(&c), "emergency:console_stale");
}

// ── Emulate entry ───────────────────────────────────────────────────

// py: test_entry_order_and_first_zero_frame_follow_settled_transfer
#[test]
fn entry_order_and_first_zero_frame_follow_settled_transfer() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);

    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert_eq!(
        last_events(&c, 5),
        vec![
            "command_zero",
            "configure_inverted_uart",
            "verify_physical_idle_low",
            "tx_enable_on",
            "wait_entry_gap",
        ]
    );
    assert!(!c.relay_cmd().get());
    assert!(c.observe_interframe_gap(ms(200)));
    assert_eq!(last_event(&c), "relay_cmd_on");
    assert!(!has_event(&c, "send_first_complete_zero_frame", 0));

    fb(&mut c, true, false, ms(205));
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    fb(&mut c, true, false, ms(206));
    assert_eq!(
        last_events(&c, 2),
        vec!["feedback_emulate_stable", "send_first_complete_zero_frame"]
    );
}

// py: test_entry_preconditions (adapted: state reached through the public API)
#[test]
fn entry_rejected_when_not_owner() {
    let owner = default_identity();
    let other = identity(Transport::Wss, 101, 1);
    let mut c = connected_controller(&owner);
    assert!(c.connect(&other));
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(!c.request_emulate(&other, ms(100), true));
    assert_eq!(last_event(&c), "entry_rejected:not_owner");
}

#[test]
fn entry_rejected_when_not_proxy() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    c.observe_console_bytes(b"[hmph:0000]", ms(200));
    assert!(!c.request_emulate(&owner, ms(200), true));
    assert_eq!(last_event(&c), "entry_rejected:not_proxy");
}

#[test]
fn entry_rejected_when_tread_not_ok() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    c.set_tread_ok(TreadOk(false), ms(100));
    assert!(!c.request_emulate(&owner, ms(500), true));
    assert_eq!(last_event(&c), "entry_rejected:tread_not_ok");
    assert!(!c.relay_cmd().get());
}

#[test]
fn entry_rejected_when_feedback_is_not_bypass_boot_unknown() {
    let mut c = SafetyController::new(); // boot: feedback UNKNOWN, never sampled
    let owner = default_identity();
    assert!(c.connect(&owner));
    assert!(c.acquire(&owner, Micros::ZERO));
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(!c.request_emulate(&owner, ms(500), true));
    assert_eq!(last_event(&c), "entry_rejected:feedback_not_bypass");
    assert!(!c.relay_cmd().get());
}

#[test]
fn entry_rejected_when_console_unknown_or_stale() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    // Unknown: no frame ever observed.
    assert!(!c.request_emulate(&owner, ms(500), true));
    assert_eq!(last_event(&c), "entry_rejected:console_not_fresh");

    // Stale: frame at 0, entry at 2.0 s.
    let mut c2 = connected_controller(&owner);
    c2.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(!c2.request_emulate(&owner, us(2 * S), true));
    assert_eq!(last_event(&c2), "entry_rejected:console_not_fresh");
    assert!(!c2.relay_cmd().get());
}

#[test]
fn entry_rejected_when_fault_latched() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    // Latch a fault via BOTH_CLOSED, then restore bypass feedback.
    fb(&mut c, false, false, ms(100));
    assert!(c.fault_latched());
    fb(&mut c, false, true, ms(200));
    // The owner's lease died with the emergency stop; reacquire.
    assert!(c.acquire(&owner, ms(250)));
    c.observe_console_bytes(b"[hmph:0000]", ms(300));
    assert!(!c.request_emulate(&owner, ms(400), true));
    assert_eq!(last_event(&c), "entry_rejected:fault_latched");
}

#[test]
fn entry_rejected_when_uart_not_idle_low() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(!c.request_emulate(&owner, ms(500), false));
    assert_eq!(last_event(&c), "entry_rejected:uart_not_idle_low");
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
}

// py: test_entry_gap_timeout_aborts_without_moving_relay
#[test]
fn entry_gap_timeout_aborts_without_moving_relay() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));

    c.tick(us(S));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(!c.relay_cmd().get());
    assert!(!has_event(&c, "relay_cmd_on", 0)); // K1 never moved
    assert_eq!(last_event(&c), "entry_abort:no_gap");
}

// py: test_gap_event_at_entry_deadline_cannot_leave_tx_enabled
#[test]
fn gap_event_at_entry_deadline_cannot_leave_tx_enabled() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    c.observe_console_bytes(b"[loop:5550]", ms(990));

    assert!(!c.observe_interframe_gap(us(S)));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.owner().is_none());
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
}

// py: test_reentrant_entry_request_cannot_rewind_an_active_transfer
#[test]
fn reentrant_entry_request_cannot_rewind_an_active_transfer() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(ms(100)));
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    assert!(c.relay_cmd().get());

    assert!(!c.request_emulate(&owner, ms(105), true));
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    c.tick(ms(110));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.owner().is_none());
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
}

// py: test_reentrant_entry_request_enforces_feedback_deadline_first
#[test]
fn reentrant_entry_request_enforces_feedback_deadline_first() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(ms(100)));

    assert!(!c.request_emulate(&owner, ms(110), true));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.owner().is_none());
    assert!(c.fault_latched());
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
    assert_eq!(last_event(&c), "emergency:entry_feedback_timeout");
}

// py: test_entry_feedback_timeout_releases_and_latches_fault
#[test]
fn entry_feedback_timeout_releases_and_latches_fault() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(ms(200)));

    c.tick(ms(210));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.fault_latched());
    assert!(!c.relay_cmd().get());
    assert_eq!(last_event(&c), "emergency:entry_feedback_timeout");
}

// py: test_entry_feedback_mismatch_releases_and_latches_fault
#[test]
fn entry_feedback_mismatch_releases_and_latches_fault() {
    for (nc, no) in [(false, true), (true, true)] {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
        assert!(c.request_emulate(&owner, Micros::ZERO, true));
        assert!(c.observe_interframe_gap(ms(200)));

        fb(&mut c, nc, no, ms(205));
        c.tick(ms(210));
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.fault_latched());
        assert!(!c.relay_cmd().get());
        assert_eq!(last_event(&c), "emergency:entry_feedback_timeout");
    }
}

// ── Normal exit ─────────────────────────────────────────────────────

// py: test_complete_normal_exit_order
#[test]
fn complete_normal_exit_order() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);

    assert!(c.request_normal_exit(&owner, ms(500)));
    assert_eq!(
        last_events(&c, 2),
        vec!["send_and_finish_complete_zero_frame", "wait_exit_gap"]
    );
    assert!(c.relay_cmd().get()); // relay still energized
    assert!(c.observe_interframe_gap(ms(700)));
    assert_eq!(last_event(&c), "relay_cmd_off");
    assert!(c.tx_enable().get()); // tx_enable still true

    fb(&mut c, false, true, ms(705));
    assert_eq!(c.mode(), SafeMode::ExitWaitFeedback);
    fb(&mut c, false, true, ms(706));
    assert_eq!(
        last_events(&c, 3),
        vec!["feedback_bypass_stable", "tx_enable_off", "lease_released"]
    );
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.owner().is_none());
}

// py: test_normal_exit_gap_timeout_bypasses_immediately_then_checks_feedback
#[test]
fn normal_exit_gap_timeout_bypasses_immediately_then_checks_feedback() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    assert!(c.request_normal_exit(&owner, ms(500)));
    c.observe_console_bytes(b"[loop:5550]", ms(1_490));

    c.tick(ms(1_500));
    assert!(!c.relay_cmd().get());
    assert_eq!(c.mode(), SafeMode::ExitWaitFeedback);
    assert_eq!(last_events(&c, 2), vec!["exit_gap_timeout", "relay_cmd_off"]);
}

// py: test_gap_event_at_exit_deadline_cannot_leave_relay_energized
#[test]
fn gap_event_at_exit_deadline_cannot_leave_relay_energized() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    assert!(c.request_normal_exit(&owner, ms(500)));
    c.observe_console_bytes(b"[loop:5550]", ms(1_490));

    assert!(!c.observe_interframe_gap(ms(1_500)));
    assert_eq!(c.mode(), SafeMode::ExitWaitFeedback);
    assert!(!c.relay_cmd().get());
    assert!(c.tx_enable().get());
}

// py: test_exit_feedback_mismatch_releases_and_latches_fault
#[test]
fn exit_feedback_mismatch_releases_and_latches_fault() {
    for (nc, no) in [(true, false), (true, true)] {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);
        assert!(c.request_normal_exit(&owner, ms(500)));
        assert!(c.observe_interframe_gap(ms(700)));

        fb(&mut c, nc, no, ms(705));
        c.tick(ms(710));
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.fault_latched());
        assert!(!c.relay_cmd().get());
        assert_eq!(last_event(&c), "emergency:exit_feedback_timeout");
    }
}

// py: test_exit_feedback_timeout_latches_fault
#[test]
fn exit_feedback_timeout_latches_fault() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    assert!(c.request_normal_exit(&owner, ms(500)));
    assert!(c.observe_interframe_gap(ms(700)));

    c.tick(ms(710));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.fault_latched());
    assert_eq!(last_event(&c), "emergency:exit_feedback_timeout");
}

// py: test_stale_console_cannot_be_raced_by_a_gap_observation
#[test]
fn stale_console_cannot_be_raced_by_a_gap_observation() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, ms(1_490), true));

    assert!(!c.observe_interframe_gap(ms(1_500)));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
    assert_eq!(last_event(&c), "emergency:console_stale");
}

// ── Feedback qualification ──────────────────────────────────────────

// py: test_matching_feedback_requires_temporal_stability
#[test]
fn matching_feedback_requires_temporal_stability() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(ms(100)));

    fb(&mut c, true, false, ms(101));
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    assert!(!has_event(&c, "send_first_complete_zero_frame", 0));
    c.tick(us(101_999));
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    c.tick(ms(102)); // a timer tick alone NEVER qualifies
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    fb(&mut c, true, false, ms(102));
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert_eq!(
        last_events(&c, 2),
        vec!["feedback_emulate_stable", "send_first_complete_zero_frame"]
    );
}

// py: test_transition_feedback_may_pass_through_both_open_before_settling
#[test]
fn transition_feedback_may_pass_through_both_open_before_settling() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(ms(100)));

    fb(&mut c, true, true, ms(101)); // break-before-make
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    assert!(!c.fault_latched());
    fb(&mut c, true, false, ms(105));
    fb(&mut c, true, false, ms(106));
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert!(!c.fault_latched());
}

// py: test_both_closed_feedback_faults_immediately_during_transfer
#[test]
fn both_closed_feedback_faults_immediately_during_transfer() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(ms(100)));

    fb(&mut c, false, false, ms(101));

    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(c.owner().is_none());
    assert!(c.fault_latched());
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
    assert_eq!(last_event(&c), "emergency:relay_feedback_both_closed");
}

// py: (BOTH_CLOSED is a latched fault in every mode)
#[test]
fn both_closed_latches_a_fault_and_releases_in_every_mode() {
    // PROXY
    {
        let mut c = SafetyController::new();
        fb(&mut c, false, false, Micros::ZERO);
        assert!(c.fault_latched());
        assert!(!c.relay_cmd().get());
        assert_eq!(last_event(&c), "emergency:relay_feedback_both_closed");
    }
    // EMULATING
    {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);
        fb(&mut c, false, false, ms(500));
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.fault_latched());
        assert!(!c.relay_cmd().get());
        assert!(!c.tx_enable().get());
    }
}

// py: test_feedback_qualification_requires_a_sample_at_stability_time
#[test]
fn feedback_qualification_requires_a_sample_at_stability_time() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&owner, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(ms(100)));
    fb(&mut c, true, false, ms(105));

    c.tick(ms(106));
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    fb(&mut c, true, false, ms(106));
    assert_eq!(c.mode(), SafeMode::Emulating);
}

// py: test_feedback_at_exact_deadline_always_fails_closed
#[test]
fn feedback_at_exact_10_ms_deadline_always_fails_closed() {
    for via_tick in [true, false] {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
        assert!(c.request_emulate(&owner, Micros::ZERO, true));
        assert!(c.observe_interframe_gap(ms(100)));
        fb(&mut c, true, false, ms(108));

        if via_tick {
            c.tick(ms(110));
        } else {
            fb(&mut c, true, false, ms(110));
        }

        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.owner().is_none());
        assert!(c.fault_latched());
        assert!(!c.relay_cmd().get());
        assert!(!c.tx_enable().get());
    }
}

// py: test_console_staleness_never_waits_for_a_transition_deadline
#[test]
fn console_staleness_never_waits_for_a_transition_deadline() {
    for target in [
        SafeMode::EntryWaitGap,
        SafeMode::EntryWaitFeedback,
        SafeMode::ExitWaitGap,
        SafeMode::ExitWaitFeedback,
    ] {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
        let entry_mode =
            target == SafeMode::EntryWaitGap || target == SafeMode::EntryWaitFeedback;
        let entry_time = if entry_mode { ms(1_490) } else { Micros::ZERO };
        assert!(c.request_emulate(&owner, entry_time, true));
        if target == SafeMode::EntryWaitFeedback {
            assert!(c.observe_interframe_gap(ms(1_495)));
        }
        if target == SafeMode::ExitWaitGap || target == SafeMode::ExitWaitFeedback {
            assert!(c.observe_interframe_gap(ms(100)));
            fb(&mut c, true, false, ms(105));
            fb(&mut c, true, false, ms(106));
            assert!(c.request_normal_exit(&owner, ms(600)));
        }
        if target == SafeMode::ExitWaitFeedback {
            assert!(c.observe_interframe_gap(ms(1_495)));
        }
        assert_eq!(c.mode(), target);

        c.tick(ms(1_500));
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.owner().is_none());
        assert!(!c.relay_cmd().get());
        assert!(!c.tx_enable().get());
        assert_eq!(last_event(&c), "emergency:console_stale");
    }
}

// ── Emergency / feedback decode / tread_ok / USB / boot ─────────────

// py: test_console_bridge_failure_matrix_remains_hardware_proxy
#[test]
fn console_bridge_failure_matrix_remains_hardware_proxy() {
    for watchdog in [false, true] {
        let mut c = SafetyController::new();
        if watchdog {
            c.watchdog_stall(us(S));
        } else {
            c.reset(us(S), "brownout");
        }
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.owner().is_none());
        assert!(!c.relay_cmd().get());
        assert!(!c.tx_enable().get());
    }
}

// py: test_emergency_paths_never_wait_for_a_gap
#[test]
fn emergency_paths_never_wait_for_a_gap() {
    let reasons = [
        "tread_not_ok",
        "console_stale",
        "lease_expired",
        "explicit_emergency_stop",
        "brownout",
        "reset",
        "watchdog",
    ];
    for reason in reasons {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);
        assert!(c.command_motion(&owner, tenths(30), half(4), ms(200)));
        let before = c.event_count();

        c.emergency_stop(reason, ms(500));

        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.owner().is_none());
        assert_eq!(c.speed_tenths(), tenths(0));
        assert_eq!(c.incline_half_percent(), half(0));
        assert!(!c.relay_cmd().get());
        assert!(!c.tx_enable().get());
        for i in before..c.event_count() {
            assert!(
                !c.event_at(i).unwrap_or("").contains("wait"),
                "reason={reason}"
            );
        }
    }
}

// py: test_all_four_relay_feedback_states_are_decoded
#[test]
fn all_four_relay_feedback_states_are_decoded() {
    assert_eq!(
        feedback_from_gpio(NcHigh(false), NoHigh(true)),
        Feedback::Bypass
    );
    assert_eq!(
        feedback_from_gpio(NcHigh(true), NoHigh(false)),
        Feedback::Emulate
    );
    assert_eq!(
        feedback_from_gpio(NcHigh(false), NoHigh(false)),
        Feedback::BothClosed
    );
    assert_eq!(
        feedback_from_gpio(NcHigh(true), NoHigh(true)),
        Feedback::BothOpen
    );
}

// py: test_any_non_emulate_feedback_while_emulating_is_a_fault
#[test]
fn any_non_emulate_feedback_while_emulating_is_a_fault() {
    for (nc, no) in [(false, true), (false, false), (true, true)] {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);

        fb(&mut c, nc, no, ms(500));
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(c.fault_latched());
    }
}

// py: test_tread_ok_loss_is_hardware_permission_loss_and_immediate
#[test]
fn tread_ok_loss_is_hardware_permission_loss_and_immediate() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);

    c.set_tread_ok(TreadOk(false), ms(500));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(!c.relay_cmd().get());
    assert_eq!(last_event(&c), "emergency:tread_not_ok");
}

// py: test_native_usb_attach_is_active_low_and_defaults_detached
#[test]
fn native_usb_attach_is_active_low_and_defaults_detached() {
    let mut c = SafetyController::new();
    assert!(!c.usb_pullup_enabled());

    c.set_vbus_present_n(true);
    assert!(!c.usb_pullup_enabled());
    c.set_vbus_present_n(false);
    assert!(c.usb_pullup_enabled());
    c.set_vbus_present_n(true);
    assert!(!c.usb_pullup_enabled());
}

// py: test_reset_requires_an_actual_bypass_feedback_sample_before_entry
#[test]
fn reset_requires_an_actual_bypass_feedback_sample_before_entry() {
    let old = default_identity();
    let mut c = connected_controller(&old);
    enter_emulate(&mut c, &old, Micros::ZERO);
    c.reset(ms(500), "reset");

    assert_eq!(c.feedback(), Feedback::Unknown);
    let fresh = identity(Transport::Wss, 100, 2);
    assert!(c.connect(&fresh));
    assert!(c.acquire(&fresh, ms(600)));
    c.observe_console_bytes(b"[hmph:0000]", ms(600));
    assert!(!c.request_emulate(&fresh, ms(600), true));
    fb(&mut c, false, true, ms(700));
    assert!(c.request_emulate(&fresh, ms(700), true));
}

// ── Relay release settle window and fault clearing (precor-9_3x-3yk) ──

// Measured on the real treadmill (Rev E board 1): a stop with K1 energised (a
// lease expiry then; since H4 a lease expiry holds the belt, and the console
// takeover is the stop that releases K1) de-asserts RELAY_CMD correctly, but
// the contacts take ~1 ms to release, so the next feedback sample still reads
// EMULATE. Before the settle window that sample latched
// `proxy_feedback_invalid`, permanently disabling emulate.
// py: test_relay_release_settle_does_not_latch_a_lingering_contact
#[test]
fn relay_release_settle_does_not_latch_a_lingering_contact() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    for t in [1_000, 2_000, 3_000, 3_900] {
        c.observe_console_bytes(b"[loop:5550]", ms(t));
    }

    assert!(c.console_takeover(ms(3_950))); // a console button press
    assert_eq!(last_event(&c), "emergency:console_takeover");
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(!c.relay_cmd().get());

    // The contacts have not physically released yet.
    assert_eq!(fb(&mut c, true, false, ms(3_950)), Feedback::Emulate);
    assert!(!c.fault_latched());
    assert_eq!(last_event(&c), "proxy_feedback_settling");
    assert_eq!(fb(&mut c, true, true, ms(3_950) + us(500)), Feedback::BothOpen);
    assert!(!c.fault_latched());
    assert_eq!(last_event(&c), "proxy_feedback_settling");
    assert_eq!(fb(&mut c, false, true, ms(3_950) + us(1_000)), Feedback::Bypass);
    assert!(!c.fault_latched());

    // Emulate is still available to the user.
    assert!(c.acquire(&owner, ms(4_200)));
    assert!(c.request_emulate(&owner, ms(4_200), true));
}

// py: test_relay_release_settle_deadline_latches_a_welded_contact
#[test]
fn relay_release_settle_deadline_latches_a_welded_contact() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    c.emergency_stop("explicit_emergency_stop", ms(500));

    fb(&mut c, true, false, ms(500) + RELAY_RELEASE_SETTLE_US - us(1));
    assert!(!c.fault_latched());
    assert_eq!(last_event(&c), "proxy_feedback_settling");
    // The exact settle deadline LOSES (N7): a contact still reading EMULATE
    // 50 ms after de-assertion is welded.
    fb(&mut c, true, false, ms(500) + RELAY_RELEASE_SETTLE_US);
    assert!(c.fault_latched());
    assert_eq!(last_event(&c), "proxy_feedback_invalid");

    // No de-assertion, no window: an emergency stop that found the relay
    // already released does not excuse a non-bypass contact.
    let mut c2 = connected_controller(&owner);
    c2.emergency_stop("explicit_emergency_stop", ms(500));
    fb(&mut c2, true, false, ms(500));
    assert!(c2.fault_latched());
    assert_eq!(last_event(&c2), "proxy_feedback_invalid");
}

// py: test_clear_fault_refuses_until_proxy_bypass_and_settled
#[test]
fn clear_fault_refuses_until_proxy_bypass_and_settled() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);

    assert!(!c.clear_fault(ms(200), true));
    assert_eq!(last_event(&c), "fault_clear_refused:not_proxy");
    assert_eq!(c.mode(), SafeMode::Emulating);

    fb(&mut c, false, false, ms(300)); // BOTH_CLOSED: latch + release
    assert!(c.fault_latched());
    assert!(!c.clear_fault(ms(310), true));
    assert_eq!(last_event(&c), "fault_clear_refused:feedback_not_bypass");
    fb(&mut c, false, true, ms(320));
    assert!(!c.clear_fault(ms(300) + RELAY_RELEASE_SETTLE_US - us(1), true));
    assert_eq!(last_event(&c), "fault_clear_refused:settling");
    assert!(c.fault_latched());

    // A welded contact keeps the latch.
    fb(&mut c, true, false, ms(400));
    assert!(!c.clear_fault(ms(450), true));
    assert_eq!(last_event(&c), "fault_clear_refused:feedback_not_bypass");
    assert!(c.fault_latched());

    // After a reset-class stop the feedback is UNKNOWN until sampled.
    c.reset(ms(500), "reset");
    assert!(!c.clear_fault(ms(600), true));
    assert_eq!(last_event(&c), "fault_clear_refused:feedback_not_bypass");
    assert!(c.fault_latched());

    // A BYPASS sample from BEFORE the release proves nothing: here the entry
    // feedback times out with no sample at all after K1 was energised.
    let mut c2 = connected_controller(&owner); // BYPASS sampled at t=0
    c2.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c2.request_emulate(&owner, Micros::ZERO, true));
    assert!(c2.observe_interframe_gap(ms(100)));
    c2.tick(ms(110)); // entry_feedback_timeout: latch + release at 110 ms
    assert!(c2.fault_latched());
    assert_eq!(c2.feedback(), Feedback::Bypass); // the stale t=0 sample
    assert!(!c2.clear_fault(ms(110) + RELAY_RELEASE_SETTLE_US, true));
    assert_eq!(last_event(&c2), "fault_clear_refused:settling");
    assert!(c2.fault_latched());
}

// py: test_clear_fault_after_settled_bypass_restores_emulate_entry
#[test]
fn clear_fault_after_settled_bypass_restores_emulate_entry() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    fb(&mut c, false, false, ms(300)); // BOTH_CLOSED
    fb(&mut c, false, true, ms(301));
    assert!(c.fault_latched());

    // A bypass sample inside the settle window is not yet proof of release.
    assert!(!c.clear_fault(ms(360), true));
    assert_eq!(last_event(&c), "fault_clear_refused:settling");
    // A sample AT the settle deadline is (the deadline is outside the window).
    fb(&mut c, false, true, ms(300) + RELAY_RELEASE_SETTLE_US);
    assert!(c.clear_fault(ms(300) + RELAY_RELEASE_SETTLE_US, true));
    assert_eq!(last_event(&c), "fault_cleared");
    assert!(!c.fault_latched());
    assert!(!c.clear_fault(ms(360), true));
    assert_eq!(last_event(&c), "fault_clear_refused:not_latched");

    assert!(c.acquire(&owner, ms(400)));
    c.observe_console_bytes(b"[hmph:0000]", ms(400));
    assert!(c.request_emulate(&owner, ms(400), true));
}

// The ONE fault-recovery design (precor-9_3x-3yk + the health gating and
// observed-run qualification of the earlier recovery-entry draft): the bypass
// run must be begun after the last release and SEEN by a later sample to hold
// for the stable interval, and the machine must pass emulate entry's own
// health checks. Clearing never enters emulate.
// py: test_clear_fault_needs_a_qualified_bypass_run_and_a_healthy_machine
#[test]
fn clear_fault_needs_a_qualified_bypass_run_and_a_healthy_machine() {
    let owner = default_identity();
    // Latched by BOTH_CLOSED at 300 ms, which also released K1; console
    // fresh at 400 ms, past the settle deadline.
    let latched = || {
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);
        fb(&mut c, false, false, ms(300));
        assert!(c.fault_latched());
        c.observe_console_bytes(b"[loop:5550]", ms(400));
        c
    };
    let refused = |c: &mut SafetyController, now: Micros, idle_low: bool, event: &str| {
        assert!(!c.clear_fault(now, idle_low));
        assert_eq!(last_event(c), event);
        assert!(c.fault_latched());
        assert_eq!(c.mode(), SafeMode::Proxy);
        assert!(!c.relay_cmd().get());
        assert!(!c.tx_enable().get());
    };
    let settled_run = |c: &mut SafetyController| {
        fb(c, false, true, ms(400));
        fb(c, false, true, ms(401));
    };

    // One settled bypass sample is not a qualified run; nor is 999 us of
    // run; nor does elapsed time alone qualify it. Only a later SAMPLE does.
    let mut single = latched();
    fb(&mut single, false, true, ms(400));
    refused(&mut single, ms(400), true, "fault_clear_refused:bypass_not_qualified");
    fb(&mut single, false, true, ms(400) + us(999));
    refused(&mut single, ms(400) + us(999), true, "fault_clear_refused:bypass_not_qualified");
    refused(&mut single, ms(405), true, "fault_clear_refused:bypass_not_qualified");
    fb(&mut single, false, true, ms(400) + RELAY_FEEDBACK_STABLE_US);
    assert!(single.clear_fault(ms(405), true));
    assert_eq!(last_event(&single), "fault_cleared");
    assert!(!single.fault_latched());
    assert_eq!(single.mode(), SafeMode::Proxy);
    assert!(single.owner().is_none());
    assert!(!single.relay_cmd().get());
    assert!(!single.tx_enable().get());

    // A BOTH_OPEN sample breaks the run; it is re-observed from the start.
    let mut interrupted = latched();
    fb(&mut interrupted, false, true, ms(400));
    fb(&mut interrupted, true, true, ms(401));
    fb(&mut interrupted, false, true, ms(402));
    refused(&mut interrupted, ms(402), true, "fault_clear_refused:bypass_not_qualified");
    fb(&mut interrupted, false, true, ms(403));
    assert!(interrupted.clear_fault(ms(403), true));

    // A relay release breaks the run too, so a run observed BEFORE an entry
    // whose feedback timed out unsampled proves nothing about the release.
    let mut released = connected_controller(&owner); // BYPASS at 0
    fb(&mut released, false, true, ms(1)); // a qualified pre-entry run
    released.observe_console_bytes(b"[hmph:0000]", ms(1));
    assert!(released.request_emulate(&owner, ms(1), true));
    assert!(released.observe_interframe_gap(ms(100)));
    released.tick(ms(110)); // entry_feedback_timeout: latch + release
    assert!(released.fault_latched());
    let settled = ms(110) + RELAY_RELEASE_SETTLE_US;
    fb(&mut released, false, true, settled);
    refused(&mut released, settled, true, "fault_clear_refused:bypass_not_qualified");
    fb(&mut released, false, true, settled + RELAY_FEEDBACK_STABLE_US);
    assert!(released.clear_fault(settled + RELAY_FEEDBACK_STABLE_US, true));

    // ...and so does a release made by the due-safety pass of the SAME call:
    // the sample supplied with it was read before that release.
    let mut same_call = connected_controller(&owner);
    same_call.observe_console_bytes(b"[hmph:0000]", ms(1));
    assert!(same_call.request_emulate(&owner, ms(1), true));
    assert!(same_call.observe_interframe_gap(ms(100)));
    fb(&mut same_call, false, true, ms(110)); // entry_feedback_timeout fires first
    assert!(same_call.fault_latched());
    assert!(!same_call.relay_cmd().get());
    fb(&mut same_call, false, true, settled);
    refused(&mut same_call, settled, true, "fault_clear_refused:bypass_not_qualified");
    fb(&mut same_call, false, true, settled + RELAY_FEEDBACK_STABLE_US);
    assert!(same_call.clear_fault(settled + RELAY_FEEDBACK_STABLE_US, true));

    // Emulate entry's own health gates the clear: the latch outlives an
    // unhealthy machine, and the same contacts clear once it is healthy.
    let mut tread = latched();
    settled_run(&mut tread);
    tread.set_tread_ok(TreadOk(false), ms(401));
    refused(&mut tread, ms(401), true, "fault_clear_refused:tread_not_ok");
    tread.set_tread_ok(TreadOk(true), ms(402));
    assert!(tread.clear_fault(ms(402), true));

    let mut stale = latched();
    settled_run(&mut stale);
    refused(
        &mut stale,
        ms(400) + CONSOLE_FRESH_US,
        true,
        "fault_clear_refused:console_not_fresh",
    );
    stale.observe_console_bytes(b"[loop:5550]", ms(1_900));
    assert!(stale.clear_fault(ms(1_900), true));

    let mut busy = latched();
    settled_run(&mut busy);
    refused(&mut busy, ms(401), false, "fault_clear_refused:uart_not_idle_low");
    assert!(busy.clear_fault(ms(401), true));

    // TX on without the relay is still not Proxy.
    let mut entering = connected_controller(&owner);
    entering.observe_console_bytes(b"[hmph:0000]", ms(1));
    assert!(entering.request_emulate(&owner, ms(1), true));
    assert!(entering.tx_enable().get());
    assert!(!entering.relay_cmd().get());
    assert!(!entering.clear_fault(ms(2), true));
    assert_eq!(last_event(&entering), "fault_clear_refused:not_proxy");

    // The run arithmetic is overflow-free across the whole i64 clock.
    let mut boundary = connected_controller(&owner); // K1 never energised
    fb(&mut boundary, true, true, us(100)); // BOTH_OPEN in Proxy: latched
    assert!(boundary.fault_latched());
    fb(&mut boundary, false, true, us(i64::MAX - 999));
    fb(&mut boundary, false, true, us(i64::MAX));
    boundary.observe_console_bytes(b"[hmph:0000]", us(i64::MAX));
    refused(
        &mut boundary,
        us(i64::MAX),
        true,
        "fault_clear_refused:bypass_not_qualified",
    );
    fb(&mut boundary, true, true, us(i64::MIN));
    fb(&mut boundary, false, true, us(i64::MIN));
    fb(&mut boundary, false, true, us(i64::MAX));
    assert!(boundary.clear_fault(us(i64::MAX), true));
}

// ── Hand-back hold and console takeover (sweep H4/M5, owner decision 3) ──
//
// The console keeps transmitting its last setpoint while K1 cuts it off, so
// returning K1 to copper after the owner goes away hands the motor that
// stale, typically nonzero, speed. Owner loss while EMULATING therefore HOLDS
// the belt at zero; only a console press (`console_takeover`) hands it back.

/// Lose `owner` while EMULATING the way `how` names; returns the reason and
/// when it happened.
fn hold_by(
    c: &mut SafetyController,
    owner: &ConnectionIdentity,
    how: &str,
) -> (&'static str, Micros) {
    match how {
        "silence" => {
            for now in [ms(1_400), ms(2_800), ms(3_900)] {
                c.observe_console_bytes(b"[loop:5550]", now);
            }
            c.tick(ms(4_200)); // the motion at 200 ms renewed the lease
            ("lease_expired", ms(4_200))
        }
        "disconnect" => {
            assert!(c.disconnect(owner, ms(400)));
            ("owner_disconnect", ms(400))
        }
        "transport_drop" => {
            assert!(c.disconnect_transport(owner.transport, ms(400)));
            ("ble_disconnect", ms(400))
        }
        _ => {
            assert!(c.connect(&identity(
                owner.transport,
                owner.handle.0,
                owner.generation.get() + 1
            )));
            ("owner_superseded", ms(400))
        }
    }
}

// py: test_owner_loss_while_emulating_holds_the_belt_at_zero
#[test]
fn owner_loss_while_emulating_holds_the_belt_at_zero() {
    for how in ["silence", "disconnect", "transport_drop", "superseded"] {
        let owner = identity(Transport::Ble, 23, 1);
        let mut c = connected_controller(&owner);
        enter_emulate(&mut c, &owner, Micros::ZERO);
        assert!(c.command_motion(&owner, tenths(30), half(4), ms(200)));

        let (reason, lost_at) = hold_by(&mut c, &owner, how);

        assert_eq!(c.mode(), SafeMode::Emulating, "{how}");
        assert!(c.relay_cmd().get(), "{how}");
        assert!(c.tx_enable().get(), "{how}");
        assert!(c.owner().is_none(), "{how}");
        assert!(c.lease_expires_at().is_none(), "{how}");
        assert_eq!(c.speed_tenths(), tenths(0), "{how}");
        assert_eq!(c.incline_half_percent(), half(0), "{how}");
        assert!(!c.fault_latched(), "{how}");
        assert!(has_event(&c, &format!("hold_zero:{reason}"), 0), "{how}");
        for i in 0..c.event_count() {
            assert!(!c.event_at(i).unwrap_or("").starts_with("emergency:"), "{how}");
        }

        // The hold has no deadline of its own.
        for step in [1, 2, 3, 4] {
            c.observe_console_bytes(b"[loop:5550]", lost_at + us(step * S));
        }
        c.tick(lost_at + ms(4_500));
        assert_eq!(c.mode(), SafeMode::Emulating, "{how}");
        assert!(c.relay_cmd().get(), "{how}");
    }
}

// py: test_held_belt_returns_to_the_console_only_on_a_console_takeover
#[test]
fn held_belt_returns_to_the_console_only_on_a_console_takeover() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    assert!(c.disconnect(&owner, ms(500)));
    assert_eq!(c.mode(), SafeMode::Emulating);

    assert!(c.console_takeover(ms(600)));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
    assert!(c.owner().is_none());
    assert_eq!(c.speed_tenths(), tenths(0));
    assert!(!c.fault_latched());
    assert_eq!(last_event(&c), "emergency:console_takeover");
}

// py: test_a_held_belt_still_fails_closed
#[test]
fn a_held_belt_still_fails_closed() {
    let owner = default_identity();
    let mut stale = connected_controller(&owner);
    enter_emulate(&mut stale, &owner, Micros::ZERO);
    assert!(stale.disconnect(&owner, ms(500)));
    stale.tick(ms(1_500)); // the last console frame was at 0
    assert_eq!(stale.mode(), SafeMode::Proxy);
    assert!(!stale.relay_cmd().get());
    assert_eq!(last_event(&stale), "emergency:console_stale");

    let mut tread = connected_controller(&owner);
    enter_emulate(&mut tread, &owner, Micros::ZERO);
    assert!(tread.disconnect(&owner, ms(500)));
    tread.set_tread_ok(TreadOk(false), ms(600));
    assert_eq!(tread.mode(), SafeMode::Proxy);
    assert!(!tread.relay_cmd().get());
    assert_eq!(last_event(&tread), "emergency:tread_not_ok");
}

// py: test_a_new_owner_drives_a_held_belt_without_a_relay_transfer
#[test]
fn a_new_owner_drives_a_held_belt_without_a_relay_transfer() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);
    assert!(c.disconnect(&owner, ms(500)));

    let fresh = identity(Transport::Wss, 101, 1);
    assert!(c.connect(&fresh));
    assert!(c.acquire(&fresh, ms(600)));
    assert_eq!(c.lease_expires_at(), Some(ms(4_600)));
    assert!(c.command_motion(&fresh, tenths(20), half(2), ms(700)));
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert!(c.relay_cmd().get());
    assert_eq!(c.speed_tenths(), tenths(20));
    assert!(!c.request_emulate(&fresh, ms(800), true));
    assert_eq!(last_event(&c), "entry_rejected:not_proxy");
    for i in 0..c.event_count() {
        assert!(!c.event_at(i).unwrap_or("").starts_with("relay_cmd_off"));
    }
}

// py: test_console_takeover_aborts_any_relay_transfer_in_flight
#[test]
fn console_takeover_aborts_any_relay_transfer_in_flight() {
    for phase in ["entry_gap", "entry_feedback", "emulating", "exit_gap"] {
        let owner = default_identity();
        let mut c = connected_controller(&owner);
        c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
        assert!(c.request_emulate(&owner, Micros::ZERO, true));
        assert!(c.command_motion(&owner, tenths(50), half(0), ms(1)));
        if phase != "entry_gap" {
            assert!(c.observe_interframe_gap(ms(20)));
            assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
        }
        if phase == "emulating" || phase == "exit_gap" {
            fb(&mut c, true, false, ms(25));
            fb(&mut c, true, false, ms(26));
            assert_eq!(c.mode(), SafeMode::Emulating);
        }
        if phase == "exit_gap" {
            assert!(c.request_normal_exit(&owner, ms(27)));
            assert_eq!(c.mode(), SafeMode::ExitWaitGap);
        }

        assert!(c.console_takeover(ms(28)), "{phase}");

        assert_eq!(c.mode(), SafeMode::Proxy, "{phase}");
        assert!(!c.relay_cmd().get(), "{phase}");
        assert!(!c.tx_enable().get(), "{phase}");
        assert!(c.owner().is_none(), "{phase}");
        assert_eq!(c.speed_tenths(), tenths(0), "{phase}");
        assert!(!c.fault_latched(), "{phase}");
        assert_eq!(last_event(&c), "emergency:console_takeover", "{phase}");
        if phase == "entry_gap" {
            assert!(!has_event(&c, "relay_cmd_on", 0));
        }
    }
}

// py: test_console_takeover_in_proxy_changes_nothing
#[test]
fn console_takeover_in_proxy_changes_nothing() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    let before = c.event_count();

    assert!(!c.console_takeover(ms(100)));
    assert_eq!(c.event_count(), before);
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert_eq!(c.owner(), Some(owner));

    // Like every timed operation it advances due deadlines first.
    assert!(!c.console_takeover(us(4 * S)));
    assert!(c.owner().is_none());
    assert_eq!(last_event(&c), "emergency:lease_expired");
}

// py: test_model_constants_are_the_normative_deadlines
#[test]
fn model_constants_are_the_normative_deadlines() {
    assert_eq!(MANUAL_LEASE_US.get(), 4_000_000);
    assert_eq!(RELAY_RELEASE_SETTLE_US.get(), 50_000);
    assert_eq!(CONSOLE_FRESH_US.get(), 1_500_000);
    assert_eq!(TRANSFER_GAP_DEADLINE_US.get(), 1_000_000);
    assert_eq!(RELAY_FEEDBACK_DEADLINE_US.get(), 10_000);
    assert_eq!(RELAY_FEEDBACK_STABLE_US.get(), 1_000);
    assert_eq!(WDT_US.get(), 2_000_000);
    assert_eq!(TREAD_OK_TO_NC_MAX_US.get(), 10_000);
    assert_eq!(SOFTWARE_TO_NC_MAX_US.get(), 250_000);
    assert_eq!(WDT_TO_NC_MAX_US.get(), 2_250_000);
    assert_eq!(NORMAL_TRANSITION_ACCEPTANCE_CYCLES, 1_000);
    assert_eq!(SPEED_MAX_TENTHS.get(), 120);
    assert_eq!(INCLINE_APP_MAX_HALF.get(), 30);
    assert_eq!(INCLINE_ABS_MAX_HALF.get(), 198);
}

// Boot state (PLAN: boot = proxy, feedback unknown, no bypass assumption)
// py: (no model twin — safety_model.py has no boot-state vector; the closest,
// test_reset_requires_an_actual_bypass_feedback_sample_before_entry, asserts
// post-RESET state, not construction). This parenthesised marker is
// LOAD-BEARING: check_case_parity.py maps a test to its model twin by
// NEAREST-PRECEDING `// py:` comment, so without it this case would silently
// inherit the previous case's `test_model_constants_are_the_normative_deadlines`.
#[test]
fn boot_state_is_proxy_with_unknown_feedback_and_no_outputs() {
    let c = SafetyController::new();
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert_eq!(c.feedback(), Feedback::Unknown);
    assert!(!c.relay_cmd().get());
    assert!(!c.tx_enable().get());
    assert!(!c.fault_latched());
    assert!(c.owner().is_none());
    assert_eq!(c.speed_tenths(), tenths(0));
    assert_eq!(c.incline_half_percent(), half(0));
    assert!(c.last_complete_console_frame_at().is_none());
    // tread_ok boots TRUE.
    assert!(c.tread_ok().get());
}

// py: (watchdog_stall clears console timestamp and feedback)
#[test]
fn watchdog_stall_clears_connections_console_and_feedback_state() {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    enter_emulate(&mut c, &owner, Micros::ZERO);

    c.watchdog_stall(ms(500));
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert_eq!(c.feedback(), Feedback::Unknown);
    assert!(c.last_complete_console_frame_at().is_none());
    assert!(!c.usb_pullup_enabled());
    // The pre-stall connection is gone: acquire requires a reconnect.
    assert!(!c.acquire(&owner, ms(600)));
}

// ── Rust-only extra: the untrusted-boundary identity form ───────────

// RUST-ONLY EXTRA (listed in tools/check_case_parity.py RUST_ONLY_EXTRA).
//
// The C++ validates `generation < 0` INSIDE `connect()`
// (safety_controller.cpp), i.e. on the only path, so the rejection is live in
// the shipped image and needs no separate case. This port makes an invalid
// identity UNREPRESENTABLE (`Generation::new` returns None), which moves the
// rejection to the boundary form `connect_raw`. That is an improvement, but
// an untested boundary check is not a check: without this vector the C++
// event string `connection_rejected:invalid_identity` would be unreachable
// AND unexercised in the Rust firmware. `connect_raw` is reserved for the
// M5 network tier, where identities arrive from the wire.
// py: (no model twin — see RUST_ONLY_EXTRA in tools/check_case_parity.py).
// Same nearest-preceding rule as the boot-state case above: without this
// marker the annotation from the previous case would leak into this one.
#[test]
fn connect_raw_rejects_a_negative_generation() {
    let mut c = SafetyController::new();

    // Negative generation: refused at the boundary, with the C++ event text.
    assert!(!c.connect_raw(Transport::Wss, 100, -1));
    assert_eq!(last_event(&c), "connection_rejected:invalid_identity");
    // Nothing was registered: the identity cannot go on to take a lease.
    assert!(!c.acquire(&default_identity(), Micros::ZERO));

    // Same boundary, valid generation: behaves exactly like `connect`.
    assert!(c.connect_raw(Transport::Wss, 100, 1));
    assert_eq!(last_event(&c), "connected:WSS:100:1");
    assert!(c.acquire(&identity(Transport::Wss, 100, 1), Micros::ZERO));
    assert_eq!(c.owner(), Some(identity(Transport::Wss, 100, 1)));

    // And the stale-generation rule still applies through it.
    assert!(!c.connect_raw(Transport::Wss, 100, 0));
    assert_eq!(last_event(&c), "connection_rejected:stale_generation");
}
