//! Bus observation: what the motor and console are actually saying.
//!
//! WP-C (Pi-parity plan v2). The serial engine hands every parsed `key=value`
//! it hears on either tap to [`note_pair`]; the API, `/ws` and BLE tiers read
//! the result through [`observed`], [`observed_parts`], [`write_motor_map`]
//! and [`write_kv_frames`].
//!
//! PASSIVE, BY CONSTRUCTION. Nothing here receives the safety controller or the
//! `Guarded` struct, so a motor reading cannot move the mode, the relay, a
//! lease or a fault. The decoding and the ring are `safety_core::observe`,
//! host-tested, including a test that one controller script ends in the same
//! state with and without a shouting motor tap. The motor's `hmph` is what the
//! belt is doing; the safety core still decides what the belt is allowed to do
//! from the console path alone.
//!
//! TWO STORES, because their readers differ:
//!  * `CELL`, the latest decoded speed and incline: a lock-free seqlock the
//!    serial task writes and anyone reads. Always updated.
//!  * `RING`, the last value per key with a pending flag, behind a `Mutex`.
//!    The serial task only ever `try_lock`s it, so a slow `/ws` render can cost
//!    the Debug feed one pair (counted in `CONTENDED`) and can never delay the
//!    5 ms serial loop. Everything else takes the lock for a few microseconds.
//!
//! No FFI, and compiler-enforced: like `context.rs` and `control.rs`, the
//! decoding of untrusted bus bytes must not be able to grow an `unsafe` block.

#![forbid(unsafe_code)]
// The consumers are the network tier; the safety-only image has none of them.
#![cfg_attr(not(feature = "net"), allow(dead_code))]

use core::sync::atomic::{AtomicU32, Ordering};
use safety_core::observe::{
    observe_pair, write_kv_json, KvRing, ObsCell, Observed, Source, KV_FRAME_MAX,
};
use safety_core::units::{InclineHalfPct, Micros, SpeedTenths};
use safety_core::FixedStr;
use std::sync::{Mutex, MutexGuard, TryLockError};

static CELL: ObsCell = ObsCell::new();
static RING: Mutex<KvRing> = Mutex::new(KvRing::new());
/// Pairs the serial task skipped recording because a reader held `RING`.
static CONTENDED: AtomicU32 = AtomicU32::new(0);

/// `kv` frames one `/ws` push may carry. A push is once a second and a wire
/// cycle is 14 keys, so a busy bus backs up at most a few seconds, and
/// coalescing means the backlog is the latest values, not a queue of stale
/// ones.
pub const KV_FRAMES_PER_PUSH: usize = 6;

/// Bytes one render of the `kv` `/ws` frames may take: the frames, newline
/// separated (`net::session::push_frames` splits them, one WebSocket message
/// each). On the httpd stack, so it is counted in `PUSH_FRAME_BYTES`.
pub const KV_FRAME_BUF: usize = KV_FRAMES_PER_PUSH * (KV_FRAME_MAX + 1);

const _: () = assert!(KV_FRAMES_PER_PUSH >= 1);

fn ms(now: Micros) -> u32 {
    // Wrapping on purpose: ages are compared with `wrapping_sub`.
    (now.get() / 1000) as u32
}

fn lock_ring() -> MutexGuard<'static, KvRing> {
    RING.lock().unwrap_or_else(|e| e.into_inner())
}

/// Force the ring's lazy mutex into existence. `std::sync::Mutex` creates its
/// pthread mutex on first use, which allocates; doing that inside the serial
/// loop's first `try_lock` (with the safety lock held) would put an allocation
/// on the one path that must have none. The serial task calls this once before
/// its loop.
pub fn init() {
    drop(lock_ring());
}

/// Record one parsed pair heard on a tap. SERIAL ENGINE ONLY (the cell is
/// single-writer). Allocation-free, never blocks, never fails.
pub fn note_pair(source: Source, key: &str, value: &str, now: Micros) {
    let now_ms = ms(now);
    match RING.try_lock() {
        Ok(mut r) => observe_pair(source, key, value, now_ms, &CELL, Some(&mut r)),
        Err(TryLockError::Poisoned(p)) => {
            observe_pair(source, key, value, now_ms, &CELL, Some(&mut p.into_inner()))
        }
        Err(TryLockError::WouldBlock) => {
            CONTENDED.fetch_add(1, Ordering::Relaxed);
            observe_pair(source, key, value, now_ms, &CELL, None);
        }
    }
}

/// The motor's own latest report of belt speed and incline, each independently
/// fresh or absent. This is what the belt IS doing, as opposed to what was
/// commanded.
pub fn observed_parts() -> Observed {
    // Clock sampled after the snapshot (see `ObsCell::read_at`).
    CELL.read_at(|| ms(crate::CTX.clock.now()))
}

/// Both halves, or `None` when either is missing or stale.
#[allow(dead_code)] // WP0 contract hook: WP-B, D and G are the consumers.
pub fn observed() -> Option<(SpeedTenths, InclineHalfPct)> {
    observed_parts().both()
}

/// Append the decoded motor KV map to a status body as ONE complete JSON
/// object, `{"hmph":"78","inc":"A"}`, or `{}` if nothing was heard (the Pi's
/// status `motor` field). The caller writes the `"motor":` key.
#[allow(dead_code)] // WP0 contract hook: net::api (WP-D) is the consumer.
pub fn write_motor_map<W: core::fmt::Write>(out: &mut W) -> core::fmt::Result {
    lock_ring().write_latest_json(Source::Motor, out)
}

/// Render the pending `{"type":"kv",...}` frames for `/ws`: up to
/// [`KV_FRAMES_PER_PUSH`], oldest first, separated by `\n`. Writes nothing when
/// nothing changed since the last push.
pub fn write_kv_frames<W: core::fmt::Write>(out: &mut W) -> core::fmt::Result {
    let mut r = lock_ring();
    for n in 0..KV_FRAMES_PER_PUSH {
        let Some(e) = r.pop_pending() else {
            break;
        };
        // Rendered whole into a bounded local first: a frame that did not fit
        // would otherwise be truncated into invalid JSON mid-message.
        let mut one: FixedStr<KV_FRAME_MAX> = FixedStr::new();
        write_kv_json(&mut one, &e)?;
        if n > 0 {
            out.write_char('\n')?;
        }
        out.write_str(one.as_str())?;
    }
    Ok(())
}

/// Counters for the debug surface: (dropped new keys, rejected pairs, pairs
/// skipped because a reader held the ring, entries pending).
#[allow(dead_code)] // QEMU `bus_state` verb and WP-D's debug surface.
pub fn counters() -> (u32, u32, u32, usize) {
    let r = lock_ring();
    (
        r.dropped(),
        r.rejected(),
        CONTENDED.load(Ordering::Relaxed),
        r.pending(),
    )
}
