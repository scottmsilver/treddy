//! The qemu_test task: audit drain, QT command execution, QTSTATE snapshots.
//!
//! Every observable string below is EXACT — the harness greps them:
//!  * `QTAUDIT <abs_index> <text>`  (`_QTAUDIT_RE`)
//!  * `QTSTATE mode=… relay=… tx=… fault=… speed=… incline=… cons_bytes=…
//!     motor_bytes=… io_relay=… io_tx=… t_us=…`  (`_QTSTATE_RE`) — FIELD ORDER
//!     and SINGLE-SPACE separation are load-bearing.
//!  * `QTOK <verb> …` — the TRAILING SPACE after `<verb>` is load-bearing
//!    (`cmd_ok()` waits for the regex `QTOK <verb> `).
//!  * `QTERR bad_frame|motion_args|k1_args|level_args|unknown_verb <verb>`

use crate::context::{lock, FirmwareContext};
use crate::hal::wdt;
use crate::qemu_test::{K1Mode, QemuTestSafetyIo};
use crate::qt;
use crate::tasks::delay_ms;
use safety_core::hal::{SafetyIo, SerialOut};
use safety_core::safety::controller::{ConnectionIdentity, Transport, EVENT_CAPACITY};
use safety_core::FixedStr;

/// The EXECUTOR handle is HARDCODED to 1: S3/S5/S7 match
/// `lease_acquired:EXECUTOR:1:` by prefix.
const EXECUTOR_HANDLE: i32 = 1;

const BATCH: usize = 32;
const QEMU_TEST_TICK_MS: u32 = 100;

fn parse_int(s: &str) -> Option<i32> {
    if s.is_empty() || s.len() > 10 {
        return None;
    }
    s.parse::<i32>().ok()
}

fn print_state(ctx: &'static FirmwareContext) {
    // Snapshot inside ONE critical section so a QTSTATE line is a coherent
    // instant; print outside.
    let (mode, relay, tx, fault, speed, incline, cons, motor, io_relay, io_tx, t_us) = {
        let g = lock(&ctx.guarded);
        (
            g.controller.mode().as_str(),
            g.controller.relay_cmd().get() as u32,
            g.controller.tx_enable().get() as u32,
            g.controller.fault_latched() as u32,
            g.controller.speed_tenths().get(),
            g.controller.incline_half_percent().get(),
            // cons_bytes/motor_bytes come from ModeStateMachine's counters —
            // NOT the controller's — which is what S1 asserts against.
            g.mode.console_bytes(),
            g.mode.motor_bytes(),
            g.io.observed_relay() as u32,
            g.io.observed_tx() as u32,
            ctx.clock.now().get(),
        )
    };
    qt!(
        "QTSTATE mode={} relay={} tx={} fault={} speed={} incline={} \
cons_bytes={} motor_bytes={} io_relay={} io_tx={} t_us={}",
        mode,
        relay,
        tx,
        fault,
        speed,
        incline,
        cons,
        motor,
        io_relay,
        io_tx,
        t_us
    );
}

struct Owner {
    identity: ConnectionIdentity,
    generation: i64,
}

/// A program ends and a new one starts in the SAME lock hold (see the
/// `program_exit_race` verb). `treddy` restarts through the Treddy GATT path
/// (`apply_program_entry_treddy`, AppDeadman on conn 1); otherwise through the
/// HTTP path (NoDeadline).
#[cfg(any(feature = "net", feature = "ble"))]
fn program_exit_race(ctx: &'static FirmwareContext, args: &str, treddy: bool) {
    let verb = if treddy { "ble_program_exit_race" } else { "program_exit_race" };
    if args != "stop" && args != "finish" {
        qt!("QTERR program_exit_race_args");
        return;
    }
    let now = ctx.clock.now();
    let mut p = lock(&ctx.program);
    let mut g = lock(&ctx.guarded);

    let exit_plan = if args == "stop" {
        p.stop()
    } else {
        // Tests load a one-interval program. Advancing beyond its
        // duration exercises ProgramState's natural finish path
        // without waiting ten guest seconds.
        let finish_at = safety_core::units::Micros::new(
            now.get()
                .saturating_add((p.total_duration().saturating_add(1)) * 1_000_000),
        );
        p.tick(finish_at)
    };
    if exit_plan.is_empty() || p.running() {
        qt!("QTERR program_exit_race_not_running");
        return;
    }

    let exit_ok =
        crate::tasks::interval_executor::apply_plan(&mut g, exit_plan, true, now).is_ok();
    if args == "stop" {
        // Match POST /api/program/stop's unconditional belt half.
        let _ = crate::control::stop_belt(&mut g, now);
    }

    let before = g.controller.mode();
    let prepared = p.prepare_start(now, 0, 0);
    let entry = if treddy {
        // The Treddy path a BLE Start takes: AppDeadman bound to conn 1. It
        // exists only in a `ble` build; only the `ble`-gated verb passes true.
        #[cfg(feature = "ble")]
        {
            crate::tasks::interval_executor::apply_program_entry_treddy(
                &mut g,
                1,
                prepared.plan(),
                now,
                crate::control::LeaseKind::AppDeadman,
            )
        }
        #[cfg(not(feature = "ble"))]
        {
            Err(crate::control::Reject::ProxyOnly)
        }
    } else {
        crate::tasks::interval_executor::apply_program_entry(
            &mut g,
            prepared.plan(),
            now,
            crate::control::LeaseKind::NoDeadline,
        )
    };
    let start_ok = match entry {
        Ok(_) => {
            g.executor_inhibited = false;
            g.executor_inhibited_at = None;
            p.commit_start(prepared);
            if treddy {
                p.set_lease_kind(crate::control::LeaseKind::AppDeadman);
            }
            true
        }
        Err(_) => {
            g.executor_inhibited = true;
            false
        }
    };
    let owner = crate::control::program_owner_debug(&g);
    qt!(
        "QTOK {} kind={} exit_ok={} before={} after={} \
start_ok={} running={} paused={} current={} active={} owns={}",
        verb,
        args,
        exit_ok as u32,
        before.as_str(),
        g.controller.mode().as_str(),
        start_ok as u32,
        p.running() as u32,
        p.paused() as u32,
        owner.current as u32,
        owner.active as u32,
        owner.owns as u32
    );
}

