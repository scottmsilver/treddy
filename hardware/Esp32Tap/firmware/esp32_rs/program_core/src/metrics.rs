//! Session metrics: distance, calories and the lifecycle rules around them
//! (Pi-parity plan v2, WP-B).
//!
//! The arithmetic of `python/workout_session.py::WorkoutSession.tick`, ported
//! to integers so it is reproducible and float-free, and kept HERE rather than
//! in the firmware crate so it can be host-tested against the Pi's own numbers
//! (`tests` below carry values computed by running `WorkoutSession`).
//! `no_std` and forbid-unsafe like the rest of this crate.
//!
//! Every accumulator is an integer in a fine unit and the division happens
//! once, at write time. Time comes in as a MEASURED `dt_ms`, as it does on the
//! Pi (`now - last_tick`), not as "one tick happened": the recorder task is a
//! 1 s loop with a flash write inside it, and a loop iteration is not a
//! second.

use crate::record::{EndReason, Run};

/// The four numbers a run carries, accumulated in integer units.
#[derive(Default, Clone, Copy, Debug)]
pub struct Metrics {
    /// Milliseconds of un-paused session time.
    elapsed_ms: u64,
    /// Sum of `speed_tenths * dt_ms`. Miles x 1000 = sum / 36_000.
    speed_acc: u64,
    /// Sum of `speed_tenths * incline_half * dt_ms`. Feet x 10 = sum * 11 / 1_500_000.
    vert_acc: u64,
    /// Sum of `vo2_micro * weight_grams * dt_ms`. kcal x 10 = sum / 1.2e15.
    cal_acc: u128,
}

impl Metrics {
    pub const fn new() -> Metrics {
        Metrics {
            elapsed_ms: 0,
            speed_acc: 0,
            vert_acc: 0,
            cal_acc: 0,
        }
    }

    pub fn elapsed_s(&self) -> u32 {
        (self.elapsed_ms / 1000).min(u32::MAX as u64) as u32
    }

    /// Accumulate `dt_ms` of wall time, porting `WorkoutSession.tick`.
    ///
    /// A PAUSED session accumulates nothing (the Pi returns before touching
    /// anything). Elapsed otherwise runs whether or not the belt moves, so a
    /// run held at zero is still one running session.
    ///
    /// ACSM metabolic equations, in milli-units so nothing is a float:
    ///   walking (< 4.5 mph): VO2 = 3.5 + 0.1*S + 1.8*S*G
    ///   running (>= 4.5):    VO2 = 3.5 + 0.2*S + 0.9*S*G
    /// with S the speed in m/min and G the fractional grade. `S_milli` is
    /// `speed_mph * 26.8224 * 1000` and `G_milli` is `incline_half / 200 *
    /// 1000`, which is exact.
    pub fn tick(
        &mut self,
        dt_ms: u32,
        paused: bool,
        speed_tenths: i32,
        incline_half: i32,
        weight_grams: u64,
    ) {
        if paused {
            return;
        }
        let dt = dt_ms as u64;
        self.elapsed_ms = self.elapsed_ms.saturating_add(dt);
        if speed_tenths <= 0 {
            return;
        }
        let st = speed_tenths as u64;
        let ih = incline_half.max(0) as u64;
        // SATURATING, not wrapping: a wrapped accumulator reports a nonsense
        // run, and a debug-build overflow panic here is a reboot.
        self.speed_acc = self.speed_acc.saturating_add(st.saturating_mul(dt));
        self.vert_acc = self
            .vert_acc
            .saturating_add(st.saturating_mul(ih).saturating_mul(dt));

        // S in m/min x 100_000: 26.8224 m/min per mph, and `speed_tenths` is
        // mph x 10, so the exact factor is 26.8224 * 10_000 = 268_224. (Using
        // 26.82 here instead is a 0.08% calorie error.)
        let s_e5 = st.saturating_mul(268_224);
        let g_milli = ih.saturating_mul(5); // fractional grade x 1000
        // VO2 in micro-units (mL/kg/min x 10^6):
        //   walking: 3.5 + 0.1*S + 1.8*S*G    running: 3.5 + 0.2*S + 0.9*S*G
        // 0.1*S x 10^6 is exactly `s_e5`; 1.8*S*G x 10^6 is 18*S_e5*G_milli
        // / 1000 (gap 11: the divisor was 10^6 too large, which made the
        // incline term ~1000x low).
        let sg = s_e5.saturating_mul(g_milli);
        let vo2_micro = if speed_tenths < 45 {
            3_500_000u64
                .saturating_add(s_e5)
                .saturating_add(sg.saturating_mul(18) / 1000)
        } else {
            3_500_000u64
                .saturating_add(s_e5.saturating_mul(2))
                .saturating_add(sg.saturating_mul(9) / 1000)
        };
        // u128: micro-units x grams x ms overflows u64 inside a 3 h run.
        self.cal_acc = self
            .cal_acc
            .saturating_add(
                (vo2_micro as u128)
                    .saturating_mul(weight_grams as u128)
                    .saturating_mul(dt as u128),
            );
    }

