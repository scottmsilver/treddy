//! AI coach & voice surface — offboarded to the companion app.
//!
//! Gemini (chat, workout generation, voice intent extraction, and ephemeral
//! Live token minting) runs on the Android companion app rather than on the
//! ESP32-S3. Keeping outbound TLS and the 12 KB coach task off-chip frees
//! internal RAM, the ~65 KB Mozilla root CA bundle in flash, and every
//! outbound socket/CPU stall that competed with BLE and the safety loop.
//!
//! All nine historical routes stay registered so `test_route_table.py` and
//! existing clients receive clean, predictable answers instead of IDF's 404:
//!
//! * `GET /api/config`: `200 OK` JSON with `gemini_api_key: ""`,
//!   `has_token: false`, `token_pending: false`, `coach_offboarded: true`,
//!   plus the model/voice names, system prompt, and tool declarations so the
//!   companion app's `AppConfig` and Gemini Live client decode unchanged.
//! * `GET /api/coach`: `200 OK`
//!   `{"ok":true,"configured":false,"offboarded":true,"busy":false,"turn":0}`.
//! * `POST /api/tool`: local, synchronous, zero-network tool execution for the
//!   companion app's `FunctionBridge` (`set_speed`, `set_incline`,
//!   `start_workout`, `stop_treadmill`, `pause_program`, `resume_program`,
//!   `skip_interval`, `extend_interval`, `load_workout`), still gated by
//!   `coach_core::tool::validate` clamps and the stop-epoch fence.
//!   `generate_workout` answers `501 Not Implemented`.
//! * `POST /api/chat`, `GET /api/chat`, `POST /api/coach/key`,
//!   `POST /api/coach/url`, `POST /api/voice/extract-intent`,
//!   `POST /api/program/generate`: `501 Not Implemented`
//!   `{"ok":false,"error":"coach runs on companion app"}`. The five POST routes
//!   use `respond_and_close` so a peer cannot dribble an unread body on the
//!   sole HTTP worker.

use crate::context::lock;
use crate::control::{self, LeaseKind};
use crate::net::api::{read_body_into, reject_unexpected_body, respond, respond_and_close};
use crate::net::program::{
    drive, drive_stop, pause_transaction, resume_transaction, route_motion, start_transaction,
    MotionOrigin, MotionReject, PauseOutcome,
};
use coach_core::tool::{describe, validate, Action};
use esp_idf_sys as sys;
use safety_core::FixedStr;

/// The chat model, as `GET /api/config` reports it (`gemini_model`).
pub const CHAT_MODEL: &str = "gemini-2.5-flash";

/// The Gemini Live model the voice client opens (`gemini_live_model`).
pub const LIVE_MODEL: &str = "gemini-3.1-flash-live-preview";

/// The Live voice (`gemini_voice`).
pub const LIVE_VOICE: &str = "Kore";

/// Body returned for every offboarded coach/Gemini route (`501 Not Implemented`).
const OFFBOARDED_BODY: &[u8] = br#"{"ok":false,"error":"coach runs on companion app"}"#;

/// Body returned by `GET /api/coach`.
const COACH_STATUS_BODY: &[u8] =
    br#"{"ok":true,"configured":false,"offboarded":true,"busy":false,"turn":0}"#;

/// Bytes the mbedtls record layer may use under `respond`, as `net::program`
/// and `net::gpx` reserve it.
const CONFIG_MBEDTLS_HEADROOM_BYTES: usize = 4096;

// The `GET /api/config` body is built ON THE HTTPD STACK, not in a static.
const _: () = assert!(
    coach_core::render::CONFIG_BYTES + CONFIG_MBEDTLS_HEADROOM_BYTES
        < crate::net::http::HTTPD_STACK_BYTES as usize,
    "the GET /api/config body no longer fits the httpd task stack"
);

