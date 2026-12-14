//! Slice 1/3 — the app-facing server: ESP-IDF's `esp_http_server`, with the
//! TLS session glue owned here.
//!
//! HTTPS ONLY. There is no plaintext listener and no fallback: the mDNS record
//! advertises `scheme=https`, and a plaintext port alongside it would mean a
//! client that ignored the TXT record still worked, so nothing downstream would
//! ever notice TLS breaking. Every handler below is byte-for-byte what it was
//! over plain HTTP: TLS lives entirely in the session's `open_fn` and its
//! send/recv/pending overrides.
//!
//! SOCKET BUDGET IS A SAFETY PARAMETER, NOT A TUNING KNOB. `max_open_sockets`
//! bounds how many clients can occupy the server at once, and IDF runs ONE
//! worker across all of them. The C++ attempt at this tier shipped 3 and the
//! app's own request burst LRU-purged its own WebSocket; it also proved that a
//! client which dribbles bytes can hold the single worker indefinitely. The
//! Stop button is behind that worker.
//!
//! # Why the TLS glue is ours and not `esp_https_server`'s (sweep R7)
//!
//! `esp_https_server` runs the handshake on the worker inside a loop that
//! checks its time budget only when mbedtls returns WANT_READ, and on a
//! blocking socket that happens only after a whole `SO_RCVTIMEO` of SILENCE.
//! After the handshake, every recv and send is bounded per call and never in
//! total. A peer that answers each call, one byte every 0.9 s, therefore held
//! the worker with the belt moving and Stop unreachable: for hours in a
//! dribbled ClientHello, ~15 min in a header block, ~8 min in a WebSocket
//! frame, minutes while slowly reading a 50 KB list. `net::api::Deadline`
//! bounds only body reads, once a handler is running.
//!
//! No IDF hook runs before that handshake. So the session glue is ours.
//! [`conn_open`] performs the handshake itself through
//! `esp_tls_server_session_init`/`continue_async` (the same calls
//! `esp_tls_server_session_create` makes). Every TLS socket is NON-BLOCKING,
//! and every wait is a `poll` checked against two numbers from
//! `reqbudget::conn`: one second of silence (the old per-recv timeout,
//! unchanged) and a TOTAL budget per phase of I/O (3 s). A session that
//! overruns a phase is DOOMED and every later call on it fails. The rules,
//! including where a phase begins, are host-tested there. In the handshake
//! the 3 s is the PEER's time: our own work between two transport calls is
//! credited back, up to a total cap (`conn::HandshakeClock`, bd 5mue, dn53).
//!
//! The same per-session clock tells [`reap_idle`] how long each session has
//! been idle, which closes the other hole (sweep H6): idle keep-alive
//! sessions used to sit in all four slots forever, and with the table full
//! httpd stops accepting, so Stop waited in the TCP backlog. Only the benign
//! (quiet-session) form; a hostile peer keeping sessions busy is out of model
//! (see `reqbudget::conn`, precor-9_3x-ds4).
//!
//! THE SOCKET BUDGET IS SIZED FOR TWO APPS AND ONE MORE (critic A3). The app
//! holds three sessions: its `/ws` and two kept-alive REST lanes
//! (`REST_LANES`). A phone and a tablet are six, and one more client (an
//! avatar fetch, `ship_check`, a second app's reconnect) is seven. The table
//! has [`MAX_SESSIONS`] = 8 because [`reap_idle`] treats a FULL table as a
//! table with no room for Stop and evicts an idle REST lane to make one, so
//! the steady-state capacity is one less than the table: at 4 the second
//! device's sessions churned the first device's lanes every second, and a
//! Stop on an evicted lane paid a TLS handshake behind a reaper tick.
//!
//! What it costs is HEAP, not sockets: an mbedtls session is context plus
//! record buffers. Under `CONFIG_MBEDTLS_DYNAMIC_BUFFER` (sdkconfig.defaults)
//! a session at REST holds only its context and transform; the record buffers
//! exist while a record is in flight, and only one session is ever mid-record
//! because one worker serves them all. Measured in QEMU
//! (`tools/qemu_scenarios/test_socket_budget.py`, which fails past 6 KB): 3.7
//! KB a session at rest, so two apps and one more hold ~26 KB and a full table
//! ~30 KB, plus one handshake in flight (~12 KB). On the no-PSRAM board that
//! is heap the radio also needs; the BLE floor's derivation must count these
//! sessions, and the figure has to be confirmed on hardware. The fixed-buffer figure this used to quote (~40 KB
//! a session, IDF's reason for `HTTPD_SSL_CONFIG_DEFAULT()`'s 4) does not
//! apply to this configuration. Sockets: 8 sessions + httpd's 3 internal + the
//! coach's client = 12, which is `CONFIG_LWIP_MAX_SOCKETS`.
//!
//! `lru_purge_enable` stays FALSE: a burst must be REFUSED, never answered by
//! silently killing the app's live WebSocket. [`reap_idle`] closes idle
//! sessions instead, and never a WebSocket. WHAT IS AND IS NOT GUARANTEED for
//! Stop: two apps and one more leave a slot free, so a Stop on a new
//! connection is accepted at once and one on a pooled lane needs no accept at
//! all (both measured by test_socket_budget.py). With the table full, Stop
//! waits in the backlog until a REST session has been idle 1 s and the next
//! reaper pass (the 1 s `/ws` work item) closes it. If every session is a
//! WebSocket, or every REST session stays busy, there is no bound: the first
//! needs [`MAX_SESSIONS`] WebSocket clients, the second is the hostile-peer
//! case `reqbudget::conn` puts out of model (precor-9_3x-ds4).
//!
//! IDF DEFAULTS ARE REPLICATED, NOT GUESSED: `HTTPD_DEFAULT_CONFIG()` and
//! `HTTPD_SSL_CONFIG_DEFAULT()` are C macros that do not survive bindgen, so
//! their expansions are transcribed from esp_http_server.h:53 and
//! esp_https_server.h:169 (IDF v5.5) with every deviation called out.

use crate::context::lock;
use crate::net::tls::Identity;
use esp_idf_sys as sys;
use reqbudget::conn::{self, HandshakeClock, HsWork, Io, IoClock, Timeout, WsLiveness};
use safety_core::FixedStr;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU8, AtomicUsize, Ordering};
use std::sync::Mutex;

/// Banner served at `/`. Byte-identical to what `python/server.py` returns, so
/// a client cannot tell the Pi and the device apart at this endpoint.
const BANNER: &[u8] = br#"{"service":"precor-treadmill","api":"/api","ws":"/ws"}"#;

const PORT: u16 = 8000;

/// The httpd task's stack, in bytes.
///
/// Public because it is a BUDGET that handler modules must live inside, and a
/// budget nobody can name is a budget nobody can check: `net::program` asserts
/// its worst-case frame against this number at compile time. Raising it here
/// without re-deriving there is the drift this exists to stop.
///
/// DEVIATION from `HTTPD_DEFAULT_CONFIG`'s 4096, and NOT a guess: 10240 is
/// esp_https_server's own default, because the handshake runs on the server
/// task and mbedtls' ECDHE/ASN.1 frames do not fit in 4 KB.
///
/// RAISED to 14336 for the persistence tier, with the arithmetic rather than
/// by feel. A stored record decodes to a ~1 KB `Entry`, and the largest frame
/// in the image — `net::program::post_impl`, measured at 4288 B against the
/// built ELF — now performs the history write inside itself. 4288 + ~1.4 KB
/// for that write + 4096 reserved for the mbedtls record layer that sits on
/// top of every `respond` is ~9.8 KB, which fitted 10240 only by ~450 bytes;
/// level-1 interrupts also run on the interrupted task's stack, so that is not
/// a margin. It cost a reboot to find that out, and a reboot drops the relay.
///
/// RAISED AGAIN to 20480, and this time because 14336 was ALSO not a margin —
/// it was a number that happened to fit. `POST /api/programs/history/{id}/resume`
/// overflowed it intermittently: `history_load` holds a decoded `Entry` (~1 KB)
/// while `store::find` has one or two more live from its own returns, hands
/// `install` a `Program` (~900 B) BY VALUE, and then renders a full program
/// snapshot into `net::program::STATE_BUF` (~2.1 KB) on top of all of it,
/// underneath mbedtls. That is ~10 KB of the firmware's own frames before the
/// TLS record layer, and mbedtls' own usage varies with the record size and
/// the handshake — which is exactly why it failed in some runs and not others.
/// An INTERMITTENT stack overflow is the worst version of this bug: it reboots
/// the device, which drops the relay mid-run, and it does so unpredictably.
/// 20480 puts ~10 KB between the measured frames and the ceiling.
///
/// The three modules that build large frames on this task —
/// `net::program`, `net::records` and `net::session`'s WebSocket push — all
/// assert against this number at COMPILE time, so the next thing that grows
/// fails the build instead of the device. Those assertions did NOT catch this
/// one, and that is worth stating: they count the frames this code declares,
/// not the ones the compiler actually lays out or the ones mbedtls adds
/// underneath. They are a floor, not a proof.
pub const HTTPD_STACK_BYTES: u32 = 20_480;

/// GET / — the discovery banner.
///
/// SAFETY: `req` is a live IDF request pointer valid for the call; the two
/// helpers only read it and the byte slices outlive the call (both are
/// `'static`). Returning ESP_OK tells IDF the response is complete.
unsafe extern "C" fn banner_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    banner_impl(req)
}

fn banner_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    crate::net::api::respond(req, c"200 OK", BANNER)
}


/// Maximum inbound WebSocket frame we will read, in bytes.
///
/// A HARD BOUND, not a tuning knob: the frame is read into a fixed stack
/// buffer, so an oversized frame is refused rather than allocated for. The app
/// only ever sends small control JSON on this socket; anything larger is
/// either a mistake or an attack.
const MAX_WS_FRAME: usize = 512;

