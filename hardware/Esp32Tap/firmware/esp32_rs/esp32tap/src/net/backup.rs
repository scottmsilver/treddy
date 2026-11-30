//! `GET /api/backup` and `POST /api/restore`: the device's records out and back
//! in (Pi-parity plan v2, WP-I1, gap #33).
//!
//! Both are gated on the update token exactly as `/api/ota` is
//! (`net::ota::authorized`), and both refuse while the belt moves or a program
//! runs (`net::ota::busy`): a backup is a long response on the one httpd worker
//! that Stop is behind, and a restore writes run records the session recorder
//! also writes.
//!
//! # The document
//!
//! ```text
//! {"format":"esp32tap-backup","version":1,"build":"<elf sha256>",
//!  "history":["<hex>",...],"workouts":[...],"runs":[...]}
//! ```
//!
//! Each element is ONE stored record in the record codec
//! (`program_core::record`), as hex, newest first. The codec rather than the
//! app's JSON because it is what the store holds (no re-rendering, no float)
//! and because restore can validate it with the same decoder the store uses.
//! A backup restores onto firmware whose decoder understands its records; a
//! record it does not understand is refused, not guessed at.
//!
//! STREAMED: one record is read under a short store hold, the hold released,
//! and the record hex-encoded through a 1 KB chunk buffer. Nothing is
//! collected. The response is bounded by the connection's per-phase send budget
//! (`reqbudget::conn`).
//!
//! THE WALK covers the WHOLE DEVICE, every profile's records (owner decision):
//! `raw_read` for the two entry sets and `run_any` for runs, all with no
//! profile view. It is not `store::export_all`/`export_runs`: those hand out
//! the stored bytes as they are, and a version 1 entry or version 3 run would
//! then fail restore's exact re-encode check; runs here are decoded and
//! re-encoded in the current format. Restore puts every record into the
//! profile active when it is posted (bd precor-9_3x-o6w4).
//!
//! # Restore
//!
//! `POST /api/restore?set=history|workouts|runs`, body = ONE record's raw codec
//! bytes (the hex of one backup element, decoded). One record per request for
//! the same reason an update is many chunks: every request is short, and the
//! worker is free between them. `hardware/Esp32Tap/tools/ota_deploy.py restore`
//! replays a backup file oldest first, so the restored records keep their
//! order.
//!
//! A restore MERGES and is idempotent:
//!   * history goes through `add_history`, the store's own dedupe by name;
//!   * a workout whose name and program are already stored is `present`;
//!   * a run whose every field but its id is already stored is `present`.
//!
//! Anything new is given a FRESH id. Keeping the source's id would let a later
//! record minted on this device take the same id (ids are a tag plus this
//! device's own sequence), and two records with one id is one unreachable
//! record.
//!
//! A record must RE-ENCODE TO EXACTLY ITS OWN BYTES. The decoder is lenient
//! on purpose for the store (it truncates an over-long label, and names pass
//! through `as_str()`, which keeps only a valid-UTF-8 prefix), so a decoded
//! value can be a lossy view of what was sent; a record that does not round
//! trip was not written by this firmware and is refused (codex review). Its
//! strings are then checked exactly as the JSON boundary sanitises them
//! (`program_core::json`): a control byte, `"` or `\` is refused, because the
//! list renderers emit stored names verbatim.

use crate::net::api::{abandon_body, reject_unexpected_body, request_content_len, respond, respond_and_close, Deadline};
use crate::net::ota::{authorized, busy};
use crate::net::store::{self, Which};
use core::ffi::CStr;
use core::fmt::Write;
use esp_idf_sys as sys;
use program_core::record::{self, Entry, Run};
use safety_core::FixedStr;

/// Chunk buffer for the backup response, on the httpd stack.
const CHUNK: usize = 1024;

/// Which record set a backup element or a restore addresses.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Set {
    History,
    Workouts,
    Runs,
}

impl Set {
    fn parse(s: &[u8]) -> Option<Set> {
        match s {
            b"history" => Some(Set::History),
            b"workouts" => Some(Set::Workouts),
            b"runs" => Some(Set::Runs),
            _ => None,
        }
    }
}

// ---------------------------------------------------------------------------
// Backup.
// ---------------------------------------------------------------------------

/// A `core::fmt::Write` over `httpd_resp_send_chunk`. A failed send makes
/// every later write a no-op, so a broken connection cannot leave a document
/// that half-parses.
struct Sink {
    req: *mut sys::httpd_req_t,
    buf: [u8; CHUNK],
    len: usize,
    failed: bool,
}

