//! Over-the-air update: `GET /api/ota`, `POST /api/ota`, and the boot
//! confirmation that keeps a good image (Pi-parity plan v2, WP-I1, gap #32).
//!
//! # The protocol
//!
//! An update is MANY SHORT REQUESTS, never one long one. IDF runs every socket
//! of this server on one worker task and the Stop button is behind it, so a
//! 1.6 MB image in one request would hold Stop for the whole transfer. Instead:
//!
//!   POST /api/ota?op=begin&size=N        open the inactive slot (no erase yet)
//!   POST /api/ota?op=chunk&offset=K      body: at most CHUNK_MAX image bytes
//!   POST /api/ota?op=commit              verify, select, restart
//!   POST /api/ota?op=abort               drop the upload
//!   GET  /api/ota                        build id, slot, upload progress
//!
//! A chunk is ONE `reqbudget` slot (2 KB), read COMPLETELY, under the same
//! 2.5 s body deadline every other handler uses (`net::api::Deadline`) and the
//! connection's own per-phase budget (`reqbudget::conn`), and only then
//! written to flash. Between chunks the worker is free and a Stop on another
//! connection is served. Chunks must arrive in order (`offset` is checked
//! against what was written); a chunk that is short or late writes nothing,
//! and `GET /api/ota` says where to resume.
//!
//! WHY NO FLASH WORK WHILE A BODY IS STILL ARRIVING. The first version read
//! 8 KB chunks in 2 KB pieces and wrote each piece as it came. A sector erase
//! stalls the cache, the network stack cannot drain the NIC meanwhile, and on
//! the QEMU NIC the frames still in flight were DROPPED (`RX frame dropped`);
//! the retransmit then outlasted the one-second silence bound and the session
//! died, every chunk. With the whole body in hand before the write, the client
//! is waiting for the answer during the erase and nothing is in flight.
//!
//! The slot is opened with `OTA_WITH_SEQUENTIAL_WRITES`, so nothing is erased
//! up front: erasing a 2 MB slot in `begin` is ~400 paced sector erases, about
//! ten seconds on one request.
//!
//! # Refusals
//!
//! Every route answers 401 without the device's update token (see
//! [`authorized`]), BEFORE it reads a byte of body or says anything about the
//! device. `begin`, every `chunk` and `commit` refuse with 409 while the belt
//! moves or a program runs ([`busy`]); a chunk refused that way also drops the
//! upload, because a moving belt is not a pause in the update, it is a reason
//! to stop doing flash work (it is checked again before every flash write in
//! a chunk). The restart additionally needs the relay RELEASED, so the
//! console, not this device, is in the belt path. That check is repeated,
//! under the program and safety locks, IMMEDIATELY before the boot selection
//! is written and `esp_restart` is called, and the hold is kept across both,
//! so nothing can command the belt in between and a refusal leaves otadata
//! untouched ([`restart_into`]).
//!
//! The image `commit` verifies must lie entirely inside the bytes uploaded
//! ([`image_len`]): the slot keeps an older image's bytes past the last write.
//!
//! An image that contains the QEMU test build's banner is refused by any image
//! that is not itself a test build (see [`TEST_MARK`]): the test image drives
//! scripted safety IO and must never reach a treadmill, and an update path is
//! exactly how one would.
//!
//! # Rollback
//!
//! `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE` (sdkconfig.defaults). A new image
//! boots once as PENDING_VERIFY; [`confirm_boot`] marks it valid, and `main`
//! calls it only after the safety tasks are running and the HTTPS server is
//! up. An image that resets before then is rolled back by the bootloader.
//!
//! # The token
//!
//! 32 random bytes, provisioned over USB into the `otatok` NVS partition
//! (hardware/Esp32Tap/tools/migrate_partitions.py), namespace `esp32tap`, key
//! `ota_token`. A partition of its own so that provisioning rewrites nothing
//! else: the main `nvs` partition holds the TLS identity and Wi-Fi
//! credentials. Only its SHA-256 is kept in RAM, and neither the token nor
//! anything derived from it is ever logged. A device with no token refuses
//! every route here (fail closed).
//!
//! # Memory
//!
//! Static: [`STATE`] and [`TOKEN`], under 100 bytes together. A chunk is read
//! through ONE `reqbudget` slot (2 KB, the pool every body reader shares), not
//! a buffer of its own. `esp_ota_begin` mallocs its handle (tens of bytes)
//! until commit or abort.

use crate::context::lock;
use crate::net::api::{
    abandon_body, reject_unexpected_body, request_content_len, respond, respond_and_close,
    Deadline,
};
use core::ffi::CStr;
use core::fmt::Write as _;
use esp_idf_sys as sys;
use safety_core::FixedStr;
use std::sync::atomic::{AtomicU8, AtomicUsize, Ordering};
use std::sync::Mutex;

/// Largest chunk body accepted, in bytes: one `reqbudget` slot, so a whole
/// chunk is in RAM before it is written (see the module note). A 1.6 MB image
/// is ~800 short requests on one keep-alive connection, each holding the
/// worker for at most one paced sector erase plus the write.
pub(crate) const CHUNK_MAX: usize = reqbudget::SLOT_BYTES;

/// Smallest image `begin` accepts. A real app image is over a megabyte; this
/// only stops an obviously wrong upload from opening a slot.
const IMAGE_MIN: u32 = 64 * 1024;

/// An upload with no chunk for this long is dropped on the next request, so a
/// client that vanished mid-update does not keep the slot open forever.
const UPLOAD_IDLE_US: i64 = 60_000_000;

/// How long `commit` waits, after answering, before the final check and the
/// restart: long enough for lwIP to put the answer on the wire.
const RESTART_DRAIN_MS: u32 = 300;

// ---------------------------------------------------------------------------
// The belt guard.
// ---------------------------------------------------------------------------

/// Why the device will not take an update (or a restore) right now.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum Busy {
    Moving,
    Program,
    /// The relay is energised: this device, not the console, is in the belt
    /// path. Only the restart checks it (see [`restart_blocked`]).
    Engaged,
}

impl Busy {
    pub(crate) fn body(self) -> &'static [u8] {
        match self {
            Busy::Moving => br#"{"ok":false,"error":"the belt is moving"}"#,
            Busy::Program => br#"{"ok":false,"error":"a program is running"}"#,
            Busy::Engaged => br#"{"ok":false,"error":"the relay is engaged; stop the belt and wait for it to release"}"#,
        }
    }
    fn word(self) -> &'static str {
        match self {
            Busy::Moving => "belt moving",
            Busy::Program => "program running",
            Busy::Engaged => "relay engaged",
        }
    }
}

