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
//!  * `QT ble_takeover_mid_exit` — a Treddy SetSpeed landing inside the
//!    normal exit of a belt the manual lease holds (bd precor-9_3x-6qs4).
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
            "ble_takeover_mid_exit" => ble_takeover_mid_exit(),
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

/// `QT ble_takeover_mid_exit` — a Treddy SetSpeed 4.0 (conn 1) landing while
/// the manual lease (an FTMS peer's, in the scenario) is in its normal exit,
/// pinned instead of raced (bd precor-9_3x-6qs4).
///
/// The exit phases are tens of milliseconds wide and are left by the serial
/// engine, so over GATT the outcome would depend on the scheduler. This holds
/// program -> guarded (the mandatory order) across the real setup and the real
/// command, with both clock readings taken under those holds as every
/// production handler takes them (`context::lock_program_guarded_at`):
///
///  1. the Treddy ProxyHandback op's body (`ProgramState::stop()` then
///     `control::proxy_handback`), which starts the gap-safe normal exit of
///     the lease holding the belt;
///  2. the Treddy SetSpeed body (`ble::treddy::set_motion_in`), conn 1, 4.0 mph.
///
/// The SetSpeed runs ONLY when the setup put the controller in an exit phase
/// with the manual lease holding the belt and no program running: a failed
/// setup issues no motion. Reports the ATT status and what the belt is told
/// afterwards. Test image only.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_takeover_mid_exit() {
    use crate::context::lock;
    use crate::control::{self, Surface};
    use safety_core::safety::controller::SafeMode;
    use safety_core::units::SpeedTenths;

    /// The Treddy peer the BLE scenarios drive.
    const CONN: u16 = 1;

    let ctx = &crate::CTX;
    let mut p = lock(&ctx.program);
    let program_now = ctx.clock.now();
    let mut g = lock(&ctx.guarded);
    let now = ctx.clock.now();

    let http_owns = |g: &crate::context::Guarded| {
        let id = control::owner(g, Surface::Http).identity();
        id.is_some() && g.controller.owner() == id
    };
    let ready = http_owns(&g) && !p.running() && g.controller.mode() == SafeMode::Emulating;
    let exiting = ready && {
        let _ = p.stop();
        control::proxy_handback(&mut g, now)
            && matches!(
                g.controller.mode(),
                SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback
            )
    };
    if !exiting {
        qt!(
            "QTERR ble_takeover_mid_exit_setup mode={} ready={}",
            g.controller.mode().as_str(),
            ready as u32
        );
        return;
    }
    let before = g.controller.mode();
    let status = crate::ble::treddy::set_motion_in(
        CONN,
        &mut p,
        &mut g,
        program_now,
        now,
        Some(SpeedTenths::new(40)),
        None,
    );
    let exec = control::owner(&g, Surface::Executor).identity();
    let owner = g.controller.owner();
    qt!(
        "QTOK ble_takeover_mid_exit before={} status={} after={} speed={} incline={} \
http_owns={} exec_owns={} running={}",
        before.as_str(),
        status,
        g.controller.mode().as_str(),
        g.controller.speed_tenths().get(),
        g.controller.incline_half_percent().get(),
        http_owns(&g) as u32,
        (exec.is_some() && owner == exec) as u32,
        p.running() as u32
    );
}
