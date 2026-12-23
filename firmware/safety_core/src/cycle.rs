//! `EmulationCycle` — the 14-key synthesized console cycle, PLAN entry step 6
//! zero-first-burst enforcement, and the 3-hour no-change safety timeout.
//!
//! Reads directly from `SafetyController` — there is no shadow mode state
//! machine to mirror into or back-mirror out of.
//!
//! Heap-free on the cycle path, which runs every 100 ms: `value_for` returns a
//! `HexStr`, the sink takes `&str`, and the crate cannot name `String`. The
//! [`KvSink`] the cycle writes through is also the observation point, so tests
//! record from it.
//!
//! ## PLAN entry step 6 (first post-entry burst is always zero)
//!
//! `SafetyController` accepts owner `command_motion` during `ENTRY_WAIT_*`, so
//! by the time it reports `EMULATING` it may already hold nonzero owner motion.
//! `EmulationCycle` tracks `Option<EmulateSessionId>` (not a bare `bool`, which
//! aliases an exit + re-entry that fit inside one 100 ms period). Whenever the
//! session id changes to a new `Some(id)`, the cycle resets to burst 0 and
//! holds `entry_zero_pending = true`, staying on burst 0 (`hmph=0`/`inc=0`)
//! until the caller confirms the burst actually transmitted via
//! [`EmulationCycle::on_burst_sent`].

use crate::kv::{encode_incline_hex, encode_speed_hex, HexStr};
use crate::safety::controller::SafetyController;
use crate::units::{EmulateSessionId, InclineHalfPct, Micros, SpeedTenths};

/// 3-hour no-change timeout.
pub const EMU_TIMEOUT_SEC: i64 = 3 * 3600;
pub const EMU_TIMEOUT_US: Micros = Micros::new(EMU_TIMEOUT_SEC * 1_000_000);
/// Inter-burst gap; OWNED BY THE CALLER (the task sleeps it, not the cycle).
pub const EMU_BURST_GAP_MS: i64 = 100;

#[derive(Clone, Copy)]
pub struct KvCycleEntry {
    pub key: &'static str,
    /// true = dynamic value, false = bare `[key]` query form.
    pub has_value: bool,
}

/// The 14-key cycle, in order.
pub const KV_CYCLE: [KvCycleEntry; 14] = [
    KvCycleEntry { key: "inc", has_value: true },      //  0 incline (half-pct hex)
    KvCycleEntry { key: "hmph", has_value: true },     //  1 speed (mph*100 hex)
    KvCycleEntry { key: "amps", has_value: false },    //  2
    KvCycleEntry { key: "err", has_value: false },     //  3
    KvCycleEntry { key: "belt", has_value: false },    //  4
    KvCycleEntry { key: "vbus", has_value: false },    //  5
    KvCycleEntry { key: "lift", has_value: false },    //  6
    KvCycleEntry { key: "lfts", has_value: false },    //  7
    KvCycleEntry { key: "lftg", has_value: false },    //  8
    KvCycleEntry { key: "part", has_value: true },     //  9 always "6"
    KvCycleEntry { key: "ver", has_value: false },     // 10
    KvCycleEntry { key: "type", has_value: false },    // 11
    KvCycleEntry { key: "diag", has_value: true },     // 12 always "0"
    KvCycleEntry { key: "loop", has_value: true },     // 13 always "5550"
];

/// Which `KV_CYCLE` indices belong to each burst (-1 = end of burst).
pub const BURSTS: [[i32; 4]; 5] = [
    [0, 1, -1, -1],  // inc, hmph
    [2, 3, 4, -1],   // amps, err, belt
    [5, 6, 7, 8],    // vbus, lift, lfts, lftg
    [9, 10, 11, -1], // part, ver, type
    [12, 13, -1, -1],// diag, loop
];

/// Where the cycle writes. Returns `true` if the frame was accepted/transmitted.
pub trait KvSink {
    fn write_kv(&mut self, key: &str, value: &str) -> bool;
}

pub struct EmulationCycle {
    burst: usize,
    last_session: Option<EmulateSessionId>,
    entry_zero_pending: bool,
    last_activity_us: Micros,
    /// `-1` sentinel on first non-entry tick, so the first observation always
    /// re-arms the 3-hour timer.
    prev_speed: i32,
    prev_incline: i32,
}

impl Default for EmulationCycle {
    fn default() -> Self {
        Self::new()
    }
}

impl EmulationCycle {
    pub const fn new() -> Self {
        EmulationCycle {
            burst: 0,
            last_session: None,
            entry_zero_pending: false,
            last_activity_us: Micros::ZERO,
            prev_speed: -1,
            prev_incline: -1,
        }
    }

    /// Re-arm the cycle and the 3-hour timer for a new session.
    fn arm_session(&mut self, session: EmulateSessionId, now: Micros) {
        self.burst = 0;
        self.last_session = Some(session);
        self.entry_zero_pending = true;
        self.last_activity_us = now;
        self.prev_speed = -1;
        self.prev_incline = -1;
    }