/// The decision, under locks the caller holds (`program` then `guarded`, the
/// firmware's one lock order). Moving means the commanded speed OR the
/// motor's own last report (`bus::observed`, which in Proxy is the only way to
/// see a belt the console is driving). A paused program is still a program.
///
/// `bus::observed` takes neither lock (WP-C's implementation reads its own
/// cell), so calling it under them cannot deadlock.
fn busy_locked(
    p: &program_core::ProgramState,
    g: &crate::context::Guarded,
) -> Option<Busy> {
    if g.controller.speed_tenths().get() > 0 {
        return Some(Busy::Moving);
    }
    if crate::bus::observed().is_some_and(|(s, _)| s.get() > 0) {
        return Some(Busy::Moving);
    }
    if p.running() {
        return Some(Busy::Program);
    }
    None
}

/// The restart's condition: [`busy_locked`], AND the relay released.
///
/// THE RELEASED RELAY IS THE INTERLOCK THAT HOLDS THROUGH THE RESET. Released,
/// the console is wired to the motor through the relay's rest contacts and
/// this device only listens, so resetting it cannot change what the belt
/// does, whether or not the console is driving it (a console-driven belt is
/// not commanded through this firmware, and on this base `bus::observed`
/// cannot see it yet). A reset also leaves the relay released (GPIO21 Hi-Z,
/// R23 pull-down), so the state checked here is the state the reset keeps.
/// Energised, this device is in the belt path, and a reset would drop it.
fn restart_blocked(
    p: &program_core::ProgramState,
    g: &crate::context::Guarded,
) -> Option<Busy> {
    busy_locked(p, g).or_else(|| g.controller.relay_cmd().get().then_some(Busy::Engaged))
}

fn restart_check() -> Option<Busy> {
    let p = lock(&crate::CTX.program);
    let g = lock(&crate::CTX.guarded);
    restart_blocked(&p, &g)
}

/// Whether the belt moves or a program runs, right now. Shared with
/// `net::backup` (restore must not write records under a live session).
pub(crate) fn busy() -> Option<Busy> {
    let p = lock(&crate::CTX.program);
    let g = lock(&crate::CTX.guarded);
    busy_locked(&p, &g)
}

// ---------------------------------------------------------------------------
// The token.
// ---------------------------------------------------------------------------

const TOKEN_PART: &CStr = c"otatok";
const TOKEN_NS: &CStr = c"esp32tap";
const TOKEN_KEY: &CStr = c"ota_token";
const TOKEN_BYTES: usize = 32;
/// `Bearer ` plus the token as 64 hex digits.
const AUTH_MAX: usize = 7 + 2 * TOKEN_BYTES;

#[derive(Clone, Copy)]
enum Token {
    /// Not read yet. [`register`] reads it at boot, before any route exists.
    Unread,
    /// The partition has none (never provisioned), or it could not be read.
    /// Provisioning is a USB flash, which resets the chip, so this is never
    /// re-read in the same boot.
    Absent,
    /// SHA-256 of the token.
    Present([u8; 32]),
}

static TOKEN: Mutex<Token> = Mutex::new(Token::Unread);

fn sha256(data: &[u8]) -> [u8; 32] {
    let mut out = [0u8; 32];
    // SAFETY: `data` is a live shared borrow read for exactly `data.len()`
    // bytes and `out` a live exclusive borrow of the 32 bytes SHA-256 writes;
    // `is224 = 0` selects SHA-256. Nothing is retained.
    unsafe { sys::mbedtls_sha256(data.as_ptr(), data.len(), out.as_mut_ptr(), 0) };
    out
}

fn wipe(buf: &mut [u8]) {
    for b in buf.iter_mut() {
        // SAFETY: `b` is a live exclusive reference into `buf`. A volatile
        // store, so the compiler cannot drop the wipe of a dead buffer.
        unsafe { core::ptr::write_volatile(b, 0) };
    }
}

/// Bring the token partition up, run `f` on an open handle, take it down.
/// Nothing stays resident: `nvs_flash_deinit_partition` frees the page cache
/// the init built.
fn with_token_part<R>(mode: sys::nvs_open_mode_t, f: impl FnOnce(sys::nvs_handle_t) -> R) -> Option<R> {
    // SAFETY: the label is a `'static` NUL-terminated literal read for the call.
    if unsafe { sys::nvs_flash_init_partition(TOKEN_PART.as_ptr()) } != sys::ESP_OK {
        return None;
    }
    let mut h: sys::nvs_handle_t = 0;
    // SAFETY: both strings are `'static` literals; `h` is a live exclusive
    // borrow written once on success.
    let rc = unsafe { sys::nvs_open_from_partition(TOKEN_PART.as_ptr(), TOKEN_NS.as_ptr(), mode, &mut h) };
    let out = (rc == sys::ESP_OK).then(|| {
        let r = f(h);
        crate::net::tls::nvs_close(h);
        r
    });
    // SAFETY: as for the init; no handle on the partition is open any more.
    unsafe { sys::nvs_flash_deinit_partition(TOKEN_PART.as_ptr()) };
    out
}

fn load_token() -> Token {
    let mut raw = [0u8; TOKEN_BYTES + 1];
    let got = with_token_part(sys::nvs_open_mode_t_NVS_READONLY, |h| {
        crate::net::tls::nvs_read(h, TOKEN_KEY, &mut raw)
    })
    .flatten();
    let t = match got {
        Some(TOKEN_BYTES) => Token::Present(sha256(&raw[..TOKEN_BYTES])),
        _ => Token::Absent,
    };
    wipe(&mut raw);
    t
}

fn token_digest() -> Option<[u8; 32]> {
    let mut t = lock(&TOKEN);
    if let Token::Unread = *t {
        *t = load_token();
        match *t {
            Token::Present(_) => crate::logi!("ota: update token provisioned"),
            _ => crate::logw!("ota: no update token provisioned; updates and backups are refused"),
        }
    }
    match *t {
        Token::Present(d) => Some(d),
        _ => None,
    }
}

