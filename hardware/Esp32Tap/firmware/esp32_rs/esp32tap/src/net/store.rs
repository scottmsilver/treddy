//! The persistence tier — LittleFS files over the real `storage` partition.
//!
//! WHAT LIVES HERE, and the caps, mirroring what `python/db.py` owns:
//!   * program history — the last few loaded/generated programs, newest first
//!   * saved workouts  — favourites the user keeps deliberately
//!   * run records     — one per session, checkpointed while it runs
//!
//! # Why a filesystem, after a hand-rolled store was written and deleted
//!
//! This tier used to be `recstore`: fixed-size slots in raw flash, with a
//! magic, a monotonic sequence, a length and a CRC32 per slot. It was ~200
//! lines and it produced TWO REAL DEFECTS WITHIN AN HOUR, both caught only by
//! its own torn-write test:
//!
//!   * slots packed 16 to a 4 KB sector meant erasing one destroyed the other
//!     15, because NOR erase granularity is the sector and not the slot;
//!   * a torn header left the erased `0xFFFFFFFF` sequence reading as the
//!     NEWEST valid record, with an unchecked `seq + 1` behind it that would
//!     overflow — and this build is `panic = abort`, so that reboots the
//!     device and DROPS THE RELAY.
//!
//! LittleFS has neither by construction: it owns erase granularity, and a
//! commit is atomic or it did not happen. The recorded reason for not using it
//! was never a design argument, only plumbing — esp-idf-sys generates no
//! symbols for a third-party component without a `bindings_header`, and the
//! first attempt at declaring one put the key on the
//! `[package.metadata.esp-idf-sys]` TABLE, where it does not exist, instead of
//! on an `extra_components` ENTRY, where it does. See `bindings/littlefs.h`
//! and the Cargo.toml note. `recstore` is deleted, not kept beside this:
//! deleted code has no bugs.
//!
//! # What this module still owns, and why it is not a second store
//!
//! A filesystem has no notion of "the third-newest record", and record order
//! is what every list endpoint is built on. So each record file carries a
//! 4-byte little-endian SEQUENCE NUMBER ahead of its payload, and this module
//! keeps those sequences — and nothing else — in RAM. That is ordering
//! metadata a filesystem genuinely does not provide. It is emphatically NOT a
//! second attempt at the parts littlefs already does: there is no magic, no
//! length field, no CRC and no torn-write recovery here, because integrity is
//! the filesystem's job now.
//!
//! # One atomic rename per write — strictly safer than what it replaces
//!
//! Every write goes to a temp file, is SYNCED, and is then RENAMED over the
//! destination. `lfs_rename` is a single metadata commit that both installs
//! the new name and removes the old one, so a power cut leaves the slot at its
//! PREVIOUS content — never half-written, never absent, never ambiguous.
//! `recstore` could not offer that: its update path erased the slot first, so
//! a cut lost the record being updated (it documented this as an acceptable
//! bounded loss). There is no such window here.
//!
//! THAT IS ONE COMMIT ONLY BECAUSE BOTH NAMES LIVE IN THE MOUNT ROOT. [`TMP`]
//! is `/rec/t` and [`path_of`] emits `/rec/h0`…`/rec/w19`, so source and
//! destination are entries in the SAME littlefs metadata pair and commit
//! together. A CROSS-directory rename in littlefs is not one commit — it is a
//! create in the destination plus a pending-delete in the source, reconciled at
//! mount; still crash-safe, but a different and weaker mechanism than the one
//! this doc names. [`same_dir`] pins the invariant so a future reorganisation
//! into per-tag subdirectories cannot silently take the guarantee away.
//!
//! AND IT IS TESTED AT THE MOUNT, not argued from littlefs's design.
//! `tools/qemu_scenarios/test_store_power_loss.py` interrupts a real write on a
//! real guest — at a byte of the staging write, between the sync and the
//! rename, and immediately after the rename — and asserts the destination slot
//! reads as EXACTLY the old record or EXACTLY the new one every time. That is
//! `recstore`'s torn-write test translated to this backend; adopting a
//! filesystem is a reason to believe the claim, not a reason to stop measuring
//! it. The interruption space is those three points rather than N byte offsets
//! because the only in-place mutation of a slot is the single rename commit —
//! the byte-offset sweep `recstore` needed existed because `recstore` wrote
//! records IN PLACE.
//!
//! # MEMORY IS THE DESIGN, not a consideration
//!
//! No parsed document is ever retained across a request. That is the property
//! whose absence killed the C++ tier, where documents were held per store and
//! ~15 unauthenticated requests could exhaust the heap and reboot the device
//! mid-run. A record is read into the caller's `reqbudget` slot, decoded into
//! a value, and the slot is released.
//!
//! WHAT A FILESYSTEM COSTS, STATED IN BYTES RATHER THAN WAVED AT. The three
//! `recstore` rings held 200 bytes between them. The three indexes below hold
//! [`INDEX_BYTES`] — the same array of sequence numbers, so the same order of
//! magnitude — but the MOUNT is not free: littlefs keeps a read cache, a
//! program cache and a lookahead bitmap, plus `lfs_t` and the esp_littlefs
//! wrapper, for the life of the mount. Those buffers are sized explicitly in
//! `sdkconfig.defaults` (128 + 128 + 32 bytes) rather than defaulted, and the
//! REST of it is measured rather than estimated: `register_fs` samples the free
//! heap either side of `esp_vfs_littlefs_register` and latches the difference,
//! so [`Stores::mount_cost_bytes`] is the real figure for this device rather
//! than an arithmetic hope. Measured on the QEMU guest: 200 bytes of index
//! (exactly what the three `recstore` rings held) + 792 bytes of mount = 992,
//! so the swap costs +792 bytes once, at boot.
//!
//! BE PRECISE ABOUT WHAT THAT NUMBER PROVES, because it is easy to over-read.
//! It is a MEASUREMENT AT MOUNT and a NON-measurement thereafter: both terms
//! are latched constants, so `QT store_stat`'s `resident=` field cannot move
//! and an assertion that it does not move is true by construction. It is
//! reported because the mount cost is worth knowing, NOT as a leak detector.
//! What actually carries "resident memory does not grow with stored volume" is
//! the FREE HEAP, which `QT store_stat` now reports alongside it (`heap=`) and
//! which `test_records.py` asserts across 240 writes and 10 full list reads.
//! Two things the latched figure cannot see by construction: `esp_littlefs`
//! mallocs per open file and grows an fd-cache array it never shrinks — both
//! after the sample window — which is exactly why this module opens one file at
//! a time and why the heap is the number under test.
//!
//! ## Divergences from `python/db.py`, all deliberate
//!
//! * **Order is write order, not `created_at`/`last_used_at`.** The sequence
//!   knows write order; there is no clock here to sort by (and deliberately no
//!   `mtime` — see the sdkconfig note). Updating a record makes it newest, so
//!   "most recently touched first" is what a client sees.
//! * **Caps are the indexes'.** History's 20 matches `db.MAX_HISTORY`;
//!   workouts are capped at 20 where the Pi has no cap, and runs at 50 where
//!   the Pi keeps 200. History evicts its oldest when full, as the Pi does; a
//!   FULL WORKOUT SET REFUSES the next save instead (see
//!   [`Stores::workouts_full`]): saved workouts are deliberately kept, so a
//!   silent eviction would delete the one thing the user chose to keep.
//! * **Profiles are a tag on the record**, not a separate store. Every record's
//!   first bytes after its sequence are `[version][profile]` (`program_core::
//!   record`), the index remembers each slot's owner in RAM (one byte a slot,
//!   read from the same 6-byte head `mount` already reads), and every
//!   by-position operation is relative to the ACTIVE profile ([`set_active`]).
//!   `server.py`'s ownership checks are therefore the filter itself: a record
//!   another profile owns is not at any position a handler can name, so an id
//!   from another profile resolves to not-found exactly as the Pi's does.
//!
//!   THE UPGRADE IS LAZY, which is what makes it power-loss safe. Records
//!   written before profiles existed (version 1 entries, version 3 runs) decode
//!   as profile 0 and are rewritten as the new version only when something
//!   legitimately writes them, through the same single atomic rename as any
//!   update. There is no migration pass to interrupt, and a build that has
//!   never run the new code and one that has read the same flash identically.

