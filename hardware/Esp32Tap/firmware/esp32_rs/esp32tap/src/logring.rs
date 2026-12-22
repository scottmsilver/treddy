//! A fixed-size ring of recent log lines, for the Treddy LogJson read (formerly `GET /api/log`).
//!
//! PURE: no allocation, no FFI, no `std`. `log.rs` owns the one static
//! instance and the lock around it; everything here is deterministic on its
//! arguments, which is why it carries its own tests and compiles on the host
//! with a bare `rustc --test` (the firmware crate itself cannot).
//!
//! # What is stored
//!
//! Printable ASCII, one line per `\n`. A byte outside `0x20..=0x7e` becomes
//! `?` on the way in, so a hostile or merely binary log argument cannot forge a
//! line boundary, and the JSON renderer below has exactly two characters to
//! escape (`"` and `\`). The ring never grows: when it is full the oldest
//! bytes are overwritten, and the reader starts at the first COMPLETE line
//! still present, never in the middle of one.
//!
//! # Positions are absolute
//!
//! `end` counts every byte ever written (a `u64`: at 115200 baud it outlives
//! the hardware by a few hundred thousand years). A reader keeps an absolute
//! position, so a ring that wraps underneath it is detected (position older
//! than the oldest surviving byte) rather than read as garbage.

#![forbid(unsafe_code)]
#![allow(dead_code)]

/// Bytes of text log history kept (`3.5 KB`). Heartbeat/BLE-scan chatter is
/// filtered out of this ring so this holds ~70-120 real text lines alongside
/// the separate 2 KB binary [`FlightRing`] below.
pub const RING_BYTES: usize = 3584;

/// Number of fixed-size binary flight-recorder slots (`256 * 8 B = 2,048 B`).
/// Holds 256 exact machine transitions (~8x denser than ASCII log lines, 0 heap,
/// 0 unsafe, and immune to text-log eviction).
pub const FLIGHT_SLOTS: usize = 256;

/// Bytes one rendered input byte can need: `\"`, `\\`, and the `","` that
/// separates two lines are the widest (3).
pub const MAX_EXPANSION: usize = 3;

pub struct LogRing {
    buf: [u8; RING_BYTES],
    /// Total bytes ever written.
    end: u64,
}

/// A reader's place in a snapshot of the ring: the next byte to render and the
/// end fixed when the read began (so lines logged WHILE the response streams
/// are not chased forever).
#[derive(Clone, Copy)]
pub struct Cursor {
    pos: u64,
    end: u64,
    /// True at the start of a line: nothing of the current line was emitted.
    fresh_line: bool,
}

impl Cursor {
    pub fn is_done(&self) -> bool {
        self.pos >= self.end
    }
}

impl LogRing {
    pub const fn new() -> LogRing {
        LogRing {
            buf: [0u8; RING_BYTES],
            end: 0,
        }
    }

    fn byte(&self, p: u64) -> u8 {
        self.buf[(p % RING_BYTES as u64) as usize]
    }

    fn put(&mut self, b: u8) {
        let i = (self.end % RING_BYTES as u64) as usize;
        self.buf[i] = b;
        self.end += 1;
    }

    /// Append one line (a trailing newline is added; the line is sanitised and
    /// cut so that it and its newline fit the ring).
    pub fn push_line(&mut self, line: &str) {
        for &b in line.as_bytes().iter().take(RING_BYTES - 1) {
            self.put(if (0x20..=0x7e).contains(&b) { b } else { b'?' });
        }
        self.put(b'\n');
    }

    /// Total bytes ever written.
    pub fn end(&self) -> u64 {
        self.end
    }

    /// First byte that is still intact.
    fn oldest(&self) -> u64 {
        self.end.saturating_sub(RING_BYTES as u64)
    }

    /// Absolute position of the first COMPLETE line still in the ring.
    pub fn first_line_start(&self) -> u64 {
        let o = self.oldest();
        if o == 0 {
            return 0;
        }
        // The byte before `o` is gone, so whether `o` begins a line is unknown:
        // drop up to the next newline. At worst one whole line is lost, which a
        // wrapped ring was going to lose a moment later anyway.
        let mut p = o;
        while p < self.end {
            if self.byte(p) == b'\n' {
                return p + 1;
            }
            p += 1;
        }
        self.end
    }

