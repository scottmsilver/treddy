//! A fixed-size ring of recent log lines, for `GET /api/log`.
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

/// Bytes of log history kept. A 192-byte line is the longest the logger emits,
/// so this holds the last 13 worst-case lines and several times that of typical
/// ones.
///
/// 2.5 KB, not 4: every byte of a `static` comes out of the boot heap NimBLE,
/// Wi-Fi and TLS share (`tools/check_ram_budget.py`), and on this board the
/// heap, not the socket table, is what runs out first (`reqbudget::conn::
/// reap_capacity`). The integration gave back 512 B here for WP-E's profiles,
/// 512 B for WP-I1's OTA tier and 512 B for WP-I2's supervisor and socket
/// table; a Debug-screen log tail is the cheapest place to find them.
pub const RING_BYTES: usize = 2560;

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
        // 35 more lines overwrite the front of what the reader has not yet read.
        for i in 10..45 {
            r.push_line(&format!("{i:03}{}", "z".repeat(100)));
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
}
