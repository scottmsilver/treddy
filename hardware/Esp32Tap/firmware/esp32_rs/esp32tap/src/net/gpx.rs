//! `POST /api/gpx/upload`: a GPX route becomes an incline program
//! (Pi-parity plan v2, WP-H; the parser is `program_core::gpx`).
//!
//! LOADS, NEVER STARTS. The route is parsed, remembered in history as
//! `GPX: <file>` and installed as the loaded program, exactly as
//! `POST /api/program/load` and the coach's `generate_workout` do, and the
//! reply is `{"ok":true,"program":{...}}` like the Pi's. Starting is a separate,
//! deliberate request. The one thing a load can do to the belt is what every
//! load does: a program that is RUNNING is stopped first (through the one stop
//! path), because a moving belt under a program that no longer exists is not a
//! state this device will hold. With nothing running the belt is not touched.
//!
//! IT IS UNTRUSTED INPUT ON THE ONE HTTPD WORKER, which is also the worker
//! Stop is behind. Three bounds keep it from starving Stop:
//!
//!  * TIME. The whole read is under `net::api::Deadline` (2.5 s end to end,
//!    one recv longer in the worst case), the same bound every body reader
//!    here obeys, and inside `reqbudget::conn::PHASE_BUDGET_US` (3 s) which
//!    dooms the session behind it. A dribbler is answered 408 and its read
//!    side is shut, so IDF's purge cannot hand it the worker back.
//!  * SIZE. [`MAX_GPX_BODY`] (the Pi allows 10 MB; a 10 MB DOM is twenty
//!    times this device's heap, and 256 KB already holds ~3 000 track
//!    points). A bigger declared length is refused before a byte is read.
//!  * MEMORY. The body is never held. Each recv lands in one reqbudget slot
//!    and is fed straight to `program_core::gpx`'s multipart splitter and
//!    streaming parser, whose state is a fixed few hundred bytes whatever the
//!    file looks like (see that module for the nesting, tag, text and segment
//!    bounds).
//!
//! The CPU between recvs is bounded by the same size cap: 256 KB through a
//! byte-at-a-time state machine is tens of milliseconds, well inside the
//! deadline.

use crate::context::lock;
use crate::net::api::{abandon_body, request_content_len, respond, respond_and_close, Deadline};
use esp_idf_sys as sys;
use program_core::gpx::multipart::{boundary_from_content_type, MpError, Splitter};
use program_core::gpx::{GpxError, GpxParser};
use program_core::Program;
use safety_core::FixedStr;

/// Largest request body accepted, in bytes. See the module header.
pub const MAX_GPX_BODY: usize = 256 * 1024;

/// Longest `Content-Type` header value read.
const CT_CAP: usize = 160;

/// Bytes of the `{"ok":true,"program":...}` reply buffer: the worst-case
/// program plus the envelope.
const REPLY_BYTES: usize = program_core::MAX_PROGRAM_JSON_BYTES + 48;

/// `net::program`'s answer to a Stop that left motion commanded (its constant is
/// private; the text must stay identical).
const STOP_FAILED_BODY: &[u8] =
    br#"{"ok":false,"error":"the belt could not be stopped; use the treadmill console"}"#;

const TOO_LARGE: &[u8] = br#"{"ok":false,"error":"GPX file too large (max 256KB)"}"#;

/// Worst-case stack this handler puts on the httpd task, counted the way
/// `net::program` counts its own.
const GPX_FRAME_BYTES: usize = core::mem::size_of::<GpxParser>()
    + core::mem::size_of::<Splitter>()
    + 2 * core::mem::size_of::<Program>()
    + REPLY_BYTES
    + CT_CAP
    + crate::net::records::HISTORY_WRITE_FRAME_BYTES;

/// Stack left below this frame for `httpd_req_recv` -> mbedtls and the
/// interrupt frames, as in `net::program`.
const MBEDTLS_HEADROOM_BYTES: usize = 4096;

