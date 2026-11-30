//! The TLS handshake's own work (bd 5mue).
//!
//! * `QT hs_work <ms>`: the next handshake spends <ms> on our side before its
//!   first write (`net::http::HS_TEST_WORK_MS`), standing in for board 1's
//!   ECC, which QEMU runs far faster.
//! * `QT ws_slow <ms> <pushes>`: each of the next <pushes> `/ws` pushes spends
//!   <ms> on every socket before its first write (`net::ws::WS_TEST_SLOW`),
//!   standing in for board 1's slow-ACKing link, where a push that went out
//!   took 0.5-0.7 s (bd wxcs). QEMU's slirp buffers megabytes, so a client
//!   that stops reading never makes the device's own send slow.

use crate::qt;
use std::sync::atomic::Ordering;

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
