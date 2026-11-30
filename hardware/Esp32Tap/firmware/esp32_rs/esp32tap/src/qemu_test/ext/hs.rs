//! The TLS handshake's own work (bd 5mue).
//!
//! * `QT hs_work <ms>`: the next handshake spends <ms> on our side before its
//!   first write (`net::http::HS_TEST_WORK_MS`), standing in for board 1's
//!   ECC, which QEMU runs far faster.
//! * `QT reap off|on`: pause or resume the once-a-second session reaper
//!   (`net::http::REAP_TEST_PAUSED`, bd 2ge4), so admission's own shedding
//!   short of heap is what a scenario sees.
//! * `QT spam <ms>`: print numbered fixed-text lines from the shim task for
//!   <ms> (at most 3000), then `QTOK spam lines=N`, so a scenario can check
//!   no other task's log line ever lands inside one (bd dwbn).
//! * `QT fdsteal arm` / `QT fdsteal check`: stand in for another task opening
//!   a socket the moment the server drops a session (bd q0ho). Armed, the
//!   next `HTTP_SERVER_EVENT_DISCONNECTED` opens a UDP socket from the event
//!   task, which runs above the httpd task, so it takes the lowest free
//!   descriptor: the one the server has just closed. `check` says whether
//!   that socket is still open, then closes it. A server that closes the same
//!   descriptor twice closes this socket instead.
//! * `QT ws_slow <ms> <pushes>`: each of the next <pushes> `/ws` pushes spends
//!   <ms> on every socket before its first write (`net::ws::WS_TEST_SLOW`),
//!   standing in for board 1's slow-ACKing link, where a push that went out
//!   took 0.5-0.7 s (bd wxcs). QEMU's slirp buffers megabytes, so a client
//!   that stops reading never makes the device's own send slow.

use crate::qt;
use esp_idf_sys as sys;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU32, AtomicU8, Ordering};

/// What every `QT spam` line carries after its number: long, so a line from
/// another task has a wide window to land inside it.
const SPAM_TEXT: &str = "abcdefghijklmnopqrstuvwxyz0123456789-abcdefghijklmnopqrstuvwxyz0123456789-end";

/// `QT fdsteal`: armed for the next disconnect; the dropped session's
/// descriptor, whether it was still open when the event ran, and the probe
/// socket opened in its place with the local port that identifies it (-1 /
/// 0: none yet).
/// Probe state: idle, armed, or taken (the handler has run or is running,
/// and the result is not yet collected). `arm` only from idle.
static STEAL_STATE: AtomicU8 = AtomicU8::new(STEAL_IDLE);
const STEAL_IDLE: u8 = 0;
const STEAL_ARMED: u8 = 1;
const STEAL_TAKEN: u8 = 2;
static STEAL_REGISTERED: AtomicBool = AtomicBool::new(false);
static STEAL_DROPPED_FD: AtomicI32 = AtomicI32::new(-1);
static STEAL_DROPPED_OPEN: AtomicBool = AtomicBool::new(false);
static STEAL_FD: AtomicI32 = AtomicI32::new(-1);
static STEAL_PORT: AtomicU32 = AtomicU32::new(0);

/// Whether `fd` is open (F_GETFL fails with EBADF on a closed descriptor).
fn is_open(fd: i32) -> bool {
    // SAFETY: integer arguments only; touches no memory of ours.
    fd >= 0 && unsafe { sys::lwip_fcntl(fd, sys::F_GETFL as i32, 0) } >= 0
}

/// The local port `fd` is bound to, 0 if none or not a socket.
fn local_port(fd: i32) -> u32 {
    // SAFETY: `a` is a live exclusive POD the call fills, `len` its size;
    // all-zero is a valid `sockaddr_in`.
    unsafe {
        let mut a: sys::sockaddr_in = core::mem::zeroed();
        let mut len = core::mem::size_of::<sys::sockaddr_in>() as sys::socklen_t;
        if sys::lwip_getsockname(fd, &mut a as *mut _ as *mut sys::sockaddr, &mut len) != 0 {
            return 0;
        }
        u16::from_be(a.sin_port) as u32
    }
}

