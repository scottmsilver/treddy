//! Passive bus observation: the motor's own `hmph`/`inc` reports decoded into
//! the speed and incline the belt is actually at, plus a coalescing ring of
//! the KV traffic (formerly the `kv` `/ws` frames and the status `motor` map; today the motor map is read only through the QEMU shim's `bus_map` verb)
//! (Pi-parity plan v2, WP-C).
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
//! parts that are logic (decode, coalescing, bounds, JSON shape, the seqlock)
//! run on the host. It is not part of the differential against the C++ core.
//!
//! Two stores, two jobs:
//!  * [`ObsCell`]: the latest decoded speed and incline. A single-writer
//!    seqlock over atomics: the serial task writes, any task reads, nobody
//!    waits and nobody allocates.
//!  * [`KvRing`]: the last value per (source, key), with a pending flag so a
//!    key that changed N times between two pushes is sent once. Plain
//!    data; the caller wraps it in whatever lock it likes and must never block
//!    the serial loop on it.

use crate::fixed_str::FixedStr;
use crate::kv::{decode_incline_hex, decode_speed_hex};
use crate::units::{InclineHalfPct, SpeedTenths};
use core::sync::atomic::{fence, AtomicU32, Ordering};

/// A reading older than this is no longer "what the belt is doing". The motor
/// reports each key about once per 14-key cycle (~1 s); several missed cycles
/// means the tap is silent, and a stale speed shown as live is worse than none.
pub const STALE_MS: u32 = 5_000;

/// Which wire a pair was heard on.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Source {
    Motor,
    Console,
}

impl Source {
    pub const fn name(self) -> &'static str {
        match self {
            Source::Motor => "motor",
            Source::Console => "console",
        }
    }
}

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
// KvRing
// ---------------------------------------------------------------------------

/// Longest key and value the ring keeps. The treadmill's keys are 2-4 bytes
/// and its values a few hex digits; anything longer is not bus data worth a
/// debug frame, and a fixed small entry is what keeps the ring ~1 KB.
pub const KEY_MAX: usize = 8;
pub const VALUE_MAX: usize = 16;

/// Longest rendered `kv` frame:
/// `{"type":"kv","ts":4294967.295,"source":"console","key":"<8>","value":"<16>"}`.
pub const KV_FRAME_MAX: usize = 96;

#[derive(Clone, Copy, Debug)]
pub struct KvEntry {
    pub source: Source,
    pub key: FixedStr<KEY_MAX>,
    pub value: FixedStr<VALUE_MAX>,
    pub ts_ms: u32,
}

#[derive(Clone, Copy)]
struct Slot {
    used: bool,
    pending: bool,
    seq: u64,
    e: KvEntry,
}

const EMPTY_SLOT: Slot = Slot {
    used: false,
    pending: false,
    seq: 0,
    e: KvEntry {
        source: Source::Motor,
        key: FixedStr::new(),
        value: FixedStr::new(),
        ts_ms: 0,
    },
};

/// A byte that may sit between two `"` with no escaping: printable ASCII
/// except space, quote and backslash. Bus bytes are untrusted, and escaping
/// (or truncating) them would make the debug feed lie about what was heard, so
/// a pair with any other byte is refused whole and counted.
const fn plain(b: u8) -> bool {
    b > 0x20 && b < 0x7f && b != b'"' && b != b'\\'
}

fn plain_str(s: &str, max: usize, allow_empty: bool) -> bool {
    (allow_empty || !s.is_empty()) && s.len() <= max && s.bytes().all(plain)
}

/// Last value per (source, key), coalescing, bounded, allocation-free.
pub struct KvRing {
    slots: [Slot; KvRing::CAPACITY],
    next_seq: u64,
    dropped: u32,
    rejected: u32,
}

impl KvRing {
    /// The 14-key cycle on each wire is 28 distinct keys, with a little room
    /// for the odd extra.
    pub const CAPACITY: usize = 32;

    pub const fn new() -> Self {
        KvRing {
            slots: [EMPTY_SLOT; KvRing::CAPACITY],
            next_seq: 1,
            dropped: 0,
            rejected: 0,
        }
    }