/// Read the token now, on `main`, before any route that checks it exists.
///
/// Both `net::backup::register` and [`register`] call it, because `main`
/// registers backup first and the server is already accepting by then (codex
/// review). Reading it lazily let the first unauthenticated request bring the
/// NVS partition up, and NVS init can erase and rewrite pages to recover them:
/// flash work a remote peer must not be able to start. Idempotent.
pub(crate) fn preload_token() {
    let _ = token_digest();
}

fn hex_val(c: u8) -> Option<u8> {
    match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        b'A'..=b'F' => Some(c - b'A' + 10),
        _ => None,
    }
}

/// Decode exactly `out.len()` bytes of hex. All-or-nothing.
pub(crate) fn unhex(s: &[u8], out: &mut [u8]) -> bool {
    if s.len() != out.len() * 2 {
        return false;
    }
    for (i, pair) in s.chunks_exact(2).enumerate() {
        match (hex_val(pair[0]), hex_val(pair[1])) {
            (Some(h), Some(l)) => out[i] = (h << 4) | l,
            _ => return false,
        }
    }
    true
}

/// Whether the request carries this device's token. Constant time in the
/// digest comparison; the token itself is never copied anywhere but the stack
/// buffers below, which are wiped.
fn token_matches(req: *mut sys::httpd_req_t, digest: &[u8; 32]) -> bool {
    // SAFETY: `req` is live for the handler; the field name is a `'static`
    // literal. Returns the value's length, or 0 if the header is absent.
    let len = unsafe { sys::httpd_req_get_hdr_value_len(req, c"Authorization".as_ptr()) };
    if len != AUTH_MAX {
        return false;
    }
    let mut hdr = [0u8; AUTH_MAX + 1];
    // SAFETY: `hdr` is a live exclusive borrow and its exact capacity is
    // passed, so IDF writes at most `AUTH_MAX` bytes plus the terminator.
    let rc = unsafe {
        sys::httpd_req_get_hdr_value_str(
            req,
            c"Authorization".as_ptr(),
            hdr.as_mut_ptr() as *mut core::ffi::c_char,
            hdr.len(),
        )
    };
    let mut raw = [0u8; TOKEN_BYTES];
    let ok = rc == sys::ESP_OK
        && hdr.starts_with(b"Bearer ")
        && unhex(&hdr[7..AUTH_MAX], &mut raw)
        && {
            let d = sha256(&raw);
            d.iter().zip(digest.iter()).fold(0u8, |acc, (a, b)| acc | (a ^ b)) == 0
        };
    wipe(&mut hdr);
    wipe(&mut raw);
    ok
}

/// Gate one request on the token. Returns `false` after answering it.
///
/// Called FIRST by every handler in this module and in `net::backup`, before
/// any body is read and before anything about the device is disclosed. The
/// refusal closes the read side, so an unread body cannot be dribbled at the
/// worker through IDF's purge (see `net::api::respond_and_close`).
pub(crate) fn authorized(req: *mut sys::httpd_req_t) -> bool {
    let Some(digest) = token_digest() else {
        respond_and_close(
            req,
            c"403 Forbidden",
            br#"{"ok":false,"error":"no update token is provisioned on this device"}"#,
        );
        return false;
    };
    if token_matches(req, &digest) {
        return true;
    }
    respond_and_close(
        req,
        c"401 Unauthorized",
        br#"{"ok":false,"error":"missing or wrong update token"}"#,
    );
    false
}

// ---------------------------------------------------------------------------
// The upload.
// ---------------------------------------------------------------------------

/// The QEMU test build's banner (`main.rs`), stored with every byte plus one
/// so this image never contains the plain text: a literal here would put the
/// banner into EVERY image and make every image look like a test build.
const TEST_MARK: [u8; 24] = {
    let plain = *b"esp32tap QEMU-TEST build";
    let mut enc = [0u8; 24];
    let mut i = 0;
    while i < 24 {
        enc[i] = plain[i] + 1;
        i += 1;
    }
    enc
};
// The streaming matcher below resets to 0 or 1 on a mismatch, which is exact
// only if the first byte occurs nowhere else in the needle.
const _: () = {
    let mut i = 1;
    while i < TEST_MARK.len() {
        assert!(TEST_MARK[i] != TEST_MARK[0]);
        i += 1;
    }
};

fn mark_step(state: u8, b: u8) -> u8 {
    let s = state as usize;
    if s >= TEST_MARK.len() {
        return state;
    }
    if b.wrapping_add(1) == TEST_MARK[s] {
        (s + 1) as u8
    } else if b.wrapping_add(1) == TEST_MARK[0] {
        1
    } else {
        0
    }
}

/// This image's own kind: a test image accepts a test image, nothing else does.
const RUNNING_IS_TEST: bool = cfg!(feature = "qemu-test");

#[derive(Clone, Copy)]
struct Upload {
    handle: sys::esp_ota_handle_t,
    /// `*const esp_partition_t` as an integer: an entry of IDF's partition
    /// list, which lives for the life of the program.
    part: usize,
    size: u32,
    received: u32,
    last_us: i64,
    mark: u8,
}

#[derive(Clone, Copy)]
enum Phase {
    Idle,
    Receiving(Upload),
    /// Verified and complete, waiting for a restart the belt guard refused.
    Staged { part: usize },
}

struct State {
    phase: Phase,
    /// Why the last commit did not restart, for `GET /api/ota`.
    refusal: Option<&'static str>,
}

static STATE: Mutex<State> = Mutex::new(State { phase: Phase::Idle, refusal: None });

fn now_us() -> i64 {
    crate::CTX.clock.now().get()
}

fn part_ref(part: usize) -> &'static sys::esp_partition_t {
    // SAFETY: every `part` stored in this module came from
    // `esp_ota_get_next_update_partition`, non-null, and IDF's partition list
    // is never freed.
    unsafe { &*(part as *const sys::esp_partition_t) }
}

fn label(p: &sys::esp_partition_t) -> &str {
    // SAFETY: `label` is IDF's NUL-terminated 17-byte array inside a live
    // partition entry.
    let c = unsafe { CStr::from_ptr(p.label.as_ptr()) };
    c.to_str().unwrap_or("?")
}

fn running_part() -> &'static sys::esp_partition_t {
    // SAFETY: no arguments; returns IDF's entry for the running app, which is
    // never null in an app that is running.
    unsafe { &*sys::esp_ota_get_running_partition() }
}

