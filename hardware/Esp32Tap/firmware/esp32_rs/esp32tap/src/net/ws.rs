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

/// How long one push may occupy the single httpd worker for state/event data.
///
/// NOT a per-send timeout — that is `send_wait_timeout`, and one blocked call
/// can still consume a whole second of it. This bounds how many such calls a
/// tick may make: after it, the rest of the data frames are dropped (remaining
/// writable sockets still get PING-only records within [`PING_BUDGET`]). The
/// Stop button is behind this worker.
const PUSH_BUDGET: Micros = Micros::from_millis(500);

/// Total time one push may spend across `PushPlan::PingOnly` writes (bd cuc5).
///
/// Normally every remaining writable socket finishes a 2 B PING record in
/// < 1 ms total (`POLLOUT` guarantees >= ~2.9 KB free in lwIP's send buffer).
/// If lwIP/storm pressure ever makes a `PingOnly` send block on `EWOULDBLOCK`
/// inside `http::bio_io`, this cap stops the stall after that one call so it
/// cannot cascade serially across 7 sockets in front of Stop.
const PING_BUDGET: Micros = Micros::from_millis(250);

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
/// TEST IMAGE ONLY: `QT ws_slow <ms> <pushes>` (`qemu_test::ext::hs`): each of
/// the next <pushes> pushes spends <ms> on every socket before its first
/// write, as board 1's slow-ACKing link made a push take (bd wxcs).
#[cfg(feature = "qemu-test")]
pub static WS_TEST_SLOW: Mutex<(u32, u32)> = Mutex::new((0, 0));

#[cfg(feature = "qemu-test")]
fn ws_test_slow() {
    // Counted down only when the delay is actually spent, so the scenario's
    // <pushes> slow writes all happen (codex P3).
    let ms = {
        let mut g = lock(&WS_TEST_SLOW);
        if g.1 == 0 {
            return;
        }
        g.1 -= 1;
        g.0
    };
    std::thread::sleep(std::time::Duration::from_millis(ms as u64));
}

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

/// A one-shot frame (codex P2, bd wxcs): sent to each client that is still
/// owed it (`WsLiveness::wants`), and marked delivered only when the record
/// carrying it went out. A client skipped this tick gets it on a later one.
pub struct Event<'a> {
    pub kind: usize,
    pub id: u32,
    pub bytes: &'a [u8],
}

/// The newest event of each kind DELIVERED to any client: what a client that
/// connects now counts as already having. An answer that landed while nobody
/// was listening is therefore still owed to the first client to arrive.
static DELIVERED: [AtomicU32; reqbudget::conn::EVENTS] = [AtomicU32::new(0), AtomicU32::new(0)];

/// What a newly opened `/ws` counts as already having: the coach turn last
/// delivered to anyone, and the CURRENT profile generation (a client that
/// connects later reads `GET /api/profile/active`). Safe from any task.
pub fn event_marks() -> [u32; reqbudget::conn::EVENTS] {
    let mut m = [0; reqbudget::conn::EVENTS];
    m[reqbudget::conn::EVENT_COACH] = DELIVERED[reqbudget::conn::EVENT_COACH].load(Ordering::Relaxed);
    m[reqbudget::conn::EVENT_PROFILE] = crate::net::profile::generation();
    m
}

/// Whether any open `/ws` is still owed event `id` of `kind`, so a push need
/// not render one nobody is owed.
pub fn wants_any(kind: usize, id: u32) -> bool {
    crate::net::http::ws_any_wants(kind, id)
}

/// The most bytes of frames one TLS record carries (bd wxcs). IDF's
/// `httpd_ws_send_frame_async` wrote each frame's header and payload as two
/// records, so a push was ~15 small records (and lwIP segments): with ACKs a
/// second late on board 1 the send queue filled and a healthy push stalled.
/// Frames are now packed into records of up to this size, comfortably under
/// lwIP's `TCP_SNDLOWAT` (~2.9 KB), which is what a writable poll guarantees
/// free; a single larger frame goes alone.
const RECORD_MAX: usize = reqbudget::conn::WS_RECORD_MAX;

/// The longest WebSocket frame header (RFC 6455 §5.2, unmasked).
const HEADER_MAX: usize = 10;