fn ws_handshake(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    // Greet the client so a connection that opens but never receives anything
    // is distinguishable from a healthy idle one.
    let hello = br#"{"type":"connection","connected":true}"#;
    let mut frame: sys::httpd_ws_frame_t = zeroed();
    frame.type_ = sys::httpd_ws_type_t_HTTPD_WS_TYPE_TEXT;
    frame.payload = hello.as_ptr() as *mut u8;
    frame.len = hello.len();
    // SAFETY: `req` is live for the callback and `frame` borrows the static
    // `hello` payload for this synchronous send only; the descriptor and the
    // server handle are scalars read off the same live request.
    let (rc, hd, fd) = unsafe { (sys::httpd_ws_send_frame(req, &mut frame), (*req).handle, sys::httpd_req_to_sockfd(req)) };
    if rc == sys::ESP_OK {
        // From now on this session counts as the app while it is heard from
        // (`conn::WS_HEARD_US`).
        let now = now_us();
        with_ws(hd, fd, |l| {
            l.opened(now);
            // Owed only events newer than it connected to (bd wxcs).
            l.start_events(crate::net::ws::event_marks());
        });
        crate::log::record_flight(crate::log::FlightEvent::WsOpen {
            fd: fd.max(0) as u16,
        });
        // The Pi's handshake sends status, session and program at once. Queue
        // a push (it runs on this task right after this handler returns, so
        // the greeting stays first) and have it carry the `connection` truth.
        crate::net::session::on_ws_connect();
    }
    rc
}

/// GET /ws — the live status stream.
///
/// IDF calls this once with `method == HTTP_GET` to complete the handshake
/// (return OK and send nothing), then again per inbound frame, CONTROL FRAMES
/// INCLUDED (`handle_ws_control_frames`, see [`ws_reply`]).
///
/// SAFETY: `req` is a live IDF request pointer valid for the duration of the
/// call. `frame` is fully initialised before every FFI use; `buf` outlives
/// each call that borrows it. No pointer derived from `req` is retained.
unsafe extern "C" fn ws_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if (*req).method == sys::http_method_HTTP_GET as i32 {
        return ws_handshake(req);
    }

    // Inbound frame: read the header first (max_len = 0 reports the true
    // length without copying), refuse anything over budget, then read the body
    // into a fixed buffer.
    let mut frame: sys::httpd_ws_frame_t = core::mem::zeroed();
    let err = sys::httpd_ws_recv_frame(req, &mut frame, 0);
    if err != sys::ESP_OK {
        return err;
    }
    if !ws_admissible(&frame) {
        // Refuse at admission rather than allocating for a hostile frame.
        return sys::ESP_ERR_INVALID_SIZE;
    }
    let mut buf = [0u8; MAX_WS_FRAME];
    if frame.len > 0 {
        frame.payload = buf.as_mut_ptr();
        let err = sys::httpd_ws_recv_frame(req, &mut frame, MAX_WS_FRAME);
        if err != sys::ESP_OK {
            return err;
        }
    }
    // Slice 1 has no command vocabulary yet — later slices dispatch here.
    if ws_reply(&mut frame, (*req).handle, sys::httpd_req_to_sockfd(req)) {
        return sys::httpd_ws_send_frame(req, &mut frame);
    }
    sys::ESP_OK
}