impl Sink {
    fn flush(&mut self) {
        if self.failed || self.len == 0 {
            return;
        }
        // SAFETY: `req` is live for the handler; `buf` is a live borrow of
        // `len` bytes that IDF sends before returning.
        let rc = unsafe {
            sys::httpd_resp_send_chunk(self.req, self.buf.as_ptr() as *const core::ffi::c_char, self.len as isize)
        };
        self.len = 0;
        if rc != sys::ESP_OK {
            self.failed = true;
        }
    }

    fn byte(&mut self, b: u8) {
        if self.len == CHUNK {
            self.flush();
        }
        if !self.failed {
            self.buf[self.len] = b;
            self.len += 1;
        }
    }

    fn hex(&mut self, data: &[u8]) {
        const D: &[u8; 16] = b"0123456789abcdef";
        for &b in data {
            self.byte(D[usize::from(b >> 4)]);
            self.byte(D[usize::from(b & 15)]);
        }
    }

    fn finish(mut self) -> sys::esp_err_t {
        self.flush();
        if self.failed {
            return sys::ESP_FAIL;
        }
        // SAFETY: a zero-length chunk is IDF's end-of-response marker.
        unsafe { sys::httpd_resp_send_chunk(self.req, core::ptr::null(), 0) }
    }
}

impl Write for Sink {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        for &b in s.as_bytes() {
            self.byte(b);
        }
        if self.failed {
            Err(core::fmt::Error)
        } else {
            Ok(())
        }
    }
}

/// Every stored record, newest first per set, one store hold per record.
/// See the module note on why this is not `store::export_all`.
fn walk(lease: &mut reqbudget::Lease, f: &mut dyn FnMut(Set, &[u8])) {
    for (set, w, slots) in [
        (Set::History, Which::History, store::HISTORY_SLOTS),
        (Set::Workouts, Which::Workouts, store::WORKOUT_SLOTS),
    ] {
        for n in 0..slots {
            if let Some(len) = store::with(|st| st.raw_read(w, n, lease.buf())).flatten() {
                f(set, &lease.buf()[..len]);
            }
        }
    }
    for n in 0..store::RUN_SLOTS {
        let buf = lease.buf();
        // EVERY profile's runs, like the entry sets above: a backup is the
        // whole device (owner decision).
        let Some(r) = store::with(|st| st.run_any(n, buf)).flatten() else {
            continue;
        };
        if let Some(len) = record::encode_run(&r, buf) {
            f(Set::Runs, &buf[..len]);
        }
    }
}

/// GET /api/backup
///
/// SAFETY: `req` is live for the call and is only passed on.
unsafe extern "C" fn backup_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    backup_impl(req)
}