/// One unmasked empty WebSocket PING frame (RFC 6455 §5.2): FIN + opcode 9,
/// length 0. Static/stack-only so a PING-only record never allocates heap
/// (bd xv60, cuc5).
const PING_FRAME: [u8; 2] = [0x89, 0x00];

/// Append one unmasked server frame (FIN, `opcode`) to `out` (RFC 6455 §5.2).
///
/// FALLIBLE (bd xv60): it reserves first and returns false, writing nothing,
/// when the heap cannot grow `out`. A failed Rust allocation is an abort and
/// a reboot, and the push runs exactly when the heap is lowest.
fn put_frame(out: &mut Vec<u8>, opcode: u8, payload: &[u8]) -> bool {
    if out.try_reserve(HEADER_MAX + payload.len()).is_err() {
        return false;
    }
    out.push(0x80 | opcode);
    let n = payload.len();
    if n < 126 {
        out.push(n as u8);
    } else if n <= u16::MAX as usize {
        out.push(126);
        out.extend_from_slice(&(n as u16).to_be_bytes());
    } else {
        out.push(127);
        out.extend_from_slice(&(n as u64).to_be_bytes());
    }
    out.extend_from_slice(payload);
    true
}

/// When a push last logged that it held a socket back for want of heap
/// ([`now_ms`]); such lines are at most one per [`SHORT_LOG_MS`].
static SHORT_LOGGED: AtomicU32 = AtomicU32::new(0);
const SHORT_LOG_MS: u32 = 10_000;

fn log_short(fd: core::ffi::c_int, what: &str, bytes: usize) {
    let now = now_ms();
    let last = SHORT_LOGGED.load(Ordering::Relaxed);
    if last == 0 || now.wrapping_sub(last) >= SHORT_LOG_MS {
        SHORT_LOGGED.store(now, Ordering::Relaxed);
        crate::logi!(
            "ws: push to fd {} held back a tick: {} ({} B, largest block {} B)",
            fd,
            what,
            bytes,
            crate::net::http::largest_block()
        );
    }
}

/// Write `rec` to the `/ws` on `fd` as ONE record through the session's own
/// send override (`net::http`'s TLS glue, all or nothing).
fn send_record(h: sys::httpd_handle_t, fd: core::ffi::c_int, rec: &[u8]) -> bool {
    // SAFETY: `h` and `fd` are live IDF tokens on the httpd task, so the
    // session cannot be closed underneath the call; `rec` is valid for its
    // length and only read.
    let rc = unsafe { sys::httpd_socket_send(h, fd, rec.as_ptr() as *const core::ffi::c_char, rec.len(), 0) };
    rc >= 0 && rc as usize == rec.len()
}

