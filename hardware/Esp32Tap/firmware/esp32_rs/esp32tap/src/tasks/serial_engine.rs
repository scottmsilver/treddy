//! UART drain + safety controller update loop.
//!
//! Coarse cadence is 5 ms; relay transfers get a dedicated SUB-MILLISECOND
//! sampling window, because the 10 ms feedback deadline plus the 1 ms
//! continuous-stable requirement is UNSATISFIABLE at 5 ms sampling.
//!
//! RX is polled, not event-queue driven (the UART event queue is M2 work): at
//! 9600 baud the 128-byte hardware FIFO plus the 1024-byte driver ring hold
//! >1 s of traffic, so a 5 ms poll can never drop bytes. Silence on both taps
//! (bench rig idle, QEMU) is a normal Proxy condition and simply yields
//! zero-byte reads.

use crate::context::{lock, FirmwareContext, Guarded};
use crate::hal::{delay::RomDelay, pulse, wdt};
use crate::{logi, logw};
use crate::tasks::{delay_ms, SERIAL_LOOP_MS};
use safety_core::FixedStr;
use safety_core::hal::{DelayUs, SafetyIo, SerialIn};
use safety_core::kv::kv_parse;
use safety_core::liveness::pulse_wanted;
use safety_core::safety::constants::{FEEDBACK_POLL_US, GAP_QUALIFY_US};
use safety_core::safety::controller::{OutputIntent, SafeMode};
use safety_core::safety::{in_feedback_wait, run_feedback_window, FeedbackWindowIo};
use safety_core::units::{Micros, NcHigh, NoHigh, TreadOk};

/// The feedback window's single IO handle.
///
/// The C++ passes five lambdas that all capture the same `ctx`, so the apply
/// path MUTATES the same `safety_io` the nc/no paths READ. Rust rejects that
/// aliasing outright, which is why the window takes one `&mut` handle.
struct WindowIo<'a> {
    io: &'a mut crate::context::SafetyIoImpl,
    clock: &'a crate::hal::Esp32Clock,
    delay: RomDelay,
}

impl FeedbackWindowIo for WindowIo<'_> {
    fn now(&self) -> Micros {
        self.clock.now()
    }
    fn nc(&self) -> NcHigh {
        self.io.k1_nc_high()
    }
    fn no(&self) -> NoHigh {
        self.io.k1_no_high()
    }
    fn tread_ok(&self) -> TreadOk {
        self.io.tread_ok()
    }
    fn apply(&mut self, intent: OutputIntent) {
        // The feedback window can hold this task for its whole 10 ms
        // deadline. Keep the liveness switch fed while the relay is being
        // commanded closed, and cut it at once when it is commanded open.
        if intent.relay.get() {
            pulse::renew();
        } else {
            pulse::cancel();
        }
        self.io.apply(intent);
    }
    fn delay(&mut self) {
        self.delay.delay_us(FEEDBACK_POLL_US.get() as u32);
    }
}

/// Drain the console tap: raw bytes into the controller's console scanner and
/// the byte counter, then parsed KV into the console-takeover path.
///
/// `scratch_raw` / `scratch_pairs` are MEMBERS of `Guarded`, not stack
/// locals — see the comment on those fields. Nothing here may become a
/// multi-KB stack local without re-sizing the task stack.
fn drain_console(g: &mut Guarded, now: Micros) -> Option<(FixedStr<16>, FixedStr<16>)> {
    let Guarded {
        console_uart,
        scratch_raw,
        scratch_pairs,
        console_parse,
        controller,
        mode,
        key_cache,
        last_console_rx,
        executor_inhibited,
        executor_inhibited_at,
        ..
    } = g;
    let n = console_uart.read(scratch_raw);
    if n == 0 {
        return None;
    }
    *last_console_rx = now;
    controller.observe_console_bytes(&scratch_raw[..n], now);
    mode.add_console_bytes(n as u32);

    let mut takeover: Option<(FixedStr<16>, FixedStr<16>)> = None;
    console_parse.append(&scratch_raw[..n]);
    let r = kv_parse(console_parse.as_slice(), scratch_pairs);
    for pair in &scratch_pairs[..r.n] {
        let key = pair.key.as_str();
        let value = pair.value.as_str();
        // `prev` is OWNED (`PrevValue`), so it stays valid across the
        // auto_proxy call by construction. The C++ needs a caller-supplied
        // buffer plus a lifetime contract enforced by a test to get here.
        // Debug feed only (`bus`): read-only, never feeds a mode decision.
        crate::bus::note_pair(safety_core::observe::Source::Console, key, value, now);
        let prev = key_cache.exchange(key, value);
        // Keeps the cycle engine's own mode consistent; NOT the takeover gate.
        let _ = mode.auto_proxy_on_console_change(key, prev.as_str(), value);
        // Console button pressed: the user takes over. Keyed to the
        // CONTROLLER (`console_takeover` acts in every mode but Proxy), not to
        // the cycle engine above, which only becomes Emulating once the
        // emulate task arms it after the entry has completed. Keyed to the
        // cycle engine, a press during the entry window became the new
        // baseline silently and the entry went on to drive the belt against
        // the console (safety sweep M5). It is also the only voluntary way out
        // of the hand-back hold. Immediate stop is never less safe than
        // staying in Emulate; `emergency:console_takeover` latches no fault
        // (S4 asserts both).
        if safety_core::mode::console_value_changed(key, prev.as_str(), value)
            && controller.console_takeover(now)
        {
            *executor_inhibited = true;
            *executor_inhibited_at = Some(now);
            if takeover.is_none() {
                let mut k = FixedStr::<16>::new();
                k.push_str(key);
                let mut v = FixedStr::<16>::new();
                v.push_str(value);
                takeover = Some((k, v));
            }
        }
    }
    console_parse.consume(r.consumed);
    // WEDGE RECOVERY (see safety_core::parse_buf). An unterminated `[` pins
    // `consumed` at 0 forever; without this the buffer fills, `append` starts
    // dropping every new byte, and this KV path — which is the ONLY feed for
    // the console-takeover interlock — dies silently for the rest of the
    // power cycle. The controller's own console scanner would keep refreshing
    // freshness, so the machine would stay in Emulate with a dead interlock.
    if console_parse.resync_if_wedged(r.consumed).recovered {
        // Not an emergency: dropping unparseable garbage is the correct,
        // conservative action and the bridge is unaffected. It IS worth an
        // audit line, because on a healthy bus it should never happen.
        controller.note_console_parse_resync();
    }
    takeover
}