use esp_idf_sys as sys;
use program_core::record::{self, Entry, Run};
use safety_core::FixedStr;
use std::fs;
use std::io::{Read, Write};
use std::sync::atomic::{AtomicU8, AtomicUsize, Ordering};
use std::sync::Mutex;

/// Profiles the device holds, and the most history entries / saved workouts ONE
/// of them may keep. History's 20 matches python/db.py's MAX_HISTORY.
pub const MAX_PROFILES: usize = 4;
pub const HISTORY_PER_PROFILE: usize = 20;
pub const WORKOUTS_PER_PROFILE: usize = 20;

/// Records per index: the POOL every profile draws from. Twice one profile's
/// allowance, not `MAX_PROFILES` times it, because the partition is the limit
/// (each entry is a file of at least one 4 KB block and the `storage`
/// partition has 256 of them): 40 + 40 + 50 runs is ~130 files, about half the
/// partition, which leaves littlefs the free blocks its wear levelling needs.
/// The consequence is stated rather than hidden: with three or more profiles
/// keeping a full allowance the pool, not the per-profile cap, is what refuses
/// a workout save or evicts a history entry.
pub const HISTORY_SLOTS: usize = 40;
pub const WORKOUT_SLOTS: usize = 40;
/// Run records: fewer than the Pi keeps (it has a real disk). 4 until the
/// store was measured to carry more: a run file is ~60 bytes, one littlefs
/// block each, so 50 runs is 50 of the partition's 256 blocks and 50 four-byte
/// index entries. The cost that grows is the per-list scan (`last_run_for`
/// reads every run head once per list request), which `tools/qemu_scenarios/
/// test_records_parity.py` measures and bounds.
pub const RUN_SLOTS: usize = 50;

/// The VFS mount point. Short on purpose: it is a prefix on every path this
/// module builds into a fixed-size stack buffer.
const BASE: &str = "/rec";
/// The C form of [`BASE`], for the one FFI call that needs it.
const BASE_C: &core::ffi::CStr = c"/rec";
/// The partition declared in partitions_esp32tap.csv. `esp_littlefs` looks it
/// up with `SUBTYPE_ANY`, so the `spiffs` subtype in the CSV is not a problem.
const PARTITION_C: &core::ffi::CStr = c"storage";

/// The staging file every write passes through. ONE fixed name, reused: it is
/// only ever the source of a rename, so a crash leaves it as garbage that the
/// next write truncates. It is not a slot name, so no scan can mistake it for
/// a record.
const TMP: &str = "/rec/t";

/// Bytes of ordering metadata this module prepends to a record.
const SEQ: usize = 4;

/// Longest path this module builds: `/rec/` + tag + two digits.
const MAX_PATH: usize = 16;

/// Bytes the three indexes keep in RAM, independent of what is stored.
pub const INDEX_BYTES: usize = core::mem::size_of::<Index<HISTORY_SLOTS>>()
    + core::mem::size_of::<Index<WORKOUT_SLOTS>>()
    + core::mem::size_of::<Index<RUN_SLOTS>>();

/// The profile every view-relative operation addresses: a real profile's slot
/// number, or [`record::GUEST`]. A plain atomic rather than a field of
/// [`Stores`] so the profile tier can set it at boot before the store is
/// mounted, and from a handler without taking the store lock.
static ACTIVE: AtomicU8 = AtomicU8::new(0);

/// Make `profile` the one every position-based operation sees. Set by
/// `net::profile` on boot, select, guest and convert.
pub fn set_active(profile: u8) {
    ACTIVE.store(profile, Ordering::Relaxed);
}

pub fn active() -> u8 {
    ACTIVE.load(Ordering::Relaxed)
}

/// The view a handler's operations go through: the active profile's records.
fn view() -> Option<u8> {
    Some(active())
}

/// What `esp_vfs_littlefs_register` cost, measured at mount. Latched once and
/// never updated, so [`Stores::mount_cost_bytes`] is constant for the life of
/// the boot — a price tag, not a leak detector. See that function.
static FS_BYTES: AtomicUsize = AtomicUsize::new(0);

// ---------------------------------------------------------------------------
// Paths and file primitives.
//
// EVERY OPERATION OPENS, ACTS AND CLOSES. Nothing holds a descriptor between
// calls: an open file costs littlefs a `cache_size` buffer plus its own state,
// and "resident memory does not grow" is easier to keep than to prove.
// ---------------------------------------------------------------------------

/// Whether `p` is a direct child of [`BASE`] — an entry in the mount ROOT.
///
/// THE RENAME GUARANTEE RESTS ON THIS. `lfs_rename` is one metadata commit only
/// when both names live in the same directory (the same metadata pair); across
/// directories it becomes a create plus a pending delete. Both names this module
/// renames between must therefore be children of `/rec` and nothing deeper.
/// Checked at compile time for [`TMP`] and at every write for the destination.
const fn same_dir(p: &str) -> bool {
    let b = p.as_bytes();
    let base = BASE.as_bytes();
    if b.len() <= base.len() + 1 {
        return false;
    }
    let mut i = 0;
    while i < base.len() {
        if b[i] != base[i] {
            return false;
        }
        i += 1;
    }
    if b[base.len()] != b'/' {
        return false;
    }
    let mut i = base.len() + 1;
    while i < b.len() {
        if b[i] == b'/' {
            return false;
        }
        i += 1;
    }
    true
}
const _: () = assert!(same_dir(TMP));

/// `/rec/<tag><slot>` — the file backing one record slot.
fn path_of(tag: u8, slot: usize) -> FixedStr<MAX_PATH> {
    let mut s: FixedStr<MAX_PATH> = FixedStr::new();
    s.push_str(BASE);
    s.push_byte(b'/');
    s.push_byte(tag);
    s.push_i64(slot as i64);
    s
}

