//! BLE strap and peer verbs (WP-G). Test image only.
//!
//! QEMU has no radio, so the HRM central never runs here. What these verbs
//! reach is the RADIO-FREE half of it, through the same functions the radio
//! path calls, so the pieces that carry the behaviour are exercised for real:
//!
//!  * `QT hrm_scan_begin` / `QT hrm_scan <addr> <rssi> <hr|nohr> [name]` /
//!    `QT hrm_scan_done` — a scan, packet by packet, into `hr::on_scan_result`
//!    (what `central::on_advert` calls) and `hr::set_scanning` (what the scan
//!    start and DISC_COMPLETE call). `hr` is the `/api/hrm` and `scan_result`
//!    frame source.
//!  * `QT hrm_cmd` — takes the pending `/api/hrm/*` command and runs
//!    `central::note_command`, the half of `central::tick` that remembers and
//!    PERSISTS the user's choice. The radio half (connect, scan) is not run.
//!  * `QT hrm_state` — what is remembered and what flash holds.
//!  * `QT ble_data` — the Treadmill Data value a peer would be notified.
//!
//! Each is out of line (`#[inline(never)]`): inlining shim bodies into the
//! dispatcher has tripped an xtensa LLVM assembly failure before (see
//! `shim_task::ble_cp`).

#[cfg(feature = "ble")]
use crate::qt;
#[cfg(feature = "ble")]
use ble_core::peer::Addr;

/// Handle a WP-G verb. Returns whether `verb` is one of ours.
pub fn dispatch(verb: &str, args: &str) -> bool {
    #[cfg(feature = "ble")]
    {
        match verb {
            "hrm_scan_begin" => hrm_scan_begin(),
            "hrm_scan" => hrm_scan(args),
            "hrm_scan_done" => hrm_scan_done(),
            "hrm_cmd" => hrm_cmd(),
            "hrm_state" => hrm_state(),
            "ble_data" => ble_data(),
            "ble_adv_sim" => ble_adv_sim(args),
            "ble_adv_start" => ble_adv_start(),
            "ble_adv_state" => ble_adv_state(),
            "ble_beacon" => ble_beacon(),
            _ => return false,
        }
        true
    }
    #[cfg(not(feature = "ble"))]
    {
        let _ = (verb, args);
        false
    }
}

#[cfg(feature = "ble")]
#[inline(never)]
fn hrm_scan_begin() {
    crate::hr::set_scanning(true);
    qt!("QTOK hrm_scan_begin ok");
}

#[cfg(feature = "ble")]
#[inline(never)]
fn hrm_scan_done() {
    crate::hr::set_scanning(false);
    qt!("QTOK hrm_scan_done ok");
}

/// `QT hrm_scan AA:BB:CC:DD:EE:FF <rssi> <hr|nohr> [name...]`
#[cfg(feature = "ble")]
#[inline(never)]
fn hrm_scan(args: &str) {
    let mut it = args.splitn(4, ' ');
    let (Some(a), Some(r), Some(f)) = (it.next(), it.next(), it.next()) else {
        qt!("QTERR hrm_scan_args");
        return;
    };
    let name = it.next().unwrap_or("");
    let (Some(val), Ok(rssi)) = (Addr::parse(a.as_bytes()), r.parse::<i8>()) else {
        qt!("QTERR hrm_scan_args");
        return;
    };
    let offers = match f {
        "hr" => true,
        "nohr" => false,
        _ => {
            qt!("QTERR hrm_scan_args");
            return;
        }
    };
    // Address type 1 (random), the common case for a strap.
    crate::hr::on_scan_result(Addr::new(val, 1), name.as_bytes(), rssi, offers);
    qt!("QTOK hrm_scan ok");
}

#[cfg(feature = "ble")]
#[inline(never)]
fn hrm_cmd() {
    match crate::hr::take() {
        Some(cmd) => {
            crate::ble::central::note_command(&cmd);
            let kind = match cmd {
                crate::hr::Command::Connect(_) => "select",
                crate::hr::Command::Forget => "forget",
                crate::hr::Command::Scan => "scan",
            };
            qt!("QTOK hrm_cmd {}", kind);
        }
        None => qt!("QTOK hrm_cmd none"),
    }
}

