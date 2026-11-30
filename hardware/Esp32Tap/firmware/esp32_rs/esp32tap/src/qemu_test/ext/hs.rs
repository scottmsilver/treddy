//! The TLS handshake's own work (bd 5mue).
//!
//! * `QT hs_work <ms>`: the next handshake spends <ms> on our side before its
//!   first write (`net::http::HS_TEST_WORK_MS`), standing in for board 1's
//!   ECC, which QEMU runs far faster.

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
        _ => false,
    }
}
