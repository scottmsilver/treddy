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