/// Drain the motor tap: byte counter plus KV parse. Each pair goes to
/// `bus::note_pair`, which decodes `hmph`/`inc` into the lock-free observation
/// cell and records the pair for the `kv` frames and status `motor` map.
///
/// PASSIVE: the controller is not even destructured here, and `bus` is never
/// handed it, so a motor reading cannot reach a mode decision (WP-C rule;
/// `safety_core/tests/observe.rs` holds the line). No allocation: the pairs
/// are the `Guarded` scratch array and `note_pair` is fixed-size all the way
/// down.
fn drain_motor(g: &mut Guarded, now: Micros) {
    let Guarded {
        motor_tap,
        scratch_raw,
        scratch_pairs,
        motor_parse,
        mode,
        ..
    } = g;
    let n = motor_tap.read(scratch_raw);
    if n == 0 {
        return;
    }
    mode.add_motor_bytes(n as u32);
    motor_parse.append(&scratch_raw[..n]);
    let r = kv_parse(motor_parse.as_slice(), scratch_pairs);
    for pair in &scratch_pairs[..r.n] {
        crate::bus::note_pair(
            safety_core::observe::Source::Motor,
            pair.key.as_str(),
            pair.value.as_str(),
            now,
        );
    }
    motor_parse.consume(r.consumed);
    // Same wedge, same fix. The observation path now reads this tap, and a
    // wedged buffer would freeze the reported speed with no error (M5).
    motor_parse.resync_if_wedged(r.consumed);
}