fn execute_command(ctx: &'static FirmwareContext, line: &str, owner: &mut Owner) {
    let Some(rest) = line.strip_prefix("QT ") else {
        qt!("QTERR bad_frame");
        return;
    };
    let rest = rest.trim_end_matches(['\r', ' ']);
    let (verb, args) = match rest.find(' ') {
        Some(sp) => (&rest[..sp], &rest[sp + 1..]),
        None => (rest, ""),
    };

    match verb {
        "state" => print_state(ctx),

        "program_owner" => {
            let d = {
                let g = lock(&ctx.guarded);
                crate::control::program_owner_debug(&g)
            };
            qt!(
                "QTOK program_owner generation={} current={} active={} owns={}",
                d.generation,
                d.current as u32,
                d.active as u32,
                d.owns as u32
            );
        }

        // A program ends and a new one is started in the SAME lock hold, with
        // no scheduler gap between them. Both variants hold program→guarded
        // across the real program end, the real release and the real
        // transactional entry path. `stop` ends it as POST /api/program/stop
        // does; `finish` lets it run out. Since the hand-back hold (safety
        // sweep H4) the release holds the belt at zero in EMULATING instead of
        // starting a normal exit, so the Start takes the held belt directly.
        #[cfg(feature = "net")]
        "program_exit_race" => program_exit_race(ctx, args, false),

        // Same race through the Treddy path, so it survives a BLE-only image.
        #[cfg(feature = "ble")]
        "ble_program_exit_race" => program_exit_race(ctx, args, true),

        // Freeze the 1 s executor before setting its sticky interlock. Taking
        // program→guarded here drains any in-flight tick before QTOK, making
        // the handler-level rejected-Pause assertion deterministic instead of
        // a scheduler race. Test image only; production has no such command.
        "executor_inhibit" => {
            let Some(v) = parse_int(args) else {
                qt!("QTERR executor_inhibit_args");
                return;
            };
            if v != 0 && v != 1 {
                qt!("QTERR executor_inhibit_args");
                return;
            }
            if v == 1 {
                let _p = lock(&ctx.program);
                crate::qemu_test::set_executor_held(true);
                let mut g = lock(&ctx.guarded);
                g.executor_inhibited = true;
            } else {
                crate::qemu_test::set_executor_held(false);
            }
            qt!("QTOK executor_inhibit v={}", v);
        }

        // Freeze the 1 s executor WITHOUT touching the sticky inhibit. This is
        // the window `executor_inhibit 1` deliberately papers over: a
        // non-console safety stop (tread_not_ok, console_stale) drops the
        // executor's lease and leaves the inhibit CLEAR until the next tick
        // notices. Holding the tick makes that window deterministic instead of
        // a <=1 s race (sweep L2). Same program-lock drain as above.
        "executor_hold" => {
            let Some(v) = parse_int(args) else {
                qt!("QTERR executor_hold_args");
                return;
            };
            if v != 0 && v != 1 {
                qt!("QTERR executor_hold_args");
                return;
            }
            {
                let _p = lock(&ctx.program);
                crate::qemu_test::set_executor_held(v == 1);
            }
            qt!("QTOK executor_hold v={}", v);
        }
        // `QT treddy_race 1|exec|0`: arm the event-synchronized race window
        // for the shim's own writes (1) or for the interval executor's tick
        // (exec), or disarm (0) (see `qemu_test::treddy_race_window`). Every
        // call reports how many windows saw a newer console frame since the
        // previous one, and the program-lock reading of the last window that
        // held the program lock (`prog_at=-1`: none).
        "treddy_race" => {
            use crate::qemu_test::RaceTarget;
            let target = match args {
                "1" => RaceTarget::Caller,
                "exec" => RaceTarget::Executor,
                "0" => RaceTarget::Off,
                _ => {
                    qt!("QTERR treddy_race_args");
                    return;
                }
            };
            let (raced, prog_at) = crate::qemu_test::set_treddy_race(target);
            qt!(
                "QTOK treddy_race v={} raced={} prog_at={}",
                args,
                raced,
                prog_at.unwrap_or(-1)
            );
        }
        // `QT prog_epoch`: the guest instant (us) the running program's clock
        // read zero (`qemu_test::program_epoch`), and the guest clock now.
        "prog_epoch" => {
            let p = lock(&ctx.program);
            let now = ctx.clock.now();
            match crate::qemu_test::program_epoch(&p, now) {
                Some(epoch) => qt!("QTOK prog_epoch epoch={} now={}", epoch, now.get()),
                None => qt!("QTERR prog_epoch_not_running"),
            }
        }
        // Hold an emulate entry in ENTRY_WAIT_GAP (see
        // `qemu_test::set_entry_gap_held`). Test image only.
        "entry_gap_hold" => {
            let Some(v) = parse_int(args) else {
                qt!("QTERR entry_gap_hold_args");
                return;
            };
            if v != 0 && v != 1 {
                qt!("QTERR entry_gap_hold_args");
                return;
            }
            crate::qemu_test::set_entry_gap_held(v == 1);
            qt!("QTOK entry_gap_hold v={}", v);
        }

        "lease" => {
            let (connected, acquired, gen) = {
                let mut g = lock(&ctx.guarded);
                // `checked_add` + a real `Option` rather than `+= 1` and
                // `expect`: this build is panic=abort, so ANY reachable panic
                // drops the relay. Overflow needs 2^63 commands and cannot
                // happen, but "unreachable" is not the same as "cannot panic".
                let Some(next) = owner.generation.checked_add(1) else {
                    qt!("QTERR lease_generation_exhausted");
                    return;
                };
                owner.generation = next;
                let Some(identity) =
                    ConnectionIdentity::new(Transport::Executor, EXECUTOR_HANDLE, next)
                else {
                    qt!("QTERR lease_generation_exhausted");
                    return;
                };
                owner.identity = identity;
                let connected = g.controller.connect(&identity);
                let now = ctx.clock.now();
                let acquired = g.controller.acquire(&identity, now);
                (connected, acquired, owner.generation)
            };
            qt!(
                "QTOK lease connect={} acquire={} gen={}",
                connected as u32,
                acquired as u32,
                gen
            );
        }

        "emulate" => {
            // The SAME gate expression production uses: the physical TX pad
            // level (GPIO17 reads 0 in QEMU -> idle-low true).
            let ok = {
                let mut g = lock(&ctx.guarded);
                let idle_low = g.console_uart.tx_idle_low();
                let now = ctx.clock.now();
                let ok = g.controller.request_emulate(&owner.identity, now, idle_low);
                g.apply_outputs();
                ok
            };
            qt!("QTOK emulate ok={}", ok as u32);
        }

        "motion" => {
            let Some(sp2) = args.find(' ') else {
                qt!("QTERR motion_args");
                return;
            };
            let (Some(speed), Some(incline)) =
                (parse_int(&args[..sp2]), parse_int(&args[sp2 + 1..]))
            else {
                qt!("QTERR motion_args");
                return;
            };
            let ok = {
                let mut g = lock(&ctx.guarded);
                let now = ctx.clock.now();
                g.controller.command_motion(
                    &owner.identity,
                    safety_core::units::SpeedTenths::new(speed),
                    safety_core::units::InclineHalfPct::new(incline),
                    now,
                )
            };
            qt!("QTOK motion ok={}", ok as u32);
        }

        "exit" => {
            let ok = {
                let mut g = lock(&ctx.guarded);
                let now = ctx.clock.now();
                let ok = g.controller.request_normal_exit(&owner.identity, now);
                g.apply_outputs();
                ok
            };
            qt!("QTOK exit ok={}", ok as u32);
        }

        "k1" => {
            let Some(m) = K1Mode::parse(args) else {
                qt!("QTERR k1_args");
                return;
            };
            {
                let g = lock(&ctx.guarded);
                g.io.script_k1(m);
            }
            qt!("QTOK k1 mode={}", args);
        }

        "tread" | "vbus" => {
            let Some(v) = parse_int(args) else {
                qt!("QTERR level_args");
                return;
            };
            if v != 0 && v != 1 {
                qt!("QTERR level_args");
                return;
            }
            {
                let g = lock(&ctx.guarded);
                if verb == "tread" {
                    g.io.script_tread_ok(v == 1);
                } else {
                    g.io.script_vbus_present(v == 1);
                }
            }
            qt!("QTOK {} v={}", verb, v);
        }

        // Reset the SoC. The ONLY way to prove a claim about persistence:
        // "the identity survives a reboot" cannot be shown by any amount of
        // in-boot checking, and QEMU's flash file outlives a guest reset
        // (`-drive file=...,if=mtd`), so the second boot reads the same NVS a
        // real power cycle would. `esp_restart` does not return, so the QTOK is
        // emitted first and the harness matches on the NEXT boot banner.
        "reboot" => {
            qt!("QTOK reboot now=1");
            // Give the UART FIFO a moment to drain, or the harness never sees
            // the acknowledgement it is waiting on.
            delay_ms(50);
            // SAFETY: `esp_restart` takes no arguments and never returns; no
            // Rust memory crosses the boundary. Test-image only — this verb
            // does not exist in the production build (`feature = "qemu-test"`).
            unsafe { esp_idf_sys::esp_restart() }
        }

        // Free-heap probe. READ-ONLY, and test-image only. It exists so the
        // memory claim — "a rejected request costs nothing permanent" — can be
        // MEASURED across a request storm rather than inferred from the
        // absence of a reboot. `largest` is reported alongside `free` because
        // fragmentation, not exhaustion, is what actually kills a long-running
        // allocator: a heap with 100 KB free in 1 KB pieces cannot serve a
        // 40 KB TLS session.
        // Store probes. The persistence tier's only claim that matters is
        // "it survives a reboot", and that cannot be shown from the HTTP API
        // alone — the harness must be able to write, reboot, and read back.
        // THE PROBES USE THE MOUNTED STORE, not a private mount of their own.
        // They used to call `Stores::mount()` per command, which was harmless
        // while nothing else touched flash and is a BUG now that the endpoints
        // do: two mounts of one ring hold two independent indexes, so a write
        // through either is invisible to the other until it re-mounts, and
        // both would eventually choose the same slot for different records.
        "store_put" => {
            let payload = args.as_bytes();
            let w = crate::net::store::Which::History;
            match crate::net::store::with(|st| st.raw_append(w, payload)) {
                Some(Some(seq)) => qt!("QTOK store_put seq={} len={}", seq, payload.len()),
                Some(None) => qt!("QTERR store_put write_failed"),
                None => qt!("QTERR store_put no_partition"),
            }
        }

        "store_get" => {
            let n: usize = args.trim().parse().unwrap_or(0);
            let mut buf = [0u8; 256];
            let w = crate::net::store::Which::History;
            match crate::net::store::with(|st| st.raw_read(w, n, &mut buf)) {
                Some(Some(len)) => {
                    let text = core::str::from_utf8(&buf[..len]).unwrap_or("<non-utf8>");
                    qt!("QTOK store_get n={} len={} body={}", n, len, text);
                }
                Some(None) => qt!("QTOK store_get n={} absent", n),
                None => qt!("QTERR store_get no_partition"),
            }
        }

        // `resident=` KEEPS ITS NAME because the acceptance tests parse it, and
        // it is what it always was: the LATCHED cost of mounting (index +
        // `esp_vfs_littlefs_register`), which cannot move after boot. `heap=` is
        // beside it because a field that cannot move cannot detect growth, and
        // "resident memory does not grow with stored volume" is the property
        // that actually matters. See `net::store::Stores::mount_cost_bytes`.
        "store_stat" => {
            match crate::net::store::with(|st| st.counts()) {
                Some((h, w, r)) => {
                    // SAFETY: one argument-free IDF accessor that returns an
                    // integer by value and touches no Rust memory.
                    let free = unsafe { esp_idf_sys::esp_get_free_heap_size() };
                    qt!(
                        "QTOK store_stat history={} workouts={} runs={} resident={} heap={}",
                        h,
                        w,
                        r,
                        crate::net::store::Stores::mount_cost_bytes(),
                        free
                    )
                }
                None => qt!("QTERR store_stat no_partition"),
            }
        }

        // A POWER CUT AT A CHOSEN POINT INSIDE ONE WRITE.
        //
        // `QT store_tear <point> <off> <n> <payload>` replaces the nth-newest
        // history record IN PLACE and interrupts the write:
        //   point 0  do not interrupt (the baseline: this must simply succeed)
        //   point 1  reset after `<off>` bytes of the payload have been staged
        //   point 2  reset after the staging file is written AND synced,
        //            immediately before the rename
        //   point 3  reset immediately after the rename commit returns
        //
        // The device RESETS, so there is no QTOK for points 1-3 — the harness
        // waits for the next boot banner exactly as it does for `QT reboot`, and
        // then asserts the slot reads as the old record or the new one and
        // nothing else. This is `recstore`'s torn-write test translated to
        // LittleFS: the claim that a rename is atomic is measured on a real
        // guest rather than taken from the component's design.
        "store_tear" => {
            let mut it = args.split_whitespace();
            let point = it.next().and_then(|s| s.parse::<usize>().ok());
            let off = it.next().and_then(|s| s.parse::<usize>().ok());
            let n = it.next().and_then(|s| s.parse::<usize>().ok());
            let payload = it.next().unwrap_or("");
            let (Some(point), Some(off), Some(n)) = (point, off, n) else {
                qt!("QTERR store_tear args");
                return;
            };
            if payload.is_empty() {
                qt!("QTERR store_tear args");
                return;
            }
            if !crate::net::store::arm_tear(point, off) {
                qt!("QTERR store_tear point");
                return;
            }
            let w = crate::net::store::Which::History;
            let wrote =
                crate::net::store::with(|st| st.raw_replace(w, n, payload.as_bytes()));
            // Only reachable with point 0 (or a point the write never passed).
            crate::net::store::arm_tear(0, 0);
            match wrote {
                Some(ok) => qt!("QTOK store_tear point={} ok={}", point, ok as u32),
                None => qt!("QTERR store_tear no_partition"),
            }
        }

        "heap" => {
            // SAFETY: three IDF accessors that take no arguments, return
            // integers by value, and touch no Rust memory.
            let (free, min_free, largest) = unsafe {
                (
                    esp_idf_sys::esp_get_free_heap_size(),
                    esp_idf_sys::esp_get_minimum_free_heap_size(),
                    esp_idf_sys::heap_caps_get_largest_free_block(
                        esp_idf_sys::MALLOC_CAP_INTERNAL | esp_idf_sys::MALLOC_CAP_8BIT,
                    ),
                )
            };
            qt!(
                "QTOK heap free={} minfree={} largest={}",
                free,
                min_free,
                largest
            );
        }

        // THE BLE BELT EDGE, WITH NO RADIO.
        //
        // `QT ble_cp <conn> [<hex> ...]` feeds bytes to the exact functions a
        // Control Point write reaches after `access_cb` has copied them out of
        // the mbuf: `ble::ftms::plan` -> `effect_of` -> `ble::ftms::apply_for` ->
        // `control::command`, the lease, the clamps, the auto-emulate policy
        // and the FTMS result mapping. NONE of that contains FFI or radio —
        // only the mbuf copy above it does — so the whole belt edge of the BLE
        // tier runs under the existing QEMU harness on a machine with no
        // Bluetooth at all.
        //
        // This is NOT a second path to the belt and it is NOT a simulated
        // radio. It is the same two function calls `on_control_point` makes,
        // in the same order, and it exists only in the `qemu-test` build that
        // is never flashed. What it does NOT prove is anything about
        // advertising, connection, pairing, notification or the mbuf copy
        // itself — bead precor-9_3x-l0h still owns all of that.
        //
        // Without it, two real defects were establishable only by READING:
        // that a Stop arriving while a program owned the lease was answered
        // FAILED with the belt still running, and that a SetTargetSpeed
        // carried a stale incline across a lock release.
        #[cfg(feature = "ble")]
        "ble_cp" => ble_cp(args),
        // The radio-free halves of the GAP connect/disconnect events and of
        // the 1 Hz BLE housekeeping tick — see `ble_link`.
        #[cfg(feature = "ble")]
        "ble_link" => ble_link(args),
        #[cfg(feature = "ble")]
        "ble_tick" => {
            crate::ble::ftms::tick();
            qt!("QTOK ble_tick done");
        }
        #[cfg(feature = "ble")]
        "ble_gatt_w" => ble_gatt_w(args),
        #[cfg(feature = "ble")]
        "ble_gatt_r" => ble_gatt_r(args),
        #[cfg(feature = "ble")]
        "ble_gatt_disc" => ble_gatt_disc(args),

        #[cfg(feature = "net")]
        "stop_race" => stop_race(ctx, verb, args, false),
        // Same pinned Stop through the Treddy paths, so it survives a
        // BLE-only image.
        #[cfg(feature = "ble")]
        "ble_stop_race" => stop_race(ctx, verb, args, true),

        // `wsdrophello` is NETWORK-TIER ONLY and out of scope for this port,
        // so it is deliberately NOT implemented and falls through to
        // unknown_verb. Nothing in S1-S7 uses it; only `test_net_scenarios.py`
        // does, and that file is `-m net`.
        // Package-owned verbs (`qemu_test::ext`), then unknown.
        _ => {
            if !crate::qemu_test::ext::dispatch(verb, args) {
                qt!("QTERR unknown_verb {}", verb);
            }
        }
    }
}

