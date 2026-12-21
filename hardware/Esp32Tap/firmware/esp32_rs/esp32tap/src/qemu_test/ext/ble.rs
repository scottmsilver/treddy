//! BLE strap and peer verbs (WP-G). Test image only.
//!
//! QEMU has no radio, so the HRM central never runs here. What these verbs
//! reach is the RADIO-FREE half of it, through the same functions the radio
//! path calls, so the pieces that carry the behaviour are exercised for real:
//!
//!  * `QT hrm_scan_begin` / `QT hrm_scan <addr> <rssi> <hr|nohr> [name]` /
//!    `QT hrm_scan_done` — a scan, packet by packet, into `hr::on_scan_result`
//!    (what `central::on_advert` calls) and `hr::set_scanning` (what the scan
//!    start and DISC_COMPLETE call). `hr` is the source of the `HrmJson`
//!    the app polls (`scanning`, the scan list).
//!  * `QT hrm_cmd` — takes the pending HRM command and runs
//!    `central::note_command`, the half of `central::tick` that remembers and
//!    PERSISTS the user's choice. The radio half (connect, scan) is not run.
//!  * `QT hrm_state` — what is remembered and what flash holds.
//!  * `QT ble_data` — the Treadmill Data value a peer would be notified.
//!  * `QT ble_takeover_mid_exit <kind>` — a Treddy SetSpeed, QuickStart,
//!    ProgCommit Start or StartLoaded landing inside the normal exit of a
//!    belt the manual lease holds (bd precor-9_3x-6qs4).
//!  * `QT ble_pin_manual_lease on|off|query` — the guest keeps an
//!    FTMS-held manual lease from running out, as a test precondition
//!    (bd precor-9_3x-6qs4); serviced by [`service_lease_pin`].
//!  * `QT ble_takeover_at_deadline` — a Treddy takeover of an FTMS-held
//!    lease landing at that lease's own deadline (bd precor-9_3x-6qs4).
//!  * `QT ble_user_metrics` — the weight and vest calorie accounting reads.
//!  * `QT ble_adv_payload` — the advertisement and scan response bytes a
//!    scanner would see, as NimBLE encodes them.
//!  * `QT ble_push_taken` — takes the Treddy "push the state now" request
//!    (`treddy::take_push_requested`, what the BLE task's 50 ms slice takes
//!    before `push_state_all`). QEMU's BLE task never syncs, so this verb is
//!    its only consumer.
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
            "ble_adv_payload" => ble_adv_payload(),
            "ble_takeover_mid_exit" => ble_takeover_mid_exit(args),
            "ble_pin_manual_lease" => ble_pin_manual_lease(args),
            "ble_takeover_at_deadline" => ble_takeover_at_deadline(),
            "ble_user_metrics" => ble_user_metrics(),
            "ble_push_taken" => ble_push_taken(),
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

/// `QT ble_adv_payload` -> `QTOK ble_adv_payload adv_rc=<rc> adv=<hex>
/// rsp_rc=<rc> rsp=<hex>`: the advertisement and scan response AD structures
/// from `ble::ftms::test_adv_payloads` (the production field builders, through
/// NimBLE's own encoder). An empty payload prints `-`.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_adv_payload() {
    let [(adv_rc, adv, adv_len), (rsp_rc, rsp, rsp_len)] = crate::ble::ftms::test_adv_payloads();
    let (mut a, mut r) = ([0u8; 62], [0u8; 62]);
    qt!(
        "QTOK ble_adv_payload adv_rc={} adv={} rsp_rc={} rsp={}",
        adv_rc,
        hex_or_dash(&adv[..usize::from(adv_len).min(31)], &mut a),
        rsp_rc,
        hex_or_dash(&rsp[..usize::from(rsp_len).min(31)], &mut r)
    );
}

/// Lower-case hex of up to 31 bytes into `out`, or `-` for none.
#[cfg(feature = "ble")]
fn hex_or_dash<'a>(raw: &[u8], out: &'a mut [u8; 62]) -> &'a str {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let raw = &raw[..raw.len().min(31)];
    if raw.is_empty() {
        return "-";
    }
    for (i, b) in raw.iter().enumerate() {
        out[2 * i] = HEX[usize::from(b >> 4)];
        out[2 * i + 1] = HEX[usize::from(b & 0x0F)];
    }
    core::str::from_utf8(&out[..raw.len() * 2]).unwrap_or("?")
}