    /// Absolute start of the last `n` complete lines (all of them if fewer).
    pub fn tail_start(&self, n: usize) -> u64 {
        let lo = self.first_line_start();
        if n == 0 {
            return self.end;
        }
        let mut seen = 0usize;
        let mut p = self.end;
        while p > lo {
            p -= 1;
            if self.byte(p) == b'\n' {
                if seen == n {
                    return p + 1;
                }
                seen += 1;
            }
        }
        lo
    }

    /// Begin reading the last `n` lines.
    pub fn cursor_for_tail(&self, n: usize) -> Cursor {
        Cursor {
            pos: self.tail_start(n),
            end: self.end,
            fresh_line: true,
        }
    }

    /// Render the next piece of the lines as the INSIDE of a JSON string array
    /// body: lines are joined by `","`, `"` and `\` are escaped, and the final
    /// newline produces nothing. The caller writes the surrounding `["` and
    /// `"]` (only when the cursor is not already done).
    ///
    /// Returns bytes written. Stops when `out` cannot take another
    /// [`MAX_EXPANSION`] bytes, so a caller loops until `is_done`.
    pub fn render_json(&self, c: &mut Cursor, out: &mut [u8]) -> usize {
        let mut n = 0usize;
        // The ring may have wrapped past the reader since the last call. Only
        // bytes already OVERWRITTEN force a jump: a reader partway through a
        // line whose start is gone but whose remaining bytes survive finishes
        // the line (`oldest`, not `first_line_start`).
        if c.pos < self.oldest() && c.pos < c.end {
            c.pos = self.first_line_start().min(c.end);
            if !c.fresh_line && out.len() >= MAX_EXPANSION && c.pos < c.end {
                // Mid-line when the rest of it vanished: close that fragment.
                n += put_all(out, n, b"\",\"");
                c.fresh_line = true;
            }
        }
        while c.pos < c.end && out.len() - n >= MAX_EXPANSION {
            let b = self.byte(c.pos);
            let last = c.pos + 1 == c.end;
            c.pos += 1;
            match b {
                b'\n' => {
                    if !last {
                        n += put_all(out, n, b"\",\"");
                    }
                    c.fresh_line = true;
                }
                b'"' => {
                    n += put_all(out, n, b"\\\"");
                    c.fresh_line = false;
                }
                b'\\' => {
                    n += put_all(out, n, b"\\\\");
                    c.fresh_line = false;
                }
                other => {
                    n += put_all(out, n, &[other]);
                    c.fresh_line = false;
                }
            }
        }
        n
    }
}

fn put_all(out: &mut [u8], at: usize, s: &[u8]) -> usize {
    match out.get_mut(at..at + s.len()) {
        Some(dst) => {
            dst.copy_from_slice(s);
            s.len()
        }
        None => 0,
    }
}

// ---------------------------------------------------------------------------
// Compact binary FlightRing (256 slots x 8 bytes = 2,048 B static DRAM)
// ---------------------------------------------------------------------------

const KIND_NONE: u8 = 0;
const KIND_BOOT: u8 = 1;
const KIND_MODE: u8 = 2;
const KIND_TAKEOVER: u8 = 3;
const KIND_SAFETY_PAUSE: u8 = 4;
const KIND_DEADMAN: u8 = 5;
const KIND_PROG: u8 = 6;
const KIND_PAUSE_SYNC: u8 = 7;
const KIND_HTTP409: u8 = 8;
const KIND_MOTION: u8 = 9;
const KIND_WS_OPEN: u8 = 10;
const KIND_WS_CLOSE: u8 = 11;

/// Coalesce back-to-back `Motion` events within 0.3 s (3 deciseconds) so rapid
/// speed/incline drags don't burn ring slots.
const MOTION_COALESCE_DS: u32 = 3;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum FlightEvent {
    Boot { reason: u8 },
    Mode { from: u8, to: u8, spd_tenths: u8 },
    Takeover { key: u8, val: u16 },
    SafetyPause { iv: u8, elapsed_s: u16 },
    Deadman { expiries: u16 },
    Prog { verb: u8, running: bool, paused: bool, iv: u8 },
    PauseSync { mode: u8, iv: u8 },
    Http409 { surface: u8, reject: u8 },
    Motion { spd_tenths: u16, inc_half: i8 },
    WsOpen { fd: u16 },
    WsClose { reason: u8, fd: u16 },
}