pub fn run(ctx: &'static FirmwareContext) -> ! {
    if !wdt::subscribe_current_task() {
        wdt::abort(c"qemu_test: task WDT subscribe failed");
    }
    crate::logi!("qemu_test task started (WDT-supervised)");

    let mut next_event: u64 = 0;
    let mut owner = Owner {
        identity: ConnectionIdentity::new(Transport::Executor, EXECUTOR_HANDLE, 0)
            .expect("generation 0 is valid"),
        generation: 0,
    };

    // Batch buffer allocated ONCE, off the task stack. The C++ uses `static`
    // arrays here with the comment "Static (not task stack): batch buffers are
    // multi-KB" — and it is not advisory: a 32-entry stack array of
    // (u64, FixedStr<96>) is ~3.6 KB against a 6144-byte stack, and the first
    // version of this task overflowed it into a LoadProhibited panic loop
    // (EXCVADDR=0x5) the moment the first audit event arrived.
    let mut batch: Vec<(u64, FixedStr<96>)> = vec![(0, FixedStr::new()); BATCH];

    loop {
        wdt::feed();

        // (i) Drain the audit ring, <= BATCH events per lock hold, looping
        // until caught up.
        loop {
            let n = {
                let g = lock(&ctx.guarded);
                let total = g.controller.event_count();
                let cap = EVENT_CAPACITY as u64;
                let mut n = 0usize;
                if total > next_event && total - next_event > cap {
                    // Evicted. Jump forward so the harness can SEE the index
                    // gap rather than silently losing events — but FIRST
                    // recover any fault/emergency record inside the skipped
                    // range from the eviction-resistant critical log. Those
                    // records say WHY the machine stopped, and losing them to
                    // a flood of routine traffic is precisely the defect that
                    // log exists to prevent.
                    //
                    // Copied into `batch` and printed OUTSIDE the lock, like
                    // everything else here: printing ~16 lines on UART0 under
                    // the safety mutex would be tens of milliseconds of lock
                    // hold, which is more than the whole relay-feedback
                    // deadline.
                    let skip_to = total - cap;
                    for (idx, text) in g.controller.critical_events() {
                        if idx >= next_event && idx < skip_to && n < BATCH {
                            batch[n] = (idx, FixedStr::from_str_truncating(text));
                            n += 1;
                        }
                    }
                    next_event = skip_to;
                }
                while next_event < total && n < BATCH {
                    let text = g.controller.event_at(next_event).unwrap_or("");
                    batch[n] = (next_event, FixedStr::from_str_truncating(text));
                    n += 1;
                    next_event += 1;
                }
                n
            };
            for (idx, text) in batch.iter().take(n) {
                qt!("QTAUDIT {} {}", idx, text.as_str());
            }
            if n < BATCH {
                break;
            }
        }

        // (ii) Execute queued harness commands. NEVER from inside the
        // serial-engine poll — that would deadlock on the safety lock.
        loop {
            let cmd = {
                let g = lock(&ctx.guarded);
                g.motor_tap.pop_command()
            };
            match cmd {
                Some(line) => execute_command(ctx, line.as_str(), &mut owner),
                None => break,
            }
        }

        // A test-image lease pin, when a scenario armed one.
        #[cfg(feature = "ble")]
        crate::qemu_test::ext::ble::service_lease_pin();

        // Report any command the ring had to drop. Without this the harness
        // sees a probe that never answers, which is indistinguishable from a
        // wedged device — the adversarial storm scenario hit exactly that.
        let dropped = crate::qemu_test::motor_tap::take_dropped();
        if dropped > 0 {
            qt!("QTERR queue_full dropped={}", dropped);
        }

        delay_ms(QEMU_TEST_TICK_MS);
    }
}

