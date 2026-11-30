//! The debug surface: `/api/emulate`, `/api/proxy`, `/api/log`,
//! `/api/device-log`, and `GET /api/session` (Pi-parity plan v2, WP-D).
//!
//! These are the Pi's debug and support endpoints. The Android Debug screen
//! (triple-tap the connection dot) and the iOS/Android clients' own diagnostics
//! use them; nothing here is on the path of a normal run.
//!
//! # `/api/proxy` and `/api/emulate` do not mean what they meant on the Pi
//!
//! On the Pi, "proxy" handed the belt back to the console at once. Here a stop
//! in emulate HOLDS the belt at zero with the relay closed until a console
//! button press (`control::release`, safety sweep H4): the console is still
//! transmitting its last setpoint, and releasing the relay used to restart the
//! belt at that speed after the user was told it had stopped. So:
//!
//! * `proxy:true` (and `emulate:false`, which means the same thing) takes the
//!   ONE stop path, `stop_program_and_belt` -> `stop_belt`, the very function
//!   behind `POST /api/program/stop` and the coach's `stop_treadmill`. It
//!   answers `held_at_zero`: true when the belt is now held at zero awaiting a
//!   console press, false when it was already the console's. It never claims
//!   "the console has the belt" when it does not.
//! * `proxy:false` has no meaning (the console takes the belt back by a
//!   button press, not by an API call) and is refused 409.
//! * `emulate:true` enters emulate AT ZERO through `control::command`, the same
//!   safety path as any app command, with the same lease (renewed by `/ws`).
//!   It refuses while a program owns the belt, exactly as `/api/speed` does,
//!   and does nothing to a belt that is already emulating (it must not zero a
//!   moving belt it was only asked to "enable").
//!
//! None of these decides whether motion is safe. The controller does.
//!
//! # `/api/log`
//!
//! A fixed RAM ring (`log.rs`) fed by every log line, seeded with the reset
//! reason and the build id. The answer is streamed in small chunks so a
//! 2.5 KB ring does not become a 2.5 KB stack buffer on the one httpd worker.

use crate::context::lock;
use crate::control;
use crate::net::api::{
    read_body, read_body_into, reject_unexpected_body, render_status, respond, MAX_CMD_BODY,
    STATUS_BUF,
};
use crate::net::program::respond_reject;
use esp_idf_sys as sys;
use safety_core::safety::controller::SafeMode;
use safety_core::units::{InclineHalfPct, SpeedTenths};
use safety_core::FixedStr;

#[path = "debugparse.rs"]
mod parse;

/// Largest `/api/device-log` body. Bigger is 413 (`read_body_into` refuses it
/// before reading a byte). One log line holds 192 bytes, so this is already
/// more than can be kept.
const DEVICE_LOG_BODY_MAX: usize = 512;

/// Lines `/api/log` returns when the client says nothing: the Pi's default.
const DEFAULT_LOG_LINES: usize = 100;

/// One chunk of `/api/log`, on the httpd stack.
const LOG_CHUNK: usize = 512;

/// Longest category kept; longer or absent is the Pi's own default.
const CATEGORY_MAX: usize = 24;
const DEFAULT_CATEGORY: &str = "device";

const KIND_EMULATE: usize = 0;
const KIND_PROXY: usize = 1;

const BAD_ENABLED: &[u8] =
    br#"{"ok":false,"error":"body must be {\"enabled\": true|false}"}"#;
const PROXY_FALSE: &[u8] = br#"{"ok":false,"error":"proxy:false is not supported: the console takes the belt back by a button press"}"#;
const STOP_FAILED: &[u8] =
    br#"{"ok":false,"error":"the belt could not be stopped; use the treadmill console"}"#;

// ---------------------------------------------------------------------------
// /api/emulate, /api/proxy
// ---------------------------------------------------------------------------

/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn toggle_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    toggle_impl(req, (*req).user_ctx as usize)
}

fn toggle_impl(req: *mut sys::httpd_req_t, kind: usize) -> sys::esp_err_t {
    let mut body = [0u8; MAX_CMD_BODY];
    let Some(n) = read_body(req, &mut body) else {
        return sys::ESP_OK; // already answered
    };
    let Some(enabled) = parse::parse_key_bool(&body[..n], b"enabled") else {
        return respond(req, c"400 Bad Request", BAD_ENABLED);
    };
    match (kind, enabled) {
        (KIND_EMULATE, true) => enter_emulate(req),
        (KIND_PROXY, false) => respond(req, c"409 Conflict", PROXY_FALSE),
        // proxy:true and emulate:false: the one stop path.
        _ => hand_back(req),
    }
}