const _: () = assert!(
    GPX_FRAME_BYTES + MBEDTLS_HEADROOM_BYTES < crate::net::http::HTTPD_STACK_BYTES as usize,
    "net::gpx's worst-case frame plus mbedtls headroom no longer fits the httpd task stack"
);

/// SAFETY: `req` is a live IDF request pointer valid for the call; nothing
/// derived from it is retained.
unsafe extern "C" fn upload_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    upload(req)
}

/// A bounded `fmt::Write` over a stack buffer; overflow is an error.
struct Sink<'a> {
    buf: &'a mut [u8],
    len: usize,
}

impl core::fmt::Write for Sink<'_> {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        let b = s.as_bytes();
        let end = self.len + b.len();
        match self.buf.get_mut(self.len..end) {
            Some(dst) => {
                dst.copy_from_slice(b);
                self.len = end;
                Ok(())
            }
            None => Err(core::fmt::Error),
        }
    }
}

/// The `Content-Type` header, copied into `out`. `None` when absent or longer
/// than the buffer.
fn content_type(req: *mut sys::httpd_req_t, out: &mut [u8; CT_CAP]) -> Option<usize> {
    // SAFETY: `req` is live; the key is a NUL-terminated literal. Reads a
    // length only.
    let len = unsafe { sys::httpd_req_get_hdr_value_len(req, c"Content-Type".as_ptr()) };
    if len == 0 || len >= CT_CAP {
        return None;
    }
    // SAFETY: `out` is a live exclusive buffer of CT_CAP bytes and IDF writes
    // at most the `len + 1` we pass, which the check above keeps inside it.
    let err = unsafe {
        sys::httpd_req_get_hdr_value_str(
            req,
            c"Content-Type".as_ptr(),
            out.as_mut_ptr() as *mut core::ffi::c_char,
            len + 1,
        )
    };
    (err == sys::ESP_OK).then_some(len)
}