/// Keep the `SafetyIo`/`QemuTestSafetyIo` bound visible in this file: the
/// shim reads the poles through the same trait production uses.
const _: fn(&QemuTestSafetyIo) -> bool = |io| io.tread_ok().get();

/// `QT ble_link up <handle>` / `QT ble_link down` — the FTMS peer's link.
///
/// The same functions `ble::ftms::gap_event` calls on CONNECT (status 0) and
/// DISCONNECT, minus re-advertising, which is the only radio part. QEMU has no
/// radio, so without this a BLE peer could never be connected or lost here,
/// and the BLE liveness rules (the link renews a BLE-commanded lease; losing
/// it stops that belt) would be review-only claims. Out of line for the same
/// xtensa reason as `ble_cp`.
#[cfg(feature = "ble")]
fn ble_link(args: &str) {
    let mut it = args.split(' ').filter(|t| !t.is_empty());
    match (it.next(), it.next(), it.next()) {
        (Some("up"), Some(h), None) => match h.parse::<u16>() {
            Ok(h) if h != 0xFFFF => {
                crate::ble::ftms::peer_connected(h);
                qt!("QTOK ble_link up");
            }
            _ => qt!("QTERR ble_link_args"),
        },
        (Some("down"), None, None) => {
            crate::ble::ftms::peer_disconnected();
            qt!("QTOK ble_link down");
        }
        _ => qt!("QTERR ble_link_args"),
    }
}