const _: () = assert!(
    CHAT_MODEL.len() <= coach_core::render::MODEL_ID_BYTES
        && LIVE_MODEL.len() <= coach_core::render::MODEL_ID_BYTES
        && LIVE_VOICE.len() <= coach_core::render::VOICE_BYTES,
    "a model id or voice outgrew the /api/config body's derivation"
);

/// Largest `POST /api/tool` body: a 192-byte `args` object, the name, and a
/// free-text `context` the device reads past.
const TOOL_BODY_BYTES: usize = 1024;

/// One-shot cleanup of legacy `coach_key` / `coach_url` NVS entries left behind
/// by pre-offboard firmware, so an upgraded board never keeps a stranded API
/// key in flash. Commits only when at least one key existed (zero flash writes
/// on subsequent boots).
pub fn purge_legacy_nvs() {
    let mut h: sys::nvs_handle_t = 0;
    if crate::net::tls::nvs_open_rw(&mut h) != sys::ESP_OK {
        return;
    }
    let erased_key = crate::net::tls::nvs_erase(h, c"coach_key") == sys::ESP_OK;
    let erased_url = crate::net::tls::nvs_erase(h, c"coach_url") == sys::ESP_OK;
    if erased_key || erased_url {
        let _ = crate::net::tls::nvs_commit(h);
        crate::logi!(
            "coach: purged legacy NVS secrets (key={} url={})",
            erased_key,
            erased_url
        );
    }
    crate::net::tls::nvs_close(h);
}

// ---------------------------------------------------------------------------
// Local tool execution (`POST /api/tool`) — zero network, epoch-fenced.
// ---------------------------------------------------------------------------

/// Execute one validated tool action on the device.
///
/// Takes `program` then `guarded`, never the reverse. Motion goes through
/// `program::route_motion` fenced on `accepted`; Stop goes through `drive_stop`.
#[inline(never)]
fn apply(action: &Action, accepted: control::StopEpoch) -> Option<&'static str> {
    if let Some(why) = stale_now(action, accepted) {
        return Some(why);
    }
    let now = crate::CTX.clock.now();
    match action {
        Action::SetSpeed(s) => motion_outcome(route_motion(
            MotionOrigin::Coach,
            Some(*s),
            None,
            Some(accepted),
        )),
        Action::SetIncline(i) => motion_outcome(route_motion(
            MotionOrigin::Coach,
            None,
            Some(*i),
            Some(accepted),
        )),
        Action::StartWorkout => {
            if !control::may_start_program() {
                return Some(control::PROXY_ONLY_REASON);
            }
            let mut p = lock(&crate::CTX.program);
            if p.program().is_none() {
                return Some("there is no workout loaded to start");
            }
            if let Some(why) = arm_entry_fence(action, accepted) {
                return Some(why);
            }
            let started = start_transaction(&mut p, now, 0, 0, LeaseKind::NoDeadline);
            match (started, disarm_entry_fence()) {
                (Ok(()), _) => None,
                (Err(_), Some(why)) => Some(why),
                (Err(_), None) => Some("the treadmill refused to start the workout"),
            }
        }
        Action::StopTreadmill => {
            let mut p = lock(&crate::CTX.program);
            let plan = p.stop();
            if drive_stop(plan) {
                None
            } else {
                Some("I could not stop the belt — use the stop button")
            }
        }
        Action::PauseProgram => {
            let mut p = lock(&crate::CTX.program);
            if !p.running() || p.paused() {
                return Some("no workout is running");
            }
            match pause_transaction(&mut p, now) {
                Ok(PauseOutcome::Paused) => None,
                Ok(PauseOutcome::NotRunning) => Some("no workout is running"),
                Err(_) => Some("the treadmill refused to pause the workout"),
            }
        }
        Action::ResumeProgram => {
            let mut p = lock(&crate::CTX.program);
            if !p.running() || !p.paused() {
                return Some("no workout is paused");
            }
            if let Some(why) = arm_entry_fence(action, accepted) {
                return Some(why);
            }
            let resumed = resume_transaction(&mut p, now, LeaseKind::NoDeadline);
            match (resumed, disarm_entry_fence()) {
                (Ok(()), _) => None,
                (Err(_), Some(why)) => Some(why),
                (Err(_), None) => Some("the treadmill refused to resume the workout"),
            }
        }
        Action::SkipInterval => {
            let mut p = lock(&crate::CTX.program);
            if let Some(why) = stale_now(action, accepted) {
                return Some(why);
            }
            if !p.running() {
                return Some("no workout is running");
            }
            let plan = p.skip(now);
            let ended = !p.running();
            let _ = drive(plan, ended);
            None
        }
        Action::ExtendInterval(s) => {
            let mut p = lock(&crate::CTX.program);
            if p.extend_current(*s as i64) {
                None
            } else {
                Some("no workout is running")
            }
        }
        Action::LoadWorkout { id, start } => {
            if !crate::net::records::load_saved_workout(id.as_str()) {
                return Some("I could not find a saved workout by that name or id");
            }
            if *start {
                apply(&Action::StartWorkout, accepted)
            } else {
                None
            }
        }
        Action::GenerateWorkout(_) => Some("coach runs on companion app"),
    }
}