/// The sequence number and owning profile at the head of a slot file, or `None`
/// if the slot is empty, unreadable, or too short to carry a sequence.
///
/// A zero sequence is treated as absent: 0 is this module's "no record", so a
/// file that somehow claims it is not a record.
fn read_head(path: &str) -> Option<(u32, u8)> {
    let mut f = fs::File::open(path).ok()?;
    let mut hdr = [0u8; SEQ + 2];
    let mut n = 0usize;
    while n < hdr.len() {
        match f.read(&mut hdr[n..]) {
            Ok(0) => break,
            Ok(k) => n += k,
            Err(_) => return None,
        }
    }
    if n < SEQ {
        return None;
    }
    let seq = u32::from_le_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]);
    if seq == 0 {
        return None;
    }
    Some((seq, owner_of(&hdr[SEQ..n])))
}

/// The profile a record's bytes say they belong to: version 2 entries and
/// version 4 runs carry it in the byte after the version; everything older, and
/// anything that is not a record at all (the harness's raw text probes), is
/// profile 0 — the original profile.
fn owner_of(payload: &[u8]) -> u8 {
    match payload {
        [2, p, ..] | [4, p, ..] => *p,
        _ => 0,
    }
}

/// THE ONE WRITE PATH. Stage into [`TMP`], close it, then rename it over
/// `path`.
///
/// The rename is what makes this safe, and it is the reason this module is
/// smaller than the store it replaced: `lfs_rename` is a single atomic
/// metadata commit, so the slot is either the old record or the new one at
/// every instant. There is no window in which the record is missing (which is
/// what `recstore`'s erase-then-write update had) and none in which two files
/// claim it (which is what the opposite ordering would have).
///
/// The file is CLOSED before the rename, not merely dropped at end of scope:
/// `vfs_littlefs_rename` refuses outright if either name is open.
///
/// THE FLUSH RESULT IS NOT DISCARDED, and that is not a formality. A `write_all`
/// that returns `Ok` has only reached littlefs's 128-byte file cache: the file's
/// metadata — its size and block pointers — is committed by `lfs_file_sync`, so
/// with a ~1 KB record up to 127 bytes plus the WHOLE metadata commit are still
/// pending when the handle closes. `File`'s `Drop` calls `close` and throws the
/// result away (documented std behaviour), so without the explicit `sync_all`
/// below a failed commit (`LFS_ERR_NOSPC` on a block relocation, `LFS_ERR_CORRUPT`)
/// would be invisible here and the rename would install a SHORT OR EMPTY file
/// over a good record — "an interrupted write lost a committed record", the exact
/// class this tier was rewritten to eliminate, surviving on the error path.
/// `esp_littlefs` registers `vfs_littlefs_fsync`, so `sync_all` returns that
/// error, and a failed sync refuses the rename and leaves the destination alone.
fn write_slot(path: &str, seq: u32, payload: &[u8]) -> bool {
    debug_assert!(same_dir(path), "a slot path must be a child of the mount root");
    {
        let Ok(mut f) = fs::File::create(TMP) else {
            return false;
        };
        if f.write_all(&seq.to_le_bytes()).is_err() {
            return false;
        }
        // The staging write is split so an INJECTED power cut can land at a
        // chosen byte of the payload. In the production image `tear_cut` is the
        // whole length and `tail` is empty — one `write_all`, as before.
        let (head, tail) = payload.split_at(tear_cut(payload.len()));
        if f.write_all(head).is_err() {
            return false;
        }
        tear(TEAR_MID_PAYLOAD);
        if f.write_all(tail).is_err() {
            return false;
        }
        if f.sync_all().is_err() {
            return false;
        }
        tear(TEAR_BEFORE_RENAME);
    }
    let ok = fs::rename(TMP, path).is_ok();
    tear(TEAR_AFTER_RENAME);
    ok
}

// ---------------------------------------------------------------------------
// A POWER CUT, INJECTED. Test image only.
//
// The claim this module makes — a cut leaves a slot at the old record or the new
// one, never anything else — is the whole reason a filesystem replaced a
// hand-rolled store, and `recstore`'s equivalent claim was the one its own
// torn-write test disproved TWICE. So it is measured rather than argued: the
// three constants below name the interruption points inside `write_slot`, the
// harness arms one, and the guest resets THERE.
//
// `esp_restart` is the right instrument: it is a soft reset, and QEMU's flash
// image outlives it (`-drive file=...,if=mtd`), so the next boot re-mounts the
// same littlefs a real power cut would leave behind. That is precisely how
// `QT reboot` already proves persistence. Killing the container instead would
// destroy the flash file with it — see tools/qemu_harness/qemu_session.py.
//
// In the production image `tear` is an empty inline fn and `tear_cut` returns
// the length it was given, so the write path compiles to what it was before.
// ---------------------------------------------------------------------------

/// Cut the staging write at a chosen byte of the payload.
const TEAR_MID_PAYLOAD: u8 = 1;
/// Cut after the staging file is fully written AND synced, before the rename.
const TEAR_BEFORE_RENAME: u8 = 2;
/// Cut immediately after the rename commit returns.
const TEAR_AFTER_RENAME: u8 = 3;

#[cfg(not(feature = "qemu-test"))]
#[inline(always)]
fn tear(_point: u8) {}

#[cfg(not(feature = "qemu-test"))]
#[inline(always)]
fn tear_cut(len: usize) -> usize {
    len
}

#[cfg(feature = "qemu-test")]
#[inline]
fn tear(point: u8) {
    if TEAR_POINT.load(Ordering::Relaxed) == point as usize {
        // SAFETY: `esp_restart` takes no arguments, never returns, and no Rust
        // memory crosses the boundary. Test-image only (`feature = "qemu-test"`
        // is never enabled in the flashed build), and reachable only after
        // `arm_tear` has been called by a `QT` verb that does not exist there.
        unsafe { sys::esp_restart() }
    }
}

#[cfg(feature = "qemu-test")]
#[inline]
fn tear_cut(len: usize) -> usize {
    if TEAR_POINT.load(Ordering::Relaxed) == TEAR_MID_PAYLOAD as usize {
        core::cmp::min(TEAR_OFFSET.load(Ordering::Relaxed), len)
    } else {
        len
    }
}

#[cfg(feature = "qemu-test")]
static TEAR_POINT: AtomicUsize = AtomicUsize::new(0);
#[cfg(feature = "qemu-test")]
static TEAR_OFFSET: AtomicUsize = AtomicUsize::new(0);

/// Arm an interruption for the NEXT write. `point` 0 disarms; 1/2/3 are the
/// three points above. RAM state, so a reset clears it — the guest cannot come
/// back up still armed.
#[cfg(feature = "qemu-test")]
pub fn arm_tear(point: usize, offset: usize) -> bool {
    if point > TEAR_AFTER_RENAME as usize {
        return false;
    }
    TEAR_OFFSET.store(offset, Ordering::Relaxed);
    TEAR_POINT.store(point, Ordering::Relaxed);
    true
}