/// The `HTTP_SERVER_EVENT_DISCONNECTED` handler (event task).
///
/// SAFETY: called by the default event loop with the event's data, which for
/// this event is a copy of the dropped session's `int` descriptor, valid for
/// the call; nothing is retained.
unsafe extern "C" fn on_disconnected(
    _arg: *mut core::ffi::c_void,
    _base: sys::esp_event_base_t,
    _id: i32,
    data: *mut core::ffi::c_void,
) {
    if STEAL_STATE
        .compare_exchange(STEAL_ARMED, STEAL_TAKEN, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    let dropped = if data.is_null() { -1 } else { *(data as *const core::ffi::c_int) };
    STEAL_DROPPED_FD.store(dropped, Ordering::Release);
    STEAL_DROPPED_OPEN.store(is_open(dropped), Ordering::Release);
    let fd = sys::lwip_socket(sys::AF_INET as i32, sys::SOCK_DGRAM as i32, 0);
    // Bound to an ephemeral port: the identity `check` verifies, so it never
    // mistakes (or closes) another socket that reused the number.
    let mut a: sys::sockaddr_in = core::mem::zeroed();
    a.sin_len = core::mem::size_of::<sys::sockaddr_in>() as u8;
    a.sin_family = sys::AF_INET as sys::sa_family_t;
    let bound = fd >= 0
        && sys::lwip_bind(fd, &a as *const _ as *const sys::sockaddr, core::mem::size_of::<sys::sockaddr_in>() as sys::socklen_t) == 0;
    // Port 0: the bind failed, which is what the double close looks like
    // when it lands between `socket` and `bind`. Recorded, never closed here
    // (the descriptor may already be someone else's); `check` reports it
    // as not alive and leaves it alone.
    let port = if bound { local_port(fd) } else { 0 };
    STEAL_PORT.store(port, Ordering::Release);
    STEAL_FD.store(fd, Ordering::Release);
}

fn fdsteal(args: &str) {
    match args.trim() {
        "arm" => {
            // One probe at a time, from arm to check: re-arming over an
            // outstanding one would leak it.
            if STEAL_STATE.load(Ordering::Acquire) != STEAL_IDLE {
                qt!("QTERR fdsteal outstanding");
                return;
            }
            if !STEAL_REGISTERED.swap(true, Ordering::AcqRel) {
                // SAFETY: registers a `'static` handler on the default loop
                // (created by `net` before the server); the base is IDF's
                // static, the argument null.
                let rc = unsafe {
                    sys::esp_event_handler_register(
                        sys::ESP_HTTP_SERVER_EVENT,
                        sys::esp_http_server_event_id_t_HTTP_SERVER_EVENT_DISCONNECTED as i32,
                        Some(on_disconnected),
                        core::ptr::null_mut(),
                    )
                };
                if rc != sys::ESP_OK {
                    STEAL_REGISTERED.store(false, Ordering::Release);
                    qt!("QTERR fdsteal register rc={}", rc);
                    return;
                }
            }
            STEAL_DROPPED_FD.store(-1, Ordering::Release);
            STEAL_DROPPED_OPEN.store(false, Ordering::Release);
            STEAL_PORT.store(0, Ordering::Release);
            STEAL_STATE.store(STEAL_ARMED, Ordering::Release);
            qt!("QTOK fdsteal armed");
        }
        "check" => {
            if STEAL_STATE.load(Ordering::Acquire) != STEAL_TAKEN {
                qt!("QTERR fdsteal not_taken");
                return;
            }
            let fd = STEAL_FD.swap(-1, Ordering::AcqRel);
            let port = STEAL_PORT.load(Ordering::Acquire);
            let dropped = STEAL_DROPPED_FD.load(Ordering::Acquire);
            let open_at_event = STEAL_DROPPED_OPEN.load(Ordering::Acquire);
            // Alive = the descriptor is open AND is still the probe (same
            // bound port), so a socket that reused the number is neither
            // counted nor closed.
            let alive = port != 0 && is_open(fd) && local_port(fd) == port;
            if alive {
                // SAFETY: the probe socket this verb opened and still owns.
                unsafe { sys::lwip_close(fd) };
            }
            STEAL_STATE.store(STEAL_IDLE, Ordering::Release);
            qt!(
                "QTOK fdsteal dropped={} open_at_event={} stolen={} port={} alive={}",
                dropped,
                open_at_event as u8,
                fd,
                port,
                alive as u8
            );
        }
        _ => qt!("QTERR fdsteal usage=arm|check"),
    }
}

pub fn dispatch(verb: &str, args: &str) -> bool {
    match verb {
        "hs_work" => {
            match args.trim().parse::<u32>() {
                Ok(ms) if ms <= 5_000 => {
                    crate::net::http::HS_TEST_WORK_MS.store(ms, Ordering::Relaxed);
                    qt!("QTOK hs_work ms={}", ms);
                }
                _ => qt!("QTERR hs_work bad_ms"),
            }
            true
        }
        "spam" => {
            match args.trim().parse::<u32>() {
                Ok(ms) if ms <= 3_000 => {
                    let t0 = crate::CTX.clock.now().get();
                    let mut n: u32 = 0;
                    while crate::CTX.clock.now().get() - t0 < ms as i64 * 1000 {
                        qt!("QTSPAM {} {}", n, SPAM_TEXT);
                        n += 1;
                        // The shim task is WDT-subscribed and spams for seconds.
                        crate::hal::wdt::feed();
                    }
                    qt!("QTOK spam lines={}", n);
                }
                _ => qt!("QTERR spam bad_ms"),
            }
            true
        }
        "fdsteal" => {
            fdsteal(args);
            true
        }
        "reap" => {
            match args.trim() {
                "off" => crate::net::http::REAP_TEST_PAUSED.store(true, Ordering::Relaxed),
                "on" => crate::net::http::REAP_TEST_PAUSED.store(false, Ordering::Relaxed),
                _ => {
                    qt!("QTERR reap usage=off|on");
                    return true;
                }
            }
            qt!("QTOK reap {}", args.trim());
            true
        }
        "ws_slow" => {
            let mut it = args.split_whitespace().map(|a| a.parse::<u32>());
            match (it.next(), it.next()) {
                (Some(Ok(ms)), Some(Ok(n))) if ms <= 5_000 && n <= 1_000 => {
                    *crate::context::lock(&crate::net::ws::WS_TEST_SLOW) = (ms, n);
                    qt!("QTOK ws_slow ms={} pushes={}", ms, n);
                }
                _ => qt!("QTERR ws_slow bad_args"),
            }
            true
        }
        _ => false,
    }
}
