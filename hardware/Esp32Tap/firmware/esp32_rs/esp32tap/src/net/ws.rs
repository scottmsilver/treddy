//! Pushing state down `/ws` — the socket the app feeds its whole live UI from.
//!
//! # Why this exists
//!
//! The `/ws` handler completed the RFC6455 handshake, sent one
//! `{"type":"connection","connected":true}` greeting, and then never spoke
//! again. MEASURED against a booted device: a real WebSocket session spanning a
//! complete running program collected exactly ONE frame in 25 s.
//!
//! That is fatal rather than cosmetic, because the Android app DISCARDS every
//! program-endpoint response body — `startProgram`, `stopProgram`,
//! `pauseProgram`, `skipInterval`, `prevInterval`, `extendInterval` and
//! `quickStart` are all bare `runCatching { api.X() }` with no `onSuccess`, and
//! `_status`/`_session`/`_program` are mutated ONLY in `handleMessage()`, which
//! is fed by `webSocket.messages`. So without a push the belt moves and the
//! screen does not: the hero timer stays at 0:00, the interval never advances,
//! the pause button never reflects a paused program, and elapsed/distance/
//! vert/calories stay at 0.00 for the whole workout.
//!
//! # EVERY FRAME IS SENT ON THE HTTPD TASK, AND THE FIRST VERSION WAS NOT
//!
//! The first version sent frames straight from the session recorder, on the
//! grounds that the app never sends anything on `/ws` so no read could race a
//! write. That reasoning was too narrow and the QEMU suite caught it: it is not
//! the app's frames that race, it is the SERVER'S OWN session teardown.
//! `httpd_ws_send_frame_async` resolves the socket to a `struct sock_db` and
//! calls its `send_fn`, which for TLS is `esp_tls_conn_write` on that session's
//! mbedtls context — while the httpd worker may be closing that same session
//! and freeing that same context, or reusing the descriptor for a new
//! connection. IDF's own documentation says the call is not thread-safe with
//! respect to the server. Symptoms observed: `esp-tls-mbedtls: write error`,
//! then read errors, then the socket closed under a client that was reading it
//! perfectly happily — intermittently, which is the worst way to be wrong.
//!
//! So the recorder now only ASKS. [`request_push`] queues one work item onto
//! the server's own control socket (`httpd_queue_work`, a single non-blocking
//! `sendto`), and the callback runs on the httpd task, serialised with every
//! request and every teardown. There is no second writer.
//!
//! # The worker-occupancy bound, because this now runs where requests run
//!
//! Moving the send onto the single worker means a stalled client's frame is in
//! front of the Stop button, which is the same class of defect as the dribbling
//! writer `net::api::Deadline` exists to stop. It is bounded three ways:
//!
//! * one `send_fn` call gives up after 1 s with no progress, and a run of them
//!   after the 3 s phase budget (`net::http`'s session glue);
//! * [`PUSH_BUDGET`] abandons the remaining frames once the push as a whole has
//!   run long, so a tick costs at most one blocked call plus change;
//! * a socket whose frame FAILED is closed, and so is one whose send buffer
//!   has stayed full for `reqbudget::conn::WS_STUCK_US`. A socket with a full
//!   buffer is otherwise SKIPPED without waiting (bd wxcs): on board 1 a
//!   healthy app's ACKs were routinely a second late (modem sleep on both
//!   ends), and closing its `/ws` for that dropped the walk it was renewing.
//!
//! # A dropped tick is a dropped frame, deliberately
//!
//! `httpd_queue_work` can fail (the control socket's queue is full because the
//! worker is busy). Nothing is retried and nothing is buffered: the next tick
//! is 1 s away and carries the newer state anyway. A queue of stale frames
//! would be memory that grows with how busy the server is, which is the exact
//! shape this firmware exists not to have.

use crate::context::lock;
use esp_idf_sys as sys;
use safety_core::units::Micros;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::Mutex;

/// The most sessions the server will ever hold open: `net::http`'s
/// `max_open_sockets`, the same constant. Passed to IDF as the capacity of the
/// array below, so it cannot be overflowed.
const MAX_CLIENTS: usize = crate::net::http::MAX_SESSIONS;

