//! Pure host tests for FTMS peripheral advertising retry/backoff
//! (bd precor-9_3x-qwzb).

use ble_core::backoff::{AdvRetry, LADDER, MAX_WAIT_SECS};

#[test]
fn failed_adv_start_is_retried_on_bounded_backoff_ladder_and_recovers() {
    let mut r = AdvRetry::new();
    assert!(!r.is_pending());
    assert!(!r.tick(), "idle state never triggers a spurious retry");

    // Initial failure arms retry #1 in 1 s and logs it.
    let f1 = r.on_failure();
    assert!(r.is_pending());
    assert_eq!(f1.retry_in_secs, LADDER[0]);
    assert_eq!(f1.failures, 1);
    assert!(f1.should_log);

    // Next 1 Hz tick fires retry #1 immediately (1 s after failure #1).
    assert!(r.tick());

    // Measure gaps across subsequent consecutive failures through the 30 s cap.
    let expected_waits = [2u32, 4, 8, 16, 30, 30, 30];
    for (idx, &want_wait) in expected_waits.iter().enumerate() {
        let f = r.on_failure();
        assert_eq!(f.retry_in_secs, want_wait, "failure {}", idx + 2);
        assert_eq!(f.failures, (idx + 2) as u32);
        // Wait want_wait - 1 idle ticks without firing, then fire on want_wait.
        for t in 1..want_wait {
            assert!(!r.tick(), "fired early at tick {t}/{want_wait}");
        }
        assert!(r.tick(), "did not fire at tick {want_wait}");
    }
    assert_eq!(*LADDER.last().unwrap(), MAX_WAIT_SECS);

    // Recovery reports prior failures and stops all further retries.
    let prior = r.on_success();
    assert_eq!(prior, 1 + expected_waits.len() as u32);
    assert!(!r.is_pending());
    assert_eq!(r.failures(), 0);
    for _ in 0..40 {
        assert!(!r.tick());
    }
}

#[test]
fn clear_cancels_pending_retry_and_restarts_ladder_from_one_second() {
    let mut r = AdvRetry::new();
    for _ in 0..6 {
        r.on_failure();
    }
    assert!(r.is_pending());

    // Connecting a peer (or controller reset) clears retry state completely.
    r.clear();
    assert!(!r.is_pending());
    assert_eq!(r.failures(), 0);
    assert!(!r.tick());

    // A later disconnect failure starts fresh at 1 s, not 30 s.
    let f = r.on_failure();
    assert_eq!(f.retry_in_secs, 1);
    assert_eq!(f.failures, 1);
    assert!(f.should_log);
}

#[test]
fn failure_logging_is_rate_limited_to_powers_of_two_and_bounded() {
    let mut r = AdvRetry::new();
    let mut logged = Vec::new();
    for n in 1..=200u32 {
        let f = r.on_failure();
        if f.should_log {
            logged.push(n);
        }
    }
    assert_eq!(logged, vec![1, 2, 4, 8, 16, 32, 64, 128]);
}

#[test]
fn bits_round_trip_through_u32_with_zero_as_idle() {
    let idle = AdvRetry::new();
    assert_eq!(idle.to_bits(), 0);
    assert_eq!(AdvRetry::from_bits(0), idle);

    let mut r = AdvRetry::new();
    for _ in 0..10 {
        r.on_failure();
        let bits = r.to_bits();
        assert_ne!(bits, 0);
        assert_eq!(AdvRetry::from_bits(bits), r);
        r.tick();
        assert_eq!(AdvRetry::from_bits(r.to_bits()), r);
    }
    r.on_success();
    assert_eq!(r.to_bits(), 0);
}

#[test]
fn due_tick_bits_are_disjoint_from_idle_and_fresh_failure_bits() {
    // Prevents ABA in ftms::start_advertising's compare_exchange(before, 0):
    // a due tick snapshot (`remaining == 0, pending == true`) can never match
    // idle (`0`) or a fresh `on_failure()` (`remaining >= 1, pending == true`).
    let mut r = AdvRetry::new();
    r.on_failure();
    assert!(r.tick());
    let due_bits = r.to_bits();
    assert_ne!(due_bits, 0);

    let mut fresh = AdvRetry::new();
    for _ in 0..10 {
        fresh.on_failure();
        assert_ne!(fresh.to_bits(), due_bits);
    }
}
