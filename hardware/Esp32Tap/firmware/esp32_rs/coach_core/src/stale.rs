//! A coach turn is a DEFERRED command, and this file says which of its actions
//! may still run once it has gone stale.
//!
//! `POST /api/chat` answers 202 the moment the message is queued; the model's
//! tool calls are applied seconds later (up to `TURN_BUDGET`) on the coach
//! task. Whatever the user did in between — pressed Stop, reset, took the belt
//! at the console — is more recent, and more authoritative, than the sentence
//! the reply is answering. Applying that reply's `set_speed` re-acquired the
//! lease, auto-entered emulate and restarted the belt after a Stop; its
//! `resume_program` cleared the sticky executor inhibit a console takeover had
//! set (safety sweep M2).
//!
//! So the firmware stamps each turn with a STOP EPOCH when it is accepted and
//! compares it, under the safety lock, when each action is applied
//! (`esp32tap/src/control.rs::stop_epoch`). This crate owns only the rule for
//! what a moved epoch means for each action, which is why it is generic over
//! the epoch type: it can be host-tested without the firmware, and it cannot
//! decide what bumps an epoch.
//!
//! # The rule
//!
//! An action that can put the belt in motion, take the relay, or re-arm a
//! program is DROPPED when the epoch moved. An action that only stops, pauses,
//! or touches no belt state runs regardless: refusing a Stop because it is
//! "stale" would be the worst bug this file could contain.

use crate::tool::Action;

/// What the user is told (and the model is given as the `functionResponse`)
/// for a dropped action. It fits `render::RESULT_BYTES` (asserted in the
/// tests) and carries nothing that needs JSON escaping.
pub const STALE_REASON: &str =
    "the belt was stopped after you asked, so I left it alone; ask again";

/// Whether `action` may only run under the epoch its turn was accepted in.
///
/// Exhaustive on purpose: a new `Action` variant must be classified here
/// before the crate compiles.
pub const fn needs_fresh_epoch(action: &Action) -> bool {
    match action {
        // Motion, and from Proxy a relay transfer: even `set_speed 0` mints a
        // lease and auto-enters emulate, so zero is not exempt.
        Action::SetSpeed(_) | Action::SetIncline(_) => true,
        // Re-arm a program: both clear the sticky executor inhibit.
        Action::StartWorkout | Action::ResumeProgram => true,
        // Commands the next interval's speed.
        Action::SkipInterval => true,
        // A load that starts is a Start; a load that does not only replaces
        // the program (stopping a running one, which is toward safe).
        Action::LoadWorkout { start, .. } => *start,
        // Toward safe, or no belt effect at all.
        Action::StopTreadmill
        | Action::PauseProgram
        | Action::ExtendInterval(_)
        | Action::GenerateWorkout(_) => false,
    }
}

/// The gate: `Some(reason)` when `action` must be dropped because the epoch it
/// was accepted under (`accepted`) is no longer the device's (`now`).
pub fn refuse_if_stale<E: PartialEq>(
    action: &Action,
    accepted: &E,
    now: &E,
) -> Option<&'static str> {
    if accepted != now && needs_fresh_epoch(action) {
        Some(STALE_REASON)
    } else {
        None
    }
}