/// How long one push may occupy the single httpd worker.
///
/// NOT a per-send timeout — that is `send_wait_timeout`, and one blocked call
/// can still consume a whole second of it. This bounds how many such calls a
/// tick may make: after it, the rest of the frames are dropped and the socket
/// that stalled is closed. The Stop button is behind this worker.
const PUSH_BUDGET: Micros = Micros::from_millis(500);

/// The running server, as an integer.
///
/// `httpd_handle_t` is a raw pointer and therefore not `Send`; the handle is an
/// opaque IDF token that is only ever passed back to IDF, so it is stored as a
/// `usize` rather than wrapped in an `unsafe impl Send` that would claim
/// something stronger than is true. 0 means "no server".
static SERVER: Mutex<usize> = Mutex::new(0);

/// Publish the started server so a task that is not the worker can ask it to
/// push.
pub fn set_server(h: sys::httpd_handle_t) {
    *lock(&SERVER) = h as usize;
}

fn server() -> sys::httpd_handle_t {
    *lock(&SERVER) as sys::httpd_handle_t
}

/// Ask the server to push a frame set. Safe to call from any task.
///
/// Returns nothing on purpose: a failure here means the worker was busy, the
/// next tick is a second away, and there is nothing a caller could usefully do
/// about it.
pub fn request_push() {
    queue_push(false);
}

/// [`request_push`] for a state change a REQUEST just made (`net::api::respond`).
///
/// SPACED: skipped when a push started less than [`CHANGE_PUSH_SPACING`] ago.
/// A client that drives the belt with a held button posts every ~100 ms, and a
/// push per post would keep every WebSocket's sends closer together than
/// `reqbudget::conn::PHASE_GAP_US`, so they would share ONE 3 s TLS phase and
/// the session would be doomed mid-workout while perfectly healthy. A skipped
/// change is not lost: the recorder asks again every second, and a spaced push
/// renders the newest state anyway.
pub fn request_push_after_change() {
    queue_push(true);
}

/// Spacing between a change-triggered push and the previous push's start. Above
/// `reqbudget::conn::PHASE_GAP_US` (250 ms) so each such push opens its own
/// phase.
const CHANGE_PUSH_SPACING_MS: u32 = 300;

/// How long a queued push is trusted to still be on its way. The queue is one
/// loopback datagram: `httpd_queue_work` reports success when it was SENT, and
/// lwIP may still drop it on the receive side. Past this the flag is ignored,
/// so a lost datagram costs one second of pushes, not all of them (the
/// recorder asks again every tick).
const QUEUED_STALE_MS: u32 = 2000;

fn queue_push(spaced: bool) {
    let h = server();
    if h.is_null() {
        return;
    }
    let now = now_ms();
    if spaced && now.wrapping_sub(PUSH_LAST_START.load(Ordering::Relaxed)) < CHANGE_PUSH_SPACING_MS {
        return;
    }
    // COALESCED: a push already queued will render the newest state anyway, so
    // a burst of state-changing requests costs one queue entry and one render,
    // not one each (the control socket's queue is small and the worker is
    // single). Cleared by `push_work` BEFORE it renders, so a change that lands
    // during a push is never lost, by a failed queue below, and by going stale.
    let asked = PUSH_ASKED_AT.load(Ordering::Acquire);
    if asked != 0 && now.wrapping_sub(asked) < QUEUED_STALE_MS {
        return;
    }
    PUSH_ASKED_AT.store(now, Ordering::Release);
    // SAFETY: `h` is the live server handle published by `set_server`. IDF
    // copies the function pointer and the argument into a control message; the
    // function is `'static` and the argument is null, so nothing of ours has to
    // outlive the call. `httpd_queue_work` is documented as callable from any
    // task and does one non-blocking `sendto` on the server's control socket.
    let rc = unsafe { sys::httpd_queue_work(h, Some(push_work), core::ptr::null_mut()) };
    if rc != sys::ESP_OK {
        PUSH_ASKED_AT.store(0, Ordering::Release);
    }
}

/// Milliseconds on the device clock, never 0 (0 means "none queued" below).
/// 32-bit because the Xtensa core has no 64-bit atomics; differences use
/// `wrapping_sub`, and every interval compared is seconds, not weeks.
fn now_ms() -> u32 {
    ((crate::CTX.clock.now().get() / 1000) as u32).max(1)
}