#[cfg(feature = "ble")]
fn addr_text(a: Addr, out: &mut [u8; ble_core::peer::ADDR_TEXT_LEN]) -> &str {
    let n = a.text(out);
    if n == 0 {
        "-"
    } else {
        core::str::from_utf8(&out[..n]).unwrap_or("-")
    }
}

#[cfg(feature = "ble")]
#[inline(never)]
fn hrm_state() {
    let (saved, persisted) = crate::hr::with(|s| (s.saved, s.persisted));
    let (mut a, mut b) = ([0u8; ble_core::peer::ADDR_TEXT_LEN], [0u8; ble_core::peer::ADDR_TEXT_LEN]);
    qt!(
        "QTOK hrm_state saved={} persisted={}",
        addr_text(saved, &mut a),
        addr_text(persisted.unwrap_or(Addr::NONE), &mut b)
    );
}

/// `QT ble_data` -> `QTOK ble_data speed=<km/h x100> incline=<tenths>`.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_data() {
    let d = crate::ble::ftms::treadmill_data();
    let speed = u16::from_le_bytes([d[2], d[3]]);
    let incline = i16::from_le_bytes([d[7], d[8]]);
    qt!("QTOK ble_data speed={} incline={}", speed, incline);
}

/// `QT ble_adv_sim <fail_count> <rc> [keep]` — simulate `fail_count` failed
/// FTMS advertising starts returning `rc` (e.g. 519 = HCI 0x07, 2 = EALREADY),
/// then success. Pass `keep` to preserve pending retry state.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_adv_sim(args: &str) {
    let mut it = args.split_whitespace();
    let (Some(n), Some(rc)) = (it.next().and_then(|s| s.parse::<u32>().ok()), it.next().and_then(|s| s.parse::<i32>().ok())) else {
        qt!("QTERR ble_adv_sim_args");
        return;
    };
    let keep = match it.next() {
        None => false,
        Some("keep") => true,
        Some(_) => {
            qt!("QTERR ble_adv_sim_args");
            return;
        }
    };
    crate::ble::ftms::test_adv_sim(n, rc, keep);
    qt!("QTOK ble_adv_sim fail_count={} rc={} keep={}", n, rc, u8::from(keep));
}

/// `QT ble_adv_start` — invoke `ble::ftms::start_advertising()` and report state.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_adv_start() {
    crate::ble::ftms::start_advertising();
    let (attempts, ok, pending, failures) = crate::ble::ftms::test_adv_state();
    qt!(
        "QTOK ble_adv_start attempts={} ok={} pending={} failures={}",
        attempts,
        ok,
        u8::from(pending),
        failures
    );
}

/// `QT ble_adv_state` — report simulated FTMS advertising attempts and retry state.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_adv_state() {
    let (attempts, ok, pending, failures) = crate::ble::ftms::test_adv_state();
    qt!(
        "QTOK ble_adv_state attempts={} ok={} pending={} failures={}",
        attempts,
        ok,
        u8::from(pending),
        failures
    );
}

/// `QT ble_beacon` — report the encoded 14-byte Scan Response Manufacturer
/// Specific Data hex (or `none`) and whether a NimBLE update is pending.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_beacon() {
    let dirty = u8::from(crate::ble::ftms::is_endpoint_dirty());
    match crate::ble::ftms::current_endpoint_mfg_data() {
        Some(raw) => {
            const HEX: &[u8; 16] = b"0123456789abcdef";
            let mut out = [0u8; ble_core::beacon::MFG_DATA_LEN * 2];
            for (i, b) in raw.iter().enumerate() {
                out[2 * i] = HEX[(b >> 4) as usize];
                out[2 * i + 1] = HEX[(b & 0x0F) as usize];
            }
            let s = core::str::from_utf8(&out).unwrap_or("");
            qt!("QTOK ble_beacon mfg={} dirty={}", s, dirty);
        }
        None => qt!("QTOK ble_beacon mfg=none dirty={}", dirty),
    }
}