/// What the tool answer says about a routed motion.
fn motion_outcome(r: Result<(), MotionReject>) -> Option<&'static str> {
    match r {
        Ok(()) => None,
        Err(MotionReject::Stale) => Some(coach_core::stale::STALE_REASON),
        Err(MotionReject::Control(control::Reject::NotOwner)) => {
            Some("a workout is running, so I left the belt alone")
        }
        Err(MotionReject::Control(control::Reject::ProxyOnly)) => Some(control::PROXY_ONLY_REASON),
        Err(MotionReject::ConsoleHasBelt) => {
            Some("the console has the belt; resume the workout to take it back")
        }
        Err(MotionReject::Control(_)) => Some("the treadmill refused that change"),
    }
}

fn stale_under_lock(
    g: &mut crate::context::Guarded,
    action: &Action,
    accepted: control::StopEpoch,
) -> Option<&'static str> {
    let now = crate::CTX.clock.now();
    let epoch = control::stop_epoch_after_due(g, now);
    if g.controller.fault_latched() {
        return None;
    }
    coach_core::stale::refuse_if_stale(action, &accepted, &epoch)
}

fn stale_now(action: &Action, accepted: control::StopEpoch) -> Option<&'static str> {
    if !coach_core::stale::needs_fresh_epoch(action) {
        return None;
    }
    let mut g = lock(&crate::CTX.guarded);
    stale_under_lock(&mut g, action, accepted)
}

fn arm_entry_fence(action: &Action, accepted: control::StopEpoch) -> Option<&'static str> {
    let mut g = lock(&crate::CTX.guarded);
    if let Some(why) = stale_under_lock(&mut g, action, accepted) {
        return Some(why);
    }
    control::fence_program_entry(&mut g, accepted);
    None
}

fn disarm_entry_fence() -> Option<&'static str> {
    let mut g = lock(&crate::CTX.guarded);
    if control::clear_program_entry_fence(&mut g) {
        Some(coach_core::stale::STALE_REASON)
    } else {
        None
    }
}

// ---------------------------------------------------------------------------
// Endpoints. Every handler is THIN: `check_unsafe_budget.py` attributes the
// whole body of an `unsafe extern "C"` fn to the unsafe budget.
// ---------------------------------------------------------------------------

/// SAFETY: `req` is a live IDF request pointer valid for the call; nothing
/// derived from it is retained.
unsafe extern "C" fn offboarded_post_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    offboarded_post_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn offboarded_get_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    offboarded_get_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn coach_get_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    coach_get_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn app_config_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    app_config_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn tool_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    tool_impl(req)
}

fn offboarded_post_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    // Immediate decline without reading body: shut down the read half so IDF's
    // `httpd_req_delete` cannot be dribbled on an unread Content-Length body.
    respond_and_close(req, c"501 Not Implemented", OFFBOARDED_BODY)
}