fn enter_emulate(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let result = {
        let mut g = lock(&crate::CTX.guarded);
        let now = crate::CTX.clock.now();
        // A running (or paused) program owns the belt in EVERY mode, so the
        // "already emulating" answer below must not hide it: `/api/emulate`
        // is refused exactly as `/api/speed` is.
        let executor_owns = control::owner(&g, control::Surface::Executor)
            .identity()
            .is_some_and(|id| g.controller.owner() == Some(id));
        // (The answer is sent AFTER the safety hold is released: a TLS send
        // can block for a second.)
        if executor_owns {
            Err(control::Reject::NotOwner)
        } else {
            match g.controller.mode() {
                // Entering at zero is what a command from Proxy does. Anything
                // already past Proxy is left exactly as it is.
                SafeMode::Proxy => control::command(
                    &mut g,
                    control::Surface::Http,
                    SpeedTenths::ZERO,
                    InclineHalfPct::ZERO,
                    now,
                ),
                SafeMode::Emulating | SafeMode::EntryWaitGap | SafeMode::EntryWaitFeedback => {
                    Ok(())
                }
                SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback => {
                    Err(control::Reject::ExitInProgress)
                }
            }
        }
    };
    match result {
        Ok(()) => {
            crate::net::ws::request_push();
            respond_status(req, r#""ok":true,"#)
        }
        Err(reject) => respond_reject(req, reject),
    }
}

/// The ONE stop path, then the truth about where the belt is.
///
/// LOCK ORDER is program then guarded, as everywhere. The mode is read inside
/// the same safety hold as the stop so "held" describes the state the stop
/// produced and not whatever a console press made of it a moment later.
fn hand_back(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let (stopped, held) = {
        let mut p = lock(&crate::CTX.program);
        let plan = p.stop();
        let mut g = lock(&crate::CTX.guarded);
        let now = crate::CTX.clock.now();
        let stopped = crate::tasks::interval_executor::stop_program_and_belt(&mut g, plan, now);
        (stopped, g.controller.mode() == SafeMode::Emulating)
    };
    if !stopped {
        return respond(req, c"409 Conflict", STOP_FAILED);
    }
    crate::net::ws::request_push();
    let mut lead = FixedStr::<48>::new();
    {
        use core::fmt::Write as _;
        let _ = write!(lead, r#""ok":true,"held_at_zero":{held},"#);
    }
    respond_status(req, lead.as_str())
}

fn respond_status(req: *mut sys::httpd_req_t, lead: &str) -> sys::esp_err_t {
    let mut buf = [0u8; STATUS_BUF];
    let n = render_status(&mut buf, lead);
    respond(req, c"200 OK", &buf[..n])
}

// ---------------------------------------------------------------------------
// /api/log
// ---------------------------------------------------------------------------

/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn log_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    log_impl(req)
}

/// The request URI (path and query), copied out of the live request.
fn request_uri(req: *mut sys::httpd_req_t, out: &mut [u8; 64]) -> usize {
    // SAFETY: `req` is live; `uri` is a NUL-terminated char array inside it,
    // read here by value and not retained.
    let src = unsafe { &(*req).uri };
    let mut n = 0usize;
    for (d, s) in out.iter_mut().zip(src.iter()) {
        if *s == 0 {
            break;
        }
        *d = *s as u8;
        n += 1;
    }
    n
}

fn send_chunk(req: *mut sys::httpd_req_t, bytes: &[u8]) -> bool {
    // SAFETY: `req` is live; IDF copies the bytes before returning, so the
    // borrow need not outlive the call.
    unsafe {
        sys::httpd_resp_send_chunk(
            req,
            bytes.as_ptr() as *const core::ffi::c_char,
            bytes.len() as isize,
        ) == sys::ESP_OK
    }
}

fn log_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut uri = [0u8; 64];
    let n = request_uri(req, &mut uri);
    let lines = parse::parse_lines_query(&uri[..n]).unwrap_or(DEFAULT_LOG_LINES);
    let (mut cursor, dropped) = crate::log::read_begin(lines);
    let non_empty = !cursor.is_done();

    // SAFETY: `req` is live; the type string is a 'static C string.
    unsafe {
        sys::httpd_resp_set_type(req, c"application/json".as_ptr());
    }
    let mut out = [0u8; LOG_CHUNK];
    let mut used = 0usize;
    let head: &[u8] = if non_empty { br#"{"lines":[""# } else { br#"{"lines":["# };
    out[..head.len()].copy_from_slice(head);
    used += head.len();

    while !cursor.is_done() {
        used += crate::log::read_chunk(&mut cursor, &mut out[used..]);
        // Send when full enough that the next piece might not fit.
        if used > 0 && (cursor.is_done() || LOG_CHUNK - used < 8) {
            if !send_chunk(req, &out[..used]) {
                return sys::ESP_FAIL;
            }
            used = 0;
        }
    }
    let mut tail = FixedStr::<48>::new();
    {
        use core::fmt::Write as _;
        let _ = write!(
            tail,
            r#"{}],"dropped":{}}}"#,
            if non_empty { "\"" } else { "" },
            dropped
        );
    }
    let t = tail.as_bytes();
    if LOG_CHUNK - used < t.len() {
        if used > 0 && !send_chunk(req, &out[..used]) {
            return sys::ESP_FAIL;
        }
        used = 0;
    }
    out[used..used + t.len()].copy_from_slice(t);
    used += t.len();
    if !send_chunk(req, &out[..used]) {
        return sys::ESP_FAIL;
    }
    // The zero-length chunk (NULL buffer, the documented form) ends the
    // response.
    // SAFETY: `req` is live; a NULL buffer with length 0 is the terminator.
    let ended = unsafe { sys::httpd_resp_send_chunk(req, core::ptr::null(), 0) };
    if ended == sys::ESP_OK {
        sys::ESP_OK
    } else {
        sys::ESP_FAIL
    }
}

// ---------------------------------------------------------------------------
// /api/device-log
// ---------------------------------------------------------------------------

/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn device_log_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    device_log_impl(req)
}