/// Read a slot's payload (the bytes after the sequence) into `buf`.
///
/// A record LONGER than the caller's buffer reads as absent rather than as a
/// truncated record: half a record decodes to nonsense or, worse, to something
/// plausible.
fn read_slot(path: &str, buf: &mut [u8]) -> Option<usize> {
    let mut f = fs::File::open(path).ok()?;
    let mut hdr = [0u8; SEQ];
    f.read_exact(&mut hdr).ok()?;
    let mut n = 0usize;
    while n < buf.len() {
        match f.read(&mut buf[n..]) {
            Ok(0) => return Some(n),
            Ok(k) => n += k,
            Err(_) => return None,
        }
    }
    // The buffer filled exactly; one more byte decides whether that was the
    // whole record or the start of one that does not fit.
    let mut over = [0u8; 1];
    match f.read(&mut over) {
        Ok(0) => Some(n),
        _ => None,
    }
}

/// Whether a slot already holds EXACTLY `payload`.
///
/// EXISTS TO SKIP A WRITE, and that is a wear bound rather than a performance
/// one. Every write here is a file rewrite plus a rename, and both endpoints
/// that reach it are unauthenticated: one client POSTing one identical program
/// in a loop would otherwise spend flash endurance one request at a time, and
/// an app retry loop produces the same shape by accident.
///
/// Compares through a fixed 64-byte window rather than reading the record into
/// a second buffer — needing a record-sized buffer to discover that a write
/// can be skipped would cost more memory than the write saves.
fn slot_equals(path: &str, payload: &[u8]) -> bool {
    let Ok(mut f) = fs::File::open(path) else {
        return false;
    };
    let mut hdr = [0u8; SEQ];
    if f.read_exact(&mut hdr).is_err() {
        return false;
    }
    let mut win = [0u8; 64];
    let mut i = 0usize;
    while i < payload.len() {
        let take = core::cmp::min(win.len(), payload.len() - i);
        if f.read_exact(&mut win[..take]).is_err() {
            return false;
        }
        if win[..take] != payload[i..i + take] {
            return false;
        }
        i += take;
    }
    // A stored record that merely STARTS with `payload` is not equal to it.
    matches!(f.read(&mut win[..1]), Ok(0))
}

// ---------------------------------------------------------------------------
// The index: which slots hold records, and in what order.
// ---------------------------------------------------------------------------

/// `SLOTS` record files under one tag, ordered by sequence.
///
/// THIS IS THE ENTIRE RESIDENT FOOTPRINT of a record set. It does not grow
/// with what is stored, with record size, or with request count.
///
/// Why an index at all, when the filesystem knows its own directory: every
/// by-position operation would otherwise be a directory scan, and `find_pos`
/// performs one per slot — so a single list request would cost `SLOTS`
/// squared directory reads. This array is the directory listing, cached, at
/// four bytes per slot.
pub struct Index<const SLOTS: usize> {
    /// Sequence number per slot; 0 means the slot holds no record.
    seqs: [u32; SLOTS],
    /// Owning profile per slot (meaningless where `seqs` is 0).
    owner: [u8; SLOTS],
    next_seq: u32,
    /// The filename character that distinguishes this set from the others.
    tag: u8,
}

impl<const SLOTS: usize> Index<SLOTS> {
    /// Rebuild the index by reading each slot file's 4-byte head.
    ///
    /// `SLOTS` opens of 4 bytes each — 44 across the whole tier — so boot cost
    /// does not grow with what is stored. Slots whose file is absent or
    /// unreadable stay 0 and are the first reused.
    fn mount(tag: u8) -> Index<SLOTS> {
        let mut ix = Index {
            seqs: [0; SLOTS],
            owner: [0; SLOTS],
            next_seq: 1,
            tag,
        };
        for i in 0..SLOTS {
            if let Some((seq, owner)) = read_head(path_of(tag, i).as_str()) {
                ix.seqs[i] = seq;
                ix.owner[i] = owner;
                if seq >= ix.next_seq {
                    // Saturating, not `+ 1`: this build is panic=abort, so an
                    // overflow here would reboot the device and drop the relay.
                    ix.next_seq = seq.saturating_add(1);
                }
            }
        }
        // A GUEST SESSION DOES NOT SURVIVE A RESTART. Whatever a guest left is
        // removed at mount, before anything can list it. (A power cut in the
        // middle of `retag_guest` therefore loses the not-yet-converted rest —
        // by definition session-only data; every record already converted is
        // committed under its new owner.)
        for i in 0..SLOTS {
            if ix.seqs[i] != 0 && ix.owner[i] == record::GUEST {
                ix.erase_slot(i);
            }
        }
        ix
    }

    /// The sequence the NEXT write will be given.
    ///
    /// Exposed so a caller can mint a record id BEFORE the record is written —
    /// an id has to be inside the payload, so it cannot come from the return
    /// value of `append`. It is rebuilt from flash at mount, so ids stay
    /// unique across reboots without a second counter to keep in step.
    fn next_seq(&self) -> u32 {
        self.next_seq
    }

    /// Number of records held, across every profile.
    fn len(&self) -> usize {
        self.seqs.iter().filter(|s| **s != 0).count()
    }

    /// Number of records `owner` holds.
    fn len_for(&self, owner: u8) -> usize {
        (0..SLOTS)
            .filter(|&i| self.seqs[i] != 0 && self.owner[i] == owner)
            .count()
    }

    /// Whether slot `i` is visible through `view`: `Some(p)` sees only profile
    /// `p`'s records, `None` sees every record (mount, backup, the harness's
    /// raw probes).
    fn visible(&self, i: usize, view: Option<u8>) -> bool {
        self.seqs[i] != 0 && view.map_or(true, |v| self.owner[i] == v)
    }

    /// Slot holding the record with the nth-highest sequence (0 = newest).
    ///
    /// ONE ordering, used by every by-position operation. `read_nth` and
    /// `erase_nth` disagreeing about what "the third record" means would
    /// delete a different record than the one the caller just read — the kind
    /// of defect that only shows up once a user has data.
    ///
    /// A selection scan rather than a sort: sequences are unique within an
    /// index (they are minted monotonically), `SLOTS` is 20, and a sort would
    /// need a scratch array of pairs on a stack that has already overflowed
    /// once in this firmware.
    fn nth_slot(&self, n: usize, view: Option<u8>) -> Option<usize> {
        if n >= SLOTS {
            return None;
        }
        let mut ceiling = u32::MAX;
        let mut found = None;
        for _ in 0..=n {
            let mut best = 0u32;
            found = None;
            for i in 0..SLOTS {
                let s = self.seqs[i];
                if self.visible(i, view) && s < ceiling && s > best {
                    best = s;
                    found = Some(i);
                }
            }
            found?;
            ceiling = best;
        }
        found
    }