    /// Record `key=value`. Same (source, key) as an existing entry updates it
    /// in place and re-arms it for sending (coalescing). A new key takes a
    /// free slot, else reclaims the oldest already-delivered one, else is
    /// DROPPED AND COUNTED: a flood of distinct junk keys must not evict
    /// readings nobody has seen yet.
    pub fn push(&mut self, source: Source, key: &str, value: &str, ts_ms: u32) {
        if !plain_str(key, KEY_MAX, false) || !plain_str(value, VALUE_MAX, true) {
            self.rejected = self.rejected.saturating_add(1);
            return;
        }
        let seq = self.next_seq;
        self.next_seq = self.next_seq.wrapping_add(1);

        let mut found: Option<usize> = None;
        let mut free: Option<usize> = None;
        let mut oldest_delivered: Option<usize> = None;
        for (i, s) in self.slots.iter().enumerate() {
            if !s.used {
                free = free.or(Some(i));
            } else if s.e.source == source && s.e.key.as_str() == key {
                found = Some(i);
                break;
            } else if !s.pending
                && oldest_delivered.map_or(true, |o| s.seq < self.slots[o].seq)
            {
                oldest_delivered = Some(i);
            }
        }
        let Some(i) = found.or(free).or(oldest_delivered) else {
            self.dropped = self.dropped.saturating_add(1);
            return;
        };
        let slot = &mut self.slots[i];
        // A key still waiting to be sent KEEPS ITS PLACE IN LINE: moving it to
        // the back on every update let the first keys of a cycle win every
        // drain and starve the rest while the bus kept cycling.
        if !(slot.used && slot.pending) {
            slot.seq = seq;
        }
        slot.used = true;
        slot.pending = true;
        slot.e.source = source;
        slot.e.key = FixedStr::from_str_truncating(key);
        slot.e.value = FixedStr::from_str_truncating(value);
        slot.e.ts_ms = ts_ms;
    }

    /// Number of entries waiting to be sent.
    pub fn pending(&self) -> usize {
        self.slots.iter().filter(|s| s.used && s.pending).count()
    }

    /// Take the longest-waiting pending entry. The entry stays in the ring as
    /// the latest value of its key.
    pub fn pop_pending(&mut self) -> Option<KvEntry> {
        let mut best: Option<usize> = None;
        for (i, s) in self.slots.iter().enumerate() {
            if s.used && s.pending && best.map_or(true, |b| s.seq < self.slots[b].seq) {
                best = Some(i);
            }
        }
        let i = best?;
        self.slots[i].pending = false;
        Some(self.slots[i].e)
    }

    /// New keys refused because every slot held an unsent reading.
    pub fn dropped(&self) -> u32 {
        self.dropped
    }

    /// Pairs refused for length or for bytes that are not safe to render.
    pub fn rejected(&self) -> u32 {
        self.rejected
    }

    /// `{"hmph":"78","inc":"A"}` for one source: the status `motor` map. `{}`
    /// when nothing was heard. Keys and values are `plain`, so no escaping.
    pub fn write_latest_json<W: core::fmt::Write>(&self, source: Source, w: &mut W) -> core::fmt::Result {
        w.write_str("{")?;
        let mut first = true;
        for s in self.slots.iter().filter(|s| s.used && s.e.source == source) {
            if !first {
                w.write_str(",")?;
            }
            first = false;
            write!(w, "\"{}\":\"{}\"", s.e.key.as_str(), s.e.value.as_str())?;
        }
        w.write_str("}")
    }
}

impl Default for KvRing {
    fn default() -> Self {
        Self::new()
    }
}

/// `{"type":"kv","ts":12.345,"source":"motor","key":"hmph","value":"78"}`:
/// the shape the app's `KVMessage` decodes. `ts` is seconds since boot.
pub fn write_kv_json<W: core::fmt::Write>(w: &mut W, e: &KvEntry) -> core::fmt::Result {
    write!(
        w,
        "{{\"type\":\"kv\",\"ts\":{}.{:03},\"source\":\"{}\",\"key\":\"{}\",\"value\":\"{}\"}}",
        e.ts_ms / 1000,
        e.ts_ms % 1000,
        e.source.name(),
        e.key.as_str(),
        e.value.as_str()
    )
}

// ---------------------------------------------------------------------------
// The one entry point the serial engine calls
// ---------------------------------------------------------------------------

/// Observe one parsed `key=value` heard on `source`.
///
/// Decodes a MOTOR `hmph`/`inc` into `cell` (a value that does not decode is
/// ignored, not guessed at, and the old reading ages out on its own), and
/// records the pair in `ring` when the caller managed to get hold of it. The
/// cell is updated even without the ring, so contention on the ring costs a
/// debug frame and never a reading.
///
/// No allocation, no blocking, no unsafe, and nothing here can see anything
/// but its arguments.
pub fn observe_pair(
    source: Source,
    key: &str,
    value: &str,
    now_ms: u32,
    cell: &ObsCell,
    ring: Option<&mut KvRing>,
) {
    if source == Source::Motor {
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
    if let Some(r) = ring {
        r.push(source, key, value, now_ms);
    }
}