/// When the queued push was asked for ([`now_ms`]); 0 when none is queued.
static PUSH_ASKED_AT: AtomicU32 = AtomicU32::new(0);
/// When the last push started ([`now_ms`]).
static PUSH_LAST_START: AtomicU32 = AtomicU32::new(0);
/// Which socket [`send_all`] starts with, advanced every push.
static PUSH_ROTATION: AtomicU32 = AtomicU32::new(0);

/// The queued work item. RUNS ON THE HTTPD TASK — that is the entire point.
///
/// It closes idle sessions first (`net::http::reap_idle`, sweep H6), which
/// needs what the push needs: a once-a-second tick, and a moment when no
/// request is in progress on any session.
///
/// SAFETY: invoked by IDF on the server task with the null argument
/// `request_push` supplied; it dereferences nothing and retains nothing.
unsafe extern "C" fn push_work(_arg: *mut core::ffi::c_void) {
    PUSH_ASKED_AT.store(0, Ordering::Release);
    PUSH_LAST_START.store(now_ms(), Ordering::Relaxed);
    crate::tasks::supervisor::stamp(crate::tasks::supervisor::Tier::WsPush);
    crate::net::http::reap_idle(server());
    crate::net::session::push_frames();
}

/// Fill `out` with the open WebSocket descriptors; returns how many.
///
/// Only ever called from the httpd task (via [`push_work`]), so the session
/// table it reads cannot change underneath it.
fn ws_clients(out: &mut [core::ffi::c_int; MAX_CLIENTS]) -> usize {
    let h = server();
    if h.is_null() {
        return 0;
    }
    let mut n: usize = MAX_CLIENTS;
    // SAFETY: `h` is the live server handle. `n` is in/out — IDF reads the
    // capacity and writes back the count, and never writes more descriptors
    // than the capacity it was given, which is exactly `out`'s length. Both
    // pointers are live exclusive borrows for the call.
    let rc = unsafe { sys::httpd_get_client_list(h, &mut n, out.as_mut_ptr()) };
    if rc != sys::ESP_OK || n > MAX_CLIENTS {
        return 0;
    }
    // Compact the WebSocket descriptors to the front. A plain HTTP client on
    // the same server must never be sent a WS frame — it would arrive as
    // garbage in the middle of whatever response it was reading.
    let mut k = 0usize;
    for i in 0..n {
        let fd = out[i];
        // SAFETY: scalars only — a live server handle and an integer
        // descriptor. IDF answers from its own session table and retains
        // nothing.
        let kind = unsafe { sys::httpd_ws_get_fd_info(h, fd) };
        if kind == sys::httpd_ws_client_info_t_HTTPD_WS_CLIENT_WEBSOCKET {
            out[k] = fd;
            k += 1;
        }
    }
    k
}

/// Whether any WebSocket is open. Httpd-task only, like everything else here.
///
/// Exists so [`crate::net::session::push_frames`] can skip RENDERING when
/// nobody is listening: the program frame alone is a ~2 KB stack buffer and a
/// full serialisation of the workout. Deliberately NOT liveness: every open
/// socket keeps being pushed to and PINGed, so a client that went quiet is
/// heard again the moment it answers.
pub fn any_client() -> bool {
    let mut fds = [0; MAX_CLIENTS];
    ws_clients(&mut fds) > 0
}

/// Whether the app is there: an open WebSocket heard from within
/// `reqbudget::conn::WS_HEARD_US`. What the session recorder renews the
/// app's leases on (`control::keep_app_leases`), from its own task.
///
/// AN OPEN SOCKET IS NOT ENOUGH (bd precor-9_3x-8hri). A client that vanished
/// without a FIN, or stopped reading, kept its socket open, and the lease was
/// renewed until a push to it finally failed. Every push PINGs every socket
/// ([`send_all`]) and the app's stack answers, so a live app is heard about
/// once a second. Safe from any task: see `net::http::any_ws_live`.
pub fn any_live_client() -> bool {
    crate::net::http::any_ws_live()
}