fn abort_upload(st: &mut State) {
    if let Phase::Receiving(u) = st.phase {
        // SAFETY: `u.handle` came from `esp_ota_begin` and is released here
        // exactly once: the phase leaves `Receiving` on the next line.
        unsafe { sys::esp_ota_abort(u.handle) };
    }
    st.phase = Phase::Idle;
}

/// Drop an upload nobody has fed for [`UPLOAD_IDLE_US`].
fn expire(st: &mut State) {
    if let Phase::Receiving(u) = st.phase {
        if now_us() - u.last_us > UPLOAD_IDLE_US {
            crate::logw!("ota: upload idle, dropped at {} of {} bytes", u.received, u.size);
            abort_upload(st);
        }
    }
}

/// Build id: the ELF SHA-256 IDF embeds in every image (`esp_app_desc_t`), as
/// 64 hex digits. What `ota_deploy.py` reads out of the file it uploads.
fn write_build_id(out: &mut impl core::fmt::Write, desc: &sys::esp_app_desc_t) {
    for b in desc.app_elf_sha256.iter() {
        let _ = write!(out, "{:02x}", b);
    }
}

fn running_desc() -> &'static sys::esp_app_desc_t {
    // SAFETY: no arguments; returns a pointer to the running image's
    // descriptor in flash-mapped rodata, valid for the life of the program.
    unsafe { &*sys::esp_app_get_description() }
}

/// The running build id, for `net::backup`'s header.
pub(crate) fn write_running_build(out: &mut impl core::fmt::Write) {
    write_build_id(out, running_desc());
}

// ---------------------------------------------------------------------------
// Handlers.
// ---------------------------------------------------------------------------

/// GET /api/ota
///
/// SAFETY: `req` is live for the call and is only passed on.
unsafe extern "C" fn status_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    status_impl(req)
}

