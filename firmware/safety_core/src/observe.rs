//! Passive bus observation: the motor's own `hmph`/`inc` reports decoded into
//! the speed and incline the belt is actually at.
//!
//! THIS IS DISPLAY DATA, NEVER A SAFETY INPUT. Nothing in this module takes,
//! returns or names the safety controller, so a motor reading cannot move
//! the mode, the relay, a lease or a fault: `tests/observe.rs` drives one
//! controller script with and without a shouting motor tap and requires the
//! same state, and scans this file for any mention of the controller. Mode
//! decisions stay with the console path and the controller's own scanner.
//!
//! It lives in this crate only so that decoding untrusted bus bytes is
//! `no_std`, allocation-free and forbid-unsafe like the rest of it, and so the
//! parts that are logic (decode, bounds, the seqlock)
//! run on the host.
//!
//! [`ObsCell`] holds the latest reading: a single-writer seqlock over atomics.
//! The serial task writes, any task reads, nobody waits and nobody allocates.

use crate::kv::{decode_incline_hex, decode_speed_hex};
use crate::units::{InclineHalfPct, SpeedTenths};
use core::sync::atomic::{fence, AtomicU32, Ordering};

/// A reading older than this is no longer "what the belt is doing". The motor
/// reports each key about once per 14-key cycle (~1 s); several missed cycles
/// means the tap is silent, and a stale speed shown as live is worse than none.
pub const STALE_MS: u32 = 5_000;

// ---------------------------------------------------------------------------
// ObsCell
// ---------------------------------------------------------------------------

const NONE: u32 = u32::MAX;

/// What the motor last reported, each half independently fresh or absent.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
pub struct Observed {
    pub speed: Option<SpeedTenths>,
    pub incline: Option<InclineHalfPct>,
}

impl Observed {
    /// Both halves, or nothing.
    pub fn both(self) -> Option<(SpeedTenths, InclineHalfPct)> {
        Some((self.speed?, self.incline?))
    }
}

/// Latest decoded `hmph`/`inc`, readable from any task without a lock.
///
/// SINGLE WRITER, by contract: exactly one task (the serial engine) calls
/// `publish_*`. The seqlock's sequence counter is only coherent with one
/// writer. Readers may be anyone. A reader that loses the race eight times in
/// a row (the writer would have to publish continuously for the whole read)
/// reports nothing rather than a torn pair.
pub struct ObsCell {
    seq: AtomicU32,
    speed: AtomicU32,
    speed_ms: AtomicU32,
    incline: AtomicU32,
    incline_ms: AtomicU32,
}

impl ObsCell {
    pub const fn new() -> Self {
        ObsCell {
            seq: AtomicU32::new(0),
            speed: AtomicU32::new(NONE),
            speed_ms: AtomicU32::new(0),
            incline: AtomicU32::new(NONE),
            incline_ms: AtomicU32::new(0),
        }
    }

    fn write_with(&self, f: impl FnOnce()) {
        let s = self.seq.load(Ordering::Relaxed);
        self.seq.store(s.wrapping_add(1), Ordering::Relaxed);
        fence(Ordering::Release);
        f();
        self.seq.store(s.wrapping_add(2), Ordering::Release);
    }

    pub fn publish_speed(&self, v: SpeedTenths, now_ms: u32) {
        let raw = v.get().max(0) as u32;
        self.write_with(|| {
            self.speed.store(raw, Ordering::Relaxed);
            self.speed_ms.store(now_ms, Ordering::Relaxed);
        });
    }

    /// The motor said it has no incline reading (its `inc:FF` sentinel, or
    /// anything past the hardware guard): forget the last value now rather
    /// than show it until it goes stale.
    pub fn clear_incline(&self, now_ms: u32) {
        self.write_with(|| {
            self.incline.store(NONE, Ordering::Relaxed);
            self.incline_ms.store(now_ms, Ordering::Relaxed);
        });
    }

    pub fn publish_incline(&self, v: InclineHalfPct, now_ms: u32) {
        let raw = v.get().max(0) as u32;
        self.write_with(|| {
            self.incline.store(raw, Ordering::Relaxed);
            self.incline_ms.store(now_ms, Ordering::Relaxed);
        });
    }

    /// A consistent snapshot, each half dropped if older than [`STALE_MS`].
    /// Ages use wrapping subtraction, so the `u32` millisecond wrap does not
    /// turn a fresh reading stale. (A reading left untouched for a full 2^32 ms,
    /// 49.7 days, would look fresh again for [`STALE_MS`]; a tap silent that
    /// long with the firmware up is not a case worth a wider timestamp.)
    pub fn read(&self, now_ms: u32) -> Observed {
        self.read_at(|| now_ms)
    }

    /// As [`read`](Self::read), but the clock is sampled AFTER the snapshot is
    /// taken. A clock sampled first can be older than a stamp the writer
    /// published in between, and wrapping subtraction would then call that
    /// brand-new reading ancient.
    pub fn read_at(&self, now_ms: impl FnOnce() -> u32) -> Observed {
        for _ in 0..8 {
            let s1 = self.seq.load(Ordering::Acquire);
            if s1 & 1 == 1 {
                continue;
            }
            let sp = self.speed.load(Ordering::Relaxed);
            let sp_ms = self.speed_ms.load(Ordering::Relaxed);
            let inc = self.incline.load(Ordering::Relaxed);
            let inc_ms = self.incline_ms.load(Ordering::Relaxed);
            fence(Ordering::Acquire);
            if self.seq.load(Ordering::Relaxed) != s1 {
                continue;
            }
            let now_ms = now_ms();
            let fresh = |v: u32, at: u32| v != NONE && now_ms.wrapping_sub(at) <= STALE_MS;
            return Observed {
                speed: fresh(sp, sp_ms).then(|| SpeedTenths::new(sp as i32)),
                incline: fresh(inc, inc_ms).then(|| InclineHalfPct::new(inc as i32)),
            };
        }
        Observed::default()
    }
}

impl Default for ObsCell {
    fn default() -> Self {
        Self::new()
    }
}

// ---------------------------------------------------------------------------
// The one entry point the serial engine calls
// ---------------------------------------------------------------------------

/// Observe one parsed `key=value` heard on the MOTOR tap.
///
/// Decodes `hmph`/`inc` into `cell`. A value that does not decode is ignored,
/// not guessed at, and the old reading ages out on its own. Other keys do
/// nothing.
///
/// No allocation, no blocking, no unsafe, and nothing here can see anything
/// but its arguments.
pub fn observe_motor_pair(key: &str, value: &str, now_ms: u32, cell: &ObsCell) {
    match key {
        "hmph" => {
            if let Some(v) = decode_speed_hex(value) {
                cell.publish_speed(v, now_ms);
            }
        }
        "inc" => {
            // `inc:FF` (seen on board 1's motor while the belt runs with
            // the deck at the bottom) is a sentinel, not 127.5%.
            match decode_incline_hex(value) {
                Some(v) if v.get() <= InclineHalfPct::ABS_MAX.get() => cell.publish_incline(v, now_ms),
                Some(_) => cell.clear_incline(now_ms),
                None => {}
            }
        }
        _ => {}
    }
}