    /// Call ONLY after the caller has actually transmitted the burst that
    /// [`Self::tick`] recorded (`tick` returned `true` and every frame on the
    /// wire succeeded). Until then the entry-zero gate stays closed and the
    /// cycle remains on burst 0 so a failed UART write cannot leak nonzero
    /// motion as the first frame on the wire.
    pub fn on_burst_sent(&mut self) {
        if self.entry_zero_pending {
            self.entry_zero_pending = false;
            self.burst = (self.burst + 1) % 5;
        }
    }

    /// Send one burst if `controller` is currently in `Emulating`. The CALLER
    /// sleeps `EMU_BURST_GAP_MS` between calls and calls [`Self::on_burst_sent`]
    /// once the recorded burst has been transmitted. Returns `true` if a burst
    /// was recorded.
    ///
    /// Hot path: no allocation.
    pub fn tick<S: KvSink>(
        &mut self,
        now: Micros,
        controller: &mut SafetyController,
        sink: &mut S,
    ) -> bool {
        let Some(session) = controller.emulate_session() else {
            self.burst = 0;
            self.last_session = None;
            self.entry_zero_pending = false;
            return false;
        };

        // A NEW session (first entry, or an exit + re-entry that happened
        // entirely between two 100 ms samples) always re-arms at burst 0 with
        // the entry-zero gate closed (PLAN entry step 6).
        if self.last_session != Some(session) {
            self.arm_session(session, now);
        }

        let (speed, incline) = if self.entry_zero_pending {
            (SpeedTenths::ZERO, InclineHalfPct::ZERO)
        } else {
            let mut speed = controller.speed_tenths().clamped();
            let mut incline = controller.incline_half_percent().clamped_abs();

            // Re-arm the 3-hour timer whenever speed or incline changed.
            if speed.get() != self.prev_speed || incline.get() != self.prev_incline {
                self.last_activity_us = now;
                self.prev_speed = speed.get();
                self.prev_incline = incline.get();
            }

            // Timeout: zero motion after 3 hours with no changes. Fires only
            // when motion is actually nonzero, and zeroes the authoritative
            // controller directly in the same lock hold. Resetting `prev_*`
            // and `last_activity_us` to zero ensures a subsequent command from
            // the owner (even re-sending the same speed within 100 ms) gets a
            // fresh 3-hour window rather than depending on tick phase.
            if now - self.last_activity_us >= EMU_TIMEOUT_US
                && (!speed.is_zero() || !incline.is_zero())
            {
                controller.safety_timeout_zero_motion(now);
                speed = SpeedTenths::ZERO;
                incline = InclineHalfPct::ZERO;
                self.prev_speed = 0;
                self.prev_incline = 0;
                self.last_activity_us = now;
            }

            (speed, incline)
        };

        for slot in 0..4 {
            let idx = BURSTS[self.burst][slot];
            if idx < 0 {
                break;
            }
            let idx = idx as usize;
            let entry = KV_CYCLE[idx];
            if entry.has_value {
                let v = Self::value_for(idx, speed, incline);
                let _ = sink.write_kv(entry.key, v.as_str());
            } else {
                let _ = sink.write_kv(entry.key, "");
            }
        }
        // While the entry-zero gate is pending, stay on burst 0 until
        // `on_burst_sent()` confirms the zero frame actually reached the wire.
        if !self.entry_zero_pending {
            self.burst = (self.burst + 1) % 5;
        }
        true
    }

    /// Write one COMPLETE ZERO FRAME: the motion pair, both at zero.
    ///
    /// PLAN normal exit, step 1: "transmit and finish a complete zero frame".
    /// Shape is burst 0 of the ordinary cycle (`BURSTS[0]` = inc, hmph), so
    /// the bytes on the wire are exactly what the motor already sees every
    /// cycle — `[inc:0]\xff[hmph:0]\xff` — with the values forced to zero.
    ///
    /// Deliberately an ASSOCIATED function, not a method: it must be callable
    /// during exit, when the controller is no longer `Emulating` and `tick`
    /// would (correctly) refuse to send anything.
    pub fn write_zero_frame<S: KvSink>(sink: &mut S) -> bool {
        let mut all_ok = true;
        for slot in 0..4 {
            let idx = BURSTS[0][slot];
            if idx < 0 {
                break;
            }
            let entry = KV_CYCLE[idx as usize];
            // Both keys in burst 0 are the motion keys and both carry values.
            debug_assert!(entry.has_value);
            if !sink.write_kv(entry.key, "0") {
                all_ok = false;
            }
        }
        all_ok
    }

    fn value_for(idx: usize, speed: SpeedTenths, incline: InclineHalfPct) -> DynValue {
        match idx {
            0 => DynValue::Hex(encode_incline_hex(incline)),
            1 => DynValue::Hex(encode_speed_hex(speed)),
            9 => DynValue::Static("6"),
            12 => DynValue::Static("0"),
            13 => DynValue::Static("5550"),
            _ => DynValue::Static(""),
        }
    }
}

/// A cycle slot's value: either a freshly encoded hex string or a static
/// literal. Both are `Copy` and neither allocates.
enum DynValue {
    Hex(HexStr),
    Static(&'static str),
}

impl DynValue {
    fn as_str(&self) -> &str {
        match self {
            DynValue::Hex(h) => h.as_str(),
            DynValue::Static(s) => s,
        }
    }
}