/// `QT ble_cp <conn> [<hex> ...]` — THE BLE BELT EDGE, WITH NO RADIO.
///
/// Feeds bytes to the exact functions a Control Point write reaches after
/// `access_cb` has copied them out of the mbuf: `ble::ftms::plan` ->
/// `effect_of` -> `ble::ftms::apply_for` -> `control::command`, the lease, the
/// clamps, the auto-emulate policy and the FTMS result mapping. NONE of that
/// contains FFI or radio — only the mbuf copy above it does — so the whole
/// belt edge of the BLE tier runs under the existing QEMU harness on a machine
/// with no Bluetooth at all.
///
/// This is NOT a second path to the belt and it is NOT a simulated radio. It
/// is the same two calls `on_control_point` makes, in the same order, in a
/// `qemu-test` build that is never flashed. It proves NOTHING about
/// advertising, connection, pairing, notification or the mbuf copy itself —
/// bead precor-9_3x-l0h still owns all of that.
///
/// Without it, two real defects were establishable only by READING: that a
/// Stop arriving while a program owned the lease was answered FAILED with the
/// belt still running, and that a SetTargetSpeed carried a stale incline
/// across a released lock.
///
/// A SEPARATE FUNCTION RATHER THAN A MATCH ARM, and that is not style. Inlined
/// into `execute_command` it made that function large enough to trip an xtensa
/// LLVM backend failure — `error: Undefined temporary symbol`, at assembly
/// time, with no source location. Keep it out of line.
#[cfg(feature = "ble")]
fn ble_cp(args: &str) {
    // First token is the connection handle the write arrives on: the same
    // `conn_handle` the radio path passes to `apply_for`, so the lease it
    // takes is the one `ftms::tick` renews for a linked peer
    // (`QT ble_link up <conn>`). precor-9_3x-igts.
    let mut toks = args.split(' ').filter(|t| !t.is_empty());
    let conn = match toks.next().map(str::parse::<u16>) {
        Some(Ok(h)) if h != 0xFFFF => h,
        _ => {
            qt!("QTERR ble_cp_args");
            return;
        }
    };
    // The same bound `access_cb` copies into, so a write this verb can express
    // is exactly a write the radio path can express — no more.
    let mut bytes = [0u8; 20];
    let mut n = 0usize;
    for tok in toks {
        if n == bytes.len() || tok.len() > 2 {
            qt!("QTERR ble_cp_args");
            return;
        }
        match u8::from_str_radix(tok, 16) {
            Ok(b) => {
                bytes[n] = b;
                n += 1;
            }
            Err(_) => {
                qt!("QTERR ble_cp_args");
                return;
            }
        }
    }
    // A ZERO-LENGTH write is a legitimate case to drive (`QT ble_cp` with no
    // argument): it is the one that used to be answered "opcode 0x00 not
    // supported", naming an opcode the peer never sent.
    match crate::ble::ftms::plan(&bytes[..n]) {
        Ok(cmd) => {
            let result = crate::ble::ftms::apply_for(conn, ble_core::ftms::effect_of(cmd));
            qt!("QTOK ble_cp op={} result={}", cmd.opcode(), result);
        }
        Err(refusal) => qt!(
            "QTOK ble_cp op={} result={}",
            refusal.echo_opcode,
            refusal.result
        ),
    }
}

