/*!
 * program_core — the interval executor (`ProgramState`).
 *
 * THE POINT OF THIS CRATE: a workout must survive the tablet walking away.
 * Once a program is loaded, nothing in here needs the network, the AI tier,
 * or a filesystem to run it to completion.
 *
 * Structural guarantees, the same three `safety_core` carries:
 *
 *  * `#![no_std]` outside `cfg(test)` and `alloc` is never named, so an
 *    allocation anywhere in the tick loop or the JSON path is a COMPILE ERROR.
 *    A program is a fixed-size value; loading one cannot grow the heap, and a
 *    heap exhaustion here is a belt AVAILABILITY event: `panic = "abort"`
 *    reboots the device, which drops the relay and interrupts a run.
 *  * `#![forbid(unsafe_code)]`.
 *  * Speed and incline are `safety_core`'s newtypes, so the value the executor
 *    hands `SafetyController::command_motion` cannot be in the wrong unit.
 *
 * NO SIDE EFFECTS. Every mutating method returns a [`Plan`] — the motion the
 * caller must command — instead of invoking a callback. That is what keeps the
 * hard requirement enforceable: the executor has no way to reach the belt
 * except by feeding a `Plan` through the SAME `SafetyController` path every
 * app command uses, and this crate cannot touch hardware even by mistake because
 * it cannot name it.
 *
 * ## Design choices
 *
 * 1. **Bounded storage.** [`MAX_INTERVALS`] intervals, [`MAX_NAME`]-byte
 *    interval names, [`MAX_PROGRAM_NAME`]-byte program names, and durations
 *    capped at [`MAX_DURATION_S`], so a client-supplied program cannot grow
 *    the heap. A `Program` is a fixed-size value with no indirection, and an
 *    oversized submission is REJECTED rather than truncated (truncating would
 *    silently run a different workout than the one the user built).
 * 2. **Encouragement is deterministic and lives one tick.** The milestones,
 *    the every-3-intervals cheer and the countdown are in
 *    `state::ProgramState::encouragement`. The cheer ROTATES rather than being
 *    random (the tick has no random source), and the pending message is
 *    cleared by the next tick (the state readers run on other tasks).
 * 3. **`split_for_manual` is bounded.** A full manual program merges its two
 *    oldest completed segments instead of growing, the new segment is anchored
 *    where the old one stopped, and a change inside a segment's first second
 *    edits it in place.
 * 4. **No task of its own.** The tick is a 1 s FreeRTOS task that runs whether
 *    or not a program is loaded, so "cancel" is just `running = false`.
 * 5. **Rounding is exact half-up on decimal hundredths.** Parsing straight to
 *    integer hundredths and rounding half-up is total, reproducible, and
 *    cannot differ between builds.
 * 6. **Time is `Micros`.** Elapsed time is read from the wall clock
 *    (`total_elapsed = int(now - loop_start - pause_accumulated)`), in integer
 *    arithmetic, truncating toward zero.
 *
 * ## What this crate does NOT decide
 *
 * It clamps a stored program to the application range so that what the app
 * DISPLAYS is what will be commanded. It is not the safety authority:
 * `SafetyController` clamps again, holds the lease, and owns the entry/exit
 * choreography. If the two ever disagree, the controller wins — by
 * construction, because it is downstream.
 *
 * ## Module map
 *
 * - [`model`]: bounded [`Program`] and [`Interval`] types and validation.
 * - [`state`]: side-effect-free [`ProgramState`] tick/control engine returning
 *   [`Plan`] motion intents.
 * - [`metrics`]: integer-arithmetic distance, vertical gain, ACSM calories,
 *   and run end-reason classification.
 * - [`cadence`]: drift-free 1 Hz monotonic grid and WDT-safe sleep slicing.
 * - [`json`]: allocation-free `ProgJson` serializer for BLE bulk readback.
 */

#![cfg_attr(not(test), no_std)]
#![forbid(unsafe_code)]

pub mod cadence;
pub mod json;
pub mod metrics;
pub mod model;
pub mod state;

pub use model::{
    Interval, Program, MAX_DURATION_S, MAX_INTERVALS, MAX_NAME, MAX_PROGRAM_NAME, MIN_DURATION_S,
};
pub use state::{Encouragement, LeaseKind, Plan, ProgramState};
