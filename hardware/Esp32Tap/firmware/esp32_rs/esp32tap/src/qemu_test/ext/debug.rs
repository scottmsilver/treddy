//! Debug-surface verbs (WP-D). Test image only.
//!
//!  * `QT log_mark <n>` — log `qt-mark <n>` through the firmware logger, so
//!    it lands on UART0 and in the LogJson ring like any firmware line (the
//!    BLE-only image's stand-in for the marker `/api/device-log` once put
//!    there).
//!  * `QT spam <ms>` — for `ms` of guest time (at most 7 s) the shim prints
//!    `QTSPAM` lines without pause, so that another task's log line (the
//!    executor's 5 s `heartbeat uptime=` line) lands while it prints (bd
//!    dwbn: a line must never land inside another). Answers
//!    `QTOK spam lines=<n>`. It spawns nothing: `main::spawn_pinned` is the
//!    only spawn path (check_wdt_chain).

use crate::qt;

const SPAM_TEXT: &str = "abcdefghijklmnopqrstuvwxyz0123456789-abcdefghijklmnopqrstuvwxyz0123456789-end";

pub fn dispatch(verb: &str, args: &str) -> bool {
    match verb {
        "log_mark" => log_mark(args),
        "spam" => spam(args),
        _ => return false,
    }
    true
}

#[inline(never)]
fn log_mark(args: &str) {
    match args.trim().parse::<u32>() {
        Ok(n) => {
            crate::logi!("qt-mark {}", n);
            qt!("QTOK log_mark n={}", n);
        }
        Err(_) => qt!("QTERR log_mark_args"),
    }
}

#[inline(never)]
fn spam(args: &str) {
    let ms = match args.trim().parse::<u32>() {
        Ok(ms) if (1..=7_000).contains(&ms) => ms,
        _ => {
            qt!("QTERR spam bad_ms");
            return;
        }
    };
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
