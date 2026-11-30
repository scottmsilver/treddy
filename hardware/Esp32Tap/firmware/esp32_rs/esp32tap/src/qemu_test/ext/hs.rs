//! The TLS handshake's own work (bd 5mue).
//!
//! * `QT hs_work <ms>`: the next handshake spends <ms> on our side before its
//!   first write (`net::http::HS_TEST_WORK_MS`), standing in for board 1's
//!   ECC, which QEMU runs far faster.
//! * `QT reap off|on`: pause or resume the once-a-second session reaper
//!   (`net::http::REAP_TEST_PAUSED`, bd 2ge4), so admission's own shedding
//!   short of heap is what a scenario sees.
//! * `QT fdsteal arm` / `QT fdsteal check`: stand in for another task opening
//!   a socket the moment the server drops a session (bd q0ho). Armed, the
//!   next `HTTP_SERVER_EVENT_DISCONNECTED` opens a UDP socket from the event
//!   task, which runs above the httpd task, so it takes the lowest free
//!   descriptor: the one the server has just closed. `check` says whether
//!   that socket is still open, then closes it. A server that closes the same
//!   descriptor twice closes this socket instead.

use crate::qt;
use esp_idf_sys as sys;
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};

/// `QT fdsteal`: armed for the next disconnect; the dropped session's
/// descriptor and the socket opened in its place (-1: none yet).
static STEAL_ARMED: AtomicBool = AtomicBool::new(false);
static STEAL_REGISTERED: AtomicBool = AtomicBool::new(false);
static STEAL_DROPPED_FD: AtomicI32 = AtomicI32::new(-1);
static STEAL_FD: AtomicI32 = AtomicI32::new(-1);

/// The `HTTP_SERVER_EVENT_DISCONNECTED` handler (event task).
///
/// SAFETY: called by the default event loop with the event's data, which for
/// this event is a pointer to the dropped session's `int` descriptor, valid
/// for the call; nothing is retained.
unsafe extern "C" fn on_disconnected(
    _arg: *mut core::ffi::c_void,
    _base: sys::esp_event_base_t,
    _id: i32,
    data: *mut core::ffi::c_void,
) {
    if !STEAL_ARMED.swap(false, Ordering::AcqRel) {
        return;
    }
    let dropped = if data.is_null() { -1 } else { *(data as *const core::ffi::c_int) };
    STEAL_DROPPED_FD.store(dropped, Ordering::Release);
    let fd = sys::lwip_socket(sys::AF_INET as i32, sys::SOCK_DGRAM as i32, 0);
    STEAL_FD.store(fd, Ordering::Release);
}

fn fdsteal(args: &str) {
    match args.trim() {
        "arm" => {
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
            STEAL_FD.store(-1, Ordering::Release);
            STEAL_DROPPED_FD.store(-1, Ordering::Release);
            STEAL_ARMED.store(true, Ordering::Release);
            qt!("QTOK fdsteal armed");
        }
        "check" => {
            let fd = STEAL_FD.swap(-1, Ordering::AcqRel);
            let dropped = STEAL_DROPPED_FD.load(Ordering::Acquire);
            // SAFETY: integer arguments only; F_GETFL on a closed descriptor
            // fails with EBADF and touches nothing.
            let alive = fd >= 0 && unsafe { sys::lwip_fcntl(fd, sys::F_GETFL as i32, 0) } >= 0;
            if alive {
                // SAFETY: the socket this verb opened and still owns.
                unsafe { sys::lwip_close(fd) };
            }
            qt!("QTOK fdsteal dropped={} stolen={} alive={}", dropped, fd, alive as u8);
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
        _ => false,
    }
}