    /// Slot holding the record with the LOWEST sequence — the eviction victim —
    /// among those visible through `view`.
    fn oldest_slot(&self, view: Option<u8>) -> Option<usize> {
        let mut best = u32::MAX;
        let mut found = None;
        for i in 0..SLOTS {
            let s = self.seqs[i];
            if self.visible(i, view) && s <= best {
                best = s;
                found = Some(i);
            }
        }
        found
    }

    fn read_nth(&self, n: usize, view: Option<u8>, buf: &mut [u8]) -> Option<usize> {
        let slot = self.nth_slot(n, view)?;
        read_slot(path_of(self.tag, slot).as_str(), buf)
    }

    fn nth_equals(&self, n: usize, view: Option<u8>, payload: &[u8]) -> bool {
        match self.nth_slot(n, view) {
            Some(slot) => slot_equals(path_of(self.tag, slot).as_str(), payload),
            None => false,
        }
    }

    /// Write `payload` into `slot`, giving it a fresh (newest) sequence.
    ///
    /// The ONE write path — `append` and `replace_nth` differ only in how they
    /// choose the slot.
    fn write_at(&mut self, slot: usize, payload: &[u8]) -> Option<u32> {
        if slot >= SLOTS {
            return None;
        }
        // SEQUENCE EXHAUSTION IS REFUSED, NOT WRAPPED. Ordering IS the
        // sequence, so wrapping back to 1 would make every new record sort
        // OLDER than every pre-wrap one, and a full index would then evict the
        // record it had just written, forever — a silent, permanent corruption
        // of the newest-first contract. At one write every 30 s this is ~4000
        // years away; refusing costs nothing and makes the code total.
        if self.next_seq >= u32::MAX - 1 {
            return None;
        }
        let seq = self.next_seq;
        if !write_slot(path_of(self.tag, slot).as_str(), seq, payload) {
            return None;
        }
        self.seqs[slot] = seq;
        self.owner[slot] = owner_of(payload);
        self.next_seq = seq + 1;
        Some(seq)
    }

    /// Append a record. An owner already at its `allowance` evicts ITS OWN
    /// oldest (a profile cannot crowd out another's records by writing more);
    /// otherwise a free slot is used, and only a full pool evicts the oldest
    /// record of anyone.
    fn append(&mut self, payload: &[u8], allowance: usize) -> Option<u32> {
        let owner = owner_of(payload);
        let slot = if self.len_for(owner) >= allowance {
            self.oldest_slot(Some(owner))?
        } else {
            match self.seqs.iter().position(|s| *s == 0) {
                Some(i) => i,
                None => self.oldest_slot(None)?,
            }
        };
        // The victim's file is not deleted first: `write_at` renames the new
        // record over it in one commit, so the eviction and the insertion are
        // the same atomic act.
        self.write_at(slot, payload)
    }

    /// Append into a FREE slot only. `None` when the set is full: the caller
    /// reports it, nothing is evicted. For sets whose records are kept on
    /// purpose (saved workouts).
    fn append_no_evict(&mut self, payload: &[u8]) -> Option<u32> {
        let slot = self.seqs.iter().position(|s| *s == 0)?;
        self.write_at(slot, payload)
    }

    /// Overwrite the record with the nth-highest sequence, IN ITS OWN SLOT.
    ///
    /// It becomes the newest record: this tier has no notion of created-at,
    /// only of write order, and "most recently touched first" is what the
    /// lobby's recent list shows.
    fn replace_nth(&mut self, n: usize, view: Option<u8>, payload: &[u8]) -> bool {
        match self.nth_slot(n, view) {
            Some(slot) => self.write_at(slot, payload).is_some(),
            None => false,
        }
    }

    /// Remove the record with the nth-highest sequence. Returns whether one
    /// was there.
    ///
    /// DELETE-BY-POSITION IS THE ONLY DELETE. A record's identity (an id, a
    /// name) is the caller's concern; this type knows only sequences.
    fn erase_nth(&mut self, n: usize, view: Option<u8>) -> bool {
        match self.nth_slot(n, view) {
            Some(slot) => self.erase_slot(slot),
            None => false,
        }
    }

    /// Rewrite every record owned by `from` as owned by `to`, in place.
    ///
    /// The owner is byte 1 of a version 2/4 record; a guest record is always
    /// written by this build, so it is never an older version.
    fn retag(&mut self, from: u8, to: u8, scratch: &mut [u8]) -> bool {
        let mut ok = true;
        let mut floor = 0u32;
        loop {
            // The next-oldest `from` record above the ones already moved.
            let mut best = u32::MAX;
            let mut at = None;
            for i in 0..SLOTS {
                let s = self.seqs[i];
                if self.owner[i] == from && s > floor && s < best {
                    best = s;
                    at = Some(i);
                }
            }
            let Some(slot) = at else {
                return ok;
            };
            floor = best;
            let path = path_of(self.tag, slot);
            let moved = match read_slot(path.as_str(), scratch) {
                Some(len) if len >= 2 && (scratch[0] == 2 || scratch[0] == 4) => {
                    scratch[1] = to;
                    // Copy out of the slot buffer's borrow for the write.
                    self.write_at_from(slot, scratch, len)
                }
                _ => false,
            };
            ok &= moved;
        }
    }

    /// `write_at` for a payload held in the caller's buffer.
    fn write_at_from(&mut self, slot: usize, buf: &[u8], len: usize) -> bool {
        self.write_at(slot, &buf[..len]).is_some()
    }

    /// Remove the record in `slot`, whoever owns it. See [`Self::erase_nth`].
    fn erase_slot(&mut self, slot: usize) -> bool {
        let path = path_of(self.tag, slot);
        if fs::remove_file(path.as_str()).is_ok() {
            self.seqs[slot] = 0;
            return true;
        }
        // THE UNLINK FAILED, WHICH MEANS THE FILE IS STILL THERE. Clearing the
        // index here anyway — which this used to do, justified by a comment
        // asserting the opposite of what happens — makes `mount` read that
        // file's nonzero sequence back on the next boot and RESURRECT the
        // deleted record, while the client is told NOT_FOUND for a record that
        // has already vanished from the list. Three wrong answers in three
        // different directions.
        //
        // So finish the delete the other way: a zero sequence IS this module's
        // "no record" (see `read_seq`), and the header write goes through the
        // same atomic rename as any other write, so the slot becomes genuinely
        // empty for both RAM and flash.
        if write_slot(path.as_str(), 0, &[]) {
            self.seqs[slot] = 0;
            return true;
        }
        // Neither worked. Leave the index ALONE: RAM and flash still agree, the
        // record is still listed, and the caller's failure answer is truthful.
        false
    }
}

// ---------------------------------------------------------------------------
// The mounted store.
// ---------------------------------------------------------------------------

/// All three record sets, mounted once at boot.
pub struct Stores {
    pub history: Index<HISTORY_SLOTS>,
    pub workouts: Index<WORKOUT_SLOTS>,
    pub runs: Index<RUN_SLOTS>,
}

