//! The HRM central's attempt backoff (Pi-parity gap #31).
//!
//! The central used to start an 8 s ACTIVE scan every second tick whenever no
//! strap was connected, for as long as the treadmill was on: radio time spent
//! on a room that contains no strap, shared with the FTMS peripheral. This is
//! the ladder that thins it.
//!
//! PURE AND TICK-COUNTED so it is host-testable: the firmware calls
//! [`Backoff::poll`] once per 1 Hz housekeeping tick, and ONLY on ticks where
//! the central is idle (not scanning, not connecting, not connected), so the
//! waits count idle time and never overlap the attempt itself. There is no
//! wall clock and no sleep here.

/// Idle ticks to wait after the 1st, 2nd, ... attempt. The last rung repeats.
pub const LADDER: [u32; 6] = [1, 2, 4, 8, 16, 30];

/// The longest wait, in seconds.
pub const MAX_WAIT_SECS: u32 = 30;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Backoff {
    step: usize,
    remaining: u32,
}

impl Backoff {
    pub const fn new() -> Backoff {
        Backoff {
            step: 0,
            remaining: 0,
        }
    }

    /// The user asked (`POST /api/hrm/scan`, a select) or a strap connected:
    /// the next [`poll`](Self::poll) fires immediately and the ladder restarts.
    pub fn reset(&mut self) {
        *self = Backoff::new();
    }

    /// One idle tick. `true` means "start an attempt now".
    pub fn poll(&mut self) -> bool {
        if self.remaining > 0 {
            self.remaining -= 1;
            return false;
        }
        let rung = self.step.min(LADDER.len() - 1);
        self.remaining = LADDER[rung];
        self.step = self.step.saturating_add(1);
        true
    }
}

impl Default for Backoff {
    fn default() -> Self {
        Self::new()
    }
}