#[derive(Clone, Copy)]
#[repr(C)]
struct FlightSlot {
    t_ds: u32,
    kind: u8,
    a: u8,
    b: u16,
}

const _: () = assert!(core::mem::size_of::<FlightSlot>() == 8);

impl FlightSlot {
    const EMPTY: FlightSlot = FlightSlot {
        t_ds: 0,
        kind: KIND_NONE,
        a: 0,
        b: 0,
    };

    fn from_event(t_ds: u32, ev: FlightEvent) -> Self {
        match ev {
            FlightEvent::Boot { reason } => FlightSlot { t_ds, kind: KIND_BOOT, a: reason, b: 0 },
            FlightEvent::Mode { from, to, spd_tenths } => FlightSlot {
                t_ds,
                kind: KIND_MODE,
                a: ((from & 0x0f) << 4) | (to & 0x0f),
                b: spd_tenths as u16,
            },
            FlightEvent::Takeover { key, val } => FlightSlot { t_ds, kind: KIND_TAKEOVER, a: key, b: val },
            FlightEvent::SafetyPause { iv, elapsed_s } => {
                FlightSlot { t_ds, kind: KIND_SAFETY_PAUSE, a: iv, b: elapsed_s }
            }
            FlightEvent::Deadman { expiries } => FlightSlot { t_ds, kind: KIND_DEADMAN, a: 0, b: expiries },
            FlightEvent::Prog { verb, running, paused, iv } => {
                let flags = (running as u16) | ((paused as u16) << 1) | ((iv as u16) << 4);
                FlightSlot { t_ds, kind: KIND_PROG, a: verb, b: flags }
            }
            FlightEvent::PauseSync { mode, iv } => {
                FlightSlot { t_ds, kind: KIND_PAUSE_SYNC, a: mode, b: iv as u16 }
            }
            FlightEvent::Http409 { surface, reject } => {
                FlightSlot { t_ds, kind: KIND_HTTP409, a: surface, b: reject as u16 }
            }
            FlightEvent::Motion { spd_tenths, inc_half } => {
                FlightSlot { t_ds, kind: KIND_MOTION, a: inc_half as u8, b: spd_tenths }
            }
            FlightEvent::WsOpen { fd } => FlightSlot { t_ds, kind: KIND_WS_OPEN, a: 0, b: fd },
            FlightEvent::WsClose { reason, fd } => {
                FlightSlot { t_ds, kind: KIND_WS_CLOSE, a: reason, b: fd }
            }
        }
    }
}

pub struct FlightRing {
    slots: [FlightSlot; FLIGHT_SLOTS],
    end: u64,
}

impl FlightRing {
    pub const fn new() -> Self {
        FlightRing {
            slots: [FlightSlot::EMPTY; FLIGHT_SLOTS],
            end: 0,
        }
    }

    pub fn push(&mut self, t_ds: u32, ev: FlightEvent) {
        let slot = FlightSlot::from_event(t_ds, ev);
        if slot.kind == KIND_MOTION && self.end > 0 {
            let prev_idx = ((self.end - 1) % FLIGHT_SLOTS as u64) as usize;
            let prev = self.slots[prev_idx];
            if prev.kind == KIND_MOTION && t_ds.saturating_sub(prev.t_ds) <= MOTION_COALESCE_DS {
                self.slots[prev_idx] = slot;
                return;
            }
        }
        let idx = (self.end % FLIGHT_SLOTS as u64) as usize;
        self.slots[idx] = slot;
        self.end += 1;
    }

    pub fn end(&self) -> u64 {
        self.end
    }

    pub fn oldest(&self) -> u64 {
        self.end.saturating_sub(FLIGHT_SLOTS as u64)
    }

    /// Inclusive-exclusive `[start, end)` sequence range for the newest `max_items`.
    pub fn tail_range(&self, max_items: usize) -> (u64, u64) {
        let lo = self.oldest();
        let want = self.end.saturating_sub(max_items as u64);
        (lo.max(want), self.end)
    }

