//! RAM-only session metrics runtime, user weight, FTMS override policy, and
//! `LastCompletedRun` latch.
//!
//! Decoupled from `feature = "net"` and LittleFS so BLE-only hardware builds
//! retain live session metrics (`elapsed_s`, `distance_mm`, `vert_tenths_ft`,
//! `calories`), `ftms_metrics()`, and `LastCompletedRun` history recovery
//! without pulling in networking or flash persistence.
//!
//! When `feature = "net"` is enabled, `net::session` runs the full task (with
//! LittleFS checkpoints and `/ws` pushes) and syncs its live snapshot and
//! completed-run latch into this module. When `all(feature = "ble", not(feature
//! = "net"))` is active, `main.rs` spawns [`run`] directly as a lightweight
//! WDT-supervised 1 Hz RAM-only task.

#![forbid(unsafe_code)]
#![cfg_attr(not(any(feature = "net", feature = "ble")), allow(dead_code))]

use crate::context::lock;
#[cfg(all(feature = "ble", not(feature = "net")))]
use crate::context::FirmwareContext;
#[cfg(all(feature = "ble", not(feature = "net")))]
use crate::hal::wdt;
#[cfg(all(feature = "ble", not(feature = "net")))]
use crate::tasks::delay_ms;
use core::sync::atomic::{AtomicBool, AtomicU32, Ordering};
#[cfg(all(feature = "ble", not(feature = "net")))]
use program_core::cadence;
#[cfg(all(feature = "ble", not(feature = "net")))]
use program_core::metrics;
use program_core::metrics::Metrics;
use program_core::record::EndReason;
use program_core::Program;
#[cfg(all(feature = "ble", not(feature = "net")))]
use safety_core::units::Micros;
use std::sync::Mutex;

/// Default body weight in pounds (matches `DEFAULT_WEIGHT_LBS` in `net/profile.rs`).
pub const DEFAULT_WEIGHT_LBS: u16 = 154;
/// Default weighted-vest mass in pounds.
pub const DEFAULT_VEST_LBS: u16 = 0;

/// Spawn parameters for the lightweight BLE-only session task (`main.rs`;
/// checked by `tools/check_wdt_chain.py` against `tasks/mod.rs`).
#[allow(dead_code)]
pub const STACK_BYTES: usize = 4096;
#[allow(dead_code)]
pub const PRIORITY: u8 = 4;

#[cfg(all(feature = "ble", not(feature = "net")))]
const TICK_MS: u32 = 1000;
#[cfg(all(feature = "ble", not(feature = "net")))]
const TICK_PERIOD_US: i64 = TICK_MS as i64 * 1000;
#[cfg(all(feature = "ble", not(feature = "net")))]
const WDT_SLEEP_SLICE_MS: u32 = 500;
/// Phase offset after `interval_executor` (which ticks at phase 0 on the
/// shared 1 Hz monotonic grid).
#[cfg(all(feature = "ble", not(feature = "net")))]
const SESSION_PHASE_OFFSET_US: i64 = 50_000;

#[cfg(all(feature = "ble", not(feature = "net")))]
const _: () = assert!(WDT_SLEEP_SLICE_MS > 0 && WDT_SLEEP_SLICE_MS <= TICK_MS / 2);
#[cfg(all(feature = "ble", not(feature = "net")))]
const _: () = assert!(crate::tasks::ms_to_ticks(WDT_SLEEP_SLICE_MS) > 0);
#[cfg(all(feature = "ble", not(feature = "net")))]
const _: () = assert!(SESSION_PHASE_OFFSET_US > 0 && SESSION_PHASE_OFFSET_US < TICK_PERIOD_US);

const FRAME_BYTES: usize =
    core::mem::size_of::<Metrics>() + core::mem::size_of::<SessionSnapshot>() + 512;
const _: () = assert!(
    FRAME_BYTES + 1536 < STACK_BYTES,
    "session_runtime task frame plus interrupt reserve no longer fits STACK_BYTES"
);

/// Active user weight for ACSM calorie calculation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct UserMetrics {
    pub weight_lbs: u16,
    pub vest_lbs: u16,
}