/// `{"message": "...", "category": "..."}` from a client's own diagnostics.
///
/// BOUNDED: a body over [`DEVICE_LOG_BODY_MAX`] is 413 before a byte is read
/// (`read_body_into`), and what is kept is one 192-byte log line. Nothing a
/// client sends can add a line boundary: control and non-ASCII bytes become
/// `?` before the text reaches the UART or the ring.
///
/// LENIENT like the Pi (`body.get("message", "")`): a missing or unreadable
/// message is an empty one, not an error. The text is the CLIENT's, and is
/// logged as given; a client that sends a secret has logged a secret.
fn device_log_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let mut body = [0u8; DEVICE_LOG_BODY_MAX];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK; // already answered (413, 408, ...)
    };
    let mut msg = [0u8; DEVICE_LOG_BODY_MAX];
    let mlen = parse::parse_key_string(&body[..n], b"message", &mut msg).unwrap_or(0);
    let mut cat = [0u8; CATEGORY_MAX];
    let clen = parse::parse_key_string(&body[..n], b"category", &mut cat).unwrap_or(0);
    let (mut cat, clen) = if clen == 0 {
        let d = DEFAULT_CATEGORY.as_bytes();
        cat[..d.len()].copy_from_slice(d);
        (cat, d.len())
    } else {
        (cat, clen)
    };
    for b in msg[..mlen].iter_mut().chain(cat[..clen].iter_mut()) {
        if !(0x20..=0x7e).contains(&*b) {
            *b = b'?';
        }
    }
    // Printable ASCII is always UTF-8; the fallback is unreachable.
    let msg = core::str::from_utf8(&msg[..mlen]).unwrap_or("");
    let cat = core::str::from_utf8(&cat[..clen]).unwrap_or(DEFAULT_CATEGORY);
    crate::logi!("device-log [{}] {}", cat, msg);
    respond(req, c"200 OK", br#"{"ok":true}"#)
}

// ---------------------------------------------------------------------------
// GET /api/session
// ---------------------------------------------------------------------------

/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn session_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    session_impl(req)
}

fn session_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut buf = [0u8; crate::net::session::SESSION_JSON_BUF];
    let n = crate::net::session::render_session_json(&mut buf);
    respond(req, c"200 OK", &buf[..n])
}

// ---------------------------------------------------------------------------

/// Register the five debug-surface routes on an already-started server.
pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    // SAFETY: a type alias only (see `net::api::register`).
    type H = unsafe extern "C" fn(*mut sys::httpd_req_t) -> sys::esp_err_t;
    let routes: [(&core::ffi::CStr, u32, H, usize); 5] = [
        (c"/api/emulate", sys::http_method_HTTP_POST, toggle_handler, KIND_EMULATE),
        (c"/api/proxy", sys::http_method_HTTP_POST, toggle_handler, KIND_PROXY),
        (c"/api/log", sys::http_method_HTTP_GET, log_handler, 0),
        (c"/api/device-log", sys::http_method_HTTP_POST, device_log_handler, 0),
        (c"/api/session", sys::http_method_HTTP_GET, session_handler, 0),
    ];
    for (path, method, handler, ctx) in routes {
        let uri = sys::httpd_uri_t {
            uri: path.as_ptr(),
            method,
            handler: Some(handler),
            user_ctx: ctx as *mut core::ffi::c_void,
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