/// `QT ble_takeover_mid_exit <set_speed|quick_start|commit|start_loaded>` —
/// a Treddy run-starting command (conn 1, 4.0 mph) landing while the manual
/// lease (an FTMS peer's, in the scenario) is in its normal exit, pinned
/// instead of raced (bd precor-9_3x-6qs4).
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
///  2. the command's real body, in the same holds:
///     `set_speed`    `ble::treddy::set_motion_in`, SetSpeed 4.0;
///     `quick_start`  `ble::treddy::quick_start_in`, 4.0 mph, 0 %, 30 min,
///                    carrying a 100 lb weight;
///     `commit`       `ble::treddy::commit_staged_in` with LoadAndStart, on
///                    the program (and weight) the scenario staged;
///     `start_loaded` `ble::treddy::start_loaded_treddy` (IntervalOp
///                    StartLoaded) on the loaded program.
///
/// The command runs ONLY when the setup put the controller in an exit phase
/// with the manual lease holding the belt and no program running: a failed
/// setup issues no motion. Reports the ATT status, what the belt is told
/// afterwards, and the executor inhibit before and after the command (a
/// refusal must leave it as it was). Test image only.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_takeover_mid_exit(args: &str) {
    use crate::context::lock;
    use crate::control::{self, Surface};
    use ble_core::treddy::PROG_COMMIT_LOAD_AND_START;
    use safety_core::safety::controller::SafeMode;
    use safety_core::units::SpeedTenths;

    /// The Treddy peer the BLE scenarios drive.
    const CONN: u16 = 1;
    /// The weight the QuickStart carries (its vest is 0); the staged
    /// program's are the scenario's ProgBegin's.
    const QUICK_START_WEIGHT_LBS: u16 = 100;

    let kind = args.trim();
    if !matches!(kind, "set_speed" | "quick_start" | "commit" | "start_loaded") {
        qt!("QTERR ble_takeover_mid_exit_args");
        return;
    }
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
    let inhibited_before = g.executor_inhibited;
    let status = match kind {
        "set_speed" => crate::ble::treddy::set_motion_in(
            CONN,
            &mut p,
            &mut g,
            program_now,
            now,
            Some(SpeedTenths::new(40)),
            None,
        ),
        "quick_start" => crate::ble::treddy::quick_start_in(
            CONN,
            &mut p,
            &mut g,
            program_now,
            now,
            crate::ble::treddy::QuickStartArgs {
                speed_tenths: 40,
                incline_half: 0,
                duration_min: 30,
                weight_lbs: QUICK_START_WEIGHT_LBS,
                vest_lbs: 0,
            },
        ),
        "commit" => crate::ble::treddy::commit_staged_in(
            CONN,
            PROG_COMMIT_LOAD_AND_START,
            &mut p,
            &mut g,
            program_now,
            now,
        ),
        _ => crate::ble::treddy::start_loaded_treddy(CONN, &mut p, &mut g, program_now, now),
    };
    let exec = control::owner(&g, Surface::Executor).identity();
    let owner = g.controller.owner();
    qt!(
        "QTOK ble_takeover_mid_exit kind={} before={} status={} after={} speed={} incline={} \
http_owns={} exec_owns={} running={} inhibited_before={} inhibited_after={}",
        kind,
        before.as_str(),
        status,
        g.controller.mode().as_str(),
        g.controller.speed_tenths().get(),
        g.controller.incline_half_percent().get(),
        http_owns(&g) as u32,
        (exec.is_some() && owner == exec) as u32,
        p.running() as u32,
        inhibited_before as u32,
        g.executor_inhibited as u32
    );
}

/// Whether `QT ble_pin_manual_lease` is armed.
#[cfg(feature = "ble")]
static LEASE_PIN: core::sync::atomic::AtomicBool = core::sync::atomic::AtomicBool::new(false);

/// Renew an armed pin's lease once less than this is left of it: about one
/// heartbeat a second, with three seconds of slack against a slow shim tick.
#[cfg(feature = "ble")]
const LEASE_PIN_RENEW_BELOW_US: i64 = 3_000_000;

/// `QT ble_pin_manual_lease on|off|query` — arm, release or just read the
/// guest-side lease pin, then report `pinned=<0|1> owns=<0|1>
/// via=<none|app|treddy:N|ftms:N> mode=...`, every field from ONE snapshot
/// taken under the guarded lock after the action.
///
/// A TEST PRECONDITION PIN, not a behaviour: in production a lease held in
/// Proxy is renewed by nothing (`control::keep_manual_lease`, sweep L3) and
/// lapses on its 4 s deadline. While armed, the shim's own tick
/// ([`service_lease_pin`]) renews the manual lease whenever an FTMS peer's
/// command holds it, so a scenario that needs that lease at a later step (a
/// Treddy takeover of the lease a REFUSED FTMS write minted) does not depend
/// on host scheduling at all. Arm it before the lease is minted, release it
/// explicitly. Never commands motion. Test image only.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_pin_manual_lease(args: &str) {
    use crate::control::{self, Via};
    use core::sync::atomic::Ordering;

    match args.trim() {
        "on" => LEASE_PIN.store(true, Ordering::SeqCst),
        "off" => LEASE_PIN.store(false, Ordering::SeqCst),
        "query" => {}
        _ => {
            qt!("QTERR ble_pin_manual_lease_args");
            return;
        }
    }
    let g = crate::context::lock(&crate::CTX.guarded);
    let pinned = LEASE_PIN.load(Ordering::SeqCst);
    let via = control::manual_lease_holder(&g);
    let mut who = safety_core::FixedStr::<16>::new();
    let _ = match via {
        None => core::fmt::Write::write_str(&mut who, "none"),
        Some(Via::App) => core::fmt::Write::write_str(&mut who, "app"),
        Some(Via::Treddy(h)) => core::fmt::Write::write_fmt(&mut who, format_args!("treddy:{}", h)),
        Some(Via::Ftms(h)) => core::fmt::Write::write_fmt(&mut who, format_args!("ftms:{}", h)),
    };
    qt!(
        "QTOK ble_pin_manual_lease pinned={} owns={} via={} mode={}",
        pinned as u32,
        via.is_some() as u32,
        who.as_str(),
        g.controller.mode().as_str()
    );
}

