//! `KeyCache` and `console_value_changed` tests.

mod common;

use common::*;
use safety_core::key_cache::KeyCache;
use safety_core::kv::{console_value_changed, KV_FIELD_SIZE};
use safety_core::safety::controller::{SafeMode, SafetyController, Transport};
use safety_core::units::{Micros, NcHigh, NoHigh, TreadOk};

#[test]
fn first_sighting_of_a_tracked_key_returns_empty_and_stores_it() {
    let mut cache = KeyCache::new();

    let prev = cache.exchange("hmph", "78");
    assert!(prev.is_empty());

    let prev = cache.exchange("hmph", "78");
    assert_eq!(prev, *"78");
}

#[test]
fn exchange_returns_the_previous_value_in_the_caller_s_buffer() {
    let mut cache = KeyCache::new();

    let _ = cache.exchange("hmph", "78");
    let prev = cache.exchange("hmph", "A0");
    assert_eq!(prev, *"78");

    let prev = cache.exchange("hmph", "B4");
    assert_eq!(prev, *"A0");
}

#[test]
fn hmph_and_inc_are_tracked_independently() {
    let mut cache = KeyCache::new();

    let _ = cache.exchange("hmph", "78");
    let _ = cache.exchange("inc", "A");

    assert_eq!(cache.exchange("hmph", "78"), *"78");
    assert_eq!(cache.exchange("inc", "1E"), *"A");
    assert_eq!(cache.exchange("inc", "1E"), *"1E");
}

#[test]
fn untracked_keys_return_empty_and_do_not_disturb_the_cache() {
    let mut cache = KeyCache::new();

    let _ = cache.exchange("hmph", "78");
    assert!(cache.exchange("belt", "1").is_empty());
    assert!(cache.exchange("loop", "5550").is_empty());
    assert!(cache.exchange("", "").is_empty());
    // hmph is untouched by the untracked exchanges above.
    assert_eq!(cache.exchange("hmph", "79"), *"78");
}

#[test]
fn oversized_values_are_truncated_to_kv_field_size_1() {
    let mut cache = KeyCache::new();

    let big = "X".repeat(200);
    let _ = cache.exchange("hmph", &big);
    let prev = cache.exchange("hmph", "0");
    assert_eq!(prev.len(), KV_FIELD_SIZE - 1);
    assert_eq!(prev.as_str(), "X".repeat(KV_FIELD_SIZE - 1));
}

#[test]
fn console_value_changed_predicate_rules() {
    assert!(console_value_changed("hmph", "78", "96"));
    assert!(console_value_changed("inc", "5", "7"));
    assert!(!console_value_changed("hmph", "78", "78"));
    assert!(!console_value_changed("hmph", "", "78"));
    assert!(!console_value_changed("belt", "0", "1"));
}

/// Mirrors `serial_engine::drain_console`'s wiring: exchange, then feed
/// `console_value_changed` into `SafetyController::console_takeover`.
struct TakeoverHarness {
    cache: KeyCache,
    ctrl: SafetyController,
    now: Micros,
}

impl TakeoverHarness {
    fn new() -> Self {
        TakeoverHarness {
            cache: KeyCache::new(),
            ctrl: SafetyController::new(),
            now: Micros::new(100_000),
        }
    }

    fn enter_emulating(&mut self) {
        let owner = identity(Transport::Executor, 1, 1);
        self.ctrl.set_tread_ok(TreadOk(true), self.now);
        self.ctrl
            .observe_relay_feedback(NcHigh(false), NoHigh(true), self.now);
        self.ctrl.observe_console_bytes(b"[hmph:0000]", self.now);
        assert!(self.ctrl.connect(&owner));
        assert!(self.ctrl.acquire(&owner, self.now));
        assert!(self.ctrl.request_emulate(&owner, self.now, true));
        self.now = self.now + Micros::new(25_000);
        assert!(self.ctrl.observe_interframe_gap(self.now));
        self.now = self.now + Micros::new(1_000);
        self.ctrl
            .observe_relay_feedback(NcHigh(true), NoHigh(false), self.now);
        self.now = self.now + Micros::new(1_500);
        self.ctrl
            .observe_relay_feedback(NcHigh(true), NoHigh(false), self.now);
        assert_eq!(self.ctrl.mode(), SafeMode::Emulating);
    }

    fn feed(&mut self, key: &str, value: &str) -> bool {
        let prev = self.cache.exchange(key, value);
        console_value_changed(key, prev.as_str(), value) && self.ctrl.console_takeover(self.now)
    }
}

#[test]
fn console_takeover_hmph_change_while_emulating_stops_emulation() {
    let mut h = TakeoverHarness::new();

    // Baseline value observed while still in proxy.
    assert!(!h.feed("hmph", "78"));

    h.enter_emulating();

    // Same value repeated: not a button press, stay emulating.
    assert!(!h.feed("hmph", "78"));
    assert_eq!(h.ctrl.mode(), SafeMode::Emulating);

    // Value change: console button press — emulation must stop.
    assert!(h.feed("hmph", "A0"));
    assert_eq!(h.ctrl.mode(), SafeMode::Proxy);
}

#[test]
fn console_takeover_inc_change_while_emulating_stops_emulation() {
    let mut h = TakeoverHarness::new();
    assert!(!h.feed("inc", "A"));
    h.enter_emulating();

    assert!(h.feed("inc", "B"));
    assert_eq!(h.ctrl.mode(), SafeMode::Proxy);
}

#[test]
fn console_takeover_first_ever_value_while_emulating_does_not_trigger() {
    let mut h = TakeoverHarness::new();
    h.enter_emulating();

    // No previous value cached: an empty old_val is "first value", not a change.
    assert!(!h.feed("hmph", "78"));
    assert_eq!(h.ctrl.mode(), SafeMode::Emulating);

    // Untracked key changes never trigger either.
    assert!(!h.feed("belt", "1"));
    assert_eq!(h.ctrl.mode(), SafeMode::Emulating);
}

// `PrevValue` must stay valid after the cache is mutated: take one, mutate the
// cache twice more, and only then use it in `console_value_changed`.
#[test]
fn key_cache_prev_value_survives_subsequent_exchanges() {
    let mut cache = KeyCache::new();

    let _ = cache.exchange("hmph", "78");
    let prev = cache.exchange("hmph", "A0"); // prev == "78"

    // Mutate the cache repeatedly AFTER capturing `prev`.
    let _ = cache.exchange("hmph", "FF");
    let _ = cache.exchange("inc", "1E");
    let _ = cache.exchange("hmph", "00");

    assert_eq!(prev, *"78", "PrevValue is owned; later writes cannot touch it");
    assert!(console_value_changed("hmph", prev.as_str(), "A0"));
}
