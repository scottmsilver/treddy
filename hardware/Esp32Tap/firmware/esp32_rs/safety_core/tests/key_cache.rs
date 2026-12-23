//! `KeyCache` tests.

use safety_core::key_cache::KeyCache;
use safety_core::kv::KV_FIELD_SIZE;
use safety_core::mode::{ModeStateMachine, TransitionResult};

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

/// Mirrors the serial engine task's `on_kv` wiring: exchange, then feed
/// prev/new into the mode machine. This is the NORMATIVE console-takeover
/// path — a console button press while emulating must stop emulation.
struct TakeoverHarness {
    cache: KeyCache,
    mode: ModeStateMachine,
}

impl TakeoverHarness {
    fn new() -> Self {
        TakeoverHarness {
            cache: KeyCache::new(),
            mode: ModeStateMachine::new(),
        }
    }
    fn feed(&mut self, key: &str, value: &str) -> TransitionResult {
        let prev = self.cache.exchange(key, value);
        // `prev` is owned, so it stays valid across this call by construction.
        self.mode
            .auto_proxy_on_console_change(key, prev.as_str(), value)
    }
}

#[test]
fn console_takeover_hmph_change_while_emulating_stops_emulation() {
    let mut h = TakeoverHarness::new();

    // Baseline value observed while still in proxy.
    let r = h.feed("hmph", "78");
    assert!(!r.emulate_stopped);

    h.mode.request_emulate(true);
    assert!(h.mode.is_emulating());

    // Same value repeated: not a button press, stay emulating.
    let r = h.feed("hmph", "78");
    assert!(!r.emulate_stopped);
    assert!(h.mode.is_emulating());

    // Value change: console button press — emulation must stop.
    let r = h.feed("hmph", "A0");
    assert!(r.emulate_stopped);
    assert!(!h.mode.is_emulating());
}

#[test]
fn console_takeover_inc_change_while_emulating_stops_emulation() {
    let mut h = TakeoverHarness::new();
    let _ = h.feed("inc", "A");
    h.mode.request_emulate(true);
    assert!(h.mode.is_emulating());

    let r = h.feed("inc", "B");
    assert!(r.emulate_stopped);
    assert!(!h.mode.is_emulating());
}

#[test]
fn console_takeover_first_ever_value_while_emulating_does_not_trigger() {
    let mut h = TakeoverHarness::new();
    h.mode.request_emulate(true);
    assert!(h.mode.is_emulating());

    // No previous value cached: an empty old_val is "first value", not a change.
    let r = h.feed("hmph", "78");
    assert!(!r.emulate_stopped);
    assert!(h.mode.is_emulating());

    // Untracked key changes never trigger either.
    let r = h.feed("belt", "1");
    assert!(!r.emulate_stopped);
    assert!(h.mode.is_emulating());
}

// `PrevValue` must stay valid after the cache is mutated: take one, mutate the
// cache twice more, and only then use it in the safety-relevant
// `auto_proxy_on_console_change` call.
#[test]
fn key_cache_prev_value_survives_auto_proxy() {
    let mut cache = KeyCache::new();
    let mut mode = ModeStateMachine::new();

    let _ = cache.exchange("hmph", "78");
    let prev = cache.exchange("hmph", "A0"); // prev == "78"

    // Mutate the cache repeatedly AFTER capturing `prev`.
    let _ = cache.exchange("hmph", "FF");
    let _ = cache.exchange("inc", "1E");
    let _ = cache.exchange("hmph", "00");

    assert_eq!(prev, *"78", "PrevValue is owned; later writes cannot touch it");

    mode.request_emulate(true);
    let r = mode.auto_proxy_on_console_change("hmph", prev.as_str(), "A0");
    assert!(r.emulate_stopped);
    assert!(!mode.is_emulating());
}