/// Send every frame to every open WebSocket. ONE enumeration, ONE budget.
///
/// Takes the whole frame set rather than being called once per frame so the
/// budget below covers the push as a whole; three independent 500 ms budgets
/// would be a 1.5 s bound wearing a 500 ms label.
pub fn send_all(frames: &[&[u8]]) {
    let h = server();
    if h.is_null() {
        return;
    }
    let mut fds = [0; MAX_CLIENTS];
    let n = ws_clients(&mut fds);
    // A DIFFERENT SOCKET GOES FIRST EACH PUSH. The budget below stops the push
    // part-way, and a client never reached is never PINGed and so stops
    // counting as the app (`any_live_client`); in a fixed order a slow first
    // client could starve a healthy later one push after push.
    fds[..n].rotate_left(PUSH_ROTATION.fetch_add(1, Ordering::Relaxed) as usize % n.max(1));
    let started = crate::CTX.clock.now();
    for fd in fds.iter().take(n) {
        // Out of the WHOLE push's budget: stop, and blame nobody. A socket that
        // was never written to did nothing wrong, and closing it because an
        // earlier one was slow would disconnect a healthy tablet.
        if crate::CTX.clock.now() - started > PUSH_BUDGET {
            break;
        }
        // NOT WRITABLE IS NOT GONE (bd wxcs). A socket whose send buffer still
        // holds earlier frames is skipped without waiting; only one that has
        // taken nothing for `conn::WS_STUCK_US` is closed (see below).
        match crate::net::http::ws_push_ready(h, *fd) {
            crate::net::http::WsPush::Send => {}
            crate::net::http::WsPush::Skip => continue,
            crate::net::http::WsPush::Gone => {
                crate::logi!("ws: fd {} took nothing for {} ms; closing it", fd, reqbudget::conn::WS_STUCK_US / 1000);
                crate::net::http::ws_closed(h, *fd);
                crate::net::http::shutdown(*fd);
                continue;
            }
        }
        let began = crate::CTX.clock.now();
        let mut alive = true;
        // ONE PING PER PUSH, after the frames. The app's stack answers it, and
        // a client that is not heard from stops renewing the app's leases
        // ([`any_live_client`]). An empty PING carries no payload.
        let ping = [(sys::httpd_ws_type_t_HTTPD_WS_TYPE_PING, &[][..])];
        let text = frames.iter().map(|p| (sys::httpd_ws_type_t_HTTPD_WS_TYPE_TEXT, *p));
        for (kind, payload) in text.chain(ping) {
            // SAFETY: `frame` is a bindgen POD; all-zero is a valid initial
            // value and every field IDF reads is set below. `payload` outlives
            // the call and IDF only READS it (the `*mut` is the C API's
            // signature, not a claim of mutation). `h` and `fd` are live IDF
            // tokens, and this runs on the httpd task, so the session `fd`
            // names cannot be closed or reused underneath the call.
            let rc = unsafe {
                let mut frame: sys::httpd_ws_frame_t = core::mem::zeroed();
                frame.type_ = kind;
                frame.payload = payload.as_ptr() as *mut u8;
                frame.len = payload.len();
                sys::httpd_ws_send_frame_async(h, *fd, &mut frame)
            };
            if rc != sys::ESP_OK {
                alive = false;
                break;
            }
            // A SLOW SUCCESS IS ALSO A FAILURE HERE, and reading it as health
            // was a real hole: `httpd_ws_send_frame_async` is SYNCHRONOUS
            // despite its name and makes two `send_fn` calls, each able to
            // consume a whole `send_wait_timeout`. A client that takes a second
            // to absorb ~200 bytes but does absorb it would have been kept, and
            // would have cost that second again on every tick, in front of
            // every request — including Stop.
            if crate::CTX.clock.now() - began > PUSH_BUDGET {
                alive = false;
                break;
            }
        }
        if !alive {
            crate::net::http::ws_closed(h, *fd);
            // A SHUTDOWN, NOT `httpd_sess_trigger_close`. This used to queue
            // the close, on the claim that `httpd_server` drains the control
            // socket and RETURNS before it accepts again. IDF v5.5.4 does not
            // return there: one loop pass handles the control message, then
            // the readable sessions, then the listener. The trigger queues a
            // pointer to the session's table ENTRY, so a peer that closed in
            // that pass, plus a new connection accepted into the freed entry,
            // would have had the NEW session closed. A shutdown names this
            // socket; IDF finds it readable at its next `select` and reaps it.
            crate::net::http::shutdown(*fd);
        }
    }
}
