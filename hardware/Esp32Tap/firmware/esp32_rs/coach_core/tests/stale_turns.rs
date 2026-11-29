//! A coach turn is a DEFERRED command, and a deferred command can go stale.
//!
//! `POST /api/chat` accepts a message and answers 202; the model's reply is
//! applied seconds later (up to `TURN_BUDGET`, 45 s) on the coach task. If the
//! user pressed Stop, or took the belt at the console, in between, then a
//! `set_speed` from that reply is a request made BEFORE the most recent and
//! most authoritative thing the user did. Applying it restarted the belt (sweep
//! M2). These tests pin which actions such a stale turn may still apply.
//!
//! The epoch itself (what bumps it, and where it is compared under the safety
//! lock) is the firmware's: `esp32tap/src/control.rs::stop_epoch`. This crate
//! only owns the classification, so it is generic over the epoch type.

use coach_core::stale::{refuse_if_stale, STALE_REASON};
use coach_core::tool::Action;
use safety_core::units::{InclineHalfPct, SpeedTenths};
use safety_core::FixedStr;

/// Every `Action` variant, so a new one cannot be added without this file
/// having an opinion about it (the match below is exhaustive).
fn every_action() -> Vec<Action> {
    let all = vec![
        Action::SetSpeed(SpeedTenths::new(60)),
        Action::SetSpeed(SpeedTenths::ZERO),
        Action::SetIncline(InclineHalfPct::new(4)),
        Action::StartWorkout,
        Action::StopTreadmill,
        Action::PauseProgram,
        Action::ResumeProgram,
        Action::SkipInterval,
        Action::ExtendInterval(60),
        Action::GenerateWorkout(FixedStr::from_str_truncating("hills")),
        Action::LoadWorkout {
            id: FixedStr::from_str_truncating("w"),
            start: true,
        },
        Action::LoadWorkout {
            id: FixedStr::from_str_truncating("w"),
            start: false,
        },
    ];
    for a in &all {
        // Exhaustiveness tripwire: adding a variant fails to compile here.
        match a {
            Action::SetSpeed(_)
            | Action::SetIncline(_)
            | Action::StartWorkout
            | Action::StopTreadmill
            | Action::PauseProgram
            | Action::ResumeProgram
            | Action::SkipInterval
            | Action::ExtendInterval(_)
            | Action::GenerateWorkout(_)
            | Action::LoadWorkout { .. } => {}
        }
    }
    all
}

#[test]
fn a_turn_whose_epoch_is_unchanged_is_never_refused() {
    for a in every_action() {
        assert_eq!(refuse_if_stale(&a, &7u64, &7u64), None, "{a:?}");
    }
}

#[test]
fn every_action_that_can_move_the_belt_is_dropped_when_the_epoch_moved() {
    // The M2 trigger, one action at a time: accepted under epoch 7, a Stop or
    // a console takeover bumped it to 8 before the reply landed.
    for a in [
        Action::SetSpeed(SpeedTenths::new(60)),
        Action::SetIncline(InclineHalfPct::new(4)),
        Action::StartWorkout,
        // A Resume after a takeover cleared the sticky executor inhibit.
        Action::ResumeProgram,
        // Moves the belt to the next interval's speed.
        Action::SkipInterval,
        // Loads AND starts: a Start by another name.
        Action::LoadWorkout {
            id: FixedStr::from_str_truncating("w"),
            start: true,
        },
    ] {
        assert_eq!(
            refuse_if_stale(&a, &7u64, &8u64),
            Some(STALE_REASON),
            "{a:?}"
        );
    }
}

#[test]
fn a_stale_zero_speed_is_still_dropped() {
    // `set_speed 0` from PROXY mints a lease and auto-enters emulate — a relay
    // transfer the user did not ask for after their Stop. It is not "safe
    // because it is zero"; the Stop already zeroed the belt.
    let a = Action::SetSpeed(SpeedTenths::ZERO);
    assert_eq!(refuse_if_stale(&a, &1u64, &2u64), Some(STALE_REASON));
}

#[test]
fn stopping_is_never_refused_however_stale() {
    // Toward safe, or no belt effect at all: these may always run. A Stop that
    // a staleness rule refused would be the worst bug this file could add.
    for a in [
        Action::StopTreadmill,
        Action::PauseProgram,
        Action::ExtendInterval(60),
        Action::GenerateWorkout(FixedStr::from_str_truncating("hills")),
        // Replaces the program (stopping one that runs) and starts nothing.
        Action::LoadWorkout {
            id: FixedStr::from_str_truncating("w"),
            start: false,
        },
    ] {
        assert_eq!(refuse_if_stale(&a, &7u64, &8u64), None, "{a:?}");
    }
}

#[test]
fn the_reason_fits_the_rendered_result_slot() {
    // `turn_impl` copies the reason into a `FixedStr<RESULT_BYTES>`, which
    // truncates silently; the user must get the whole sentence.
    assert!(STALE_REASON.len() <= coach_core::render::RESULT_BYTES);
    assert!(!STALE_REASON.contains('"') && !STALE_REASON.contains('\\'));
}