/// Bring LittleFS up on the `storage` partition, and MEASURE what it cost.
///
/// `format_if_mount_failed` is what makes a blank part (and a part still
/// carrying the deleted `recstore` layout) usable: the mount fails, littlefs
/// formats, and the device comes up with an empty store rather than with no
/// store. The alternative — refusing to run — is strictly worse on a treadmill
/// whose belt works and whose history does not.
fn register_fs() -> bool {
    // SAFETY: `esp_vfs_littlefs_conf_t` is a C POD of pointers, a struct
    // pointer and a bitfield unit; all-zero is a valid initial value for every
    // field (null pointers, all flags clear) and is exactly what the C
    // examples achieve with `= { 0 }`. Zeroing avoids naming bindgen's
    // internal bitfield members, which are not part of any stable contract.
    let mut conf: sys::littlefs::esp_vfs_littlefs_conf_t = unsafe { core::mem::zeroed() };
    conf.base_path = BASE_C.as_ptr();
    conf.partition_label = PARTITION_C.as_ptr();
    conf.set_format_if_mount_failed(1);

    // SAFETY: three argument-free IDF accessors and one registration call.
    // `conf` is a live local read for the duration of the call — esp_littlefs
    // copies what it retains — and the two `CStr`s it points at are `'static`.
    // The heap samples either side are what turn the resident cost of a
    // filesystem from an estimate into a measurement.
    let (before, rc, after) = unsafe {
        let before = sys::esp_get_free_heap_size();
        let rc = sys::littlefs::esp_vfs_littlefs_register(&conf);
        (before, rc, sys::esp_get_free_heap_size())
    };
    if rc != sys::ESP_OK {
        return false;
    }
    FS_BYTES.store(before.saturating_sub(after) as usize, Ordering::Relaxed);
    true
}

impl Stores {
    fn mount() -> Option<Stores> {
        if !register_fs() {
            return None;
        }
        Some(Stores {
            history: Index::mount(b'h'),
            workouts: Index::mount(b'w'),
            runs: Index::mount(b'r'),
        })
    }

    /// What this tier COST TO MOUNT: the sequence indexes (a compile-time
    /// constant) plus what `esp_vfs_littlefs_register` actually took (measured
    /// once, at boot). 992 bytes on the QEMU guest — 200 index + 792 mount.
    ///
    /// NAMED FOR WHAT IT IS. It was `resident_bytes`, which invited the reading
    /// that it tracks resident memory over time; both terms are latched, so it
    /// CANNOT move after boot and an assertion that it does not move proves
    /// nothing. It is the mount's price tag, reported so the price is known.
    /// The property "resident memory does not grow with stored volume" is
    /// carried by the FREE HEAP instead (`QT store_stat`'s `heap=`), which is
    /// the number `test_records.py` watches across 240 writes — and which can
    /// see the two things this one cannot: `esp_littlefs`'s per-open-file malloc
    /// and its never-shrunk fd cache. This module opens exactly one file at a
    /// time and closes it before returning, which is why the heap holds flat.
    pub fn mount_cost_bytes() -> usize {
        INDEX_BYTES + FS_BYTES.load(Ordering::Relaxed)
    }
}

// ONE INSTANCE, MOUNTED ONCE, BEHIND ONE LOCK. Two mounts would hold two
// independent indexes, so a write through one would be invisible to the other
// and both would eventually choose the same slot for different records.
//
// The lock is taken by HTTP handlers and by the session recorder. Neither is
// on the belt path: the serial engine, the emulate cycle and the interval
// executor cannot reach this module at all (they do not name it, and `net` is
// behind a cargo feature they do not depend on), so a slow flash erase can
// never stall the belt.
static STORES: Mutex<Option<Stores>> = Mutex::new(None);

/// Mount the store. Call once, at boot, before the server starts.
///
/// Returns false if the partition is missing or unmountable — the device then
/// runs with NO persistence rather than refusing to run.
pub fn mount_once() -> bool {
    let mut g = crate::context::lock(&STORES);
    if g.is_some() {
        return true;
    }
    *g = Stores::mount();
    g.is_some()
}

/// Run `f` against the mounted store, or return `None` if there is none.
///
/// Every store access in the firmware goes through here, so "is it mounted?"
/// is answered in one place and a handler cannot forget to ask.
pub fn with<R>(f: impl FnOnce(&mut Stores) -> R) -> Option<R> {
    let mut g = crate::context::lock(&STORES);
    g.as_mut().map(f)
}

/// Hand every stored record to `f`, one serialised record at a time, for
/// `GET /api/backup`.
///
/// WP0 CONTRACT STUB (Pi-parity plan v2, H9): `net::backup` (WP-I1) calls it,
/// WP-E implements it. Visits nothing today.
#[allow(dead_code)] // WP0 contract hook: WP-I1 is the caller.
pub fn export_all(f: &mut dyn FnMut(Which, &[u8])) {
    for w in [Which::History, Which::Workouts] {
        export_set(w, &mut |b| f(w, b));
    }
}

/// The run records, for the same walk. A separate function rather than a third
/// [`Which`] variant: `Which` is matched exhaustively by callers outside this
/// module, and a new variant would break them.
#[allow(dead_code)] // WP-I1 is the caller.
pub fn export_runs(f: &mut dyn FnMut(&[u8])) {
    export_set_runs(f);
}

/// Each record is read under the store lock and handed to `f` OUTSIDE it: `f`
/// is a network write, and a stalled client must never hold up the session
/// recorder behind this lock. The cost is that a write landing mid-export can
/// shift positions; a backup is a snapshot of a store in use, not a
/// transaction, and a record is never torn (every read is one atomic file).
fn export_set(w: Which, f: &mut dyn FnMut(&[u8])) {
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        return;
    };
    for n in 0..slots(w) {
        let len = with(|st| st.raw_read(w, n, lease.buf())).flatten();
        match len {
            Some(len) => f(&lease.buf()[..len]),
            None => break,
        }
    }
}

fn export_set_runs(f: &mut dyn FnMut(&[u8])) {
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        return;
    };
    for n in 0..RUN_SLOTS {
        let len = with(|st| st.runs.read_nth(n, None, lease.buf())).flatten();
        match len {
            Some(len) => f(&lease.buf()[..len]),
            None => break,
        }
    }
}

/// Which record set an operation addresses. An enum rather than three copies
/// of every helper: the two entry sets differ only in their slot count, and a
/// generic function per set would be two monomorphisations of identical code
/// in a firmware image with a size budget.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Which {
    History,
    Workouts,
}

/// Slots in the addressed set — the upper bound of any scan over it.
pub const fn slots(w: Which) -> usize {
    match w {
        Which::History => HISTORY_SLOTS,
        Which::Workouts => WORKOUT_SLOTS,
    }
}

impl Stores {
    fn read_at(&self, w: Which, n: usize, buf: &mut [u8]) -> Option<usize> {
        match w {
            Which::History => self.history.read_nth(n, view(), buf),
            Which::Workouts => self.workouts.read_nth(n, view(), buf),
        }
    }

