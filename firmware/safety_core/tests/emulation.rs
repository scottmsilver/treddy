//! Emulation cycle tests (driving `EmulationCycle` directly against `SafetyController`).

mod common;

use common::*;
use safety_core::cycle::{EmulationCycle, EMU_BURST_GAP_MS, EMU_TIMEOUT_US};
use safety_core::safety::controller::{ConnectionIdentity, SafeMode, SafetyController, Transport};
use safety_core::units::{Micros, NcHigh, NoHigh, TreadOk};

/// Bring a fresh `SafetyController` into `Emulating` owned by `(Executor, 1, 1)`
/// and return `(controller, owner, now)`.
fn enter_emulating() -> (SafetyController, ConnectionIdentity, Micros) {
    let mut ctrl = SafetyController::new();
    let owner = identity(Transport::Executor, 1, 1);
    let mut t = Micros::new(100_000);

    ctrl.set_tread_ok(TreadOk(true), t);
    ctrl.observe_relay_feedback(NcHigh(false), NoHigh(true), t); // Bypass
    ctrl.observe_console_bytes(b"[hmph:0000]", t);
    assert!(ctrl.connect(&owner));
    assert!(ctrl.acquire(&owner, t));
    assert!(ctrl.request_emulate(&owner, t, true));

    t = t + Micros::new(25_000);
    assert!(ctrl.observe_interframe_gap(t));

    // Emulate feedback stable >= 1 ms before 10 ms deadline.
    t = t + Micros::new(1_000);
    ctrl.observe_relay_feedback(NcHigh(true), NoHigh(false), t);
    t = t + Micros::new(1_500);
    ctrl.observe_relay_feedback(NcHigh(true), NoHigh(false), t);
    assert_eq!(ctrl.mode(), SafeMode::Emulating);

    (ctrl, owner, t)
}

/// Drive `n` bursts with 100 ms fake gaps (confirming each burst sent); returns final time.
fn run_bursts<S: safety_core::cycle::KvSink>(
    cycle: &mut EmulationCycle,
    ctrl: &mut SafetyController,
    sink: &mut S,
    n: usize,
    start: Micros,
) -> Micros {
    let mut t = start;
    for _ in 0..n {
        if cycle.tick(t, ctrl, sink) {
            cycle.on_burst_sent();
        }
        t = t + Micros::new(EMU_BURST_GAP_MS * 1000);
    }
    t
}

#[test]
fn emulation_cycle_sends_14_key_cycle() {
    let (mut ctrl, _owner, t0) = enter_emulating();
    let mut cycle = EmulationCycle::new();
    let mut sink = RecordingSink::default();

    run_bursts(&mut cycle, &mut ctrl, &mut sink, 5, t0); // one full cycle

    let keys: Vec<&str> = sink.kv_log.iter().map(|(k, _)| k.as_str()).collect();
    assert!(keys.len() >= 14);
    assert_eq!(
        &keys[..14],
        &[
            "inc", "hmph", "amps", "err", "belt", "vbus", "lift", "lfts", "lftg", "part", "ver",
            "type", "diag", "loop",
        ]
    );
}

#[test]
fn emulation_cycle_applies_speed_and_incline_after_entry_zero_burst() {
    let (mut ctrl, owner, t0) = enter_emulating();
    assert!(ctrl.command_motion(&owner, tenths(50), half(14), t0));

    let mut cycle = EmulationCycle::new();
    let mut sink = RecordingSink::default();

    // First cycle: burst 0 is the PLAN entry-zero frame; second cycle carries 50/14.
    run_bursts(&mut cycle, &mut ctrl, &mut sink, 10, t0);

    // Very first pair is zero (PLAN entry step 6).
    assert_eq!(sink.kv_log[0], ("inc".into(), "0".into()));
    assert_eq!(sink.kv_log[1], ("hmph".into(), "0".into()));

    // Subsequent cycle carries the commanded speed/incline.
    // 14 half-pct = 0xE, 50 tenths = 500 hundredths = 0x1F4.
    assert!(sink.kv_log.iter().any(|(k, v)| k == "inc" && v == "E"));
    assert!(sink.kv_log.iter().any(|(k, v)| k == "hmph" && v == "1F4"));
}

#[test]
fn emulation_cycle_stops_when_controller_leaves_emulating() {
    let (mut ctrl, _owner, t0) = enter_emulating();
    let mut cycle = EmulationCycle::new();
    let mut sink = RecordingSink::default();

    assert!(cycle.tick(t0, &mut ctrl, &mut sink));
    cycle.on_burst_sent();

    let t1 = t0 + Micros::new(100_000);
    ctrl.emergency_stop("test_stop", t1);
    assert_eq!(ctrl.mode(), SafeMode::Proxy);

    let before = sink.kv_log.len();
    assert!(!cycle.tick(t1, &mut ctrl, &mut sink));
    assert!(!cycle.tick(t1 + Micros::new(100_000), &mut ctrl, &mut sink));
    assert_eq!(sink.kv_log.len(), before);
}