    /// Render the event at absolute sequence `seq` into `out` as JSON-safe
    /// printable ASCII (never containing `"` or `\`), returning bytes written.
    pub fn render_at(&self, seq: u64, out: &mut [u8; 48]) -> Option<usize> {
        if seq < self.oldest() || seq >= self.end {
            return None;
        }
        let slot = self.slots[(seq % FLIGHT_SLOTS as u64) as usize];
        if slot.kind == KIND_NONE {
            return None;
        }
        Some(render_slot(seq, slot, out))
    }
}

struct BufWriter<'a> {
    buf: &'a mut [u8],
    pos: usize,
}

impl<'a> BufWriter<'a> {
    fn new(buf: &'a mut [u8]) -> Self {
        BufWriter { buf, pos: 0 }
    }
}

impl core::fmt::Write for BufWriter<'_> {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        let bytes = s.as_bytes();
        let space = self.buf.len().saturating_sub(self.pos);
        let take = core::cmp::min(space, bytes.len());
        self.buf[self.pos..self.pos + take].copy_from_slice(&bytes[..take]);
        self.pos += take;
        Ok(())
    }
}

fn mode_tag(m: u8) -> &'static str {
    match m {
        0 => "px",
        1 => "eg",
        2 => "ef",
        3 => "em",
        4 => "xg",
        5 => "xf",
        _ => "?",
    }
}

fn takeover_key_tag(k: u8) -> &'static str {
    match k {
        1 => "spd",
        2 => "inc",
        _ => "key",
    }
}

fn prog_verb_tag(v: u8) -> &'static str {
    match v {
        1 => "start",
        2 => "stop",
        3 => "pause",
        4 => "resume",
        5 => "quick",
        6 => "reset",
        7 => "skip",
        8 => "prev",
        9 => "ext",
        _ => "op",
    }
}

fn surface_tag(s: u8) -> &'static str {
    match s {
        1 => "pgm",
        2 => "mot",
        _ => "api",
    }
}

fn reject_tag(r: u8) -> &'static str {
    match r {
        1 => "own",
        2 => "inh",
        3 => "ref",
        4 => "exit",
        5 => "gen",
        6 => "prx",
        7 => "con",
        8 => "stl",
        _ => "err",
    }
}

fn ws_close_tag(r: u8) -> &'static str {
    match r {
        0 => "cls",
        1 => "psh",
        2 => "eof",
        3 => "reap",
        _ => "end",
    }
}

fn render_slot(seq: u64, slot: FlightSlot, out: &mut [u8; 48]) -> usize {
    use core::fmt::Write as _;
    let mut w = BufWriter::new(out);
    let _ = write!(w, "{}#{}:", seq, slot.t_ds);
    match slot.kind {
        KIND_BOOT => {
            let _ = write!(w, "boot:{}", slot.a);
        }
        KIND_MODE => {
            let from = mode_tag((slot.a >> 4) & 0x0f);
            let to = mode_tag(slot.a & 0x0f);
            let _ = write!(w, "m:{}>{}:{}", from, to, slot.b);
        }
        KIND_TAKEOVER => {
            let _ = write!(w, "tk:{}:{}", takeover_key_tag(slot.a), slot.b);
        }
        KIND_SAFETY_PAUSE => {
            let _ = write!(w, "sp:{}:{}", slot.a, slot.b);
        }
        KIND_DEADMAN => {
            let _ = write!(w, "dm:{}", slot.b);
        }
        KIND_PROG => {
            let r = (slot.b & 1) as u8;
            let p = ((slot.b >> 1) & 1) as u8;
            let iv = (slot.b >> 4) as u8;
            let _ = write!(w, "p:{}:r{}p{}@{}", prog_verb_tag(slot.a), r, p, iv);
        }
        KIND_PAUSE_SYNC => {
            let _ = write!(w, "psync:{}@{}", mode_tag(slot.a), slot.b);
        }
        KIND_HTTP409 => {
            let _ = write!(w, "409:{}:{}", surface_tag(slot.a), reject_tag(slot.b as u8));
        }
        KIND_MOTION => {
            let inc = slot.a as i8;
            let _ = write!(w, "spd:{}:{}", slot.b, inc);
        }
        KIND_WS_OPEN => {
            let _ = write!(w, "ws+:{}", slot.b);
        }
        KIND_WS_CLOSE => {
            let _ = write!(w, "ws-:{}:{}", ws_close_tag(slot.a), slot.b);
        }
        _ => {
            let _ = write!(w, "unk:{}", slot.kind);
        }
    }
    w.pos
}