impl UserMetrics {
    pub const fn default_metrics() -> Self {
        UserMetrics {
            weight_lbs: DEFAULT_WEIGHT_LBS,
            vest_lbs: DEFAULT_VEST_LBS,
        }
    }

    /// Total mass in grams for `program_core::metrics::Metrics::tick`.
    pub const fn weight_grams(&self) -> u64 {
        let lbs = self.weight_lbs as u64 + self.vest_lbs as u64;
        lbs * 45359 / 100
    }
}

static USER_METRICS: Mutex<UserMetrics> = Mutex::new(UserMetrics::default_metrics());

/// Owner decision #3: FTMS is read-only during active Treddy programs unless
/// explicitly enabled (FTMS `STOP` is always honored regardless).
static FTMS_OVERRIDE_ALLOWED: AtomicBool = AtomicBool::new(false);

pub fn user_metrics() -> UserMetrics {
    *lock(&USER_METRICS)
}

pub fn set_user_metrics(weight_lbs: u16, vest_lbs: u16) {
    let mut u = lock(&USER_METRICS);
    u.weight_lbs = if weight_lbs == 0 {
        DEFAULT_WEIGHT_LBS
    } else {
        weight_lbs
    };
    u.vest_lbs = vest_lbs;
}

pub fn weight_grams() -> u64 {
    user_metrics().weight_grams()
}

pub fn ftms_override_allowed() -> bool {
    FTMS_OVERRIDE_ALLOWED.load(Ordering::Relaxed)
}

pub fn set_ftms_override_allowed(allowed: bool) {
    FTMS_OVERRIDE_ALLOWED.store(allowed, Ordering::Relaxed);
}

/// Live RAM-only session metrics snapshot.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SessionSnapshot {
    pub active: bool,
    pub elapsed_s: u32,
    /// Distance in thousandths of a mile (`Metrics::distance_milli`).
    pub distance_milli: u32,
    /// Distance in millimetres (derived from `distance_milli`).
    pub distance_mm: u32,
    /// Vertical gain in tenths of a foot.
    pub vert_tenths_ft: u32,
    /// Calories in tenths of a kcal.
    pub calories: u32,
    pub end_reason: Option<EndReason>,
}

static SNAPSHOT: Mutex<SessionSnapshot> = Mutex::new(SessionSnapshot {
    active: false,
    elapsed_s: 0,
    distance_milli: 0,
    distance_mm: 0,
    vert_tenths_ft: 0,
    calories: 0,
    end_reason: None,
});

/// Convert thousandths of a mile (`0.001 mi`) to millimetres (`1 mi = 1_609_344 mm`).
pub const fn miles_milli_to_mm(distance_milli: u32) -> u32 {
    let mm = (distance_milli as u64).saturating_mul(1_609_344) / 1000;
    if mm > u32::MAX as u64 {
        u32::MAX
    } else {
        mm as u32
    }
}

/// Publish a new live session metrics snapshot into RAM.
pub fn publish(active: bool, m: &Metrics, end_reason: Option<EndReason>) -> SessionSnapshot {
    let distance_milli = m.distance_milli();
    let snap = SessionSnapshot {
        active,
        elapsed_s: m.elapsed_s(),
        distance_milli,
        distance_mm: miles_milli_to_mm(distance_milli),
        vert_tenths_ft: m.vert_feet_tenths(),
        calories: m.calories_tenths(),
        end_reason,
    };
    *lock(&SNAPSHOT) = snap;
    snap
}

/// Read the latest live session snapshot.
pub fn snapshot() -> SessionSnapshot {
    *lock(&SNAPSHOT)
}

/// Distance in METRES and workout elapsed in seconds, for FTMS Treadmill Data.
pub fn ftms_metrics() -> (u32, u16) {
    let s = snapshot();
    (
        ble_core::ftms::miles_milli_to_meters(s.distance_milli),
        s.elapsed_s.min(u16::MAX as u32) as u16,
    )
}