/// `QT ble_gatt_w <conn> <char_id> [hex]` — drive `ble::treddy::dispatch_write`
/// directly without a radio.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_gatt_w(args: &str) {
    let mut it = args.split_whitespace();
    let Some(conn) = it.next().and_then(|s| s.parse::<u16>().ok()) else {
        qt!("QTERR ble_gatt_w_args");
        return;
    };
    let Some(char_id) = it.next().and_then(|s| s.parse::<u8>().ok()) else {
        qt!("QTERR ble_gatt_w_args");
        return;
    };
    let mut bytes = [0u8; 244];
    let mut n = 0usize;
    for tok in it {
        let b = tok.as_bytes();
        if b.len() % 2 != 0 {
            qt!("QTERR ble_gatt_w_hex");
            return;
        }
        let mut i = 0;
        while i < b.len() {
            if n >= bytes.len() {
                qt!("QTERR ble_gatt_w_len");
                return;
            }
            let Ok(v) = u8::from_str_radix(&tok[i..i + 2], 16) else {
                qt!("QTERR ble_gatt_w_hex");
                return;
            };
            bytes[n] = v;
            n += 1;
            i += 2;
        }
    }
    let status = crate::ble::treddy::dispatch_write(conn, char_id, &bytes[..n]);
    qt!(
        "QTOK ble_gatt_w conn={} char_id={} status={}",
        conn,
        char_id,
        status
    );
}