#[cfg(test)]
mod tests {
    use super::*;

    fn render_all(r: &LogRing, mut c: Cursor) -> String {
        let mut s = String::new();
        if c.is_done() {
            return "[]".to_string();
        }
        s.push_str("[\"");
        let mut out = [0u8; 7]; // tiny on purpose: exercise the chunking
        while !c.is_done() {
            let before = c.pos;
            let n = r.render_json(&mut c, &mut out);
            // The final newline renders to nothing, so judge progress by the
            // cursor, not by bytes.
            assert!(c.pos > before, "no progress");
            s.push_str(std::str::from_utf8(&out[..n]).unwrap());
        }
        s.push_str("\"]");
        s
    }

    #[test]
    fn empty_ring_renders_no_lines() {
        let r = LogRing::new();
        assert_eq!(render_all(&r, r.cursor_for_tail(100)), "[]");
    }

    #[test]
    fn lines_join_with_separators_and_no_trailing_one() {
        let mut r = LogRing::new();
        r.push_line("one");
        r.push_line("two");
        r.push_line("three");
        assert_eq!(render_all(&r, r.cursor_for_tail(100)), r#"["one","two","three"]"#);
        assert_eq!(render_all(&r, r.cursor_for_tail(2)), r#"["two","three"]"#);
        assert_eq!(render_all(&r, r.cursor_for_tail(1)), r#"["three"]"#);
        assert_eq!(render_all(&r, r.cursor_for_tail(0)), "[]");
        assert_eq!(render_all(&r, r.cursor_for_tail(99)), r#"["one","two","three"]"#);
    }

    #[test]
    fn quote_and_backslash_are_escaped_and_control_bytes_cannot_split_a_line() {
        let mut r = LogRing::new();
        r.push_line("a\"b\\c\nd\te\u{1}\u{e9}");
        let s = render_all(&r, r.cursor_for_tail(10));
        assert_eq!(s, r#"["a\"b\\c?d?e???"]"#, "{s}");
    }

    #[test]
    fn the_ring_is_bounded_and_evicts_the_oldest_whole_lines() {
        let mut r = LogRing::new();
        let long = "x".repeat(150);
        for i in 0..80 {
            r.push_line(&format!("{i:03}{long}"));
        }
        let s = render_all(&r, r.cursor_for_tail(1000));
        // What comes back fits the ring (the separators are 3 bytes where the
        // stored form had 1, so measure the stored lines).
        let lines: Vec<&str> = s[2..s.len() - 2].split("\",\"").collect();
        let stored: usize = lines.iter().map(|l| l.len() + 1).sum();
        assert!(stored <= RING_BYTES, "{stored}");
        assert!(lines.last().unwrap().starts_with("079"), "{}", lines.last().unwrap());
        assert!(!lines.iter().any(|l| l.starts_with("000")), "the oldest line survived");
        // Every returned line is whole: it starts with its 3-digit index.
        assert!(lines.iter().all(|l| l.len() == 153), "a partial line was returned");
    }

    #[test]
    fn a_ring_that_wraps_under_a_reader_resumes_on_a_line_boundary() {
        let mut r = LogRing::new();
        for i in 0..10 {
            r.push_line(&format!("{i:03}{}", "y".repeat(100)));
        }
        let mut c = r.cursor_for_tail(1000);
        let mut out = [0u8; 40];
        let mut got = String::from("[\"");
        let n0 = r.render_json(&mut c, &mut out);
        got.push_str(std::str::from_utf8(&out[..n0]).unwrap());
        // Overwrite the front of what the reader has not yet read, leaving later
        // lines of the captured snapshot still intact.
        let mut i = 10usize;
        while r.oldest() < 500 {
            r.push_line(&format!("{i:03}{}", "z".repeat(100)));
            i += 1;
        }
        while !c.is_done() {
            let before = c.pos;
            let n = r.render_json(&mut c, &mut out);
            assert!(c.pos > before);
            got.push_str(std::str::from_utf8(&out[..n]).unwrap());
        }
        got.push_str("\"]");
        // Still a valid array of strings: no raw quote or backslash escaped
        // out of context, and a fragment was closed by a separator.
        assert!(got.starts_with("[\"000"), "{got}");
        assert!(got.contains("\",\""), "{got}");
        assert!(!got.contains("\\"), "{got}");
        // Reading stops at the end captured when the read began.
        assert!(c.is_done());
    }

    #[test]
    fn a_reader_mid_line_keeps_reading_bytes_that_are_still_intact() {
        // The writer overwrites only bytes the reader already has: the line it
        // is halfway through is intact from its position on, so it must be
        // finished, not abandoned at the next newline.
        let mut r = LogRing::new();
        let first = format!("000{}", "a".repeat(100));
        r.push_line(&first);
        for i in 1..10 {
            r.push_line(&format!("{i:03}{}", "b".repeat(100)));
        }
        let mut c = r.cursor_for_tail(1000);
        let mut out = [0u8; 40];
        let n0 = r.render_json(&mut c, &mut out); // 40 bytes of the first line
        let mut got = String::from_utf8(out[..n0].to_vec()).unwrap();
        // Overwrite the front 20 bytes of the ring only (oldest < reader).
        while r.end() < (RING_BYTES as u64) + 20 {
            r.push_line("dddd");
        }
        assert!(r.oldest() > 0 && r.oldest() < c.pos, "setup: oldest {} pos {}", r.oldest(), c.pos);
        while !c.is_done() {
            let n = r.render_json(&mut c, &mut out);
            got.push_str(std::str::from_utf8(&out[..n]).unwrap());
        }
        assert!(got.starts_with(&first), "the line being read was cut short: {got}");
    }

    #[test]
    fn an_overlong_line_is_cut_to_fit() {
        let mut r = LogRing::new();
        r.push_line(&"q".repeat(RING_BYTES * 2));
        assert_eq!(r.end() as usize, RING_BYTES);
    }

    #[test]
    fn flight_ring_records_coalesces_motion_and_wraps_cleanly() {
        let mut f = FlightRing::new();
        f.push(0, FlightEvent::Boot { reason: 1 });
        f.push(10, FlightEvent::Mode { from: 0, to: 3, spd_tenths: 20 });
        f.push(12, FlightEvent::Motion { spd_tenths: 25, inc_half: 2 });
        // Within 3 ds -> coalesces into slot 2 in place
        f.push(14, FlightEvent::Motion { spd_tenths: 30, inc_half: 4 });
        // Past 3 ds -> new slot
        f.push(20, FlightEvent::Motion { spd_tenths: 35, inc_half: 4 });
        assert_eq!(f.end(), 4);

        let mut buf = [0u8; 48];
        let s0 = f.render_at(0, &mut buf).unwrap();
        assert_eq!(core::str::from_utf8(&buf[..s0]).unwrap(), "0#0:boot:1");
        let s1 = f.render_at(1, &mut buf).unwrap();
        assert_eq!(core::str::from_utf8(&buf[..s1]).unwrap(), "1#10:m:px>em:20");
        let s2 = f.render_at(2, &mut buf).unwrap();
        assert_eq!(core::str::from_utf8(&buf[..s2]).unwrap(), "2#14:spd:30:4");
        let s3 = f.render_at(3, &mut buf).unwrap();
        assert_eq!(core::str::from_utf8(&buf[..s3]).unwrap(), "3#20:spd:35:4");

        // Overflow past FLIGHT_SLOTS (256) and verify oldest eviction
        for i in 0..(FLIGHT_SLOTS as u32 + 20) {
            f.push(100 + i * 10, FlightEvent::Deadman { expiries: i as u16 });
        }
        assert!(f.render_at(0, &mut buf).is_none());
        let (lo, hi) = f.tail_range(128);
        assert_eq!(hi - lo, 128);
        let last = f.render_at(hi - 1, &mut buf).unwrap();
        let text = core::str::from_utf8(&buf[..last]).unwrap();
        assert!(text.contains(":dm:"), "{text}");
        assert!(!text.contains('"') && !text.contains('\\'), "{text}");
    }
}
