//! Bus observation: the speed and incline the motor itself reports.
//!
//! The serial engine hands every `key=value` it hears on the motor tap to
//! [`note_motor_pair`]; the rest of the firmware reads the decoded result
//! through [`observed`] and [`observed_parts`].
//!
//! PASSIVE, BY CONSTRUCTION. Nothing here receives the safety controller or the
//! `Guarded` struct, so a motor reading cannot move the mode, the relay, a
//! lease or a fault. The decoding is `safety_core::observe`, host-tested,
//! including a test that one controller script ends in the same state with and
//! without a shouting motor tap. The motor's `hmph` is what the belt is doing;
//! the safety core still decides what the belt is allowed to do from the
//! console path alone.
//!
//! No FFI, and compiler-enforced: like `context.rs` and `control.rs`, the
//! decoding of untrusted bus bytes must not be able to grow an `unsafe` block.

#![forbid(unsafe_code)]

use safety_core::observe::{observe_motor_pair, ObsCell, Observed};
use safety_core::units::{InclineHalfPct, Micros, SpeedTenths};

static CELL: ObsCell = ObsCell::new();

fn ms(now: Micros) -> u32 {
    // Wrapping on purpose: ages are compared with `wrapping_sub`.
    (now.get() / 1000) as u32
}

/// Record one parsed pair heard on the motor tap. SERIAL ENGINE ONLY (the cell
/// is single-writer). Allocation-free, never blocks, never fails.
pub fn note_motor_pair(key: &str, value: &str, now: Micros) {
    observe_motor_pair(key, value, ms(now), &CELL);
}

/// The motor's own latest report of belt speed and incline, each independently
/// fresh or absent. This is what the belt IS doing, as opposed to what was
/// commanded.
pub fn observed_parts() -> Observed {
    // Clock sampled after the snapshot (see `ObsCell::read_at`).
    CELL.read_at(|| ms(crate::CTX.clock.now()))
}

/// Both halves, or `None` when either is missing or stale.
#[cfg_attr(not(feature = "ble"), allow(dead_code))]
pub fn observed() -> Option<(SpeedTenths, InclineHalfPct)> {
    observed_parts().both()
}