/// Compact summary of the most recently finished run, latched in RAM until
/// acknowledged via [`ack_run`]. Preserves run history and resume cursors
/// across tablet disconnects without ESP32 LittleFS.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct LastCompletedRun {
    pub run_seq: u32,
    pub end_reason: EndReason,
    pub program_crc16: u16,
    pub cur_iv: u16,
    pub iv_elapsed_s: u32,
    pub elapsed_s: u32,
    pub distance_mm: u32,
    pub vert_tenths_ft: u32,
    pub calories: u32,
}

static LAST_RUN: Mutex<Option<LastCompletedRun>> = Mutex::new(None);
static RUN_SEQ: AtomicU32 = AtomicU32::new(0);

/// Compute the canonical non-zero 16-bit CRC-CCITT tag of a program,
/// matching `ble_core::treddy::StagedProgram::canonical_crc16` and
/// `ble_core::treddy::compute_program_crc16` bit-for-bit (`0` unambiguously
/// means "no program").
pub fn program_crc16(prog: Option<&Program>) -> u16 {
    let Some(p) = prog else {
        return 0;
    };
    let ivs = p.intervals();
    if ivs.is_empty() {
        return 0;
    }
    let mut crc = ble_core::treddy::Crc16::new();
    let total = ivs.len().min(ble_core::treddy::MAX_STAGED_INTERVALS) as u8;
    let flags = if p.manual {
        ble_core::treddy::PROG_FLAG_MANUAL
    } else {
        0
    };
    let name = p.name.as_str().as_bytes();
    let n_len = name.len().min(ble_core::treddy::MAX_PROG_NAME_LEN);
    crc.update(&[total, flags, n_len as u8]);
    crc.update(&name[..n_len]);
    for iv in &ivs[..total as usize] {
        let iv_name = iv.name.as_str().as_bytes();
        let iv_len = iv_name.len().min(ble_core::treddy::MAX_INTERVAL_NAME_LEN);
        let dur = (iv.duration_s().min(u16::MAX as u32) as u16).to_le_bytes();
        let spd = iv.speed.get().clamp(0, u8::MAX as i32) as u8;
        let inc = iv.incline.get().clamp(i8::MIN as i32, i8::MAX as i32) as i8;
        crc.update(&[dur[0], dur[1], spd, inc as u8, iv_len as u8]);
        crc.update(&iv_name[..iv_len]);
    }
    crc.finalize_nonzero()
}

/// Latch a finished run in RAM, assigning a monotonic non-zero `run_seq`.
pub fn latch_completed_run(
    end_reason: EndReason,
    program_crc16: u16,
    cur_iv: u16,
    iv_elapsed_s: u32,
    snap: &SessionSnapshot,
) -> u32 {
    let seq = loop {
        let cur = RUN_SEQ.load(Ordering::Relaxed);
        let next = cur.wrapping_add(1).max(1);
        if RUN_SEQ
            .compare_exchange_weak(cur, next, Ordering::Relaxed, Ordering::Relaxed)
            .is_ok()
        {
            break next;
        }
    };
    *lock(&LAST_RUN) = Some(LastCompletedRun {
        run_seq: seq,
        end_reason,
        program_crc16,
        cur_iv,
        iv_elapsed_s,
        elapsed_s: snap.elapsed_s,
        distance_mm: snap.distance_mm,
        vert_tenths_ft: snap.vert_tenths_ft,
        calories: snap.calories,
    });
    seq
}

/// Read the currently latched completed run, if any.
pub fn last_completed_run() -> Option<LastCompletedRun> {
    *lock(&LAST_RUN)
}

/// Clear the latched completed run if its sequence number matches `seq`.
pub fn ack_run(seq: u32) -> bool {
    let mut slot = lock(&LAST_RUN);
    if slot.is_some_and(|r| r.run_seq == seq) {
        *slot = None;
        true
    } else {
        false
    }
}

