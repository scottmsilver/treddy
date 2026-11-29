//! The device-state sentence the coach is given every turn.
//!
//! Pure so the wording is a host test: the firmware reads the controller, the
//! heart-rate state and the program into a [`Snapshot`] (each under its own
//! lock, none nested) and this renders it. The Pi's `_build_chat_system` hands
//! Gemini the heart rate, the current interval's name and the time remaining;
//! this device used to give the interval index and the elapsed time only
//! (gap #42).
//!
//! NO WALL-CLOCK TIME, as before: every time here is a duration the session
//! itself counted.

use crate::req::STATE_BYTES;
use safety_core::FixedStr;

/// What a running (or paused) program looks like to the coach.
#[derive(Clone, Copy, Debug)]
pub struct Running<'a> {
    pub paused: bool,
    /// Zero-based, as `ProgramState::current_interval`.
    pub interval: usize,
    pub intervals: usize,
    pub interval_name: &'a str,
    pub interval_remaining_s: i64,
    pub elapsed_s: i64,
    pub remaining_s: i64,
}

#[derive(Clone, Copy, Debug)]
pub enum Program<'a> {
    None,
    Loaded,
    Running(Running<'a>),
}

/// One consistent-enough read of the device: the belt, the strap, the program.
#[derive(Clone, Copy, Debug)]
pub struct Snapshot<'a> {
    pub speed_tenths: i32,
    pub incline_half: i32,
    /// `Some` only when a strap is connected and reporting (the same
    /// `is_displayable` gate the app applies).
    pub heart_rate: Option<u16>,
    pub program: Program<'a>,
}

/// Render `s` into `out`. Every number is at most a few digits and the one
/// string is capped by `program_core::model::MAX_NAME`, so the widest line
/// fits [`STATE_BYTES`]; a host test pins that.
pub fn render(s: &Snapshot<'_>, out: &mut FixedStr<STATE_BYTES>) {
    out.clear();
    out.push_str("Right now: belt ");
    push_tenths(out, i64::from(s.speed_tenths));
    out.push_str(" mph, incline ");
    // Half-percent units -> tenths of a percent.
    push_tenths(out, i64::from(s.incline_half) * 5);
    out.push_str("%");
    if let Some(bpm) = s.heart_rate {
        out.push_str(", heart rate ");
        out.push_i64(i64::from(bpm));
        out.push_str(" bpm");
    }
    out.push_str(".");
    match s.program {
        Program::None => out.push_str(" No workout is loaded."),
        Program::Loaded => out.push_str(" A workout is loaded but not started."),
        Program::Running(r) => {
            out.push_str(" A workout is ");
            out.push_str(if r.paused { "paused" } else { "running" });
            out.push_str(", on interval ");
            out.push_i64(r.interval as i64 + 1);
            out.push_str(" of ");
            out.push_i64(r.intervals as i64);
            out.push_str(" (");
            for b in r.interval_name.bytes() {
                out.push_byte(crate::tool::sanitise(b));
            }
            out.push_str("), ");
            out.push_i64(r.interval_remaining_s.max(0));
            out.push_str("s left in this interval, ");
            out.push_i64(r.elapsed_s.max(0));
            out.push_str("s elapsed, ");
            out.push_i64(r.remaining_s.max(0));
            out.push_str("s left in the workout.");
        }
    }
}

fn push_tenths(out: &mut FixedStr<STATE_BYTES>, v: i64) {
    let v = v.max(0);
    out.push_i64(v / 10);
    out.push_byte(b'.');
    out.push_i64(v % 10);
}