    pub fn distance_milli(&self) -> u32 {
        (self.speed_acc / 36_000).min(u32::MAX as u64) as u32
    }

    pub fn vert_feet_tenths(&self) -> u32 {
        (self.vert_acc.saturating_mul(11) / 1_500_000).min(u32::MAX as u64) as u32
    }

    pub fn calories_tenths(&self) -> u32 {
        (self.cal_acc / 1_200_000_000_000_000).min(u32::MAX as u128) as u32
    }

    pub fn write_into(&self, r: &mut Run) {
        r.elapsed_s = self.elapsed_s();
        r.distance_milli = self.distance_milli();
        r.vert_feet_tenths = self.vert_feet_tenths();
        r.calories_tenths = self.calories_tenths();
    }
}

/// Is there a session right now?
///
/// A belt that is moving, or a program that is running. `running` stays true
/// across a user pause and across a hold at zero (a lost owner), so both are
/// ONE session, as the Pi's `WorkoutSession` has it: the session ends when the
/// program is stopped or finishes, not when the belt happens to be at zero.
pub const fn session_live(moving: bool, running: bool) -> bool {
    moving || running
}

/// The event text the safety controller records when the OWNER hands the belt
/// back on purpose: a Stop, the end of a program, a pause that releases it
/// (`lose_owner("owner_disconnect")` while emulating). It is a CRITICAL record
/// like the emergencies are, so the count alone cannot tell the two apart; the
/// text can. Anything else the controller records as critical (`emergency:*`,
/// `hold_zero:lease_expired`, `entry_abort:*`, `proxy_feedback_invalid`,
/// `fault_cleared`) is the safety side acting.
pub fn is_owner_release(critical_text: &str) -> bool {
    critical_text == "hold_zero:owner_disconnect"
}

/// Did the SAFETY side, rather than the user, cut the belt this tick?
///
/// The Pi ends a session `disconnect` when its client goes away. This device's
/// equivalent is the owner going away under a moving belt: a latched fault,
/// stale console, emergency stop or lease loss. `safety_recorded` is whether
/// the controller recorded a critical event this tick that is NOT an
/// [`is_owner_release`]; with the belt dropping to zero, that is a cut.
///
/// Neither the critical-event COUNT nor the user-stop count can be the test:
/// QEMU showed a plain Stop moves the critical count (`hold_zero:
/// owner_disconnect`) and a stale console under a program moves the stop
/// count (the program releases the belt in the same window).
pub const fn safety_cut(
    prev_speed_tenths: i32,
    speed_tenths: i32,
    safety_recorded: bool,
    fault_latched: bool,
) -> bool {
    fault_latched || (safety_recorded && prev_speed_tenths > 0 && speed_tenths <= 0)
}

