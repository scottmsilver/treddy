//! Fixed-rate periodic cadence and WDT-safe sleep slicing.
//!
//! Pure arithmetic, `#![no_std]`, `#![forbid(unsafe_code)]`, host-tested.
//!
//! `tasks::interval_executor` (and the deleted `net::session`, whose measurement is quoted below) run 1 Hz loops under a
//! 2 s task watchdog (`CONFIG_ESP_TASK_WDT_TIMEOUT_S = 2`). Relative
//! `delay_ms(1000)` after tick work drifts longer on every tick (measured on
//! Board 1: `+1.6 ms/tick` in `interval_executor`, `+18.4 ms/tick` in `session`,
//! plus `200-400 ms` on every 30 s LittleFS checkpoint). Tracking a fixed
//! monotonic grid absorbs tick work into the remaining sleep and keeps
//! `session` phase-locked strictly after `interval_executor`, while capping
//! each sleep slice to `<= 500 ms` so the WDT is always fed with full headroom.

use safety_core::units::Micros;

/// First grid deadline strictly after `now`, aligned to
/// `k * period_us + phase_offset_us`.
pub fn initial_deadline(now: Micros, period_us: i64, phase_offset_us: i64) -> Micros {
    debug_assert!(period_us > 0);
    debug_assert!(phase_offset_us >= 0 && phase_offset_us < period_us);
    let shifted = now.get().saturating_sub(phase_offset_us);
    let k = shifted.div_euclid(period_us).saturating_add(1);
    Micros::new(k.saturating_mul(period_us).saturating_add(phase_offset_us))
}

/// Advance a fixed-rate periodic deadline without cumulative drift.
///
/// * On a normal or moderately busy tick (`prev + period_us > now`), returns
///   `prev + period_us`, absorbing tick work (such as a 200-400 ms flash
///   checkpoint) into the remaining sleep instead of stretching the period.
/// * On an overrun (`prev + period_us <= now`), skips forward in whole
///   multiples of `period_us` to the first grid point strictly after `now`,
///   preserving phase alignment without ever bursting zero-sleep catch-up ticks.
pub fn next_deadline(prev: Micros, now: Micros, period_us: i64) -> Micros {
    debug_assert!(period_us > 0);
    let candidate = prev.get().saturating_add(period_us);
    if candidate > now.get() {
        Micros::new(candidate)
    } else {
        let behind = now.get().saturating_sub(candidate);
        let skips = (behind / period_us).saturating_add(1);
        Micros::new(candidate.saturating_add(skips.saturating_mul(period_us)))
    }
}

/// Next WDT-safe sleep slice in milliseconds to reach `deadline`, or `None`
/// once `now >= deadline`.
///
/// Rounds sub-millisecond remainders up to `1 ms` so `delay_ms` never receives
/// `0` (`vTaskDelay(0)` busy spin) or `< 1 tick` (`esp_rom_delay_us` busy
/// wait), and caps each slice to `max_slice_ms`.
pub fn sleep_slice_ms(now: Micros, deadline: Micros, max_slice_ms: u32) -> Option<u32> {
    debug_assert!(max_slice_ms > 0);
    let remaining_us = deadline.get().saturating_sub(now.get());
    if remaining_us <= 0 {
        return None;
    }
    let remaining_ms = (remaining_us.saturating_add(999) / 1000).min(u32::MAX as i64) as u32;
    Some(remaining_ms.min(max_slice_ms).max(1))
}

#[cfg(test)]
mod tests {
    use super::*;

    const SEC: i64 = 1_000_000;

    #[test]
    fn fixed_cadence_has_zero_drift_across_busy_and_checkpoint_ticks() {
        let mut last = Micros::new(initial_deadline(Micros::new(550_000), SEC, 0).get() - SEC);
        assert_eq!(last.get(), 0);

        let mut now = Micros::new(550_000);
        let mut ticks = Vec::new();
        for i in 0..60 {
            let deadline = next_deadline(last, now, SEC);
            while let Some(ms) = sleep_slice_ms(now, deadline, 500) {
                assert!((1..=500).contains(&ms));
                now = Micros::new(now.get() + ms as i64 * 1000);
            }
            last = deadline;
            ticks.push(now.get());
            // Normal tick: 18 ms work; every 30th tick: 350 ms flash checkpoint.
            let work_us = if i % 30 == 29 { 350_000 } else { 18_000 };
            now = Micros::new(now.get() + work_us);
        }

        // Exact 1.000 Hz over 60 ticks despite 18 ms normal work and 350 ms checkpoints.
        assert_eq!(ticks[0], 1_000_000);
        assert_eq!(ticks[59], 60_000_000);
        for w in ticks.windows(2) {
            assert_eq!(w[1] - w[0], SEC);
        }
    }

    #[test]
    fn overrun_skips_whole_periods_without_zero_sleep_catchup_burst() {
        let prev = Micros::new(10_050_000);
        // 1,250 ms stall past prev: next grid point strictly after 11.300 s is 12.050 s.
        let next = next_deadline(prev, Micros::new(11_300_000), SEC);
        assert_eq!(next.get(), 12_050_000);
        assert_eq!(sleep_slice_ms(Micros::new(11_300_000), next, 500), Some(500));

        // Exact boundary equality also advances a full period (never 0 ms).
        let exact = next_deadline(prev, Micros::new(11_050_000), SEC);
        assert_eq!(exact.get(), 12_050_000);
    }

    #[test]
    fn sub_millisecond_remainder_rounds_up_to_one_ms_never_zero() {
        let deadline = Micros::new(2_000_000);
        assert_eq!(sleep_slice_ms(Micros::new(1_999_750), deadline, 500), Some(1));
        assert_eq!(sleep_slice_ms(Micros::new(2_000_000), deadline, 500), None);
        assert_eq!(sleep_slice_ms(Micros::new(2_000_001), deadline, 500), None);
    }

    #[test]
    fn session_phase_offset_stays_strictly_after_executor_on_shared_grid() {
        let boot_exec = Micros::new(550_000);
        let boot_sess = Micros::new(1_540_000);
        let d_exec = initial_deadline(boot_exec, SEC, 0);
        let d_sess = initial_deadline(boot_sess, SEC, 50_000);
        assert_eq!(d_exec.get(), 1_000_000);
        assert_eq!(d_sess.get(), 2_050_000);
        assert_eq!((d_sess.get() - d_exec.get()).rem_euclid(SEC), 50_000);

        // Even if session starts just before the 50 ms phase mark, it lands on
        // the current second's +50 ms slot rather than skipping a whole second.
        assert_eq!(initial_deadline(Micros::new(2_010_000), SEC, 50_000).get(), 2_050_000);
        assert_eq!(initial_deadline(Micros::new(2_050_000), SEC, 50_000).get(), 3_050_000);
    }

    #[test]
    fn extreme_i64_boundaries_saturate_without_overflow_panic() {
        assert_eq!(
            sleep_slice_ms(Micros::ZERO, Micros::new(i64::MAX), 500),
            Some(500)
        );
        assert_eq!(
            sleep_slice_ms(Micros::new(i64::MIN), Micros::new(i64::MAX), 500),
            Some(500)
        );
        assert_eq!(
            sleep_slice_ms(Micros::new(i64::MAX), Micros::new(i64::MIN), 500),
            None
        );
        let d = next_deadline(Micros::new(i64::MIN), Micros::new(i64::MAX), SEC);
        assert!(d.get() >= 0);
        assert_eq!(
            next_deadline(Micros::new(i64::MAX), Micros::new(i64::MAX), SEC).get(),
            i64::MAX
        );
    }
}