fn offboarded_get_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    respond(req, c"501 Not Implemented", OFFBOARDED_BODY)
}

fn coach_get_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    respond(req, c"200 OK", COACH_STATUS_BODY)
}

fn app_config_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut out: FixedStr<{ coach_core::render::CONFIG_BYTES }> = FixedStr::new();
    coach_core::render::config_offboarded(&mut out, CHAT_MODEL, LIVE_MODEL, LIVE_VOICE);
    respond(req, c"200 OK", out.as_bytes())
}

fn tool_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let accepted = {
        let g = lock(&crate::CTX.guarded);
        control::stop_epoch(&g)
    };
    let mut body = [0u8; TOOL_BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK; // already answered
    };
    let call = match coach_core::tool::call_from_request(&body[..n]) {
        Ok(c) => c,
        Err(coach_core::Reject::MissingArg) => {
            return respond(
                req,
                c"400 Bad Request",
                br#"{"ok":false,"error":"missing tool name"}"#,
            )
        }
        Err(r) => return tool_answer(req, c"200 OK", false, r.message()),
    };
    let action = match validate(&call) {
        Ok(a) => a,
        Err(r) => return tool_answer(req, c"200 OK", false, r.message()),
    };
    if matches!(action, Action::GenerateWorkout(_)) {
        return respond(req, c"501 Not Implemented", OFFBOARDED_BODY);
    }
    let mut result: FixedStr<{ coach_core::render::RESULT_BYTES }> = FixedStr::new();
    describe(&action, &mut result);
    let refused = apply(&action, accepted);
    crate::net::ws::request_push();
    match refused {
        Some(why) => tool_answer(req, c"200 OK", false, why),
        None => tool_answer(req, c"200 OK", true, result.as_str()),
    }
}

/// `{"ok":true,"result":"..."}` or `{"ok":false,"error":"..."}` — the Pi's
/// `/api/tool` shape, which `FunctionBridge` reads.
fn tool_answer(
    req: *mut sys::httpd_req_t,
    status: &core::ffi::CStr,
    ok: bool,
    text: &str,
) -> sys::esp_err_t {
    let mut s: FixedStr<256> = FixedStr::new();
    s.push_str(if ok {
        r#"{"ok":true,"result":""#
    } else {
        r#"{"ok":false,"error":""#
    });
    for b in text.bytes().take(192) {
        s.push_byte(coach_core::tool::sanitise(b));
    }
    s.push_str(r#""}"#);
    respond(req, status, s.as_bytes())
}

/// Register the coach & voice routes on an already-started server.
pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    // SAFETY: a type alias only. IDF handlers are `unsafe extern "C"` by
    // signature; naming that type lets the table below hold them uniformly and
    // introduces no unsafe operation of its own.
    type H = unsafe extern "C" fn(*mut sys::httpd_req_t) -> sys::esp_err_t;
    let routes: [(&core::ffi::CStr, u32, H); 9] = [
        (c"/api/chat", sys::http_method_HTTP_POST, offboarded_post_handler),
        (c"/api/chat", sys::http_method_HTTP_GET, offboarded_get_handler),
        (c"/api/coach", sys::http_method_HTTP_GET, coach_get_handler),
        (c"/api/coach/key", sys::http_method_HTTP_POST, offboarded_post_handler),
        (c"/api/coach/url", sys::http_method_HTTP_POST, offboarded_post_handler),
        (c"/api/config", sys::http_method_HTTP_GET, app_config_handler),
        (c"/api/tool", sys::http_method_HTTP_POST, tool_handler),
        (
            c"/api/voice/extract-intent",
            sys::http_method_HTTP_POST,
            offboarded_post_handler,
        ),
        (
            c"/api/program/generate",
            sys::http_method_HTTP_POST,
            offboarded_post_handler,
        ),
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