/// The end reason of a session that just stopped being live.
pub const fn end_reason(completed: bool, cut_by_safety: bool) -> EndReason {
    if completed {
        EndReason::ProgramComplete
    } else if cut_by_safety {
        EndReason::Disconnect
    } else {
        EndReason::UserStop
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Run `secs` one-second ticks, as the recorder does when nothing stalls.
    fn run(speed_tenths: i32, incline_half: i32, grams: u64, secs: u32) -> Metrics {
        let mut m = Metrics::new();
        for _ in 0..secs {
            m.tick(1000, false, speed_tenths, incline_half, grams);
        }
        m
    }

    fn near(got: u32, want: f64, scale: f64, tol: f64, what: &str) {
        let g = got as f64 / scale;
        assert!(
            (g - want).abs() <= tol,
            "{what}: firmware {g} vs workout_session.py {want} (tol {tol})"
        );
    }

    /// Values from running `python/workout_session.py::WorkoutSession` with a
    /// stepped monotonic clock: (speed_tenths, incline_half, grams, secs,
    /// elapsed, miles, vert_feet, kcal). Firmware floors where Python rounds,
    /// so distance is within 0.001, vert 0.1 and kcal 0.1.
    const PI: &[(i32, i32, u64, u32, f64, f64, f64, f64)] = &[
        (30, 0, 70_000, 600, 600.0, 0.5, 0.0, 40.414),
        (30, 10, 70_000, 600, 600.0, 0.5, 132.0, 65.761),
        (60, 20, 80_000, 1800, 1800.0, 3.0, 1584.0, 602.052),
        (44, 30, 70_000, 60, 60.0, 0.073333, 58.08, 16.508),
        (45, 15, 62_000, 300, 300.0, 0.375, 148.5, 55.471),
        (12, 1, 90_000, 3600, 3600.0, 1.2, 31.68, 189.226),
        (120, 30, 100_000, 60, 60.0, 0.2, 158.4, 55.663),
    ];

    #[test]
    fn matches_the_pi_workout_session_values() {
        for &(st, ih, g, secs, el, mi, vf, kc) in PI {
            let m = run(st, ih, g, secs);
            let tag = format!("({st},{ih},{g},{secs})");
            assert_eq!(m.elapsed_s() as f64, el, "{tag} elapsed");
            near(m.distance_milli(), mi, 1000.0, 0.0011, &format!("{tag} miles"));
            near(m.vert_feet_tenths(), vf, 10.0, 0.11, &format!("{tag} vert"));
            near(m.calories_tenths(), kc, 10.0, 0.11, &format!("{tag} kcal"));
        }
    }

    #[test]
    fn the_incline_term_of_the_calorie_burn_is_not_a_thousand_times_low() {
        // 3 mph, 70 kg, 10 minutes: flat 40.4 kcal, at 5% grade 65.8 kcal.
        let flat = run(30, 0, 70_000, 600).calories_tenths();
        let hill = run(30, 10, 70_000, 600).calories_tenths();
        assert!(hill > flat + 200, "a 5% grade added only {} tenths", hill - flat);
    }

    #[test]
    fn time_is_the_measured_dt_not_the_number_of_ticks() {
        // One 2.5 s tick equals five 0.5 s ticks of distance.
        let mut a = Metrics::new();
        a.tick(2500, false, 60, 0, 70_000);
        let mut b = Metrics::new();
        for _ in 0..5 {
            b.tick(500, false, 60, 0, 70_000);
        }
        assert_eq!(a.elapsed_s(), 2);
        assert_eq!(a.distance_milli(), b.distance_milli());
        assert_eq!(a.calories_tenths(), b.calories_tenths());
        // A stalled loop (3 s between ticks at 6 mph) is 0.005 mi.
        let mut c = Metrics::new();
        c.tick(3000, false, 60, 0, 70_000);
        assert_eq!(c.distance_milli(), 5);
    }

    #[test]
    fn a_paused_session_accumulates_nothing_and_a_held_belt_only_elapsed() {
        let mut m = Metrics::new();
        m.tick(1000, true, 30, 4, 70_000);
        assert_eq!((m.elapsed_s(), m.distance_milli()), (0, 0));
        m.tick(1000, false, 0, 0, 70_000);
        assert_eq!(
            (m.elapsed_s(), m.distance_milli(), m.calories_tenths()),
            (1, 0, 0)
        );
    }

    #[test]
    fn extremes_saturate_instead_of_wrapping() {
        let mut m = Metrics::new();
        m.tick(u32::MAX, false, i32::MAX, i32::MAX, u64::MAX);
        let _ = (m.distance_milli(), m.vert_feet_tenths(), m.calories_tenths());
    }

    #[test]
    fn a_held_or_paused_run_is_one_session() {
        assert!(session_live(false, true));
        assert!(session_live(true, false));
        assert!(!session_live(false, false));
    }

    #[test]
    fn only_the_owner_release_text_is_not_a_safety_event() {
        assert!(is_owner_release("hold_zero:owner_disconnect"));
        for t in [
            "emergency:console_stale",
            "emergency:owner_disconnect",
            "hold_zero:lease_expired",
            "entry_abort:no_gap",
            "proxy_feedback_invalid",
            "fault_cleared",
        ] {
            assert!(!is_owner_release(t), "{t}");
        }
    }

    #[test]
    fn end_reason_maps_safety_cuts_to_disconnect() {
        assert_eq!(end_reason(true, true), EndReason::ProgramComplete);
        assert_eq!(end_reason(false, true), EndReason::Disconnect);
        assert_eq!(end_reason(false, false), EndReason::UserStop);
        // An owner loss cutting a moving belt. The stop count moving in the
        // same window (the program releasing the belt) is not an input.
        assert!(safety_cut(30, 0, true, false));
        // A plain user Stop records no critical event: not a cut.
        assert!(!safety_cut(30, 0, false, false));
        // A latched fault is a cut even with the belt already at zero.
        assert!(safety_cut(0, 0, false, true));
        // A critical event that did not stop a moving belt is not one.
        assert!(!safety_cut(30, 30, true, false));
    }
}