pub fn run(ctx: &'static FirmwareContext) -> ! {
    if !wdt::subscribe_current_task() {
        // PLAN normative WDT matrix: this task MUST be supervised. Refuse to
        // run unsupervised — abort -> panic -> silent reboot -> GPIO21 Hi-Z
        // -> R23 pull-down -> relay released (fail loud).
        wdt::abort(c"serial_engine: task WDT subscribe failed");
    }
    logi!("serial_engine task started (WDT-supervised)");
    // Create the observation ring's mutex here, not lazily inside the loop.
    crate::bus::init();

    // VBUS_PRESENT_N edge detector. `set_vbus_present_n` logs an audit event
    // per call; calling it every 5 ms would push 200 events/s and wrap the
    // 64-slot audit ring in ~0.3 s, EVICTING emergency and fault events.
    // `None` forces one call on the first sample to establish the real level.
    let mut last_vbus_level_n: Option<bool> = None;
    let mut last_mode: SafeMode = SafeMode::Proxy;
    let mut last_deadman_expiries: u32 = 0;

    loop {
        wdt::feed();
        {
            let mut g = lock(&ctx.guarded);
            let now = ctx.clock.now();

            // Hardware permission + relay feedback samples FIRST.
            let tread = g.io.tread_ok();
            g.controller.set_tread_ok(tread, now);
            let (nc, no) = (g.io.k1_nc_high(), g.io.k1_no_high());
            g.controller.observe_relay_feedback(nc, no, now);

            let vbus_level_n = !g.io.vbus_present().get();
            if last_vbus_level_n != Some(vbus_level_n) {
                g.controller.set_vbus_present_n(vbus_level_n);
                last_vbus_level_n = Some(vbus_level_n);
            }

            // Drain both taps.
            let takeover_log = drain_console(&mut g, now);
            drain_motor(&mut g, now);

            // Console inter-frame gap qualification for relay transfers.
            // TODO(M2): GAP_QUALIFY_US is a placeholder pending bench capture
            // qualification. Changing it silently retunes S1-S7.
            let now = ctx.clock.now();
            let m = g.controller.mode();
            // PLAN normal exit is ORDERED: step 1 transmits and finishes a
            // complete zero frame, step 2 waits for the gap, step 3 opens K1.
            // Qualifying the gap while the zero frame is still owed would run
            // step 3 before step 1 and leave the motor's last command at the
            // owner's speed as the bridge returns to copper. The emulate task
            // discharges the obligation; this is the interlock that keeps the
            // order. It gates ONLY this voluntary observation — the 1 s
            // exit-gap deadline in `enforce_due_safety` still fires on time
            // and opens K1 without it (N19), so a stuck writer cannot hold the
            // relay closed.
            let exit_frame_owed = m == SafeMode::ExitWaitGap && g.controller.exit_zero_frame_owed();

            // Relay liveness switch (Rev E Q3). Renew the pulse permission on
            // every pass while the controller is out of Proxy; this renewal
            // is the only thing that keeps IO8 toggling, so a stall here opens
            // Q3 in hardware. Entry additionally waits for the gate to charge:
            // the pump needs several milliseconds and the controller gives
            // the relay only 10 ms to report closed, so commanding K1 into a
            // cold switch would fail every transfer. `precharged` counts
            // edges the timer really emitted without interruption, so a pass
            // that was blocked long enough for the pulses to lapse starts the
            // wait again. Like `exit_frame_owed`, this gates ONLY the
            // voluntary gap observation; the 1 s transfer deadline still
            // fires on time.
            if pulse_wanted(m) {
                pulse::renew();
            } else {
                pulse::cancel();
            }
            let entry_precharging = m == SafeMode::EntryWaitGap && !pulse::precharged();
            // QEMU scenario hook (test image only): hold the entry window open.
            #[cfg(feature = "qemu-test")]
            let entry_gap_held = m == SafeMode::EntryWaitGap && crate::qemu_test::entry_gap_held();
            #[cfg(not(feature = "qemu-test"))]
            let entry_gap_held = false;

            if (m == SafeMode::EntryWaitGap || m == SafeMode::ExitWaitGap)
                && !exit_frame_owed
                && !entry_precharging
                && !entry_gap_held
                && now - g.last_console_rx >= GAP_QUALIFY_US
            {
                g.controller.observe_interframe_gap(now);
            }

            g.controller.tick(now);
            g.apply_outputs();

            // Relay transfer in flight: run the dedicated sub-ms window until
            // the controller either qualifies the transfer or fails it closed
            // at its own 10 ms deadline. Bounded well under the 2 s task WDT.
            if in_feedback_wait(&g.controller) {
                let Guarded { controller, io, .. } = &mut *g;
                let mut wio = WindowIo {
                    io,
                    clock: &ctx.clock,
                    delay: RomDelay::new(),
                };
                run_feedback_window(controller, &mut wio);
            }

            // Keep the cycle parameter engine consistent with the
            // authoritative safety controller.
            let final_mode = g.controller.mode();
            if final_mode != SafeMode::Emulating && g.mode.is_emulating() {
                g.mode.watchdog_reset_to_proxy();
            }
            let mode_edge = if final_mode != last_mode {
                let edge = (last_mode, final_mode, g.controller.speed_tenths().get().clamp(0, 255) as u8);
                last_mode = final_mode;
                Some(edge)
            } else {
                None
            };
            let dm_edge = if g.app_deadman_expiries != last_deadman_expiries {
                last_deadman_expiries = g.app_deadman_expiries;
                Some(last_deadman_expiries.min(u16::MAX as u32) as u16)
            } else {
                None
            };
            drop(g);
            if let Some((from, to, spd_tenths)) = mode_edge {
                crate::log::record_flight(crate::log::FlightEvent::Mode {
                    from: crate::log::safe_mode_code(from),
                    to: crate::log::safe_mode_code(to),
                    spd_tenths,
                });
            }
            if let Some(expiries) = dm_edge {
                crate::log::record_flight(crate::log::FlightEvent::Deadman { expiries });
            }
            if let Some((key, val)) = takeover_log {
                let kcode = match key.as_str() {
                    "hmph" | "speed" => 1,
                    "inc" | "incline" => 2,
                    _ => 0,
                };
                let vnum = u16::from_str_radix(val.as_str(), 16).unwrap_or(0);
                crate::log::record_flight(crate::log::FlightEvent::Takeover {
                    key: kcode,
                    val: vnum,
                });
                logw!("takeover:{}={}", key.as_str(), val.as_str());
            }
        }
        delay_ms(SERIAL_LOOP_MS);
    }
}