fn backup_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if !authorized(req) || reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    if let Some(b) = busy() {
        return respond(req, c"409 Conflict", b.body());
    }
    if store::with(|_| ()).is_none() {
        return respond(req, c"503 Service Unavailable", br#"{"ok":false,"error":"no storage"}"#);
    }
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        return respond(req, c"503 Service Unavailable", br#"{"ok":false,"error":"server busy"}"#);
    };
    // SAFETY: `req` is live; both strings are `'static` literals.
    unsafe {
        sys::httpd_resp_set_status(req, c"200 OK".as_ptr());
        sys::httpd_resp_set_type(req, c"application/json".as_ptr());
    }
    let mut sink = Sink { req, buf: [0u8; CHUNK], len: 0, failed: false };
    let _ = sink.write_str(r#"{"format":"esp32tap-backup","version":1,"build":""#);
    crate::net::ota::write_running_build(&mut sink);
    let _ = sink.write_str(r#"","history":["#);
    let mut at = Set::History;
    let mut first = true;
    walk(&mut lease, &mut |set, bytes| {
        while at != set {
            let next = match at {
                Set::History => (Set::Workouts, r#"],"workouts":["#),
                _ => (Set::Runs, r#"],"runs":["#),
            };
            let _ = sink.write_str(next.1);
            at = next.0;
            first = true;
        }
        if !first {
            sink.byte(b',');
        }
        first = false;
        sink.byte(b'"');
        sink.hex(bytes);
        sink.byte(b'"');
    });
    let tail = match at {
        Set::History => r#"],"workouts":[],"runs":[]}"#,
        Set::Workouts => r#"],"runs":[]}"#,
        Set::Runs => "]}",
    };
    let _ = sink.write_str(tail);
    drop(lease);
    sink.finish()
}

// ---------------------------------------------------------------------------
// Restore.
// ---------------------------------------------------------------------------

/// The JSON boundary's rule (`program_core::json`): no control byte, no `"`,
/// no `\`, and valid UTF-8, over EVERY stored byte. Not over `as_str()`: a
/// `FixedStr` holding invalid UTF-8 shows only its valid prefix there, so a
/// check of that would pass bytes it never saw (codex review).
fn clean(b: &[u8]) -> bool {
    core::str::from_utf8(b).is_ok() && b.iter().all(|&c| c >= 0x20 && c != b'"' && c != b'\\')
}

fn entry_clean(e: &Entry) -> bool {
    clean(e.id.as_bytes())
        && clean(e.prompt.as_bytes())
        && clean(e.program.name.as_bytes())
        && e.program.intervals().iter().all(|iv| clean(iv.name.as_bytes()))
}

/// Same run in every field the user can see, ignoring the id.
fn same_run(a: &Run, b: &Run) -> bool {
    a.program_name == b.program_name
        && a.fp == b.fp
        && a.elapsed_s == b.elapsed_s
        && a.distance_milli == b.distance_milli
        && a.vert_feet_tenths == b.vert_feet_tenths
        && a.calories_tenths == b.calories_tenths
        && a.end_reason == b.end_reason
        && a.program_completed == b.program_completed
        && a.is_manual == b.is_manual
}

/// Room to re-encode one run. A run that does not fit is not one this
/// firmware wrote. From the codec, not restated here: a hand-kept copy of the
/// version 3 layout refused valid version 4 runs (WP-E's profile byte and
/// stamps, 9 bytes) whose names were near the limit.
const RUN_BYTES_MAX: usize = record::max_run_bytes();

enum Outcome {
    Added(FixedStr<{ record::MAX_ID }>),
    Present,
    Invalid,
    Failed,
    /// The saved-workout set is at its allowance: refused like a save.
    Full,
}

/// The profile a restored record goes back to: its own, when this device has
/// that profile (owner decision, bd o6w4), else the one active now.
fn own_profile(tagged: u8) -> u8 {
    if tagged != record::GUEST && crate::net::profile::exists(tagged) {
        tagged
    } else {
        store::active()
    }
}

/// Run `f` with the store's view on `profile`, UNDER THE STORE LOCK (the
/// session recorder reads the active profile only inside `store::with`, so it
/// can never see the switch), and put the view back after.
fn in_profile<R>(profile: u8, f: impl FnOnce(&mut store::Stores) -> R) -> Option<R> {
    store::with(|st| {
        let prev = store::active();
        store::set_active(profile);
        let r = f(st);
        store::set_active(prev);
        r
    })
}

fn restore_record(set: Set, len: usize, lease: &mut reqbudget::Lease) -> Option<Outcome> {
    match set {
        Set::History | Set::Workouts => {
            let Some(mut e) = record::decode_entry(&lease.buf()[..len]) else {
                return Some(Outcome::Invalid);
            };
            let mut again = [0u8; record::max_entry_bytes()];
            let exact = record::encode_entry(&e, &mut again).is_some_and(|n| again[..n] == lease.buf()[..len]);
            if !exact || !entry_clean(&e) {
                return Some(Outcome::Invalid);
            }
            in_profile(own_profile(e.profile), |st| {
                let buf = lease.buf();
                if set == Set::History {
                    return if st.add_history(&mut e, buf) { Outcome::Added(e.id) } else { Outcome::Failed };
                }
                for n in 0..store::WORKOUT_SLOTS {
                    let same_name = st
                        .head_at(Which::Workouts, n, buf)
                        .is_some_and(|h| h.name.as_str() == e.program.name.as_str());
                    if same_name && st.match_at(Which::Workouts, n, &e.program, buf).is_some() {
                        return Outcome::Present;
                    }
                }
                // INSERTED LIKE A SAVE (WP-E): refused at capacity rather than
                // evicting. The view is the record's own profile here
                // (`in_profile`), so `stamp_new` gives it back its owner, as
                // `add_history` does for history and `put_run` for a run.
                if st.workouts_full() {
                    return Outcome::Full;
                }
                e.id = st.next_id(Which::Workouts);
                st.stamp_new(&mut e);
                if st.put(Which::Workouts, None, &e, buf) {
                    Outcome::Added(e.id)
                } else {
                    Outcome::Failed
                }
            })
        }
        Set::Runs => {
            let Some(mut r) = record::decode_run(&lease.buf()[..len]) else {
                return Some(Outcome::Invalid);
            };
            let mut again = [0u8; RUN_BYTES_MAX];
            let exact = record::encode_run(&r, &mut again).is_some_and(|n| again[..n] == lease.buf()[..len]);
            if !exact || !clean(r.id.as_bytes()) || !clean(r.program_name.as_bytes()) {
                return Some(Outcome::Invalid);
            }
            in_profile(own_profile(r.profile), |st| {
                let buf = lease.buf();
                for n in 0..store::RUN_SLOTS {
                    if st.run_at(n, buf).is_some_and(|x| same_run(&x, &r)) {
                        return Outcome::Present;
                    }
                }
                r.id = st.next_run_id();
                if st.put_run(None, &r, buf) {
                    Outcome::Added(r.id)
                } else {
                    Outcome::Failed
                }
            })
        }
    }
}

fn query_set(req: *mut sys::httpd_req_t) -> Option<Set> {
    let mut q = [0u8; 48];
    let mut v = [0u8; 16];
    // SAFETY: `q` is a live exclusive borrow and its capacity is passed; IDF
    // writes a NUL-terminated copy of the query.
    let rc = unsafe { sys::httpd_req_get_url_query_str(req, q.as_mut_ptr() as *mut core::ffi::c_char, q.len()) };
    if rc != sys::ESP_OK {
        return None;
    }
    let key: &CStr = c"set";
    // SAFETY: `q` is NUL-terminated (above); `key` is a `'static` literal; `v`
    // is a live exclusive borrow of the size passed.
    let rc = unsafe {
        sys::httpd_query_key_value(
            q.as_ptr() as *const core::ffi::c_char,
            key.as_ptr(),
            v.as_mut_ptr() as *mut core::ffi::c_char,
            v.len(),
        )
    };
    if rc != sys::ESP_OK {
        return None;
    }
    let n = v.iter().position(|&b| b == 0).unwrap_or(v.len());
    Set::parse(&v[..n])
}

/// POST /api/restore
///
/// SAFETY: `req` is live for the call and is only passed on.
unsafe extern "C" fn restore_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    restore_impl(req)
}

fn restore_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if !authorized(req) {
        return sys::ESP_OK;
    }
    let Some(set) = query_set(req) else {
        return respond_and_close(req, c"400 Bad Request", br#"{"ok":false,"error":"set must be history, workouts or runs"}"#);
    };
    if let Some(b) = busy() {
        return respond_and_close(req, c"409 Conflict", b.body());
    }
    let declared = request_content_len(req);
    if declared == 0 || declared > reqbudget::SLOT_BYTES {
        return respond_and_close(req, c"413 Payload Too Large", br#"{"ok":false,"error":"body must be one record"}"#);
    }
    // A FULL slot, not `declared`: the same buffer is the store's scratch for
    // the dedupe scan and the write, which need a whole record's room.
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        return respond_and_close(req, c"503 Service Unavailable", br#"{"ok":false,"error":"server busy"}"#);
    };
    let deadline = Deadline::start();
    let mut got = 0usize;
    while got < declared {
        if deadline.expired() {
            drop(lease);
            return abandon_body(req);
        }
        let buf = lease.buf();
        // SAFETY: `buf` is the lease's live slot; `declared - got` is within
        // it because `declared <= SLOT_BYTES` (checked above).
        let n = unsafe {
            sys::httpd_req_recv(req, buf.as_mut_ptr().add(got) as *mut core::ffi::c_char, declared - got)
        };
        if n <= 0 {
            drop(lease);
            return respond_and_close(req, c"400 Bad Request", br#"{"ok":false,"error":"short body"}"#);
        }
        got += n as usize;
    }
    let outcome = restore_record(set, got, &mut lease);
    drop(lease);
    match outcome {
        None => respond(req, c"503 Service Unavailable", br#"{"ok":false,"error":"no storage"}"#),
        Some(Outcome::Invalid) => respond(
            req,
            c"422 Unprocessable Entity",
            br#"{"ok":false,"error":"not a record this firmware can store"}"#,
        ),
        Some(Outcome::Failed) => respond(req, c"507 Insufficient Storage", br#"{"ok":false,"error":"the store refused the record"}"#),
        Some(Outcome::Present) => respond(req, c"200 OK", br#"{"ok":true,"result":"present"}"#),
        Some(Outcome::Full) => respond(req, c"200 OK", crate::net::records::WORKOUTS_FULL),
        Some(Outcome::Added(id)) => {
            let mut out: FixedStr<64> = FixedStr::new();
            let _ = write!(out, r#"{{"ok":true,"result":"added","id":"{}"}}"#, id.as_str());
            respond(req, c"200 OK", out.as_bytes())
        }
    }
}

pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    // Before the routes exist: see `net::ota::preload_token`.
    crate::net::ota::preload_token();
    // SAFETY: a type alias only (see net::records::register).
    type H = unsafe extern "C" fn(*mut sys::httpd_req_t) -> sys::esp_err_t;
    let routes: [(&CStr, u32, H); 2] = [
        (c"/api/backup", sys::http_method_HTTP_GET, backup_handler),
        (c"/api/restore", sys::http_method_HTTP_POST, restore_handler),
    ];
    for (path, method, handler) in routes {
        let uri = sys::httpd_uri_t {
            uri: path.as_ptr(),
            method,
            handler: Some(handler),
            user_ctx: core::ptr::null_mut(),
            is_websocket: false,
            handle_ws_control_frames: false,
            supported_subprotocol: core::ptr::null(),
        };
        let err = crate::net::http::register_uri(handle, &uri);
        if err != sys::ESP_OK {
            return Err(err);
        }
    }
    Ok(())
}