/// `QT ble_gatt_r <conn> <char_id>` — drive `ble::treddy::dispatch_read`
/// directly without a radio.
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_gatt_r(args: &str) {
    let mut it = args.split_whitespace();
    let Some(conn) = it.next().and_then(|s| s.parse::<u16>().ok()) else {
        qt!("QTERR ble_gatt_r_args");
        return;
    };
    let Some(char_id) = it.next().and_then(|s| s.parse::<u8>().ok()) else {
        qt!("QTERR ble_gatt_r_args");
        return;
    };
    // `qt!` formats into a 256-byte line buffer; 96 raw bytes = 192 hex chars
    // + ~45-byte QTOK header fits safely on one line while exercising multi-chunk
    // BULK_STREAM assembly (`read_bulk_chunk` honors `out.len()`).
    let mut buf = [0u8; 96];
    match crate::ble::treddy::dispatch_read(conn, char_id, &mut buf) {
        Ok(n) => {
            let mut hex = String::with_capacity(n * 2);
            const HEX: &[u8; 16] = b"0123456789abcdef";
            for &b in &buf[..n] {
                hex.push(HEX[(b >> 4) as usize] as char);
                hex.push(HEX[(b & 0x0F) as usize] as char);
            }
            qt!(
                "QTOK ble_gatt_r conn={} char_id={} status=0 len={} hex={}",
                conn,
                char_id,
                n,
                hex
            );
        }
        Err(status) => {
            qt!(
                "QTOK ble_gatt_r conn={} char_id={} status={} len=0 hex=",
                conn,
                char_id,
                status
            );
        }
    }
}

/// `QT ble_gatt_disc <conn>` — drive per-handle peripheral disconnect
/// (`ble::ftms::peer_disconnected_handle` -> `ftms_link_lost` + `treddy::on_disconnect`).
#[cfg(feature = "ble")]
#[inline(never)]
fn ble_gatt_disc(args: &str) {
    let Some(conn) = args.trim().parse::<u16>().ok() else {
        qt!("QTERR ble_gatt_disc_args");
        return;
    };
    crate::ble::ftms::peer_disconnected_handle(conn);
    qt!("QTOK ble_gatt_disc conn={}", conn);
}