fn status_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if !authorized(req) || reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut st = lock(&STATE);
    expire(&mut st);
    let running = running_part();
    let (pending, invalid) = boot_flags();
    let confirmed = !pending;
    let invalid = invalid as *const sys::esp_partition_t;

    let mut out: FixedStr<384> = FixedStr::new();
    let _ = out.write_str(r#"{"ok":true,"build":""#);
    write_build_id(&mut out, running_desc());
    let _ = write!(out, r#"","running":"{}","confirmed":{}"#, label(running), confirmed);
    match invalid.is_null() {
        true => {
            let _ = out.write_str(r#","rolled_back":null"#);
        }
        false => {
            // SAFETY: non-null, so a live entry of IDF's partition list.
            let p = unsafe { &*invalid };
            let _ = write!(out, r#","rolled_back":"{}""#, label(p));
        }
    }
    let _ = match st.phase {
        Phase::Idle => out.write_str(r#","state":"idle""#),
        Phase::Receiving(u) => write!(
            out,
            r#","state":"receiving","slot":"{}","received":{},"size":{}"#,
            label(part_ref(u.part)),
            u.received,
            u.size
        ),
        Phase::Staged { part } => write!(out, r#","state":"staged","slot":"{}""#, label(part_ref(part))),
    };
    let _ = match st.refusal {
        Some(r) => write!(out, r#","refusal":"{}"}}"#, r),
        None => out.write_str(r#","refusal":null}"#),
    };
    drop(st);
    respond(req, c"200 OK", out.as_bytes())
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Op {
    Begin,
    Chunk,
    Commit,
    Abort,
}

/// `op`, `size` and `offset` from the query string. Unknown keys are ignored.
fn query(req: *mut sys::httpd_req_t) -> Option<(Op, Option<u32>, Option<u32>)> {
    let mut q = [0u8; 96];
    // SAFETY: `q` is a live exclusive borrow and its capacity is passed; IDF
    // writes a NUL-terminated copy of the query (truncated if longer).
    let rc = unsafe {
        sys::httpd_req_get_url_query_str(req, q.as_mut_ptr() as *mut core::ffi::c_char, q.len())
    };
    if rc != sys::ESP_OK {
        return None;
    }
    let mut v = [0u8; 16];
    let get = |key: &CStr, v: &mut [u8; 16]| -> Option<usize> {
        *v = [0u8; 16];
        // SAFETY: `q` is NUL-terminated by the call above; `key` is a
        // `'static` literal; `v` is a live exclusive borrow of the size passed.
        let rc = unsafe {
            sys::httpd_query_key_value(
                q.as_ptr() as *const core::ffi::c_char,
                key.as_ptr(),
                v.as_mut_ptr() as *mut core::ffi::c_char,
                v.len(),
            )
        };
        (rc == sys::ESP_OK).then(|| v.iter().position(|&b| b == 0).unwrap_or(v.len()))
    };
    let op = match get(c"op", &mut v).map(|n| &v[..n]) {
        Some(b"begin") => Op::Begin,
        Some(b"chunk") => Op::Chunk,
        Some(b"commit") => Op::Commit,
        Some(b"abort") => Op::Abort,
        _ => return None,
    };
    let num = |v: &[u8]| -> Option<u32> {
        if v.is_empty() || v.len() > 9 || !v.iter().all(u8::is_ascii_digit) {
            return None;
        }
        Some(v.iter().fold(0u32, |a, d| a * 10 + u32::from(d - b'0')))
    };
    let size = get(c"size", &mut v).and_then(|n| num(&v[..n]));
    let offset = get(c"offset", &mut v).and_then(|n| num(&v[..n]));
    Some((op, size, offset))
}

/// POST /api/ota
///
/// SAFETY: `req` is live for the call and is only passed on.
unsafe extern "C" fn post_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    post_impl(req)
}

fn bad(req: *mut sys::httpd_req_t, status: &CStr, body: &[u8]) -> sys::esp_err_t {
    respond_and_close(req, status, body)
}

fn post_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if !authorized(req) {
        return sys::ESP_OK;
    }
    let Some((op, size, offset)) = query(req) else {
        return bad(req, c"400 Bad Request", br#"{"ok":false,"error":"op must be begin, chunk, commit or abort"}"#);
    };
    if op != Op::Chunk && reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut st = lock(&STATE);
    expire(&mut st);
    match op {
        Op::Abort => {
            abort_upload(&mut st);
            st.refusal = None;
            respond(req, c"200 OK", br#"{"ok":true,"state":"idle"}"#)
        }
        Op::Begin => begin(req, &mut st, size),
        Op::Chunk => chunk(req, &mut st, offset),
        Op::Commit => commit(req, st),
    }
}

fn begin(req: *mut sys::httpd_req_t, st: &mut State, size: Option<u32>) -> sys::esp_err_t {
    if let Some(b) = busy() {
        return respond(req, c"409 Conflict", b.body());
    }
    // A new begin replaces whatever was in flight, staged or not.
    abort_upload(st);
    st.refusal = None;
    if boot_flags().0 {
        return respond(
            req,
            c"409 Conflict",
            br#"{"ok":false,"error":"the running image is not confirmed yet"}"#,
        );
    }
    // SAFETY: null asks IDF for the slot after the running one; the result is
    // an entry of its partition list, or null when the table has no OTA slots.
    let part = unsafe { sys::esp_ota_get_next_update_partition(core::ptr::null()) };
    if part.is_null() {
        return respond(
            req,
            c"501 Not Implemented",
            br#"{"ok":false,"error":"this partition table has no update slot"}"#,
        );
    }
    // SAFETY: non-null, so a live entry of IDF's partition list.
    let slot = unsafe { &*part };
    let Some(size) = size.filter(|&s| s >= IMAGE_MIN && s <= slot.size) else {
        return respond(
            req,
            c"413 Payload Too Large",
            br#"{"ok":false,"error":"size must be given and fit the update slot"}"#,
        );
    };
    let at = part as usize;
    let (rc, handle) = on_cpu0(|| {
        let mut handle: sys::esp_ota_handle_t = 0;
        // SAFETY: `at` is a live entry of IDF's partition list; `handle` a
        // live exclusive borrow written on success. Sequential-write mode
        // erases nothing here: each sector is erased by `esp_ota_write` as the
        // data reaches it.
        let rc = unsafe {
            sys::esp_ota_begin(at as *const sys::esp_partition_t, sys::OTA_WITH_SEQUENTIAL_WRITES as usize, &mut handle)
        };
        (rc, handle)
    });
    if rc != sys::ESP_OK {
        crate::logw!("ota: begin failed (err {})", rc);
        return respond(req, c"500 Internal Server Error", br#"{"ok":false,"error":"could not open the update slot"}"#);
    }
    st.phase = Phase::Receiving(Upload {
        handle,
        part: part as usize,
        size,
        received: 0,
        last_us: now_us(),
        mark: 0,
    });
    crate::logi!("ota: receiving {} bytes into {}", size, label(slot));
    let mut out: FixedStr<96> = FixedStr::new();
    let _ = write!(out, r#"{{"ok":true,"slot":"{}","chunk_max":{}}}"#, label(slot), CHUNK_MAX);
    respond(req, c"200 OK", out.as_bytes())
}

fn chunk(req: *mut sys::httpd_req_t, st: &mut State, offset: Option<u32>) -> sys::esp_err_t {
    let Phase::Receiving(mut u) = st.phase else {
        return bad(req, c"409 Conflict", br#"{"ok":false,"error":"no upload in progress"}"#);
    };
    if let Some(b) = busy() {
        crate::logw!("ota: upload dropped ({})", b.word());
        abort_upload(st);
        return bad(req, c"409 Conflict", b.body());
    }
    if offset != Some(u.received) {
        let mut out: FixedStr<64> = FixedStr::new();
        let _ = write!(out, r#"{{"ok":false,"error":"wrong offset","expected":{}}}"#, u.received);
        return bad(req, c"409 Conflict", out.as_bytes());
    }
    let declared = request_content_len(req);
    if declared == 0 || declared > CHUNK_MAX || declared as u64 + u64::from(u.received) > u64::from(u.size) {
        return bad(req, c"413 Payload Too Large", br#"{"ok":false,"error":"chunk empty, over chunk_max, or past the declared size"}"#);
    }
    let Ok(mut lease) = reqbudget::admit(declared) else {
        return bad(req, c"503 Service Unavailable", br#"{"ok":false,"error":"server busy"}"#);
    };
    let deadline = Deadline::start();
    let mut got = 0usize;
    while got < declared {
        if deadline.expired() {
            drop(lease);
            return abandon_body(req);
        }
        let buf = lease.buf();
        // SAFETY: `buf` is the lease's live slot of exactly `declared` bytes,
        // so `declared - got` bytes from `got` are inside it.
        let n = unsafe {
            sys::httpd_req_recv(req, buf.as_mut_ptr().add(got) as *mut core::ffi::c_char, declared - got)
        };
        if n <= 0 {
            drop(lease);
            return bad(req, c"400 Bad Request", br#"{"ok":false,"error":"short body"}"#);
        }
        got += n as usize;
    }
    // Checked again now that the body is in, immediately before the write:
    // the recv above can wait, and the belt may have started meanwhile
    // (codex review).
    if let Some(b) = busy() {
        crate::logw!("ota: upload dropped ({})", b.word());
        abort_upload(st);
        drop(lease);
        return respond(req, c"409 Conflict", b.body());
    }
    let piece = &lease.buf()[..declared];
    for &b in piece {
        u.mark = mark_step(u.mark, b);
    }
    // SAFETY: `u.handle` is the open upload's; `piece` is a live borrow of
    // exactly `declared` bytes that IDF writes to flash before returning.
    let rc = unsafe { sys::esp_ota_write(u.handle, piece.as_ptr() as *const core::ffi::c_void, piece.len()) };
    if rc != sys::ESP_OK {
        crate::logw!("ota: write failed at {} (err {}); upload dropped", u.received, rc);
        abort_upload(st);
        drop(lease);
        return respond(req, c"422 Unprocessable Entity", br#"{"ok":false,"error":"the slot refused the image bytes"}"#);
    }
    u.received += declared as u32;
    drop(lease);
    u.last_us = now_us();
    st.phase = Phase::Receiving(u);
    let mut out: FixedStr<48> = FixedStr::new();
    let _ = write!(out, r#"{{"ok":true,"received":{}}}"#, u.received);
    respond(req, c"200 OK", out.as_bytes())
}

fn commit(req: *mut sys::httpd_req_t, mut st: std::sync::MutexGuard<'_, State>) -> sys::esp_err_t {
    let part = match st.phase {
        Phase::Receiving(u) if u.received == u.size => {
            // Before any finalisation: a complete upload waits here, intact,
            // until the belt is idle and the client asks again.
            if let Some(b) = busy() {
                st.refusal = Some(b.word());
                return respond(req, c"409 Conflict", b.body());
            }
            if usize::from(u.mark) == TEST_MARK.len() && !RUNNING_IS_TEST {
                crate::logw!("ota: refused a QEMU test image");
                abort_upload(&mut st);
                return respond(
                    req,
                    c"422 Unprocessable Entity",
                    br#"{"ok":false,"error":"this is a QEMU test image; it must never run on a treadmill"}"#,
                );
            }
            let handle = u.handle;
            // SAFETY: `handle` is the open upload's and is released by this
            // call whatever it returns (IDF frees the handle in both cases).
            let rc = on_cpu0(|| unsafe { sys::esp_ota_end(handle) });
            st.phase = Phase::Idle;
            if rc != sys::ESP_OK {
                crate::logw!("ota: image failed verification (err {})", rc);
                return respond(
                    req,
                    c"422 Unprocessable Entity",
                    br#"{"ok":false,"error":"the image failed verification"}"#,
                );
            }
            // THE VERIFIED IMAGE MUST LIE INSIDE THE UPLOAD. IDF verifies
            // whatever the header describes, and sequential writes leave the
            // slot's old bytes in place past the last one written, so a short
            // upload over an older image could verify against that image's
            // tail, which no marker scan here ever saw (codex review).
            let at = u.part;
            if on_cpu0(|| image_len(part_ref(at))).map_or(true, |n| n > u.size) {
                crate::logw!("ota: the image extends past the {} bytes uploaded", u.size);
                return respond(
                    req,
                    c"422 Unprocessable Entity",
                    br#"{"ok":false,"error":"the image is longer than the upload"}"#,
                );
            }
            st.phase = Phase::Staged { part: u.part };
            u.part
        }
        Phase::Staged { part } => part,
        Phase::Receiving(_) => {
            return respond(req, c"409 Conflict", br#"{"ok":false,"error":"the upload is not complete"}"#);
        }
        Phase::Idle => {
            return respond(req, c"409 Conflict", br#"{"ok":false,"error":"nothing to commit"}"#);
        }
    };
    let slot = part_ref(part);
    // SAFETY: an all-zero `esp_app_desc_t` is a valid POD (integers and byte
    // arrays) that the call below overwrites on success.
    let mut desc: sys::esp_app_desc_t = unsafe { core::mem::zeroed() };
    // SAFETY: `part` names a live entry; `desc` a live exclusive borrow.
    let rc = on_cpu0(|| unsafe { sys::esp_ota_get_partition_description(part_ref(part), &mut desc) });
    let mut out: FixedStr<160> = FixedStr::new();
    let _ = out.write_str(r#"{"ok":true,"restarting":true,"build":""#);
    if rc == sys::ESP_OK {
        write_build_id(&mut out, &desc);
    }
    let _ = write!(out, r#"","slot":"{}"}}"#, label(slot));

    if let Some(b) = restart_check() {
        st.refusal = Some(b.word());
        return respond(req, c"409 Conflict", b.body());
    }
    st.refusal = None;
    drop(st);
    // 202, not 200: the selection and the restart happen after this answer,
    // and either can still be refused (`GET /api/ota` reports the outcome).
    respond(req, c"202 Accepted", out.as_bytes());
    crate::tasks::delay_ms(RESTART_DRAIN_MS);
    restart_into(slot);
    sys::ESP_OK
}

/// Length of the image IDF finds at the start of `slot`, from its header and
/// segment table (`esp_image_get_metadata`), or `None` if there is none.
fn image_len(slot: &sys::esp_partition_t) -> Option<u32> {
    let pos = sys::esp_partition_pos_t { offset: slot.address, size: slot.size };
    let mut md = sys::esp_image_metadata_t::default();
    // SAFETY: `pos` and `md` are live locals for the call; IDF reads the
    // flash range `pos` names and fills `md`, retaining neither.
    let rc = unsafe { sys::esp_image_get_metadata(&pos, &mut md) };
    (rc == sys::ESP_OK).then_some(md.image_len)
}

/// The last check, the boot selection and the restart. Returns only if the
/// check or the selection failed, and then NOTHING on flash has changed.
///
/// THE HOLD IS THE GUARANTEE. The program lock, then the safety lock (the
/// firmware's lock order), are taken; [`restart_blocked`] is checked; the new
/// slot is selected (`esp_ota_set_boot_partition`: one more verify of the
/// image and an otadata write); and `esp_restart` is called, ALL with both
/// locks still held. Every path that commands the belt takes the safety lock,
/// so none can run between the check and the reset, and the relay, released
/// at the check, stays released through it.
///
/// The boot selection is written only here, after the check (codex review).
/// Selecting earlier and putting the old one back on a refusal both opened a
/// window in which a reset booted the refused image, and re-selecting a
/// running OTA slot marks it NEW, which makes the refused image its fallback.
///
/// The safety tasks wait on the lock during the selection, a few hundred
/// milliseconds on a real part (one image read and a paced 4 KB erase). They
/// are about to be reset anyway, the relay is released, and the 2 s task
/// watchdog is well clear; a watchdog reset there would itself boot whichever
/// selection otadata's two-sector scheme last committed.
fn restart_into(slot: &'static sys::esp_partition_t) {
    let p = lock(&crate::CTX.program);
    let g = lock(&crate::CTX.guarded);
    let refusal = match restart_blocked(&p, &g) {
        Some(b) => b.word(),
        None => {
            let at = slot as *const sys::esp_partition_t as usize;
            // SAFETY: `at` is a live entry holding an image `esp_ota_end`
            // verified; IDF verifies it again and writes otadata.
            let rc = on_cpu0(|| unsafe { sys::esp_ota_set_boot_partition(part_ref(at)) });
            if rc == sys::ESP_OK {
                crate::logi!("ota: restarting into {}", label(slot));
                // SAFETY: takes no arguments and never returns.
                unsafe { sys::esp_restart() }
            }
            crate::logw!("ota: could not select {} (err {})", label(slot), rc);
            "could not select the new image"
        }
    };
    drop(g);
    drop(p);
    crate::logw!("ota: restart refused ({}); staying on the running image", refusal);
    lock(&STATE).refusal = Some(refusal);
}

/// Mark the running image valid. `main` calls this once, after the safety
/// tasks are running and the HTTPS server is up, which is what "trusted"
/// means for an update: an image that cannot get that far is rolled back by
/// the bootloader at its next reset.
///
/// The work is queued onto the httpd task (`httpd_queue_work`), so it is
/// serialised with every request; if the queue refuses, it runs here. Its
/// flash mapping goes through [`on_cpu0`] like every other in this module.
pub fn confirm_boot() {
    let h = SERVER.load(Ordering::Relaxed);
    if h != 0 {
        // SAFETY: `h` is the handle `register` stored from the live server;
        // IDF copies the function pointer and the null argument into a
        // control message and runs it on its own task. `confirm_work` is
        // `'static` and takes nothing borrowed.
        let rc = unsafe { sys::httpd_queue_work(h as sys::httpd_handle_t, Some(confirm_work), core::ptr::null_mut()) };
        if rc == sys::ESP_OK {
            return;
        }
    }
    on_cpu0(confirm_now);
}

/// SAFETY: called by IDF on the httpd task with the null argument queued in
/// `confirm_boot`; nothing is dereferenced.
unsafe extern "C" fn confirm_work(_arg: *mut core::ffi::c_void) {
    on_cpu0(confirm_now);
}

/// Whether the running image still awaits confirmation, and which slot (if
/// any) the bootloader last rolled back, as read from otadata.
///
/// CACHED, because reading otadata MAPS it (`esp_partition_mmap` inside IDF),
/// and `GET /api/ota` is polled: a status request should cost no flash work.
/// Read once, then kept: the pending state changes only through
/// [`confirm_now`] (which updates it) or a reset, and the rolled-back slot
/// only at a reset.
fn boot_flags() -> (bool, usize) {
    match BOOT_PENDING.load(Ordering::Relaxed) {
        PENDING_UNKNOWN => on_cpu0(read_boot_flags),
        p => (p == PENDING_YES, BOOT_INVALID.load(Ordering::Relaxed)),
    }
}

fn read_boot_flags() -> (bool, usize) {
    let mut state: sys::esp_ota_img_states_t = 0;
    // SAFETY: `running_part()` is a live entry; `state` a live exclusive
    // borrow written on success. Factory has no otadata record and answers an
    // error, which reads as not pending.
    let rc = unsafe { sys::esp_ota_get_state_partition(running_part(), &mut state) };
    let pending = rc == sys::ESP_OK && state == sys::esp_ota_img_states_t_ESP_OTA_IMG_PENDING_VERIFY;
    // SAFETY: no arguments; null when no slot was ever rolled back.
    let invalid = unsafe { sys::esp_ota_get_last_invalid_partition() } as usize;
    BOOT_INVALID.store(invalid, Ordering::Relaxed);
    BOOT_PENDING.store(if pending { PENDING_YES } else { PENDING_NO }, Ordering::Relaxed);
    (pending, invalid)
}

const PENDING_UNKNOWN: u8 = 0;
const PENDING_YES: u8 = 1;
const PENDING_NO: u8 = 2;
static BOOT_PENDING: AtomicU8 = AtomicU8::new(PENDING_UNKNOWN);
static BOOT_INVALID: AtomicUsize = AtomicUsize::new(0);

/// Run `f`, which maps flash through the MMU, where the QEMU guest survives it.
///
/// IN THE PRODUCTION IMAGES THIS IS JUST `f()`. In the QEMU test image it runs
/// `f` on a short-lived task pinned to CPU0 and waits for it.
///
/// WHY, AND WHY IT IS QEMU-ONLY. On the ESP32-S3, IDF maps and unmaps flash
/// pages with the caches FROZEN (`esp_mmu_map.c` `s_stop_cache` ->
/// `esp_cache_freeze_caches_disable_interrupts`, chosen by
/// `SOC_CACHE_FREEZE_SUPPORTED`), not by stalling the other CPU: the silicon
/// holds the other core's cache accesses until the unfreeze. Espressif's QEMU
/// does not model that (`hw/misc/esp32s3_cache.c`: the freeze registers only
/// set a DONE bit; an MMU-entry write `blk_pread`s 64 KB into a flash image
/// both vCPUs read, with no vCPU synchronisation; an unmap overwrites the
/// physical page with 0xdeadbeef even under a live alias). So the other vCPU
/// keeps running while a mapping changes under it. In this firmware that
/// faulted the guest with `LoadStorePIFAddrError` on registers that cannot
/// fault on silicon: SYSTIMER from `esp_timer_get_time` in the 2 kHz
/// RELAY_PULSE tick on CPU0 (integration run dc18ee13, while `esp_ota_end`
/// verified the new slot or `GET /api/ota` read otadata on the httpd task,
/// usually CPU1), and the RSA accelerator during a handshake on CPU1 (run
/// ea177595, while `main` on CPU0 wrote otadata). A bare
/// `esp_partition_mmap`/`munmap` loop (300 cycles of a blank slot, nothing
/// else of this module involved) HUNG the whole guest in 3 of 14 boots, from
/// either core (2 of 7 on CPU1, 1 of 7 on CPU0), while 3000 SPI1 flash reads
/// (which DO stall the other CPU) never did. QEMU turns any failed memory
/// transaction into EXCCAUSE 15 (`target/xtensa/helper.c`
/// `xtensa_cpu_do_transaction_failed`), and its SYSTIMER model never fails one.
///
/// SO THIS LOWERS EXPOSURE; IT CANNOT REMOVE THE DEFECT. The hazard is a
/// mapping changing while the OTHER vCPU is busy. Both crash configurations
/// seen are avoided: the mapping is never on CPU1 while CPU0 runs the safety
/// tasks and the 2 kHz tick (dc18ee13), and it is never on CPU0 while CPU1
/// runs a TLS handshake (ea177595), because every caller here (but confirm's
/// rare inline fallback) is on the httpd
/// task (the one TLS user), which waits for the helper. CPU0's own tasks are
/// held off by the interrupt mask IDF takes for the mapping. The same IDF
/// calls run; only the core differs. Production keeps the caller's core, where
/// the hardware freeze makes the choice irrelevant. If no task can be
/// created, `f` runs inline, as in production.
#[cfg(not(feature = "qemu-test"))]
#[inline(always)]
fn on_cpu0<R>(f: impl FnOnce() -> R) -> R {
    f()
}

#[cfg(feature = "qemu-test")]
fn on_cpu0<R>(f: impl FnOnce() -> R) -> R {
    /// The mapping calls' frames under `esp_image_verify` plus logging; the
    /// task's stack is heap, freed when it deletes itself.
    const CPU0_STACK: u32 = 10_240;
    static SERIAL: Mutex<usize> = Mutex::new(0);

    struct Job<C> {
        run: C,
        done: sys::QueueHandle_t,
    }
    /// SAFETY: `arg` is the `Job<C>` `start` passed, alive on the waiting
    /// caller's stack until `done` is given; nothing touches it after that.
    unsafe extern "C" fn trampoline<C: FnMut()>(arg: *mut core::ffi::c_void) {
        // SAFETY: as above; exclusive, the caller is blocked on `done`.
        let job = unsafe { &mut *(arg as *mut Job<C>) };
        (job.run)();
        let done = job.done;
        // SAFETY: `done` is the live binary semaphore created once below.
        unsafe { sys::xQueueGenericSend(done, core::ptr::null(), 0, 0) };
        // SAFETY: deletes the calling task and does not return.
        unsafe { sys::vTaskDelete(core::ptr::null_mut()) };
    }
    fn start<C: FnMut()>(job: &mut Job<C>) -> bool {
        // SAFETY: the name is a `'static` literal; `job` outlives the task's
        // use of it because the caller waits on `done` before returning.
        let created = unsafe {
            sys::xTaskCreatePinnedToCore(
                Some(trampoline::<C>),
                c"ota_cpu0".as_ptr(),
                CPU0_STACK,
                job as *mut Job<C> as *mut core::ffi::c_void,
                3,
                core::ptr::null_mut(),
                0,
            )
        };
        created == 1
    }

    // One job at a time, and ONE semaphore for the life of the program:
    // deleting it after each wait would race the helper's own exit from the
    // give on the other core.
    let mut sem = lock(&SERIAL);
    if *sem == 0 {
        // SAFETY: creates a binary semaphore (length 1, item size 0, type 3).
        *sem = unsafe { sys::xQueueGenericCreate(1, 0, 3) } as usize;
    }
    let done = *sem as sys::QueueHandle_t;
    let mut f = Some(f);
    let mut out = None;
    {
        let mut job = Job { run: || out = f.take().map(|f| f()), done };
        if !done.is_null() && start(&mut job) {
            // SAFETY: `done` is live; blocks until the helper gives it.
            unsafe { sys::xQueueSemaphoreTake(done, u32::MAX) };
        } else {
            (job.run)();
        }
    }
    drop(sem);
    out.expect("on_cpu0: the job ran")
}

/// The server, for [`confirm_boot`]'s queued work. 0 until [`register`].
static SERVER: AtomicUsize = AtomicUsize::new(0);

fn confirm_now() {
    #[cfg(feature = "qemu-test")]
    if qt_take_noconfirm() {
        crate::logw!("ota: boot left unconfirmed (QT ota_noconfirm)");
        return;
    }
    let running = running_part();
    let (pending, invalid) = read_boot_flags();
    if pending {
        // SAFETY: no arguments; marks the running slot valid in otadata.
        let rc = unsafe { sys::esp_ota_mark_app_valid_cancel_rollback() };
        if rc == sys::ESP_OK {
            BOOT_PENDING.store(PENDING_NO, Ordering::Relaxed);
            crate::logi!("ota: image in {} confirmed", label(running));
        } else {
            crate::logw!("ota: could not confirm the image in {} (err {})", label(running), rc);
        }
    }
    let invalid = invalid as *const sys::esp_partition_t;
    if !invalid.is_null() {
        // SAFETY: non-null, so a live entry of IDF's partition list.
        crate::logw!("ota: the image in {} was rolled back", label(unsafe { &*invalid }));
    }
    crate::logi!("ota: running {}", label(running));
}

// ---------------------------------------------------------------------------
// Test-image hooks (`QT ota_token`, `QT ota_noconfirm`; qemu_test/ext/ota.rs).
// ---------------------------------------------------------------------------

#[cfg(feature = "qemu-test")]
const QT_NOCONFIRM_KEY: &CStr = c"qt_noconfirm";

/// Write `hex` (64 digits) as the update token, through the same partition,
/// namespace and key the USB provisioning writes, and use it from now on.
#[cfg(feature = "qemu-test")]
pub fn qt_set_token(hex: &str) -> bool {
    let mut raw = [0u8; TOKEN_BYTES];
    if !unhex(hex.as_bytes(), &mut raw) {
        return false;
    }
    let ok = with_token_part(sys::nvs_open_mode_t_NVS_READWRITE, |h| {
        crate::net::tls::nvs_write(h, TOKEN_KEY, &raw) == sys::ESP_OK
            && crate::net::tls::nvs_commit(h) == sys::ESP_OK
    })
    .unwrap_or(false);
    if ok {
        *lock(&TOKEN) = Token::Present(sha256(&raw));
    }
    wipe(&mut raw);
    ok
}

/// Make the NEXT boot skip [`confirm_boot`], so the bootloader's rollback can
/// be shown without a second, broken firmware image.
#[cfg(feature = "qemu-test")]
pub fn qt_set_noconfirm() -> bool {
    with_token_part(sys::nvs_open_mode_t_NVS_READWRITE, |h| {
        crate::net::tls::nvs_write(h, QT_NOCONFIRM_KEY, &[1]) == sys::ESP_OK
            && crate::net::tls::nvs_commit(h) == sys::ESP_OK
    })
    .unwrap_or(false)
}

#[cfg(feature = "qemu-test")]
fn qt_take_noconfirm() -> bool {
    with_token_part(sys::nvs_open_mode_t_NVS_READWRITE, |h| {
        let mut b = [0u8; 1];
        let set = crate::net::tls::nvs_read(h, QT_NOCONFIRM_KEY, &mut b).is_some();
        if set {
            // SAFETY: `h` is the live handle `with_token_part` opened; the key
            // is a `'static` literal.
            unsafe { sys::nvs_erase_key(h, QT_NOCONFIRM_KEY.as_ptr()) };
            crate::net::tls::nvs_commit(h);
        }
        set
    })
    .unwrap_or(false)
}

// ---------------------------------------------------------------------------
// Registration.
// ---------------------------------------------------------------------------

pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    preload_token();
    SERVER.store(handle as usize, Ordering::Relaxed);
    // SAFETY: a type alias only (see net::records::register).
    type H = unsafe extern "C" fn(*mut sys::httpd_req_t) -> sys::esp_err_t;
    let routes: [(&CStr, u32, H); 2] = [
        (c"/api/ota", sys::http_method_HTTP_GET, status_handler),
        (c"/api/ota", sys::http_method_HTTP_POST, post_handler),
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