/// Lightweight RAM-only 1 Hz session tick task for BLE-only builds
/// (`all(feature = "ble", not(feature = "net"))`).
///
/// Subscribes to the task WDT (same contract as `net::session::run`) and
/// maintains live [`SessionSnapshot`] and [`LastCompletedRun`] in RAM with
/// zero flash writes or networking dependencies.
#[cfg(all(feature = "ble", not(feature = "net")))]
pub fn run(ctx: &'static FirmwareContext) -> ! {
    if !wdt::subscribe_current_task() {
        wdt::abort(c"session_runtime: task WDT subscribe failed");
    }
    crate::logi!("session_runtime task started (WDT-supervised, RAM-only)");

    let mut m = Metrics::new();
    let mut active = false;
    let mut cut_by_safety = false;
    let mut final_reason: Option<EndReason> = None;
    let mut last_now = ctx.clock.now();
    let mut prev_speed = 0i32;
    let mut prev_paused = false;
    let mut last_crc16: u16 = 0;
    let mut last_iv: u16 = 0;
    let mut last_iv_elapsed_s: u32 = 0;
    let mut deadman_seen: u32 = lock(&ctx.guarded).app_deadman_expiries;
    let mut crit_next: u64 = lock(&ctx.guarded)
        .controller
        .critical_events()
        .map(|(i, _)| i + 1)
        .max()
        .unwrap_or(0);

    let mut last_deadline = Micros::new(
        cadence::initial_deadline(ctx.clock.now(), TICK_PERIOD_US, SESSION_PHASE_OFFSET_US).get()
            - TICK_PERIOD_US,
    );

    loop {
        let deadline = cadence::next_deadline(last_deadline, ctx.clock.now(), TICK_PERIOD_US);
        while let Some(slice_ms) =
            cadence::sleep_slice_ms(ctx.clock.now(), deadline, WDT_SLEEP_SLICE_MS)
        {
            wdt::feed();
            delay_ms(slice_ms);
        }
        wdt::feed();
        last_deadline = deadline;

        // Program first, then safety lock — mandatory lock order.
        let (running, paused, completed, cur_iv, iv_elapsed_s, crc16) = {
            let p = lock(&ctx.program);
            (
                p.running(),
                p.paused(),
                p.completed(),
                p.current_interval().min(u16::MAX as usize) as u16,
                p.interval_elapsed().clamp(0, u32::MAX as i64) as u32,
                program_crc16(p.program()),
            )
        };
        let now = ctx.clock.now();
        let (speed_tenths, incline_half, safety_recorded, fault, app_left) = {
            let g = lock(&ctx.guarded);
            let mut recorded = false;
            for (idx, text) in g.controller.critical_events() {
                if idx >= crit_next {
                    recorded |= !metrics::is_owner_release(text);
                    crit_next = crit_next.max(idx + 1);
                }
            }
            let app_left = g.app_deadman_expiries != deadman_seen;
            deadman_seen = g.app_deadman_expiries;
            (
                g.controller.speed_tenths().get(),
                g.controller.incline_half_percent().get(),
                recorded,
                g.controller.fault_latched(),
                app_left,
            )
        };

        let dt_ms = ((now - last_now).get() / 1000).clamp(0, u32::MAX as i64) as u32;
        last_now = now;
        let cut = metrics::safety_cut(prev_speed, speed_tenths, safety_recorded, fault);
        prev_speed = speed_tenths;

        let moving = speed_tenths > 0;
        let live = metrics::session_live(moving, running);

        if live && !active {
            m = Metrics::new();
            cut_by_safety = false;
            active = true;
            final_reason = None;
            last_crc16 = crc16;
            last_iv = cur_iv;
            last_iv_elapsed_s = iv_elapsed_s;
        }

        if active && running && prev_paused && !paused {
            cut_by_safety = false;
        }
        prev_paused = paused;
        if active && (cut || app_left) {
            cut_by_safety = true;
        }

        if active && live {
            if crc16 != 0 {
                last_crc16 = crc16;
                last_iv = cur_iv;
                last_iv_elapsed_s = iv_elapsed_s;
            }
            m.tick(dt_ms, paused, speed_tenths, incline_half, weight_grams());
        }

        if active && !live {
            active = false;
            let reason = metrics::end_reason(completed, cut_by_safety);
            final_reason = Some(reason);
            let snap = publish(false, &m, final_reason);
            latch_completed_run(reason, last_crc16, last_iv, last_iv_elapsed_s, &snap);
            crate::logi!(
                "session_runtime: ended {} (safety cut: {})",
                reason.as_str(),
                cut_by_safety
            );
        } else {
            publish(active, &m, final_reason);
        }
    }
}