#[test]
fn emulation_cycle_3_hour_safety_timeout_zeros_controller_motion() {
    let (mut ctrl, owner, t0) = enter_emulating();
    assert!(ctrl.command_motion(&owner, tenths(50), half(10), t0));

    let mut cycle = EmulationCycle::new();
    let mut sink = RecordingSink::default();

    // Burst 0 is the entry zero frame; send it so subsequent ticks observe 50/10.
    assert!(cycle.tick(t0, &mut ctrl, &mut sink));
    cycle.on_burst_sent();

    // First post-entry tick observes 50/10 and arms the 3-hour timer at t1.
    let t1 = t0 + Micros::new(100_000);
    assert!(cycle.tick(t1, &mut ctrl, &mut sink));
    cycle.on_burst_sent();
    assert_eq!(ctrl.speed_tenths(), tenths(50));
    assert_eq!(ctrl.incline_half_percent(), half(10));

    // Just before 3 hours of no changes: motion persists.
    assert!(cycle.tick(t1 + EMU_TIMEOUT_US - Micros::new(1), &mut ctrl, &mut sink));
    assert_eq!(ctrl.speed_tenths(), tenths(50));
    assert_eq!(ctrl.incline_half_percent(), half(10));

    // At 3 hours: controller motion is zeroed directly in the same tick.
    assert!(cycle.tick(t1 + EMU_TIMEOUT_US, &mut ctrl, &mut sink));
    assert_eq!(ctrl.speed_tenths(), tenths(0));
    assert_eq!(ctrl.incline_half_percent(), half(0));
    // Still emulating — the timeout zeroes motion, it does not exit emulate.
    assert_eq!(ctrl.mode(), SafeMode::Emulating);
    assert!(has_event(&ctrl, "safety_timeout_zero_motion", 0));
}

#[test]
fn failed_entry_zero_burst_retries_burst_0_and_never_leaks_nonzero_first_frame() {
    let (mut ctrl, owner, t0) = enter_emulating();
    assert!(ctrl.command_motion(&owner, tenths(50), half(10), t0));

    let mut cycle = EmulationCycle::new();
    let mut dropped = RecordingSink::default();

    // First tick records burst 0 (inc:0, hmph:0), but simulated UART TX FAILS
    // so the caller does NOT call `on_burst_sent()`.
    assert!(cycle.tick(t0, &mut ctrl, &mut dropped));
    assert_eq!(dropped.kv_log[0], ("inc".into(), "0".into()));
    assert_eq!(dropped.kv_log[1], ("hmph".into(), "0".into()));

    // Next tick: UART recovers. Because burst 0 never reached the wire, the
    // cycle MUST stay on burst 0 and transmit [inc:0][hmph:0] — NOT advance
    // to burst 1 (amps/err/belt) and later send [hmph:1F4] as the first motion
    // frame on the wire.
    let mut wire = RecordingSink::default();
    let t1 = t0 + Micros::new(100_000);
    assert!(cycle.tick(t1, &mut ctrl, &mut wire));
    cycle.on_burst_sent();

    assert_eq!(wire.kv_log[0], ("inc".into(), "0".into()));
    assert_eq!(wire.kv_log[1], ("hmph".into(), "0".into()));

    // After burst 0 IS confirmed sent, the cycle advances normally and carries
    // owner motion on the next burst 0.
    run_bursts(&mut cycle, &mut ctrl, &mut wire, 5, t1 + Micros::new(100_000));
    assert!(wire.kv_log.iter().any(|(k, v)| k == "hmph" && v == "1F4"));
}

/// Advance from `from` to `to` while keeping console freshness alive (1 s frames)
/// so `SafetyController`'s 1.5 s console-freshness interlock stays satisfied.
fn advance_with_fresh_console(ctrl: &mut SafetyController, from: Micros, to: Micros) {
    let mut t = from;
    while t < to {
        t = Micros::new((t.get() + 1_000_000).min(to.get()));
        ctrl.observe_console_bytes(b"[hmph:0000]", t);
    }
}

#[test]
fn three_hour_timer_rearms_on_speed_or_incline_change() {
    let (mut ctrl, owner, t0) = enter_emulating();
    assert!(ctrl.command_motion(&owner, tenths(30), half(0), t0));

    let mut cycle = EmulationCycle::new();
    let mut sink = RecordingSink::default();

    // Entry zero burst, then first post-entry tick arms timer at t1.
    assert!(cycle.tick(t0, &mut ctrl, &mut sink));
    cycle.on_burst_sent();
    let t1 = t0 + Micros::new(100_000);
    assert!(cycle.tick(t1, &mut ctrl, &mut sink));

    // Halfway to 3 hours, owner changes speed -> timer must re-arm at t_mid.
    let t_mid = t1 + Micros::from_secs(2 * 3600);
    advance_with_fresh_console(&mut ctrl, t1, t_mid);
    assert!(ctrl.command_motion(&owner, tenths(40), half(0), t_mid));
    assert!(cycle.tick(t_mid, &mut ctrl, &mut sink));

    // Past the original 3-hour mark from t1, but only 2 hours since t_mid:
    // motion must still persist.
    let t_after_orig = t1 + EMU_TIMEOUT_US + Micros::from_secs(60);
    assert!(cycle.tick(t_after_orig, &mut ctrl, &mut sink));
    assert_eq!(ctrl.speed_tenths(), tenths(40));

    // 3 hours after t_mid: now it zeroes.
    assert!(cycle.tick(t_mid + EMU_TIMEOUT_US, &mut ctrl, &mut sink));
    assert_eq!(ctrl.speed_tenths(), tenths(0));
}