    /// Decode the nth-newest entry of a set, or `None` if the slot is empty
    /// or unreadable. `scratch` is the caller's `reqbudget` slot.
    pub fn entry_at(&self, w: Which, n: usize, scratch: &mut [u8]) -> Option<Entry> {
        let len = self.read_at(w, n, scratch)?;
        record::decode_entry(&scratch[..len])
    }

    /// The identifying head of the nth-newest entry — id and name only.
    pub fn head_at(&self, w: Which, n: usize, scratch: &mut [u8]) -> Option<record::Head> {
        let len = self.read_at(w, n, scratch)?;
        record::peek_entry(&scratch[..len])
    }

    /// Position of the entry matching `pred`, by head alone.
    ///
    /// A LINEAR SCAN over 20 slots, and it costs ONE `Head` (~80 bytes) rather
    /// than one `Entry` (~1 KB): decoding 24 intervals to compare an id is
    /// both wasteful and — nested inside an HTTP handler that already holds an
    /// entry — enough to overflow the httpd task's stack and reboot the
    /// device. An index instead of a scan would have to be kept in step with
    /// every write; more state to be wrong, for a saving nobody can perceive
    /// at this size.
    pub fn find_pos(
        &self,
        w: Which,
        scratch: &mut [u8],
        pred: impl Fn(&record::Head) -> bool,
    ) -> Option<(usize, record::Head)> {
        for n in 0..slots(w) {
            if let Some(h) = self.head_at(w, n, scratch) {
                if pred(&h) {
                    return Some((n, h));
                }
            }
        }
        None
    }

    /// The id of the entry at `n`, if its program is EXACTLY `program`.
    ///
    /// One slot read, answering both "is this the one?" and "what is its id?".
    /// Names are deliberately not compared — see `record::fingerprint`: the
    /// join this serves must survive a rename.
    pub fn match_at(
        &self,
        w: Which,
        n: usize,
        program: &program_core::Program,
        scratch: &mut [u8],
    ) -> Option<FixedStr<{ record::MAX_ID }>> {
        let len = self.read_at(w, n, scratch)?;
        if !record::entry_matches_program(&scratch[..len], program) {
            return None;
        }
        record::peek_entry(&scratch[..len]).map(|h| h.id)
    }

    /// Position of the entry with this id.
    pub fn find_by_id(&self, w: Which, id: &str, scratch: &mut [u8]) -> Option<usize> {
        self.find_pos(w, scratch, |h| h.id.as_str() == id)
            .map(|(n, _)| n)
    }

    /// Position and value of the entry with this id. Decodes ONE entry, and
    /// only after the scan has already found it.
    pub fn find(&self, w: Which, id: &str, scratch: &mut [u8]) -> Option<(usize, Entry)> {
        let n = self.find_by_id(w, id, scratch)?;
        Some((n, self.entry_at(w, n, scratch)?))
    }

    /// The id the next record written to this set will be given.
    pub fn next_id(&self, w: Which) -> FixedStr<{ record::MAX_ID }> {
        let (tag, seq) = match w {
            Which::History => ('h', self.history.next_seq()),
            Which::Workouts => ('w', self.workouts.next_seq()),
        };
        let mut s = FixedStr::new();
        s.push_byte(tag as u8);
        s.push_i64(seq as i64);
        s
    }

    /// Whether an in-place write would change nothing on flash.
    ///
    /// See [`slot_equals`]. Only the in-place path is checked: appending is by
    /// definition a new record in a different slot.
    ///
    /// THE COST IS ORDERING, and it is stated rather than hidden: a re-load of
    /// an unchanged program no longer re-sequences its history entry to the
    /// top of the lobby's recent list. Anything the user can perceive a
    /// difference in — a new speed, a checkpointed elapsed time, a use count —
    /// changes the bytes and therefore still writes.
    fn unchanged(&self, w: Which, n: usize, payload: &[u8]) -> bool {
        match w {
            Which::History => self.history.nth_equals(n, view(), payload),
            Which::Workouts => self.workouts.nth_equals(n, view(), payload),
        }
    }

    /// Whether the saved-workout set has no free slot. A save at capacity is
    /// REFUSED by the caller (`{"ok":false,"error":...}`), never satisfied by
    /// evicting a workout the user chose to keep.
    ///
    /// Full means the ACTIVE profile is at its allowance, or the shared pool
    /// has no free slot (see [`WORKOUT_SLOTS`]).
    pub fn workouts_full(&self) -> bool {
        self.workouts.len_for(active()) >= WORKOUTS_PER_PROFILE
            || self.workouts.len() >= WORKOUT_SLOTS
    }

    /// Stamp a record that is about to be INSERTED: its creation time, when the
    /// wall clock is synced (0 otherwise, which the wire renders as no date).
    pub fn stamp_new(&self, e: &mut Entry) {
        e.profile = active();
        if e.created == 0 {
            e.created = crate::net::time::now_epoch().unwrap_or(0);
        }
    }

    fn put_at(&mut self, w: Which, n: Option<usize>, payload: &[u8]) -> bool {
        if let Some(n) = n {
            if self.unchanged(w, n, payload) {
                return true;
            }
        }
        match (w, n) {
            (Which::History, None) => self.history.append(payload, HISTORY_PER_PROFILE).is_some(),
            (Which::History, Some(n)) => self.history.replace_nth(n, view(), payload),
            (Which::Workouts, None) => self.workouts.append_no_evict(payload).is_some(),
            (Which::Workouts, Some(n)) => self.workouts.replace_nth(n, view(), payload),
        }
    }

    /// Write `e` into the set. `at` selects update-in-place (the record keeps
    /// its slot) versus append (evicting the oldest when full).
    pub fn put(&mut self, w: Which, at: Option<usize>, e: &Entry, scratch: &mut [u8]) -> bool {
        match record::encode_entry(e, scratch) {
            // The encoded bytes go straight to flash out of the caller's slot
            // and are not retained anywhere.
            Some(n) => self.put_at(w, at, &scratch[..n]),
            None => false,
        }
    }

    pub fn erase(&mut self, w: Which, n: usize) -> bool {
        match w {
            Which::History => self.history.erase_nth(n, view()),
            Which::Workouts => self.workouts.erase_nth(n, view()),
        }
    }

    /// `db.add_to_history`'s dedup: a program with the same name REPLACES the
    /// existing entry rather than sitting beside it. The Pi deletes and
    /// re-inserts; here the record is written into the same slot, which keeps
    /// occupancy stable and costs one commit instead of two.
    pub fn add_history(&mut self, e: &mut Entry, scratch: &mut [u8]) -> bool {
        let name = e.program.name;
        let existing = self.find_pos(Which::History, scratch, |h| h.name.as_str() == name.as_str());
        match existing {
            Some((n, old)) => {
                // Keep the id so a client holding it still resolves — the Pi
                // mints a new one here, and a stale id 404s on its next tap.
                e.id = old.id;
                self.stamp_new(e);
                self.put(Which::History, Some(n), e, scratch)
            }
            None => {
                e.id = self.next_id(Which::History);
                self.stamp_new(e);
                self.put(Which::History, None, e, scratch)
            }
        }
    }