/// Turn an inbound frame into the control frame that answers it, if it needs
/// one; `false` when it needs none.
///
/// THE HANDLER TAKES CONTROL FRAMES because IDF v5.5.4 mishandles a PONG
/// otherwise: with `handle_ws_control_frames` false it neither dispatches nor
/// consumes one (`httpd_req_new`, httpd_parse.c:808), so the PONG's second
/// byte and mask key were read as the next frame's header, a random length
/// followed, and the session closed (`httpd_ws_recv_frame: Failed to receive
/// payload`). The device PINGs every `/ws` (`net::ws::send_all`), so every
/// PONG hit that. Taking control frames means answering the other two as IDF
/// did: a PING with a PONG carrying its payload, a CLOSE with an empty CLOSE.
/// IDF still marks the session closed on a CLOSE and closes it once this
/// handler returns; it stops counting as the app at once. A PONG, and every
/// data frame, is read and needs no answer.
fn ws_reply(frame: &mut sys::httpd_ws_frame_t, hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> bool {
    match frame.type_ {
        // The payload already read stays where it is, echoed.
        sys::httpd_ws_type_t_HTTPD_WS_TYPE_PING => frame.type_ = sys::httpd_ws_type_t_HTTPD_WS_TYPE_PONG,
        sys::httpd_ws_type_t_HTTPD_WS_TYPE_CLOSE => {
            let mut was_open = false;
            with_ws(hd, fd, |l| {
                was_open = l.is_open();
                l.closed();
            });
            if was_open {
                crate::log::record_flight(crate::log::FlightEvent::WsClose {
                    reason: 0,
                    fd: fd.max(0) as u16,
                });
            }
            frame.len = 0;
        }
        _ => return false,
    }
    true
}

/// Whether an inbound frame may be read at all: data frames up to
/// [`MAX_WS_FRAME`], and control frames as RFC 6455 5.5 has them, unfragmented
/// and at most 125 bytes (so a PONG never echoes more than a PING may carry).
fn ws_admissible(frame: &sys::httpd_ws_frame_t) -> bool {
    let control = frame.type_ >= sys::httpd_ws_type_t_HTTPD_WS_TYPE_CLOSE;
    match control {
        true => frame.final_ && frame.len <= 125,
        false => frame.len <= MAX_WS_FRAME,
    }
}

fn zeroed<T>() -> T {
    // SAFETY: `httpd_config_t` and `esp_tls_cfg_server_t` are bindgen PODs of
    // integers, pointers, unions of pointers and function pointers; all-zero is
    // a valid initial value and every field the server requires is set
    // explicitly below. Zero is also the correct default for the fields
    // deliberately left alone — no client-cert CA, no ALPN, no session
    // tickets, no secure element, `ecdsa_curve`/SECP256R1.
    unsafe { core::mem::zeroed() }
}

// ---------------------------------------------------------------------------
// The TLS session glue (sweep R7). See the module header for why it is ours.
// Everything here runs on the httpd task: IDF calls the open, recv, send,
// pending and free callbacks from its one worker, and `reap_idle` runs from
// `net::ws`'s queued work item on that same task.
// ---------------------------------------------------------------------------

/// The most sessions the server holds open at once.
///
/// `max_open_sockets` below, and the capacity `net::ws` enumerates sessions
/// into. One number, so the two cannot drift. See the module header for why
/// it is 8 (two apps of three sessions, one more client, and the slot the
/// reaper keeps free for Stop).
pub const MAX_SESSIONS: usize = 8;

/// TCP keepalive on every session: probe after 5 s idle, every 2 s, give up
/// after 3 unanswered. A tablet that leaves Wi-Fi without a FIN (a blip, sleep)
/// leaves a half-open session; this ends it in ~11 s instead of never, and
/// frees its ~40 KB of TLS state. A live peer's stack answers the probes, so
/// it reaps nothing that is still there.
const KEEPALIVE_IDLE_S: i32 = 5;
const KEEPALIVE_INTERVAL_S: i32 = 2;
const KEEPALIVE_COUNT: i32 = 3;

/// One open TLS session. `tls` is the `esp_tls_t` as an integer, for the same
/// reason `net::ws` keeps the server handle as one: it is an IDF token that is
/// only ever passed back to IDF.
#[derive(Clone, Copy)]
struct Conn {
    tls: usize,
    clock: IoClock,
    /// The session's descriptor and when its handshake finished, and whether
    /// it has received any bytes since: so a session closed before its first
    /// request says so (bd 5mue), instead of the client alone seeing it.
    fd: core::ffi::c_int,
    opened_us: i64,
    got_request: bool,
    /// Whether the session has carried a Stop or a Pause ([`mark_stop_lane`]).
    stop_lane: bool,
    /// Whether this is a `/ws` heard from recently (`conn::WS_HEARD_US`).
    ws: WsLiveness,
}

/// The sessions, by slot. A session's IDF transport context is its slot index
/// plus one (never null), so a callback finds its slot without dereferencing
/// any pointer of ours.
static CONNS: Mutex<[Option<Conn>; MAX_SESSIONS]> = Mutex::new([None; MAX_SESSIONS]);

/// The TLS server configuration, leaked once in [`start`] and read by every
/// handshake. Stored as an integer; 0 until the server starts.
static TLS_CFG: AtomicUsize = AtomicUsize::new(0);

fn now_us() -> i64 {
    crate::CTX.clock.now().get()
}

// mbedtls' net error codes (mbedtls/net_sockets.h, which the bindings do not
// carry). Returned from the transport callbacks below; mbedtls passes them up.
const MBEDTLS_ERR_NET_RECV_FAILED: i32 = -0x004C;
const MBEDTLS_ERR_NET_SEND_FAILED: i32 = -0x004E;
const MBEDTLS_ERR_NET_CONN_RESET: i32 = -0x0050;

/// The deadline of the call in progress. All TLS I/O runs on the httpd task
/// and never nests, so one value is the deadline of whichever call is running.
/// [`open_impl`] and [`io`] set it before entering esp-tls; the transport
/// callbacks read it.
/// (A mutex, not an atomic: Xtensa has no 64-bit atomics.)
static IO_DEADLINE: Mutex<i64> = Mutex::new(0);

/// Why the transport callbacks stopped, for the call in progress. One of the
/// `OUT_*` values; [`open_impl`] and [`io`] clear it before each call.
static IO_OUTCOME: AtomicU8 = AtomicU8::new(OUT_NONE);

/// How long the call in progress has spent waiting on the socket, in
/// microseconds: for the handshake's timing line, which splits our own work
/// from waiting on the peer and the network (bd 5mue). Cleared by [`arm`].
static IO_WAITED_US: AtomicU32 = AtomicU32::new(0);

/// A handshake slower than this logs its timing (bd 5mue): on board 1 a
/// fresh connection's handshake runs past the 3 s budget now and then, and
/// the split between ECC work and the network is what decides the fix.
const SLOW_HANDSHAKE_US: i64 = 1_000_000;
const OUT_NONE: u8 = 0;
const OUT_SILENCE: u8 = 1;
const OUT_EXPIRED: u8 = 2;
const OUT_FAILED: u8 = 3;

/// What a wait on the socket came back with.
enum Waited {
    Ready,
    Timeout(Timeout),
    Failed,
}

/// Wait until `fd` is ready for `events`, for at most one silence and never
/// past `deadline`.
fn wait(fd: core::ffi::c_int, events: u32, deadline: i64) -> Waited {
    // Inside the handshake, ONCE THE PEER HAS SPOKEN, a quiet wait is bytes
    // still in transit, not a silent client (`conn::handshake_silence_us`,
    // bd 5mue). A peer that has sent nothing gets the 1 s.
    let silence = match HANDSHAKING.load(Ordering::Relaxed) {
        true => conn::handshake_silence_us(HS_UNDERWAY.load(Ordering::Relaxed)),
        false => conn::SILENCE_US,
    };
    let Some(ms) = conn::wait_ms_within(now_us(), deadline, silence) else {
        return Waited::Timeout(Timeout::Expired);
    };
    let mut p = sys::pollfd { fd, events: events as i16, revents: 0 };
    let polled = now_us();
    // SAFETY: `p` is a live exclusive borrow for the call and the count is 1.
    // `poll` only writes `revents` and retains nothing.
    let rc = unsafe { sys::poll(&mut p, 1, ms) };
    let took = (now_us() - polled).clamp(0, u32::MAX as i64) as u32;
    IO_WAITED_US.fetch_add(took, Ordering::Relaxed);
    note_hs_wait(took, events == sys::POLLIN);
    if rc > 0 {
        // We only wait after the socket said "nothing more right now", so an
        // error or invalid descriptor here means nothing more will come.
        if p.revents as u32 & (sys::POLLERR | sys::POLLHUP | sys::POLLNVAL) != 0 {
            return Waited::Failed;
        }
        return Waited::Ready;
    }
    if rc == 0 {
        return Waited::Timeout(conn::on_timeout(now_us(), deadline));
    }
    Waited::Failed
}

/// Apply `f` to the `/ws` liveness of the session on `fd`, if it has a slot
/// of ours. Httpd task only: it resolves `fd` through IDF's session table.
/// `hd` comes from the request or the push, never `net::ws::server()`, which
/// is published only after the routes are registered.
fn with_ws(hd: sys::httpd_handle_t, fd: core::ffi::c_int, f: impl FnOnce(&mut WsLiveness)) {
    if let Some(i) = slot_of(hd, fd) {
        if let Some(c) = lock(&CONNS)[i].as_mut() {
            f(&mut c.ws);
        }
    }
}

/// The WebSocket on `fd` is being shut down for a failed push
/// (`net::ws::send_all`): it stops counting as the app now. Httpd task only.
pub(crate) fn ws_closed(hd: sys::httpd_handle_t, fd: core::ffi::c_int) {
    let mut was_open = false;
    with_ws(hd, fd, |l| {
        was_open = l.is_open();
        l.closed();
    });
    if was_open {
        crate::log::record_flight(crate::log::FlightEvent::WsClose {
            reason: 1,
            fd: fd.max(0) as u16,
        });
    }
}

/// Whether any open WebSocket has been heard from within
/// `conn::WS_HEARD_US`: what renews the app's leases (`net::ws::any_live_client`).
///
/// SAFE FROM ANY TASK, which is why it exists: it reads only this module's own
/// session table, under its lock, and never IDF's. Every write to it is made
/// on the httpd task (the handshake, each read, a CLOSE, a failed push, and
/// the session's free, which empties the slot), so a slot IDF reuses starts
/// from `WsLiveness::new()`, not from the session it replaced.
///
/// Bytes waiting unread on a socket (a clean close the worker has not reached,
/// `readable`, a zero-timeout `poll`, safe from any task) shorten its window to
/// `conn::WS_HEARD_UNREAD_US`: only silence gets the long one (codex). A
/// descriptor reused between the snapshot and the poll can only read as
/// waiting, the shorter window: never a longer one.
pub(crate) fn any_ws_live() -> bool {
    // Copied under the lock, polled after it: no lwIP call under CONNS.
    let (now, socks) = {
        let conns = lock(&CONNS);
        // Read under the lock: a clock read before a wait for it would be stale.
        let now = now_us();
        let mut socks = [(WsLiveness::new(), -1 as core::ffi::c_int); MAX_SESSIONS];
        for (slot, c) in socks.iter_mut().zip(conns.iter().flatten()) {
            *slot = (c.ws, c.fd);
        }
        (now, socks)
    };
    socks.iter().any(|(ws, fd)| ws.live(now) && ws.live_unread(now, readable(*fd)))
}

/// The slot a session's transport context names, if it names one.
fn slot_of(hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> Option<usize> {
    // SAFETY: scalars only; IDF looks the session up in its own table and
    // returns the context we stored (an integer, never dereferenced) or null.
    let ctx = unsafe { sys::httpd_sess_get_transport_ctx(hd, fd) } as usize;
    (1..=MAX_SESSIONS).contains(&ctx).then(|| ctx - 1)
}

#[derive(Clone, Copy)]
enum Dir {
    Recv(*mut core::ffi::c_void),
    Send(*const core::ffi::c_void),
}

/// mbedtls' transport callbacks: the socket under the TLS session.
///
/// THEY WAIT THEMSELVES AND NEVER HAND MBEDTLS A "TRY AGAIN" MID-RECORD.
/// The first version returned WANT_READ to mbedtls whenever the
/// non-blocking socket was empty, and that broke on a TLS record header that
/// arrived in two TCP segments: IDF's dynamic RX buffer
/// (esp_mbedtls_dynamic_impl.c, `esp_mbedtls_add_rx_buffer`) reads the 5-byte
/// header into a STACK array, so the 2 bytes it already had were gone when
/// mbedtls was called again (scenario
/// `test_a_tls_record_header_split_across_segments_still_reads`). So the wait
/// happens here, under the deadline, and mbedtls sees either bytes or the end
/// of the session: on silence or an overrun the callback returns WANT_READ or
/// WANT_WRITE, which esp-tls passes up without logging, and the caller dooms
/// the session so mbedtls is never re-entered with that half-read state.
///
/// `ctx` is the socket descriptor plus one, set in [`open_impl`].
///
/// SAFETY: called by mbedtls on the httpd task, inside an esp-tls call made by
/// `open_impl` or `io`, with a buffer valid for `len` bytes. Delegates at once.
unsafe extern "C" fn bio_recv(ctx: *mut core::ffi::c_void, buf: *mut u8, len: usize) -> core::ffi::c_int {
    bio(ctx as usize, Dir::Recv(buf as *mut core::ffi::c_void), len)
}

/// See [`bio_recv`].
///
/// SAFETY: as [`bio_recv`]. Delegates at once.
unsafe extern "C" fn bio_send(ctx: *mut core::ffi::c_void, buf: *const u8, len: usize) -> core::ffi::c_int {
    bio(ctx as usize, Dir::Send(buf as *const core::ffi::c_void), len)
}

fn bio(ctx: usize, dir: Dir, len: usize) -> core::ffi::c_int {
    let fd = ctx.wrapping_sub(1) as core::ffi::c_int;
    // In the handshake the deadline is the peer's budget plus OUR work (every
    // gap between these callbacks), credited by `conn::HandshakeClock` up to
    // its cap (bd 5mue, dn53).
    let handshake = HANDSHAKING.load(Ordering::Relaxed);
    let deadline = match handshake {
        true => {
            let work = hs_work(dir);
            #[cfg(feature = "qemu-test")]
            hs_test_work(work);
            let d = lock(&HS_CLOCK).enter(now_us(), work);
            *lock(&IO_DEADLINE) = d;
            d
        }
        false => *lock(&IO_DEADLINE),
    };
    // The handshake's heap is sampled around every transport call: mbedtls
    // holds its record buffers and key exchange across them (bd 2ge4).
    if handshake {
        note_hs_heap();
    }
    let rc = bio_io(fd, dir, len, deadline);
    if handshake {
        lock(&HS_CLOCK).exit(now_us());
        note_hs_heap();
    }
    rc
}

fn bio_io(fd: core::ffi::c_int, dir: Dir, len: usize, deadline: i64) -> core::ffi::c_int {
    let (events, want, failed) = match dir {
        Dir::Recv(_) => (sys::POLLIN, sys::MBEDTLS_ERR_SSL_WANT_READ, MBEDTLS_ERR_NET_RECV_FAILED),
        Dir::Send(_) => (sys::POLLOUT, sys::MBEDTLS_ERR_SSL_WANT_WRITE, MBEDTLS_ERR_NET_SEND_FAILED),
    };
    loop {
        // THE TOTAL BOUND IS CHECKED ON EVERY CALL, not only when the socket
        // is empty (review blocker B1). mbedtls silently ignores a warning
        // alert and loops for the next record inside ONE read call, so a peer
        // that keeps the receive buffer non-empty never reached `wait` below:
        // a flood of plaintext warning alerts in the handshake held the worker
        // (and Stop) indefinitely. Same verdict as `wait`'s, same answer.
        if conn::wait_ms(now_us(), deadline).is_none() {
            IO_OUTCOME.store(OUT_EXPIRED, Ordering::Relaxed);
            return want;
        }
        // SAFETY: `fd` is this session's socket, and the buffer is valid for
        // `len` bytes for this call (mbedtls' contract on the callback).
        // MSG_DONTWAIT: the wait is ours, below, not lwIP's.
        let n = unsafe {
            match dir {
                Dir::Recv(p) => sys::lwip_recv(fd, p, len, sys::MSG_DONTWAIT as i32),
                Dir::Send(p) => sys::lwip_send(fd, p, len, sys::MSG_DONTWAIT as i32),
            }
        };
        if n > 0 {
            HS_UNDERWAY.store(true, Ordering::Relaxed);
        }
        if n >= 0 {
            // A count, or 0 = the peer closed (mbedtls reads that as EOF).
            return n.min(i32::MAX as isize) as core::ffi::c_int;
        }
        // SAFETY: reads this task's errno slot, which the call above just set.
        let e = unsafe { *sys::__errno() } as u32;
        if e != sys::EAGAIN && e != sys::EWOULDBLOCK && e != sys::EINTR {
            IO_OUTCOME.store(OUT_FAILED, Ordering::Relaxed);
            return if e == sys::ECONNRESET { MBEDTLS_ERR_NET_CONN_RESET } else { failed };
        }
        match wait(fd, events, deadline) {
            Waited::Ready => {}
            Waited::Timeout(Timeout::Silence) => {
                IO_OUTCOME.store(OUT_SILENCE, Ordering::Relaxed);
                return want;
            }
            Waited::Timeout(Timeout::Expired) => {
                IO_OUTCOME.store(OUT_EXPIRED, Ordering::Relaxed);
                return want;
            }
            Waited::Failed => {
                IO_OUTCOME.store(OUT_FAILED, Ordering::Relaxed);
                return failed;
            }
        }
    }
}

/// TEST IMAGE ONLY: `QT hs_work <ms>` makes the next handshake spend that long
/// on our side before its first write, between two transport calls, where
/// mbedtls does its ECC on the board (bd 5mue). QEMU's ECC is too quick to
/// show what board 1's costs the budget.
#[cfg(feature = "qemu-test")]
pub static HS_TEST_WORK_MS: AtomicU32 = AtomicU32::new(0);

/// TEST IMAGE ONLY: `QT reap off|on` pauses the once-a-second reaper, so a
/// scenario can show what ADMISSION does short of heap (bd 2ge4) without the
/// reaper having shed for it first.
#[cfg(feature = "qemu-test")]
pub static REAP_TEST_PAUSED: AtomicBool = AtomicBool::new(false);

#[cfg(feature = "qemu-test")]
fn hs_test_work(work: HsWork) {
    if work == HsWork::ServerKeyExchange {
        let ms = HS_TEST_WORK_MS.swap(0, Ordering::Relaxed);
        if ms > 0 {
            crate::logi!("tls: test work {} ms at the ServerKeyExchange", ms);
            std::thread::sleep(std::time::Duration::from_millis(ms as u64));
        }
    }
}

/// Which ECC step, if any, the gap before this transport call was, read off
/// mbedtls's handshake state (`conn::HsWork`). mbedtls advances the state
/// BEFORE it writes a message and after it parses one, so: a write in
/// CERTIFICATE_REQUEST (the state after SERVER_KEY_EXCHANGE) is the
/// ServerKeyExchange's, its key and signature having come just before; and a
/// read in CLIENT_CHANGE_CIPHER_SPEC is the first after the ClientKeyExchange,
/// its shared secret having come just before (CERTIFICATE_VERIFY is skipped
/// without I/O: this server asks for no client certificate, and resumes no
/// session). mbedtls 3.6 `ssl_tls12_server.c`, `ssl_write_server_key_exchange`
/// and `ssl_parse_client_key_exchange`; the QEMU scenario asserts the credit
/// lands, so a misread state fails it. Httpd task, inside the handshake only.
fn hs_work(dir: Dir) -> HsWork {
    let Some(state) = hs_state() else {
        return HsWork::None;
    };
    match (dir, state) {
        (Dir::Send(_), sys::mbedtls_ssl_states_MBEDTLS_SSL_CERTIFICATE_REQUEST) => HsWork::ServerKeyExchange,
        (Dir::Recv(_), sys::mbedtls_ssl_states_MBEDTLS_SSL_CLIENT_CHANGE_CIPHER_SPEC) => HsWork::ClientKeyExchange,
        _ => HsWork::None,
    }
}

/// mbedtls's state for the handshake in progress, if one is.
fn hs_state() -> Option<sys::mbedtls_ssl_states> {
    let ssl = HS_SSL.load(Ordering::Relaxed) as *const sys::mbedtls_ssl_context;
    if ssl.is_null() {
        return None;
    }
    // SAFETY: `HS_SSL` is the context of the handshake in progress on this
    // task (set in `open_impl` before it starts, cleared when it returns),
    // and mbedtls is inside a callback, not writing the field. An int read.
    Some(unsafe { (*ssl).private_state } as sys::mbedtls_ssl_states)
}

/// The handshake's long waits on the socket (bd 5mue, board 1): which flight
/// each was for and how long, for the slow-handshake line. A wait the length
/// of lwIP's retransmission timeout (1.5 s), of a Linux one (~0.2-0.4 s and
/// doubling) or of a DTIM interval says which side lost what. Also the lowest
/// free heap seen while the handshake ran, for its refusal line (bd 2ge4).
const HS_WAIT_LONG_US: u32 = 100_000;
static HS_WAITS: Mutex<conn::HsWaits> = Mutex::new(conn::HsWaits::new());

fn note_hs_wait(took_us: u32, recv: bool) {
    if took_us < HS_WAIT_LONG_US || !HANDSHAKING.load(Ordering::Relaxed) {
        return;
    }
    let state = hs_state().unwrap_or(0).min(u8::MAX as u32) as u8;
    lock(&HS_WAITS).note_wait(took_us / 1000, state, recv);
}

/// `HS_WAITS` as "1490 ms read in state 10, ..." for the slow-handshake line.
/// A FIXED BUFFER, NOT A `String` (bd 2ge4): a slow handshake is when board 1's
/// heap is lowest (the router's mDNS storm), and a failed Rust allocation
/// aborts the firmware.
fn hs_waits_text() -> FixedStr<{ conn::HS_WAITS_TEXT_MAX }> {
    let w = *lock(&HS_WAITS);
    let mut out = FixedStr::new();
    // Cannot fail: `FixedStr` truncates, and the text is bounded to fit.
    let _ = w.write_text(&mut out);
    out
}

/// Free internal heap, as mbedtls allocates it (`esp_mem.c`: internal, 8-bit),
/// and the largest block of it.
fn tls_heap() -> (u32, u32) {
    let caps = sys::MALLOC_CAP_INTERNAL | sys::MALLOC_CAP_8BIT;
    // SAFETY: two IDF accessors taking integer capability flags and returning
    // integers by value; no Rust memory is touched.
    unsafe { (sys::heap_caps_get_free_size(caps) as u32, sys::heap_caps_get_largest_free_block(caps) as u32) }
}

/// The largest free internal block (the same caps mbedtls allocates with).
pub(crate) fn largest_block() -> u32 {
    tls_heap().1
}

/// Whether a TLS write can get its OUT buffer now (`conn::tls_write_fits`).
pub(crate) fn tls_write_fits() -> bool {
    conn::tls_write_fits(largest_block())
}

/// Note the free heap now as a moment of the handshake in progress.
fn note_hs_heap() {
    let (free, _) = tls_heap();
    lock(&HS_WAITS).note_free(free);
}

/// Whether the httpd task is inside a TLS handshake (`open_impl`), and
/// whether that handshake has moved any byte yet (the peer's ClientHello
/// begun): from then on its waits use [`conn::handshake_silence_us`].
/// Httpd task only.
static HANDSHAKING: AtomicBool = AtomicBool::new(false);
static HS_UNDERWAY: AtomicBool = AtomicBool::new(false);

/// The handshake in progress' clock (`conn::HandshakeClock`) and its mbedtls
/// context, which says which step it is at ([`hs_work`]). Httpd task only.
static HS_CLOCK: Mutex<HandshakeClock> = Mutex::new(HandshakeClock::start(0));
static HS_SSL: AtomicUsize = AtomicUsize::new(0);

/// Arm the transport callbacks for one esp-tls call bounded by `deadline`.
fn arm(deadline: i64) {
    *lock(&IO_DEADLINE) = deadline;
    IO_OUTCOME.store(OUT_NONE, Ordering::Relaxed);
    IO_WAITED_US.store(0, Ordering::Relaxed);
}

/// `open_fn`: the TLS handshake, bounded in total. Returning anything but
/// ESP_OK makes IDF close the socket.
///
/// SAFETY: called by IDF on the httpd task with a live server handle and the
/// freshly accepted descriptor. Delegates at once.
unsafe extern "C" fn conn_open(hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> sys::esp_err_t {
    open_impl(hd, fd)
}

fn open_impl(hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> sys::esp_err_t {
    let cfg = TLS_CFG.load(Ordering::Acquire) as *mut sys::esp_tls_cfg_server_t;
    if cfg.is_null() || fd < 0 {
        return sys::ESP_FAIL;
    }
    // Non-blocking as well, so nothing that reaches this socket other than
    // the callbacks above (which pass MSG_DONTWAIT anyway) can block the
    // worker on it.
    // SAFETY: integer arguments only, on a descriptor IDF just accepted.
    let set = unsafe {
        let fl = sys::fcntl(fd, sys::F_GETFL as i32, 0);
        fl >= 0 && sys::fcntl(fd, sys::F_SETFL as i32, fl | sys::O_NONBLOCK as i32) >= 0
    };
    if !set {
        return sys::ESP_FAIL;
    }
    // NO NAGLE (bd 5mue). mbedtls writes every handshake message as its own
    // record and httpd sends a response's head and body separately, and with
    // Nagle each small segment after the first waits for the ACK of the one
    // before. A modem-sleeping station hears that ACK only at a DTIM beacon,
    // so on board 1 each handshake paid about two extra round trips and each
    // response one more. Every write here is already a whole record, so there
    // is nothing for Nagle to coalesce.
    let one: core::ffi::c_int = 1;
    let (opt, opt_len) = (&one as *const core::ffi::c_int as *const core::ffi::c_void, core::mem::size_of_val(&one) as u32);
    let (level, name) = (sys::IPPROTO_TCP as i32, sys::TCP_NODELAY as i32);
    // SAFETY: `opt` points at `one`, which outlives the call, and `opt_len`
    // is its size; lwIP copies the value and retains nothing.
    let nodelay = unsafe { sys::lwip_setsockopt(fd, level, name, opt, opt_len) };
    if nodelay != 0 {
        crate::logw!("tls: fd {} kept Nagle (setsockopt failed)", fd);
    }
    // HEAP BEFORE ANY ALLOCATION (bd 2ge4). The session's context, its config
    // parse, the key exchange and the first request's record buffers come to
    // ~24 KB; started on less, the handshake took board 1's heap to 348 B and
    // the failure landed on the next allocation anywhere (Wi-Fi's, another
    // session's). Short of heap: shed one idle REST lane now, else refuse.
    *lock(&HS_WAITS) = conn::HsWaits::new();
    if !admit_new_session(hd, fd) {
        return sys::ESP_FAIL;
    }
    // SAFETY: no arguments; returns a fresh heap context or null.
    let tls = unsafe { sys::esp_tls_init() };
    if tls.is_null() {
        // Said, not silent: this is the heap, and the client only sees EOF.
        // SAFETY: an argument-free IDF accessor returning an integer.
        let free = unsafe { sys::esp_get_free_heap_size() };
        crate::logw!("tls: no memory for a session (fd {}, heap free {} B)", fd, free);
        return sys::ESP_ERR_NO_MEM;
    }
    // SAFETY: `cfg` is the leaked, never-freed server config; `tls` is ours
    // and unshared.
    let init = unsafe { sys::esp_tls_server_session_init(cfg, fd, tls) };
    // The mbedtls code of a failed handshake, for the refusal line: -0x7F00
    // (MBEDTLS_ERR_SSL_ALLOC_FAILED) is the heap running out mid-handshake.
    let mut hs_rc = init;
    let refused = if init != sys::ESP_OK {
        Some("session init failed")
    } else {
        // Our transport callbacks in place of esp-tls' blocking ones, before
        // the first byte is read. The context is the descriptor plus one.
        // SAFETY: `tls` was initialised above, so its mbedtls context exists;
        // both callbacks are `'static` fns and the context is an integer.
        let ssl = unsafe {
            let ssl = sys::esp_tls_get_ssl_context(tls) as *mut sys::mbedtls_ssl_context;
            sys::mbedtls_ssl_set_bio(
                ssl,
                (fd as usize + 1) as *mut core::ffi::c_void,
                Some(bio_send),
                Some(bio_recv),
                None,
            );
            ssl
        };
        HS_SSL.store(ssl as usize, Ordering::Relaxed);
        let hs_started = now_us();
        let clock = HandshakeClock::start(hs_started);
        *lock(&HS_CLOCK) = clock;
        note_hs_heap();
        arm(clock.deadline());
        // One call runs the whole handshake: the callbacks wait, so mbedtls
        // only ever stops at the end or on an error.
        HS_UNDERWAY.store(false, Ordering::Relaxed);
        HANDSHAKING.store(true, Ordering::Relaxed);
        // SAFETY: `tls` was initialised above and is used by this task only.
        let rc = unsafe { sys::esp_tls_server_session_continue_async(tls) };
        HANDSHAKING.store(false, Ordering::Relaxed);
        note_hs_heap();
        HS_SSL.store(0, Ordering::Relaxed);
        hs_rc = rc;
        let total = now_us() - hs_started;
        if total >= SLOW_HANDSHAKE_US {
            let waited = IO_WAITED_US.load(Ordering::Relaxed) as i64;
            let credited = lock(&HS_CLOCK).credited();
            crate::logw!(
                "tls: slow handshake (fd {}, rc {}, {} ms: {} ms waiting on the socket, {} ms our own work, {} ms of it credited; waits: {})",
                fd,
                rc,
                total / 1000,
                waited / 1000,
                (total - waited) / 1000,
                credited / 1000,
                hs_waits_text()
            );
        }
        match (rc, IO_OUTCOME.load(Ordering::Relaxed)) {
            (0, _) => None,
            // Silence ends a handshake wait only before the peer's first
            // byte (`conn::handshake_silence_us`): this peer never spoke.
            (_, OUT_SILENCE) => Some("client silent"),
            (_, OUT_EXPIRED) => Some("over budget"),
            (_, OUT_FAILED) => Some("socket closed"),
            _ => Some("handshake error"),
        }
    };
    // Unreachable while `max_open_sockets == MAX_SESSIONS`, because IDF never
    // opens more sessions than it has slots. Refused rather than assumed.
    let slot = match refused {
        Some(_) => None,
        None => {
            let mut conns = lock(&CONNS);
            let free = conns.iter().position(|c| c.is_none());
            if let Some(i) = free {
                let now = now_us();
                conns[i] = Some(Conn {
                    tls: tls as usize,
                    clock: IoClock::opened(now),
                    fd,
                    opened_us: now,
                    got_request: false,
                    stop_lane: false,
                    ws: WsLiveness::new(),
                });
            }
            free
        }
    };
    let Some(i) = slot else {
        // The silent case is the one the scenario client attributes
        // (tools/qemu_scenarios/httpc.py); keep the wording in step.
        // SAFETY: an argument-free IDF accessor returning an integer.
        let free = unsafe { sys::esp_get_free_heap_size() };
        // The free heap now is after mbedtls released most of the handshake;
        // the lowest seen while it ran is what says whether heap was why.
        let lowest = lock(&HS_WAITS).lowest_free().unwrap_or(free);
        crate::logw!(
            "tls: handshake refused: {} (fd {}, rc {}, heap free {} B, lowest {} B during the handshake)",
            refused.unwrap_or("no slot"),
            fd,
            hs_rc,
            free,
            lowest
        );
        // SAFETY: `tls` is ours, unshared, and not used again.
        unsafe { sys::esp_tls_server_session_delete(tls) };
        return sys::ESP_FAIL;
    };
    // SAFETY: `hd` and `fd` name the session IDF is opening; the context is an
    // integer it only hands back to us, and every callback is a `'static` fn.
    // From here IDF owns the cleanup: on any later close it calls `conn_free`.
    unsafe {
        sys::httpd_sess_set_transport_ctx(hd, fd, (i + 1) as *mut core::ffi::c_void, Some(conn_free));
        sys::httpd_sess_set_send_override(hd, fd, Some(conn_send));
        sys::httpd_sess_set_recv_override(hd, fd, Some(conn_recv));
        sys::httpd_sess_set_pending_override(hd, fd, Some(conn_pending));
    }
    sys::ESP_OK
}

/// `close_fn`: IDF is deleting the session on `fd` (bd q0ho).
///
/// IDF v5.5.4 CLOSES A REFUSED SESSION'S DESCRIPTOR TWICE. When `open_fn`
/// fails, `httpd_sess_new` deletes the session, whose delete closes the fd
/// (httpd_sess.c, `httpd_sess_delete`), and returns the error to
/// `httpd_accept_conn`, whose `exit:` path closes the same number again
/// (httpd_main.c). lwIP hands out the lowest free descriptor, so a socket
/// another task opened in between (the coach's, the update client's) was the
/// one the second close ended. With a `close_fn` set, IDF closes nothing
/// itself and leaves that to this function (its documented contract), so:
/// a session [`open_impl`] accepted has our transport context and is closed
/// here; one it refused has none, and is left to the accept path's close,
/// the only one it then gets.
///
/// SAFETY: called by IDF on the httpd task with a live server handle and the
/// session's descriptor, before its contexts are freed. Delegates at once.
unsafe extern "C" fn conn_close(hd: sys::httpd_handle_t, fd: core::ffi::c_int) {
    close_impl(hd, fd)
}

fn close_impl(hd: sys::httpd_handle_t, fd: core::ffi::c_int) {
    if slot_of(hd, fd).is_none() {
        return;
    }
    // SAFETY: an integer argument; the descriptor is this session's, which
    // IDF is deleting and never uses again.
    unsafe { sys::close(fd) };
}

/// The session's transport-context free function: IDF has closed the socket.
///
/// SAFETY: called by IDF on the httpd task with the context `open_impl` set,
/// once per session. Delegates at once.
unsafe extern "C" fn conn_free(ctx: *mut core::ffi::c_void) {
    free_impl(ctx as usize)
}

fn free_impl(ctx: usize) {
    if !(1..=MAX_SESSIONS).contains(&ctx) {
        return;
    }
    let Some(c) = lock(&CONNS)[ctx - 1].take() else {
        return;
    };
    if !c.got_request {
        crate::logw!(
            "http: fd {} closed before its first request ({} ms after the handshake)",
            c.fd,
            (now_us() - c.opened_us) / 1000
        );
    }
    let tls = c.tls;
    if tls != 0 {
        // SAFETY: the slot held the only copy of this context, and it has just
        // been taken out, so nothing can use it after this call.
        unsafe { sys::esp_tls_server_session_delete(tls as *mut sys::esp_tls_t) };
    }
}

/// Session recv override.
///
/// SAFETY: called by IDF on the httpd task; `buf` is valid for `len` bytes for
/// the call. Delegates at once.
unsafe extern "C" fn conn_recv(
    hd: sys::httpd_handle_t,
    fd: core::ffi::c_int,
    buf: *mut core::ffi::c_char,
    len: usize,
    _flags: core::ffi::c_int,
) -> core::ffi::c_int {
    io(hd, fd, Dir::Recv(buf as *mut core::ffi::c_void), len)
}

/// Session send override.
///
/// SAFETY: called by IDF on the httpd task; `buf` is valid for `len` bytes for
/// the call. Delegates at once.
unsafe extern "C" fn conn_send(
    hd: sys::httpd_handle_t,
    fd: core::ffi::c_int,
    buf: *const core::ffi::c_char,
    len: usize,
    _flags: core::ffi::c_int,
) -> core::ffi::c_int {
    io(hd, fd, Dir::Send(buf as *const core::ffi::c_void), len)
}

/// Session pending override: bytes mbedtls has decrypted but nobody has read.
///
/// SAFETY: called by IDF on the httpd task. Delegates at once.
unsafe extern "C" fn conn_pending(hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> core::ffi::c_int {
    pending_impl(hd, fd)
}

fn pending_impl(hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> core::ffi::c_int {
    let Some(tls) = slot_of(hd, fd).and_then(|i| lock(&CONNS)[i]).map(|c| c.tls) else {
        return sys::HTTPD_SOCK_ERR_FAIL;
    };
    // Shed for a new handshake (`release_tls`): its context is gone.
    if tls == 0 {
        return 0;
    }
    // SAFETY: `tls` is the live context of this session, used by this task only.
    let n = unsafe { sys::esp_tls_get_bytes_avail(tls as *mut sys::esp_tls_t) };
    n.clamp(i32::MIN as isize, i32::MAX as isize) as core::ffi::c_int
}

/// One recv or send on a TLS session, bounded by the session's phase.
///
/// A send is all or nothing: esp-tls writes record after record, and the
/// transport callbacks wait inside each, so a short count can only come with
/// the end of the session. That matters for `httpd_ws_send_frame_async`,
/// which takes any positive count as the whole frame.
fn io(hd: sys::httpd_handle_t, fd: core::ffi::c_int, dir: Dir, len: usize) -> core::ffi::c_int {
    let Some(i) = slot_of(hd, fd) else {
        crate::logw!("http: fd {} has no session slot; refusing its I/O", fd);
        return sys::HTTPD_SOCK_ERR_INVALID;
    };
    let (tls, deadline) = {
        let mut conns = lock(&CONNS);
        let Some(c) = conns[i].as_mut() else {
            return sys::HTTPD_SOCK_ERR_INVALID;
        };
        let way = match dir {
            Dir::Recv(_) => Io::Recv,
            Dir::Send(_) => Io::Send,
        };
        (c.tls as *mut sys::esp_tls_t, c.clock.enter(now_us(), way))
    };
    // Doomed: a phase on this session overran or went silent. Fail without
    // touching the socket, so our own processing gaps never buy a slow peer
    // more time, and so mbedtls is never re-entered after a stopped read.
    let Some(deadline) = deadline else {
        crate::logw!("http: fd {} refused an I/O: the session is doomed", fd);
        return sys::HTTPD_SOCK_ERR_FAIL;
    };
    arm(deadline);
    let began = now_us();
    // SAFETY: `tls` is this session's live context, used by this task only,
    // and the buffer is valid for `len` bytes for this call (IDF's contract on
    // the override).
    let rc = unsafe {
        match dir {
            Dir::Recv(p) => sys::esp_tls_conn_read(tls, p, len),
            Dir::Send(p) => sys::esp_tls_conn_write(tls, p, len),
        }
    };
    let outcome = IO_OUTCOME.load(Ordering::Relaxed);
    let raw_rc = rc;
    let stopped = rc == sys::ESP_TLS_ERR_SSL_WANT_READ as isize
        || rc == sys::ESP_TLS_ERR_SSL_WANT_WRITE as isize;
    let rc = match outcome {
        OUT_EXPIRED => {
            crate::logw!(
                "http: fd {} overran its {} ms phase; closing it",
                fd,
                conn::PHASE_BUDGET_US / 1000
            );
            sys::HTTPD_SOCK_ERR_FAIL
        }
        // The old per-recv timeout, unchanged: one second of nothing.
        OUT_SILENCE => sys::HTTPD_SOCK_ERR_TIMEOUT,
        OUT_FAILED => sys::HTTPD_SOCK_ERR_FAIL,
        // A short send with no outcome cannot happen (see above); refuse to
        // report one as success rather than trust that.
        _ if stopped || (matches!(dir, Dir::Send(_)) && rc >= 0 && (rc as usize) < len) => {
            sys::HTTPD_SOCK_ERR_FAIL
        }
        _ => rc.clamp(i32::MIN as isize, i32::MAX as isize) as core::ffi::c_int,
    };
    // Every failure says so (bd 5mue): the client sees only EOF, and on board
    // 1 a request answered by EOF before its status line logged nothing. The
    // overrun has its own line above.
    let why = match outcome {
        OUT_SILENCE => Some("silent"),
        OUT_FAILED => Some("socket failed"),
        OUT_NONE if rc == sys::HTTPD_SOCK_ERR_FAIL => Some("tls error"),
        _ => None,
    };
    if let Some(why) = why {
        crate::logw!(
            "http: fd {} {} failed: {} (tls rc {}, {} ms, {} B asked, largest block {} B)",
            fd,
            if matches!(dir, Dir::Recv(_)) { "recv" } else { "send" },
            why,
            raw_rc,
            (now_us() - began) / 1000,
            len,
            largest_block()
        );
    }
    let mut ws_closed_fd: Option<u16> = None;
    {
        let mut conns = lock(&CONNS);
        if let Some(c) = conns[i].as_mut() {
            if matches!(dir, Dir::Recv(_)) && rc > 0 {
                c.got_request = true;
            }
            let now = now_us();
            if outcome != OUT_NONE || rc == sys::HTTPD_SOCK_ERR_FAIL {
                c.clock.doom();
            }
            c.clock.exit(now);
            // On a /ws: bytes from the peer (a PONG or anything else it sent) are
            // the app being there; EOF or a doomed session is the app gone
            // (`conn::WS_HEARD_US`).
            if c.clock.doomed() || (matches!(dir, Dir::Recv(_)) && rc == 0) {
                if c.ws.is_open() {
                    ws_closed_fd = Some(c.fd.max(0) as u16);
                }
                c.ws.closed();
            } else if matches!(dir, Dir::Recv(_)) && rc > 0 {
                c.ws.heard(now);
            }
        }
    }
    if let Some(closed_fd) = ws_closed_fd {
        crate::log::record_flight(crate::log::FlightEvent::WsClose {
            reason: 2,
            fd: closed_fd,
        });
    }
    rc
}

/// Close the sessions [`conn::reap`] picks: idle keep-alive sessions that fill
/// the table or have sat for 30 s, and doomed ones. NEVER a WebSocket for
/// being idle.
///
/// RUNS ON THE HTTPD TASK, from `net::ws`'s once-a-second work item, so no
/// request is in progress on any session while it looks: the worker is here.
///
/// THE CLOSE IS A `shutdown`, NOT `httpd_sess_trigger_close`. The trigger
/// queues the session's table entry and deletes whatever occupies it when the
/// queue is drained. If the peer closes first and a new connection (Stop,
/// say) is accepted into the freed entry in the meantime, the queued close
/// kills the new one. A shutdown names the socket itself. IDF then finds it
/// readable at its next `select`, the recv fails, and IDF tears the session
/// down through its own path, `conn_free` included.
pub fn reap_idle(h: sys::httpd_handle_t) {
    #[cfg(feature = "qemu-test")]
    if REAP_TEST_PAUSED.load(Ordering::Relaxed) {
        return;
    }
    let mut fds = [0 as core::ffi::c_int; MAX_SESSIONS];
    let mut seen = [NO_SESSION; MAX_SESSIONS];
    let n = sessions(h, &mut fds, &mut seen);
    // HEAP, NOT THE TABLE, RUNS OUT FIRST (`conn::reap_capacity`): short of a
    // new session's worth of heap the table counts as full, so an idle REST lane
    // is shed to keep a new connection (Stop) admittable.
    // Measured with mbedtls's own caps (`esp_mem.c`: internal, 8-bit), and as
    // the largest block too: a record buffer is one allocation, and a
    // fragmented heap can show enough in total while failing it (codex).
    let (free, largest) = tls_heap();
    let capacity = conn::reap_capacity(MAX_SESSIONS, n, free, largest);
    let mask = conn::reap(&seen[..n], capacity);
    for (k, fd) in fds.iter().take(n).enumerate() {
        if mask & (1 << k) != 0 {
            if seen[k].websocket && !seen[k].doomed {
                crate::logi!(
                    "http: closing unanswering /ws fd {} ({} ms unheard, heap free {} B)",
                    fd,
                    seen[k].unheard_us / 1000,
                    free
                );
            } else {
                crate::logi!(
                    "http: closing idle session fd {} ({} ms idle, heap free {} B)",
                    fd,
                    seen[k].idle_us / 1000,
                    free
                );
            }
            shutdown(*fd);
        }
    }
}

const NO_SESSION: conn::Session =
    conn::Session { websocket: false, idle_us: 0, doomed: false, stop_lane: false, unheard_us: 0 };

/// The server's open sessions as the reaper and admission see them, into
/// `fds`/`seen`; returns how many. Httpd task only, between requests or in
/// `open_impl`, so no request is in progress on any of them.
fn sessions(
    h: sys::httpd_handle_t,
    fds: &mut [core::ffi::c_int; MAX_SESSIONS],
    seen: &mut [conn::Session; MAX_SESSIONS],
) -> usize {
    if h.is_null() {
        return 0;
    }
    let mut n: usize = MAX_SESSIONS;
    // SAFETY: `h` is the live server; `n` is in/out and IDF never writes more
    // descriptors than the capacity it is given, which is `fds`' length.
    let rc = unsafe { sys::httpd_get_client_list(h, &mut n, fds.as_mut_ptr()) };
    if rc != sys::ESP_OK || n > MAX_SESSIONS {
        return 0;
    }
    let now = now_us();
    for (k, fd) in fds.iter().take(n).enumerate() {
        // SAFETY: scalars only; IDF answers from its own session table.
        let kind = unsafe { sys::httpd_ws_get_fd_info(h, *fd) };
        let slot = slot_of(h, *fd);
        let conn = slot.and_then(|i| lock(&CONNS)[i]);
        let clock = conn.map(|c| c.clock);
        // A REQUEST MAY ALREADY BE WAITING. The reaper runs at the top of IDF's
        // loop pass, after its `select`, so a session whose next request has
        // just arrived is about to be served in this same pass, and its clock
        // still says "idle". Closing it would throw that request away.
        let waiting = slot.is_some_and(|_| pending_impl(h, *fd) > 0) || readable(*fd);
        seen[k] = conn::Session {
            websocket: kind == sys::httpd_ws_client_info_t_HTTPD_WS_CLIENT_WEBSOCKET,
            // A session with no clock of ours is unknown (the one being opened
            // included): never idle, so never reaped. Neither is one with a
            // request waiting.
            idle_us: if waiting { 0 } else { clock.map(|c| c.idle(now)).unwrap_or(0) },
            doomed: clock.is_some_and(|c| c.doomed()),
            stop_lane: conn.is_some_and(|c| c.stop_lane),
            // Bytes waiting are the peer speaking (a PONG not yet read): heard.
            // Every writable /ws is PINGed every push regardless of the data
            // budget (bd cuc5), so time-since-heard is accurate without a PING
            // counter.
            unheard_us: if waiting { 0 } else { conn.and_then(|c| c.ws.unheard(now)).unwrap_or(0) },
        };
    }
    n
}

/// Whether the new session on `fd` may start its handshake (bd 2ge4).
///
/// Short of the comfortable reserve (`conn::admit_handshake`), sessions are
/// shed for it first (`conn::shed_for_handshake`: doomed, or idle REST lanes
/// by idle time, never a live /ws or a stop lane), each one's TLS state freed
/// at once, lane after lane until the heap is back at the reserve (one freed
/// context returns only ~1.7-3.3 KB). Only if it
/// is still below the floor with nothing left to shed is the connection
/// refused, before anything is allocated: the client sees it close, instead
/// of a handshake that fails part-way after taking the heap Wi-Fi and the
/// other sessions needed.
fn admit_new_session(hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> bool {
    let (mut free, mut largest) = tls_heap();
    let mut band = conn::admit_handshake(free, largest);
    if band == conn::HandshakeHeap::Comfortable {
        return true;
    }
    let mut fds = [0 as core::ffi::c_int; MAX_SESSIONS];
    let mut seen = [NO_SESSION; MAX_SESSIONS];
    let n = sessions(hd, &mut fds, &mut seen);
    let mut taken = 0u32;
    let mut shed = 0usize;
    while let Some(k) = conn::shed_for_handshake(&seen[..n], taken) {
        taken |= 1 << k;
        let victim = fds[k];
        // Looked at again right before it goes (codex): a request (a Stop on
        // a pooled lane) that arrived since `sessions` polled it keeps it.
        let waiting = !seen[k].doomed && (pending_impl(hd, victim) > 0 || readable(victim));
        if victim == fd || waiting || !release_tls(hd, victim) {
            continue;
        }
        shutdown(victim);
        let before = free;
        (free, largest) = tls_heap();
        band = conn::admit_handshake(free, largest);
        shed += 1;
        crate::logi!(
            "tls: shed idle session fd {} to admit fd {} (heap free {} -> {} B)",
            victim,
            fd,
            before,
            free
        );
        // Toward the RESERVE, not just above the floor (bd t18x): admitted
        // at ~15.7 KB after one shed, a handshake and its request took the
        // QEMU heap to ~0 in 2 of 12 runs; the Stop's answer never left and
        // the apps' /ws died. Every run admitted at >= 17.3 KB survived.
        if band == conn::HandshakeHeap::Comfortable {
            break;
        }
    }
    if band != conn::HandshakeHeap::Short {
        return true;
    }
    crate::logw!(
        "tls: handshake refused: short of heap (fd {}, heap free {} B, largest block {} B, {} shed)",
        fd,
        free,
        largest,
        shed
    );
    false
}

/// Free the TLS state of the session on `fd` NOW and doom it, so its heap is
/// back before the caller's handshake (bd 2ge4). IDF still owns the socket:
/// the caller shuts it down, and every later call on the session fails on the
/// doom without touching the freed context ([`io`], [`pending_impl`]);
/// [`free_impl`] skips a context that is already gone. Httpd task only.
fn release_tls(hd: sys::httpd_handle_t, fd: core::ffi::c_int) -> bool {
    let Some(i) = slot_of(hd, fd) else {
        return false;
    };
    let (tls, ws_reaped_fd) = {
        let mut conns = lock(&CONNS);
        let Some(c) = conns[i].as_mut() else {
            return false;
        };
        c.clock.doom();
        let reaped_fd = c.ws.is_open().then(|| c.fd.max(0) as u16);
        c.ws.closed();
        (core::mem::replace(&mut c.tls, 0), reaped_fd)
    };
    if let Some(closed_fd) = ws_reaped_fd {
        crate::log::record_flight(crate::log::FlightEvent::WsClose {
            reason: 3,
            fd: closed_fd,
        });
    }
    if tls != 0 {
        // SAFETY: the slot held the only copy of this context and it has just
        // been zeroed, so nothing can reach it after this call; the session is
        // doomed, so no call of ours re-enters mbedtls on it.
        unsafe { sys::esp_tls_server_session_delete(tls as *mut sys::esp_tls_t) };
    }
    true
}

/// The request on `req` is a Stop or a Pause: its session is the app's stop
/// lane, which is never closed to make room (`conn::Session::stop_lane`), only
/// for age or doom. Httpd task only (a request handler).
pub(crate) fn mark_stop_lane(req: *mut sys::httpd_req_t) {
    // SAFETY: `req` is the live request IDF handed the handler; both reads are
    // scalars and nothing of ours is retained.
    let (hd, fd) = unsafe { ((*req).handle, sys::httpd_req_to_sockfd(req)) };
    if fd < 0 {
        return;
    }
    if let Some(i) = slot_of(hd, fd) {
        if let Some(c) = lock(&CONNS)[i].as_mut() {
            c.stop_lane = true;
        }
    }
}

/// Whether bytes (or a FIN, or an error) are waiting on `fd` right now.
fn readable(fd: core::ffi::c_int) -> bool {
    poll_now(fd, sys::POLLIN as i16)
}

/// Whether `fd` reports any of `events` (or an error) right now. Never waits.
fn poll_now(fd: core::ffi::c_int, events: i16) -> bool {
    let mut p = sys::pollfd { fd, events, revents: 0 };
    // SAFETY: `p` is a live exclusive borrow for the call; a zero timeout
    // makes this a non-blocking check.
    unsafe { sys::poll(&mut p, 1, 0) > 0 }
}

/// What a `/ws` push does with the session on `fd` now (bd wxcs, cuc5): poll
/// it for room (never wait) and let its `WsLiveness` decide given whether the
/// push as a whole still has `data_budget`. lwIP reports a TCP socket writable
/// only with at least `TCP_SNDLOWAT` (about half the send buffer) free. A
/// session with no slot of ours follows the same budget/writability rule.
/// Httpd task only.
pub(crate) fn ws_push_plan(
    hd: sys::httpd_handle_t,
    fd: core::ffi::c_int,
    data_budget: bool,
) -> conn::PushPlan {
    let writable = ws_writable(fd);
    let now = now_us();
    let mut plan = if !writable {
        conn::PushPlan::Skip
    } else if data_budget {
        conn::PushPlan::Send
    } else {
        conn::PushPlan::PingOnly
    };
    with_ws(hd, fd, |l| {
        let was = l.is_stuck();
        plan = l.push_plan(now, writable, data_budget);
        if l.is_stuck() && !was {
            crate::logi!("ws: fd {} cannot take a push; skipping it until it can", fd);
        }
    });
    plan
}

/// Whether `fd` has room for another record right now. Never waits.
pub(crate) fn ws_writable(fd: core::ffi::c_int) -> bool {
    poll_now(fd, sys::POLLOUT as i16)
}

/// A push to the `/ws` on `fd` finished; `slow` when it ran past the push
/// budget, which backs it off instead of closing it. Httpd task only.
pub(crate) fn ws_pushed(hd: sys::httpd_handle_t, fd: core::ffi::c_int, slow: bool) {
    let now = now_us();
    with_ws(hd, fd, |l| l.pushed(now, slow));
}

/// Whether the `/ws` on `fd` is still owed event `id` of `kind`. Httpd task.
pub(crate) fn ws_wants(hd: sys::httpd_handle_t, fd: core::ffi::c_int, kind: usize, id: u32) -> bool {
    let mut wants = false;
    with_ws(hd, fd, |l| wants = l.wants(kind, id));
    wants
}

/// Event `id` of `kind` went out to the `/ws` on `fd`. Httpd task only.
pub(crate) fn ws_delivered(hd: sys::httpd_handle_t, fd: core::ffi::c_int, kind: usize, id: u32) {
    with_ws(hd, fd, |l| l.delivered(kind, id));
}

/// Whether any open `/ws` is still owed event `id` of `kind`: whether a push
/// needs to render it at all. Reads only this module's own table.
pub(crate) fn ws_any_wants(kind: usize, id: u32) -> bool {
    lock(&CONNS).iter().flatten().any(|c| c.ws.is_open() && c.ws.wants(kind, id))
}

/// Shut a session's socket in both directions; IDF reaps the session itself.
pub(crate) fn shutdown(fd: core::ffi::c_int) {
    // SAFETY: integer arguments only. The descriptor is still owned by IDF's
    // session table, which closes it; this only ends the TCP connection.
    unsafe {
        sys::lwip_shutdown(fd, sys::SHUT_RDWR as i32);
    }
}

/// Start the HTTPS server and register the banner route.
///
/// `id` must be `'static`: the TLS config holds the PEM POINTERS and every
/// handshake parses them, long after this frame is gone.
///
/// Returns the handle so later slices can register more routes on the same
/// server rather than starting a second one.
pub fn start(id: &'static Identity) -> Result<sys::httpd_handle_t, sys::esp_err_t> {
    // The TLS side: what `esp_https_server`'s create_secure_context builds
    // (https_server.c:258), minus the copy. It copies the PEMs into the heap;
    // ours are already `'static`, so they are pointed at directly. Both
    // lengths INCLUDE the terminating NUL, as mbedtls' PEM parser requires.
    let mut tls: sys::esp_tls_cfg_server_t = zeroed();
    tls.__bindgen_anon_3.servercert_buf = id.cert().as_ptr();
    tls.__bindgen_anon_4.servercert_bytes = id.cert().len() as u32;
    tls.__bindgen_anon_5.serverkey_buf = id.key().as_ptr();
    tls.__bindgen_anon_6.serverkey_bytes = id.key().len() as u32;
    // Unused: `conn_open` runs its own bounded loop instead of
    // `esp_tls_server_session_create`, the only reader of this field.
    tls.tls_handshake_timeout_ms = 0;
    TLS_CFG.store(Box::leak(Box::new(tls)) as *mut _ as usize, Ordering::Release);

    // HTTPD_DEFAULT_CONFIG() — esp_http_server.h:53, with the overrides
    // HTTPD_SSL_CONFIG_DEFAULT() applies (stack 10240, sockets 4, ctrl port
    // 32769) and ours. Deviations marked.
    let mut cfg: sys::httpd_config_t = zeroed();
    cfg.task_priority = 5; // tskIDLE_PRIORITY + 5
    cfg.stack_size = HTTPD_STACK_BYTES as usize; // see the const's derivation
    cfg.core_id = i32::MAX; // tskNO_AFFINITY
    cfg.task_caps = (sys::MALLOC_CAP_INTERNAL | sys::MALLOC_CAP_8BIT) as u32;
    cfg.max_req_hdr_len = sys::CONFIG_HTTPD_MAX_REQ_HDR_LEN as usize;
    cfg.max_uri_len = sys::CONFIG_HTTPD_MAX_URI_LEN as usize;
    cfg.server_port = PORT; // DEVIATION: the mDNS-advertised port
    cfg.ctrl_port = 32769; // ESP_HTTPD_DEF_CTRL_PORT + 1, per the SSL default
    // DEVIATION from the SSL default's 4: two apps and one more client, plus
    // the slot the reaper keeps free (see the module header).
    cfg.max_open_sockets = MAX_SESSIONS as u16;
    // The route table. See [`MAX_URI_HANDLERS`] for the size and its cost;
    // every registration goes through [`register_uri`], which counts it, and
    // [`log_route_table`] reports the count once `main` has registered all.
    cfg.max_uri_handlers = MAX_URI_HANDLERS as u16;
    // DEVIATION from the IDF default's exact-match `httpd_uri_match_wildcard`
    // is REQUIRED, not a convenience: `/api/workouts/{id}` and
    // `/api/programs/history/{id}/load` carry the record id IN THE PATH, which
    // an exact matcher cannot express at all.
    //
    // It changes nothing for the routes already registered. The IDF matcher
    // only relaxes templates that END in `*` or `?`; every other template is
    // still compared for exact equality including length, so `/api/status`
    // cannot start answering `/api/statusXYZ`. Handlers are walked in
    // REGISTRATION ORDER and the first match wins, which is why each module's
    // table lists its exact routes before its wildcards.
    cfg.uri_match_fn = Some(sys::httpd_uri_match_wildcard);
    cfg.max_resp_headers = 8;
    cfg.backlog_conn = 5;
    // DEVIATION from the SSL default's `true`: purging the least-recently-used
    // socket to admit a new one would evict the app's own status WebSocket,
    // which is exactly the bug the C++ tier shipped. Refuse instead, and let
    // `reap_idle` free a slot from an idle session that is not a WebSocket.
    cfg.lru_purge_enable = false;
    // INERT on a TLS session, and set only so the fields say what the bound
    // is. IDF applies these as SO_RCVTIMEO/SO_SNDTIMEO, but `conn_open` makes
    // every session non-blocking before any I/O, so no call blocks on them.
    // The one second of silence they used to enforce is
    // `reqbudget::conn::SILENCE_US` now, checked in `wait`.
    cfg.recv_wait_timeout = 1;
    cfg.send_wait_timeout = 1;
    // DEVIATION: TCP keepalive on, so a half-open peer is reaped. See the
    // constants.
    cfg.keep_alive_enable = true;
    cfg.keep_alive_idle = KEEPALIVE_IDLE_S;
    cfg.keep_alive_interval = KEEPALIVE_INTERVAL_S;
    cfg.keep_alive_count = KEEPALIVE_COUNT;
    // The TLS handshake, and every recv/send/pending after it, through ours.
    cfg.open_fn = Some(conn_open);
    // Ours so a refused session's descriptor is closed ONCE (bd q0ho).
    cfg.close_fn = Some(conn_close);

    let mut handle: sys::httpd_handle_t = core::ptr::null_mut();
    // SAFETY: `cfg` is read for the call (IDF copies it into the server) and
    // `handle` is written exactly once on success.
    let err = unsafe { sys::httpd_start(&mut handle, &cfg) };
    if err != sys::ESP_OK {
        return Err(err);
    }

    let uri = sys::httpd_uri_t {
        uri: c"/".as_ptr(),
        method: sys::http_method_HTTP_GET,
        handler: Some(banner_handler),
        user_ctx: core::ptr::null_mut(),
        is_websocket: false,
        handle_ws_control_frames: false,
        supported_subprotocol: core::ptr::null(),
    };
    let err = register_uri(handle, &uri);
    if err != sys::ESP_OK {
        return Err(err);
    }

    let ws = sys::httpd_uri_t {
        uri: c"/ws".as_ptr(),
        method: sys::http_method_HTTP_GET,
        handler: Some(ws_handler),
        user_ctx: core::ptr::null_mut(),
        is_websocket: true,
        // Control frames come to `ws_handler`, which answers PING and CLOSE
        // (see `ws_reply` for why IDF cannot be left to do it). The C++
        // attempt took them and then answered neither; the scenarios pin both
        // (test_ws_liveness `close`, wsc's PING round trip).
        handle_ws_control_frames: true,
        supported_subprotocol: core::ptr::null(),
    };
    let err = register_uri(handle, &ws);
    if err != sys::ESP_OK {
        return Err(err);
    }
    Ok(handle)
}

/// Slots in the server's URI handler table (`httpd_config_t::max_uri_handlers`).
///
/// SIZED FOR THE PLAN, NOT FOR TODAY. 44 handlers are registered now: 2 here
/// (banner, `/ws`) + 3 control + 11 program (incl. `/api/reset`) + 8 record
/// + 11 profile + 4 hrm + 5 coach. The Pi-parity work still adds 13-14
/// (debug 4, coach/voice 4, gpx 1, ota/backup 3, session 1, avatar GET 0-1),
/// which is 57-58 and would have overflowed the previous 56 with whichever
/// module registered last. 72 leaves 14-15 spare after all of it.
///
/// WHY OVERFLOW MATTERS. Registration fails with `ESP_ERR_HTTPD_HANDLERS_FULL`
/// the moment the table is full, IDF logs `no slots left`, and every route
/// that did fit keeps working: the coach tier's routes once could not register
/// at all against a 40-slot table, and the device looked healthy while
/// `POST /api/chat` answered `404 Nothing matches the given URI`.
/// `tools/qemu_scenarios/test_route_table.py` now fails on exactly that.
///
/// WHAT IT COSTS, read from IDF v5.5 `httpd_main.c:429`: the table is ONE
/// `calloc(max_uri_handlers, sizeof(httpd_uri_t *))`, made once in
/// `httpd_start`, so a slot is one 4-byte pointer of internal heap. 56 -> 72 is
/// 64 bytes, once. A handler's own descriptor and URI copy are allocated when
/// it REGISTERS, not per slot, and the lookup (`httpd_find_uri_handler`) stops
/// at the first empty slot, so spare slots cost no request time.
pub const MAX_URI_HANDLERS: usize = 72;

/// Handlers accepted so far. Only `main`'s single-threaded boot path
/// registers, so a relaxed counter is exact.
static REGISTERED: AtomicUsize = AtomicUsize::new(0);

/// Register one handler, counting it. EVERY route in the firmware goes through
/// here, so the boot log's count ([`log_route_table`]) is the real number and a
/// refused registration names its route.
pub(crate) fn register_uri(handle: sys::httpd_handle_t, uri: &sys::httpd_uri_t) -> sys::esp_err_t {
    // SAFETY: `handle` is a live server returned by `httpd_start`; `uri` is
    // read for the call and IDF copies the descriptor and the URI string it
    // retains. Every handler passed in is a `'static` fn and every
    // `user_ctx` is a plain integer, so nothing borrowed outlives the call.
    let err = unsafe { sys::httpd_register_uri_handler(handle, uri) };
    if err == sys::ESP_OK {
        REGISTERED.fetch_add(1, Ordering::Relaxed);
    } else {
        // SAFETY: every `uri.uri` in this firmware is a `'static` C string
        // literal (`c"..."`), NUL-terminated and never freed.
        let path = unsafe { core::ffi::CStr::from_ptr(uri.uri) };
        crate::logw!(
            "http: route {} not registered (err {})",
            path.to_str().unwrap_or("?"),
            err
        );
    }
    err
}

/// Log how full the route table is. `main` calls it once, after the last
/// module has registered. EXACT FORMAT: test_route_table.py parses it.
pub fn log_route_table() {
    crate::logi!(
        "http: {} uri handlers registered, table holds {}",
        REGISTERED.load(Ordering::Relaxed),
        MAX_URI_HANDLERS
    );
}

pub const fn port() -> u16 {
    PORT
}