#[test]
fn three_hour_timeout_fires_on_incline_only_motion() {
    let (mut ctrl, owner, t0) = enter_emulating();
    assert!(ctrl.command_motion(&owner, tenths(0), half(10), t0));

    let mut cycle = EmulationCycle::new();
    let mut sink = RecordingSink::default();

    assert!(cycle.tick(t0, &mut ctrl, &mut sink));
    cycle.on_burst_sent();
    let t1 = t0 + Micros::new(100_000);
    assert!(cycle.tick(t1, &mut ctrl, &mut sink));
    assert_eq!(ctrl.incline_half_percent(), half(10));

    assert!(cycle.tick(t1 + EMU_TIMEOUT_US, &mut ctrl, &mut sink));
    assert_eq!(ctrl.speed_tenths(), tenths(0));
    assert_eq!(ctrl.incline_half_percent(), half(0));
    assert!(has_event(&ctrl, "safety_timeout_zero_motion", 0));
}

#[test]
fn re_commanding_same_speed_after_three_hour_timeout_gets_a_fresh_window() {
    let (mut ctrl, owner, t0) = enter_emulating();
    assert!(ctrl.command_motion(&owner, tenths(50), half(10), t0));

    let mut cycle = EmulationCycle::new();
    let mut sink = RecordingSink::default();

    assert!(cycle.tick(t0, &mut ctrl, &mut sink));
    cycle.on_burst_sent();
    let t1 = t0 + Micros::new(100_000);
    assert!(cycle.tick(t1, &mut ctrl, &mut sink));

    // Fire the 3-hour timeout (with live console throughout).
    let t_to = t1 + EMU_TIMEOUT_US;
    advance_with_fresh_console(&mut ctrl, t1, t_to);
    assert!(cycle.tick(t_to, &mut ctrl, &mut sink));
    assert_eq!(ctrl.speed_tenths(), tenths(0));

    // Owner immediately re-sends the exact same speed (50/10) within 100 ms.
    // Because the timeout reset `prev_*` to 0 and re-armed `last_activity_us`,
    // this new command must survive and get a fresh 3-hour window.
    let t_resume = t_to + Micros::new(50_000);
    assert!(ctrl.command_motion(&owner, tenths(50), half(10), t_resume));
    assert!(cycle.tick(t_resume + Micros::new(50_000), &mut ctrl, &mut sink));
    assert_eq!(ctrl.speed_tenths(), tenths(50));
    assert_eq!(ctrl.incline_half_percent(), half(10));
}

#[test]
fn failed_exit_zero_frame_requeues_until_confirmed_and_does_not_leak_after_stop() {
    let (mut ctrl, owner, t0) = enter_emulating();
    assert!(ctrl.command_motion(&owner, tenths(50), half(0), t0));

    let t1 = t0 + Micros::new(100_000);
    assert!(ctrl.request_normal_exit(&owner, t1));
    assert_eq!(ctrl.mode(), SafeMode::ExitWaitGap);
    assert!(ctrl.exit_zero_frame_owed());

    // Emulate task claims the token, UART TX fails -> requeue keeps the
    // obligation owed so serial_engine cannot open K1 yet, and the next tick
    // can claim it again.
    let proof1 = ctrl.take_exit_zero_frame().expect("owed");
    assert!(ctrl.exit_zero_frame_owed());
    assert!(ctrl.take_exit_zero_frame().is_none());
    ctrl.requeue_exit_zero_frame(proof1);
    assert!(ctrl.exit_zero_frame_owed());

    // Second attempt succeeds -> discharged.
    let proof2 = ctrl.take_exit_zero_frame().expect("requeued");
    ctrl.discharge_exit_zero_frame(proof2);
    assert!(!ctrl.exit_zero_frame_owed());

    // Edge case: if an emergency stop happens while a token is in flight,
    // requeue must be a no-op and never leak an owed frame into Proxy.
    let (mut ctrl2, owner2, t0) = enter_emulating();
    assert!(ctrl2.request_normal_exit(&owner2, t0 + Micros::new(100_000)));
    let proof_aborted = ctrl2.take_exit_zero_frame().expect("owed");
    ctrl2.emergency_stop("abort_mid_tx", t0 + Micros::new(120_000));
    ctrl2.requeue_exit_zero_frame(proof_aborted);
    assert!(!ctrl2.exit_zero_frame_owed());
}