/// Send every frame (and every still-owed event) to every open WebSocket.
/// ONE enumeration, ONE budget.
///
/// Takes the whole frame set rather than being called once per frame so the
/// budget below covers the push as a whole; three independent 500 ms budgets
/// would be a 1.5 s bound wearing a 500 ms label.
pub fn send_all(frames: &[&[u8]], events: &[Event<'_>]) {
    use crate::net::http;
    use reqbudget::conn::PushPlan;
    let h = server();
    if h.is_null() {
        return;
    }
    let mut fds = [0; MAX_CLIENTS];
    let n = ws_clients(&mut fds);
    // A DIFFERENT SOCKET GOES FIRST EACH PUSH. The data budget below stops
    // state/event sends part-way while PING-only records still reach every
    // remaining writable socket (within [`PING_BUDGET`], bd cuc5); rotating
    // gives every client fair turns at data frames even when one is slow.
    fds[..n].rotate_left(PUSH_ROTATION.fetch_add(1, Ordering::Relaxed) as usize % n.max(1));
    let started = crate::CTX.clock.now();
    let mut ping_elapsed_us: i64 = 0;
    // One heap buffer for the whole push, a record at a time, reserved
    // fallibly per socket below (bd xv60).
    let mut rec: Vec<u8> = Vec::new();
    for fd in fds.iter().take(n) {
        // Out of the WHOLE push's data budget: stop sending state/event data,
        // NOT PINGs (bd cuc5). Every remaining writable socket still gets one
        // tiny PING-only record (non-blocking: POLLOUT guarantees >= ~2.9 KB
        // free in lwIP's send buffer, and a 2 B PING record needs no heap of
        // its own), capped in total by [`PING_BUDGET`] so an unexpected
        // `EWOULDBLOCK` stall cannot cascade serially across remaining sockets.
        let data_budget = crate::CTX.clock.now() - started <= PUSH_BUDGET;
        if !data_budget && ping_elapsed_us > PING_BUDGET.get() {
            break;
        }
        if !data_budget && rec.capacity() > 0 {
            // No more data records will go out this push; give the 2 KB buffer
            // back before checking `tls_write_fits` for PING-only writes.
            rec = Vec::new();
        }
        // NOT WRITABLE IS NOT GONE (bd wxcs). A socket without room is skipped
        // without waiting; one that has taken nothing for `conn::WS_STUCK_US`
        // is closed; one that is writable but backed off (or past the push's
        // data budget) gets a PING-only record without waiting.
        match http::ws_push_plan(h, *fd, data_budget) {
            PushPlan::Send => {}
            PushPlan::PingOnly => {
                if ping_elapsed_us > PING_BUDGET.get() {
                    continue;
                }
                if !http::tls_write_fits() && rec.capacity() > 0 {
                    rec = Vec::new();
                }
                if !http::tls_write_fits() {
                    log_short(*fd, "no block for the write's buffer", PING_FRAME.len());
                    continue;
                }
                let ping_began = crate::CTX.clock.now();
                let ok = send_record(h, *fd, &PING_FRAME);
                ping_elapsed_us = ping_elapsed_us
                    .saturating_add((crate::CTX.clock.now() - ping_began).get().max(0));
                if !ok {
                    http::ws_closed(h, *fd);
                    http::shutdown(*fd);
                }
                continue;
            }
            PushPlan::Skip => continue,
            PushPlan::Gone => {
                crate::logi!("ws: fd {} took nothing for {} ms; closing it", fd, reqbudget::conn::WS_STUCK_US / 1000);
                http::ws_closed(h, *fd);
                http::shutdown(*fd);
                continue;
            }
        }
        // FALLIBLE (bd xv60): a whole record, else a stack-allocated PING
        // alone, which keeps a healthy app heard through the pressure (codex);
        // else this socket backs off a tick. After `ws_push_plan`, so a socket
        // that takes nothing still runs out its stuck window.
        //
        // THE WRITE'S OUT BUFFER COMES FIRST (codex): a record buffer
        // reserved first could take the only block a TLS write can use and
        // hold every record back, PING included, push after push. Nothing can
        // go without that block, so without it the socket backs off; the full
        // record buffer is taken only when both fit, else just `&PING_FRAME`.
        rec.clear();
        let mut largest = http::largest_block();
        if !reqbudget::conn::tls_write_fits(largest) && rec.capacity() > 0 {
            rec = Vec::new();
            largest = http::largest_block();
        }
        if !reqbudget::conn::tls_write_fits(largest) {
            log_short(*fd, "no block for the write's buffer", 0);
            http::ws_pushed(h, *fd, true);
            continue;
        }
        let full = reqbudget::conn::tls_write_fits(largest.saturating_sub(RECORD_MAX as u32));
        if rec.capacity() < RECORD_MAX && !(full && rec.try_reserve_exact(RECORD_MAX).is_ok()) {
            log_short(*fd, "no heap for a data record; PING only", RECORD_MAX);
            if send_record(h, *fd, &PING_FRAME) {
                http::ws_pushed(h, *fd, true);
            } else {
                http::ws_closed(h, *fd);
                http::shutdown(*fd);
            }
            continue;
        }
        let began = crate::CTX.clock.now();
        #[cfg(feature = "qemu-test")]
        ws_test_slow();
        let mut alive = true;
        // The first record always goes (it carries the PING and the owed
        // events); the budget is checked before each one after it.
        let mut sent_one = false;
        // Events riding in the record being built: marked delivered only once
        // it went out.
        let mut riding: [Option<(usize, u32)>; 4] = [None; 4];
        let owed = events.iter().filter(|e| http::ws_wants(h, *fd, e.kind, e.id));
        // ONE PING PER PUSH, FIRST, then the owed events, then the state
        // frames (codex): if only the first record fits, the client is still
        // PINGed (the app's stack answers it, and an unheard client stops
        // renewing the app's leases, [`any_live_client`]) and still gets its
        // events; the state is re-sent whole next tick anyway.
        let items = core::iter::once((0x9u8, &[][..], None))
            .chain(owed.map(|e| (0x1u8, e.bytes, Some((e.kind, e.id)))))
            .chain(frames.iter().map(|f| (0x1u8, *f, None)));
        let mut partial = false;
        // Short of heap for the next frame: what is built still goes (the
        // PING first of all), then the socket backs off a tick.
        let mut heap_short = false;
        for (opcode, payload, event) in items {
            if !rec.is_empty() && rec.len() + payload.len() + HEADER_MAX > RECORD_MAX {
                // The WHOLE push's budget, before every record (codex): a
                // client that takes each record but slowly must not hold the
                // single worker (and Stop) for its whole TLS phase.
                if sent_one && crate::CTX.clock.now() - started > PUSH_BUDGET {
                    partial = true;
                    break;
                }
                // No block for the write's OUT buffer: hold the record back
                // (the socket backs off a tick) rather than fail the send and
                // lose the /ws. The rest is re-sent next tick; an owed event
                // stays owed.
                if !http::tls_write_fits() {
                    log_short(*fd, "no block for the write's buffer", rec.len());
                    partial = true;
                    break;
                }
                if !send_record(h, *fd, &rec) {
                    alive = false;
                    break;
                }
                sent_one = true;
                for e in riding.iter_mut().filter_map(|e| e.take()) {
                    http::ws_delivered(h, *fd, e.0, e.1);
                    DELIVERED[e.0].store(e.1, Ordering::Relaxed);
                }
                rec.clear();
                // Room for the next record, or stop here WITHOUT waiting: the
                // rest of this tick's state is re-sent next tick, and an owed
                // event stays owed.
                if !http::ws_writable(*fd) {
                    partial = true;
                    break;
                }
            }
            if !put_frame(&mut rec, opcode, payload) {
                log_short(*fd, "no heap to grow the record", rec.len() + payload.len());
                heap_short = true;
                break;
            }
            if let Some(e) = event {
                if let Some(slot) = riding.iter_mut().find(|r| r.is_none()) {
                    *slot = Some(e);
                }
            }
        }
        if alive && !partial && !rec.is_empty() && sent_one && crate::CTX.clock.now() - started > PUSH_BUDGET {
            partial = true;
        }
        if alive && !partial && !rec.is_empty() && !http::tls_write_fits() {
            log_short(*fd, "no block for the write's buffer", rec.len());
            partial = true;
        }
        if alive && !partial && !rec.is_empty() {
            if send_record(h, *fd, &rec) {
                for e in riding.iter_mut().filter_map(|e| e.take()) {
                    http::ws_delivered(h, *fd, e.0, e.1);
                    DELIVERED[e.0].store(e.1, Ordering::Relaxed);
                }
            } else {
                alive = false;
            }
        }
        partial |= heap_short;
        if alive {
            // A SLOW SUCCESS IS NOT A FAILURE (bd wxcs). It used to close the
            // socket, on the reasoning that a client absorbing ~200 bytes in a
            // second would cost that second on every tick in front of Stop.
            // On board 1 it closed the healthy app every minute. It now backs
            // the socket off for `conn::WS_BACKOFF_US`, which bounds what it
            // can cost the worker without dropping the walk it renews.
            http::ws_pushed(h, *fd, partial || crate::CTX.clock.now() - began > PUSH_BUDGET);
        } else {
            http::ws_closed(h, *fd);
            // A SHUTDOWN, NOT `httpd_sess_trigger_close`. This used to queue
            // the close, on the claim that `httpd_server` drains the control
            // socket and RETURNS before it accepts again. IDF v5.5.4 does not
            // return there: one loop pass handles the control message, then
            // the readable sessions, then the listener. The trigger queues a
            // pointer to the session's table ENTRY, so a peer that closed in
            // that pass, plus a new connection accepted into the freed entry,
            // would have had the NEW session closed. A shutdown names this
            // socket; IDF finds it readable at its next `select` and reaps it.
            http::shutdown(*fd);
        }
    }
}