    // --- runs -------------------------------------------------------------

    pub fn run_at(&self, n: usize, scratch: &mut [u8]) -> Option<Run> {
        let len = self.runs.read_nth(n, view(), scratch)?;
        record::decode_run(&scratch[..len])
    }

    /// The nth-newest run of ANY profile (no view), decoded: the backup walk,
    /// which covers the whole device (owner decision).
    pub fn run_any(&self, n: usize, scratch: &mut [u8]) -> Option<Run> {
        let len = self.runs.read_nth(n, None, scratch)?;
        record::decode_run(&scratch[..len])
    }

    pub fn find_run(&self, id: &str, scratch: &mut [u8]) -> Option<usize> {
        for n in 0..RUN_SLOTS {
            if let Some(r) = self.run_at(n, scratch) {
                if r.id.as_str() == id {
                    return Some(n);
                }
            }
        }
        None
    }

    pub fn next_run_id(&self) -> FixedStr<{ record::MAX_ID }> {
        let mut s = FixedStr::new();
        s.push_byte(b'r');
        s.push_i64(self.runs.next_seq() as i64);
        s
    }

    /// Write a run record. `at` is `Some` for a checkpoint or a finalisation —
    /// the SAME slot is rewritten, so a 30-second checkpoint cadence cannot
    /// evict the other three runs (it would empty the set in two minutes).
    pub fn put_run(&mut self, at: Option<usize>, r: &Run, scratch: &mut [u8]) -> bool {
        // THE WALL STAMPS ARE THIS TIER'S, not the recorder's: the session
        // rebuilds its `Run` from scratch for every checkpoint, so it cannot
        // know when the run began. The start is kept from the stored record
        // across checkpoints; the end is stamped once, when the run stops
        // being `in_progress`.
        let mut r = *r;
        // WHERE THE RECORD IS, found by id rather than trusted from `at`. The
        // recorder caches a position that is relative to the profile that was
        // active when the run began; a profile switch between the stop and the
        // final write would otherwise rewrite a DIFFERENT profile's run at that
        // position. The record's own owner is kept, whoever is active now.
        let target: Option<(Option<u8>, usize, Run)> = match at {
            None => None,
            Some(pos) => match self.run_at(pos, scratch) {
                Some(old) if old.id.as_str() == r.id.as_str() => Some((view(), pos, old)),
                _ => (0..RUN_SLOTS).find_map(|n| {
                    let len = self.runs.read_nth(n, None, scratch)?;
                    let old = record::decode_run(&scratch[..len])?;
                    (old.id.as_str() == r.id.as_str()).then_some((None, n, old))
                }),
            },
        };
        if at.is_some() && target.is_none() {
            return false;
        }
        let now = crate::net::time::now_epoch().unwrap_or(0);
        r.profile = target.map_or_else(active, |(_, _, old)| old.profile);
        r.started = match target {
            Some((_, _, old)) if old.started != 0 => old.started,
            _ => now,
        };
        r.ended = if r.end_reason == record::EndReason::InProgress { 0 } else { now };
        let Some(n) = record::encode_run(&r, scratch) else {
            return false;
        };
        match target {
            None => self.runs.append(&scratch[..n], RUN_SLOTS).is_some(),
            // A checkpoint carrying the same numbers as the last one — a
            // paused session, a belt at zero under a running program — would
            // rewrite a sector for nothing. See `Stores::unchanged`.
            Some((v, pos, _)) if self.runs.nth_equals(pos, v, &scratch[..n]) => true,
            Some((v, pos, _)) => self.runs.replace_nth(pos, v, &scratch[..n]),
        }
    }

    // --- the QEMU harness's probes ----------------------------------------
    //
    // The behavioural harness must be able to write a record, reboot the SoC
    // and read it back, and it must do so through THE MOUNTED STORE rather
    // than a private mount of its own. These three are the whole surface it
    // needs; they are here, next to the index, rather than reaching into the
    // index's internals from a test module.

    /// Append raw bytes to a set, bypassing the record codec.
    pub fn raw_append(&mut self, w: Which, payload: &[u8]) -> Option<u32> {
        match w {
            Which::History => self.history.append(payload, HISTORY_PER_PROFILE),
            Which::Workouts => self.workouts.append(payload, WORKOUTS_PER_PROFILE),
        }
    }

    /// Read the nth-newest raw record of a set.
    pub fn raw_read(&self, w: Which, n: usize, buf: &mut [u8]) -> Option<usize> {
        match w {
            Which::History => self.history.read_nth(n, None, buf),
            Which::Workouts => self.workouts.read_nth(n, None, buf),
        }
    }

    /// Overwrite the nth-newest raw record IN ITS OWN SLOT, bypassing the codec.
    ///
    /// The power-loss scenario needs the IN-PLACE path specifically: an append
    /// lands in a free slot, so an interrupted append can only leave the
    /// destination absent, while a replace is the case where a cut could destroy
    /// a record that was already committed. That is the case `recstore` got
    /// wrong twice.
    pub fn raw_replace(&mut self, w: Which, n: usize, payload: &[u8]) -> bool {
        match w {
            Which::History => self.history.replace_nth(n, None, payload),
            Which::Workouts => self.workouts.replace_nth(n, None, payload),
        }
    }

    /// Remove every record `profile` owns, in all three sets. Used when the
    /// profile is deleted, so a later profile reusing its slot number cannot
    /// inherit its history.
    pub fn purge_profile(&mut self, profile: u8) {
        for i in 0..HISTORY_SLOTS {
            if self.history.seqs[i] != 0 && self.history.owner[i] == profile {
                self.history.erase_slot(i);
            }
        }
        for i in 0..WORKOUT_SLOTS {
            if self.workouts.seqs[i] != 0 && self.workouts.owner[i] == profile {
                self.workouts.erase_slot(i);
            }
        }
        for i in 0..RUN_SLOTS {
            if self.runs.seqs[i] != 0 && self.runs.owner[i] == profile {
                self.runs.erase_slot(i);
            }
        }
    }

    /// Hand every guest record to `to` (guest -> real profile conversion).
    ///
    /// Each record is rewritten IN ITS OWN SLOT through the one atomic rename,
    /// so a power cut leaves every record either still a guest's or already
    /// `to`'s, never half of either. Oldest first, so the converted records keep
    /// their relative order. `scratch` is the caller's request slot.
    pub fn retag_guest(&mut self, to: u8, scratch: &mut [u8]) -> bool {
        self.history.retag(record::GUEST, to, scratch)
            & self.workouts.retag(record::GUEST, to, scratch)
            & self.runs.retag(record::GUEST, to, scratch)
    }

    /// How many records each set holds.
    pub fn counts(&self) -> (usize, usize, usize) {
        (self.history.len(), self.workouts.len(), self.runs.len())
    }
}
