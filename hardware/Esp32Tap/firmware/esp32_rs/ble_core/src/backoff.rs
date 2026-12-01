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

/// Outcome of recording one failed FTMS advertising start attempt.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct AdvFailure {
    /// Ticks (seconds at 1 Hz) until the next retry attempt.
    pub retry_in_secs: u32,
    /// Consecutive failed attempts since the last success/reset.
    pub failures: u32,
    /// Whether this failure should be logged (rate-limited to powers of two
    /// so a persistent error cannot flood UART0).
    pub should_log: bool,
}

/// Bit layout for [`AdvRetry::to_bits`] / [`AdvRetry::from_bits`]:
/// `[31] pending | [30:24] remaining (0..=127) | [23:20] step (0..=15) | [19:0] failures (0..=1_048_575)`.
/// Zero is the idle state (`pending == false`).
const ADV_PENDING_BIT: u32 = 1 << 31;
const ADV_REMAINING_SHIFT: u32 = 24;
const ADV_REMAINING_MASK: u32 = 0x7F;
const ADV_STEP_SHIFT: u32 = 20;
const ADV_STEP_MASK: u32 = 0x0F;
const ADV_FAILURES_MASK: u32 = 0x000F_FFFF;

/// FTMS peripheral advertising retry state (bd precor-9_3x-qwzb).
///
/// If `ble_gap_adv_start` (or the setup before it) fails — e.g. HCI 0x07
/// Memory Capacity Exceeded (`rc = 519`) during a transient heap spike at boot
/// or after a peer disconnects — the board used to stay BLE-invisible until
/// reboot. This pure, tick-counted state machine schedules bounded backoff
/// retries from the 1 Hz BLE housekeeping tick (`LADDER`: 1, 2, 4, 8, 16,
/// then 30 s) and rate-limits failure logs to powers of two (at most 20 log
/// lines across >1M failures), resetting on success, peer connect, or reset.
///
/// Packs into a single `u32` (`0` = idle) so the firmware holds it in one
/// `AtomicU32` (4 B static RAM, 0 heap, lock-free across NimBLE's host task
/// and the 1 Hz BLE task).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub struct AdvRetry {
    pending: bool,
    remaining: u8,
    step: u8,
    failures: u32,
}

impl AdvRetry {
    pub const fn new() -> AdvRetry {
        AdvRetry { pending: false, remaining: 0, step: 0, failures: 0 }
    }

    pub const fn from_bits(bits: u32) -> AdvRetry {
        let pending = (bits & ADV_PENDING_BIT) != 0;
        let remaining = ((bits >> ADV_REMAINING_SHIFT) & ADV_REMAINING_MASK) as u8;
        let step = ((bits >> ADV_STEP_SHIFT) & ADV_STEP_MASK) as u8;
        let failures = bits & ADV_FAILURES_MASK;
        AdvRetry { pending, remaining, step, failures }
    }

    pub const fn to_bits(&self) -> u32 {
        let mut bits = self.failures & ADV_FAILURES_MASK;
        bits |= ((self.step as u32) & ADV_STEP_MASK) << ADV_STEP_SHIFT;
        bits |= ((self.remaining as u32) & ADV_REMAINING_MASK) << ADV_REMAINING_SHIFT;
        if self.pending {
            bits |= ADV_PENDING_BIT;
        }
        bits
    }

    pub const fn is_pending(&self) -> bool {
        self.pending
    }

    pub const fn failures(&self) -> u32 {
        self.failures
    }

    /// Record a failed advertising start attempt and schedule the next retry
    /// using [`LADDER`] (1, 2, 4, 8, 16, then 30 s).
    pub fn on_failure(&mut self) -> AdvFailure {
        let rung = (self.step as usize).min(LADDER.len() - 1);
        let wait = LADDER[rung];
        self.pending = true;
        self.remaining = wait as u8;
        self.step = (self.step + 1).min(LADDER.len() as u8);
        self.failures = self.failures.saturating_add(1).min(ADV_FAILURES_MASK);
        // Log on powers of two (1, 2, 4, 8, ...); once `failures` saturates at
        // ADV_FAILURES_MASK (all 1s, not a power of two), logging stops.
        let should_log = self.failures.is_power_of_two();
        AdvFailure { retry_in_secs: wait, failures: self.failures, should_log }
    }

    /// Record a successful advertising start. Returns how many consecutive
    /// failures preceded this recovery, and resets state to idle.
    pub fn on_success(&mut self) -> u32 {
        let prior = self.failures;
        *self = AdvRetry::new();
        prior
    }

    /// Clear any pending retry (peer connected, already advertising, or reset).
    pub fn clear(&mut self) {
        *self = AdvRetry::new();
    }

    /// One 1 Hz idle tick (no peer connected). Returns `true` when it is time
    /// to retry `start_advertising()`.
    pub fn tick(&mut self) -> bool {
        if !self.pending {
            return false;
        }
        if self.remaining > 1 {
            self.remaining -= 1;
            return false;
        }
        self.remaining = 0;
        true
    }
}