/// The armed pin's service, run on every shim tick (`shim_task`): renew the
/// manual lease with an owner heartbeat (the controller's own renewal) when
/// an FTMS peer's command holds it and less than
/// [`LEASE_PIN_RENEW_BELOW_US`] is left. Takes the guarded lock alone, its
/// clock read under it (plainly: the shim thread may be the one a race
/// scenario armed in `context::lock_guarded_at`). Does nothing unarmed.
#[cfg(feature = "ble")]
pub fn service_lease_pin() {
    use crate::control::{self, Surface, Via};
    use core::sync::atomic::Ordering;

    if !LEASE_PIN.load(Ordering::SeqCst) {
        return;
    }
    let ctx = &crate::CTX;
    let mut g = crate::context::lock(&ctx.guarded);
    let now = ctx.clock.now();
    if !matches!(control::manual_lease_holder(&g), Some(Via::Ftms(_))) {
        return;
    }
    let due = matches!(
        g.controller.lease_expires_at(),
        Some(deadline) if (deadline - now).get() < LEASE_PIN_RENEW_BELOW_US
    );
    if let (true, Some(id)) = (due, control::owner(&g, Surface::Http).identity()) {
        let _ = g.controller.heartbeat(&id, now);
        g.apply_outputs();
    }
}

/// `QT ble_takeover_at_deadline` — a Treddy takeover
/// (`control::treddy_takeover`) of the FTMS peer's manual lease, landing at
/// THAT LEASE'S OWN DEADLINE, with an entry that only notes it ran.
///
/// The collision is a real interleaving (the serial engine has not yet
/// advanced due safety when the BLE host takes the lock at the deadline
/// instant), but host scheduling cannot hit a microsecond. So the clock is
/// read under the lock as everywhere, and the takeover is handed
/// `max(now, deadline)`: the instant the guest would reach within the
/// lease's remaining time. Due safety therefore wins inside the takeover,
/// and the question is what the wrapper then records. A hold at zero stores
/// no timestamp, so nothing is left dated in the future.
///
/// Requires an FTMS peer's command to hold the manual lease; otherwise
/// `QTERR` and nothing runs. Reports `holder_before`, `early_us` (how far
/// ahead of the guest clock the deadline was), `entry_ran`, `outcome`
/// (`ok` or the reject), `owns_after` and `mode`. Test image only.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_takeover_at_deadline() {
    use crate::control::{self, Reject, Via};

    /// The Treddy peer the BLE scenarios drive.
    const CONN: u16 = 1;

    let (mut g, now) = crate::context::lock_guarded_at();
    let holder = match control::manual_lease_holder(&g) {
        Some(Via::Ftms(h)) => h,
        _ => {
            qt!("QTERR ble_takeover_at_deadline_setup holder=not_ftms");
            return;
        }
    };
    let Some(deadline) = g.controller.lease_expires_at() else {
        qt!("QTERR ble_takeover_at_deadline_setup deadline=none");
        return;
    };
    let at = if now > deadline { now } else { deadline };
    let mut entry_ran = false;
    let outcome = control::treddy_takeover(&mut g, CONN, at, |_| {
        entry_ran = true;
        Ok::<(), Reject>(())
    });
    let owns_after = control::manual_lease_holder(&g).is_some();
    qt!(
        "QTOK ble_takeover_at_deadline holder_before=ftms:{} early_us={} entry_ran={} outcome={} \
owns_after={} mode={}",
        holder,
        (deadline - now).get(),
        entry_ran as u32,
        match outcome {
            Ok(()) => "ok",
            Err(_) => "refused",
        },
        owns_after as u32,
        g.controller.mode().as_str()
    );
}

/// `QT ble_user_metrics` — `weight=<lbs> vest=<lbs>`: the user's metrics as
/// `session_runtime::user_metrics()` holds them, which is what the BLE-only
/// image's calorie accounting reads (`session_runtime::weight_grams`). Read
/// only. Test image only.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_user_metrics() {
    let m = crate::session_runtime::user_metrics();
    qt!("QTOK ble_user_metrics weight={} vest={}", m.weight_lbs, m.vest_lbs);
}

/// `QT ble_push_taken` — `v=1` if a Treddy state push was requested since the
/// last take, and takes it. Test image only.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_push_taken() {
    let v = crate::ble::treddy::take_push_requested();
    qt!("QTOK ble_push_taken v={}", v as u32);
}