/// `QT stop_race <entry_http|entry_program|exit_http|lost_program>` and its
/// Treddy twin `QT ble_stop_race <entry_treddy|entry_program|exit_treddy|lost_program>`
/// — a Stop landing in a transfer phase, pinned instead of raced.
///
/// The phases a Stop can land in are tens of milliseconds wide and are left by
/// the serial engine, so over HTTP or GATT the outcome would depend on the
/// scheduler. This holds program -> guarded (the mandatory order) across the
/// real setup and the real Stop, so the serial engine cannot advance the
/// transfer between them. Both clock readings are taken under those holds, as
/// every production handler takes them (`context::lock_program_guarded_at`,
/// precor-9_3x-7cw9).
///
///  * `entry_http`    `control::command(Http, 3.0 mph)` from Proxy, which
///                    auto-enters emulate and leaves ENTRY_WAIT_GAP holding the
///                    re-asserted speed (safety sweep H3).
///    `entry_treddy`  the same on the shared manual lease as a Treddy peer
///                    (`control::command_treddy`, conn 1).
///  * `entry_program` the program Start transaction for the loaded program,
///                    leaving the executor's lease in ENTRY_WAIT_GAP (safety
///                    sweep L4). `stop_race`: the NoDeadline entry;
///                    `ble_stop_race`: the Treddy Start's AppDeadman entry
///                    bound to conn 1 (`apply_program_entry_treddy`).
///  * `exit_http`     from Emulating under the manual lease: the normal exit a
///    `exit_treddy`   Stop begins, then a queued speed 3.0 through
///                    `control::command` (`command_treddy`), which must refuse
///                    it, and a program entry (which must be refused
///                    ExitInProgress), then motion forced at the controller so
///                    the Stop's exit-phase zeroing is exercised regardless.
///  * `lost_program`  a running program whose executor lease a safety stop
///                    has just taken (before the executor's next tick notices):
///                    the Stop must not mint a new executor lease to zero it.
///
/// Then THE Stop: `ProgramState::stop()`'s plan through
/// `interval_executor::stop_program_and_belt`, the function every production
/// Stop path calls (the Treddy Stop op included). Test image only. The Treddy
/// verb exists so this coverage survives the BLE-only image.
///
/// Out of line for the reason `ble_cp` is (an xtensa LLVM assembly failure
/// when `execute_command` grows).
#[cfg(any(feature = "net", feature = "ble"))]
#[inline(never)]
fn stop_race(ctx: &'static FirmwareContext, verb: &str, args: &str, treddy: bool) {
    use crate::control::{self, Surface};
    use safety_core::safety::controller::SafeMode;
    use safety_core::units::{InclineHalfPct, Micros, SpeedTenths};

    /// The Treddy peer the BLE scenarios drive.
    const CONN: u16 = 1;

    let kind_ok = match args {
        "entry_program" | "lost_program" => true,
        "entry_http" | "exit_http" => !treddy,
        "entry_treddy" | "exit_treddy" => treddy,
        _ => false,
    };
    if !kind_ok {
        qt!("QTERR {}_args", verb);
        return;
    }

    let mut p = lock(&ctx.program);
    let program_now = ctx.clock.now();
    let mut g = lock(&ctx.guarded);
    let now = ctx.clock.now();
    let three = SpeedTenths::new(30);
    let manual = |g: &mut crate::context::Guarded, s: SpeedTenths, i: InclineHalfPct, now: Micros| {
        if treddy {
            control::command_treddy(g, CONN, s, i, now)
        } else {
            control::command(g, s, i, now)
        }
    };
    // exit_* only: whether the manual command path refused the mid-exit
    // write, and whether a program entry was refused ExitInProgress
    // (`control::command_program_entry`'s guard; since the hand-back hold no
    // app path starts a normal exit, so only this pins it).
    let mut mid_exit_refused = false;
    let mut mid_exit_entry_refused = false;

    let setup_ok = match args {
        "entry_http" | "entry_treddy" => {
            manual(&mut g, three, InclineHalfPct::ZERO, now).is_ok()
                && g.controller.mode() == SafeMode::EntryWaitGap
        }
        "entry_program" => {
            let prepared = p.prepare_start(program_now, 0, 0);
            let entry = if treddy {
                // Only the `ble`-gated verb passes true.
                #[cfg(feature = "ble")]
                {
                    crate::tasks::interval_executor::apply_program_entry_treddy(
                        &mut g,
                        CONN,
                        prepared.plan(),
                        now,
                        control::LeaseKind::AppDeadman,
                    )
                }
                #[cfg(not(feature = "ble"))]
                {
                    Err(control::Reject::ProxyOnly)
                }
            } else {
                crate::tasks::interval_executor::apply_program_entry(
                    &mut g,
                    prepared.plan(),
                    now,
                    control::LeaseKind::NoDeadline,
                )
            };
            let ok = entry.is_ok();
            if ok {
                g.executor_inhibited = false;
                g.executor_inhibited_at = None;
                p.commit_start(prepared);
                if treddy {
                    p.set_lease_kind(control::LeaseKind::AppDeadman);
                }
            }
            ok && p.running() && g.controller.mode() == SafeMode::EntryWaitGap
        }
        "exit_http" | "exit_treddy" => {
            let id = control::owner(&g, Surface::Http).identity();
            let owns = id.is_some() && g.controller.owner() == id;
            let exiting = owns
                && g.controller.mode() == SafeMode::Emulating
                && id.is_some_and(|id| g.controller.request_normal_exit(&id, now));
            g.apply_outputs();
            // The queued speed 3.0, through the real path.
            mid_exit_refused = exiting
                && manual(&mut g, three, InclineHalfPct::ZERO, now)
                    == Err(control::Reject::ExitInProgress);
            // Only inside the exit: a failed setup must never issue an entry
            // (it would take the executor lease and command the belt).
            if exiting {
                let entry = if treddy {
                    control::command_program_entry_treddy(
                        &mut g,
                        CONN,
                        three,
                        InclineHalfPct::ZERO,
                        now,
                        control::LeaseKind::AppDeadman,
                    )
                } else {
                    control::command_program_entry(
                        &mut g,
                        three,
                        InclineHalfPct::ZERO,
                        now,
                        control::LeaseKind::NoDeadline,
                    )
                };
                mid_exit_entry_refused = entry == Err(control::Reject::ExitInProgress);
            }
            // Whatever that answered, put motion on the still-owning identity
            // at the CONTROLLER (test-only), so the Stop below is proven to
            // zero both axes in an exit phase even if some path lets one in.
            exiting
                && id.is_some_and(|id| {
                    g.controller
                        .command_motion(&id, three, InclineHalfPct::new(4), now)
                })
                && g.controller.mode() == SafeMode::ExitWaitGap
                && g.controller.speed_tenths() == three
        }
        "lost_program" => {
            let running = p.running() && g.controller.mode() == SafeMode::Emulating;
            if running {
                g.controller.emergency_stop("qemu_lost_lease", now);
                g.apply_outputs();
            }
            running && g.controller.owner().is_none()
        }
        _ => false,
    };
    let before = g.controller.mode();
    if !setup_ok {
        qt!("QTERR {}_setup mode={}", verb, before.as_str());
        return;
    }

    let plan = p.stop();
    let stopped = crate::tasks::interval_executor::stop_program_and_belt(&mut g, plan, now);

    let http = control::owner(&g, Surface::Http).identity();
    let exec = control::owner(&g, Surface::Executor).identity();
    let owner = g.controller.owner();
    qt!(
        "QTOK {} kind={} before={} after={} stopped={} speed={} incline={} \
relay={} tx={} http_owns={} exec_owns={} running={} mid_exit_refused={} \
mid_exit_entry_refused={}",
        verb,
        args,
        before.as_str(),
        g.controller.mode().as_str(),
        stopped as u32,
        g.controller.speed_tenths().get(),
        g.controller.incline_half_percent().get(),
        g.controller.relay_cmd().get() as u32,
        g.controller.tx_enable().get() as u32,
        (http.is_some() && owner == http) as u32,
        (exec.is_some() && owner == exec) as u32,
        p.running() as u32,
        mid_exit_refused as u32,
        mid_exit_entry_refused as u32
    );
}