fn refuse(req: *mut sys::httpd_req_t, message: &str) -> sys::esp_err_t {
    // The Pi answers every refusal as 200 `{"ok":false,"error":...}` and the
    // app prints `error`, so a non-2xx would lose the sentence.
    let mut buf = [0u8; 160];
    let mut sink = Sink { buf: &mut buf, len: 0 };
    use core::fmt::Write;
    let _ = write!(sink, r#"{{"ok":false,"error":"{message}"}}"#);
    let n = sink.len;
    respond(req, c"200 OK", &buf[..n])
}

/// As [`refuse`], for a body that has NOT been fully read: the read side is
/// shut so IDF's purge cannot be dribbled.
fn refuse_and_close(req: *mut sys::httpd_req_t, message: &str) -> sys::esp_err_t {
    let mut buf = [0u8; 160];
    let mut sink = Sink { buf: &mut buf, len: 0 };
    use core::fmt::Write;
    let _ = write!(sink, r#"{{"ok":false,"error":"{message}"}}"#);
    let n = sink.len;
    respond_and_close(req, c"200 OK", &buf[..n])
}

fn mp_message(e: &MpError<GpxError>) -> &'static str {
    match e {
        MpError::Malformed => "malformed multipart body",
        MpError::Truncated => "no file part named 'file' in the upload",
        MpError::Sink(g) => g.message(),
    }
}

fn upload(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let declared = request_content_len(req);
    if declared == 0 {
        return respond_and_close(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"expected a multipart/form-data upload"}"#,
        );
    }
    if declared > MAX_GPX_BODY {
        // Nothing has been read: close the read side with the answer.
        return respond_and_close(req, c"200 OK", TOO_LARGE);
    }

    let mut ct_buf = [0u8; CT_CAP];
    let boundary = content_type(req, &mut ct_buf)
        .and_then(|n| boundary_from_content_type(&ct_buf[..n]))
        .and_then(Splitter::new);
    let Some(mut splitter) = boundary else {
        return respond_and_close(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"expected a multipart/form-data upload"}"#,
        );
    };

    // One fixed slot is the recv buffer; admission refuses when all are in use.
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        return respond_and_close(
            req,
            c"503 Service Unavailable",
            br#"{"ok":false,"error":"server busy"}"#,
        );
    };

    let mut parser = GpxParser::new();
    let deadline = Deadline::start();
    let mut got = 0usize;
    while got < declared {
        if deadline.expired() {
            drop(lease);
            return abandon_body(req);
        }
        let buf = lease.buf();
        let want = (declared - got).min(buf.len());
        // SAFETY: `buf` is a live exclusive borrow of a slot; IDF writes at
        // most `want <= buf.len()` bytes into it.
        let n = unsafe {
            sys::httpd_req_recv(req, buf.as_mut_ptr() as *mut core::ffi::c_char, want)
        };
        if n <= 0 {
            drop(lease);
            return respond_and_close(
                req,
                c"400 Bad Request",
                br#"{"ok":false,"error":"short body"}"#,
            );
        }
        let n = n as usize;
        got += n;
        let chunk = &buf[..n];
        if let Err(e) = splitter.feed(chunk, &mut |d: &[u8]| parser.feed(d)) {
            drop(lease);
            // Not all of the body was read when this fired mid-stream.
            return if got < declared {
                refuse_and_close(req, mp_message(&e))
            } else {
                refuse(req, mp_message(&e))
            };
        }
    }
    drop(lease);

    if let Err(e) = splitter.finish::<GpxError>() {
        return refuse(req, mp_message(&e));
    }
    let program = match parser.finish() {
        Ok(p) => p,
        Err(e) => return refuse(req, e.message()),
    };

    // The history write runs BEFORE the program lock is taken, so a 4 KB
    // sector erase never sits inside the section the interval executor
    // contends for (see `net::program`).
    let mut prompt: FixedStr<{ program_core::record::MAX_PROMPT }> = FixedStr::new();
    prompt.push_str("GPX: ");
    prompt.push_str(splitter.filename.as_str());
    let history_id = crate::net::records::record_loaded(&program, prompt.as_str());

    let stopped_ok = {
        let mut p = lock(&crate::CTX.program);
        // Loading over a RUNNING program stops it first, belt and all, through
        // the one stop path (`drive_stop` -> `stop_program_and_belt`), and a
        // stop that leaves motion commanded is REFUSED rather than reported as
        // a successful load: the executor's own zero is denied when something
        // else owns the belt, and `stop_belt` is what finishes the job. With
        // nothing running the plan is empty and the belt is not commanded.
        let stop = p.stop();
        if !stop.is_empty() && !crate::net::program::drive_stop(stop) {
            false
        } else {
            match history_id.as_ref() {
                Some(id) => crate::net::session::set_current(id),
                None => crate::net::session::set_current(&FixedStr::new()),
            }
            p.load(program);
            true
        }
    };
    if !stopped_ok {
        return respond(req, c"409 Conflict", STOP_FAILED_BODY);
    }

    let mut out = [0u8; REPLY_BYTES];
    let mut sink = Sink { buf: &mut out, len: 0 };
    use core::fmt::Write;
    let ok = sink.write_str(r#"{"ok":true,"program":"#).is_ok()
        && program_core::json::write_program(&mut sink, &program).is_ok()
        && sink.write_char('}').is_ok();
    let n = sink.len;
    if !ok {
        return respond(
            req,
            c"500 Internal Server Error",
            br#"{"ok":false,"error":"program too large to render"}"#,
        );
    }
    respond(req, c"200 OK", &out[..n])
}

pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    let uri = sys::httpd_uri_t {
        uri: c"/api/gpx/upload".as_ptr(),
        method: sys::http_method_HTTP_POST,
        handler: Some(upload_handler),
        user_ctx: core::ptr::null_mut(),
        is_websocket: false,
        handle_ws_control_frames: false,
        supported_subprotocol: core::ptr::null(),
    };
    let err = crate::net::http::register_uri(handle, &uri);
    if err != sys::ESP_OK {
        return Err(err);
    }
    Ok(())
}
