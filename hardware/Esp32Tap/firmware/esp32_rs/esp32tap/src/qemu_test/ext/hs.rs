//! The TLS handshake's own work (bd 5mue).
//!
//! * `QT hs_work <ms>`: the next handshake spends <ms> on our side before its
//!   first write (`net::http::HS_TEST_WORK_MS`), standing in for board 1's
//!   ECC, which QEMU runs far faster.
//! * `QT reap off|on`: pause or resume the once-a-second session reaper
//!   (`net::http::REAP_TEST_PAUSED`, bd 2ge4), so admission's own shedding
//!   short of heap is what a scenario sees.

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
