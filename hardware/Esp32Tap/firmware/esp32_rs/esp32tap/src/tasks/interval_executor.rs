//! The interval executor: drives structured and manual workout intervals on a
//! 1 Hz clock under the controller's `AppDeadman` (4.0 s) lease.
//!
//! All workouts (structured and manual) run under [`crate::control::LeaseKind::AppDeadman`]:
//! if the companion app stops renewing its deadman (freeze, crash, or link
//! loss), the belt stops and the executor safety-pauses the workout within 4 s.
//!
//! It is a 1 s WDT-supervised task and nothing else. The DECISIONS — advance,
//! finish, what motion each interval wants — belong to `program_core`, which
//! is portable, allocation-free and host-tested in 0.00 s. This file is the
//! part that cannot be host-tested: the clock, the locks, the WDT, and the
//! route to the belt.
//!
//! # It never blocks on the network or on flash
//!
//! Not by care, by construction: the tick touches only the program mutex, the
//! safety mutex and `esp_timer`. After releasing both locks, a network build
//! may queue a non-blocking WebSocket push when safety pauses a program; it
//! never renders or writes a frame here. A wedged socket, an unreachable
//! tablet, a full flash — none of them can stall the tick, so none of them can
//! stall the WDT and reboot the device mid-run.
//!
//! # It has no private route to the belt
//!
//! Every speed and incline it commands goes through [`crate::control::command`],
//! which is the same function `POST /api/speed` calls: same clamps (the
//! controller's), same lease, same auto-emulate attempt, same
//! `apply_outputs()`. There is no `command_motion` call anywhere in this file.
//!
//! # Lock order
//!
//! `program` then `guarded`, and both are held across a tick. That is
//! deliberate: the decision and the command must be atomic, or a concurrent
//! `POST /api/program/stop` can land between them and leave the belt running
//! after the program has stopped. See `context.rs` for why the order is
//! sufficient.
//!
//! The 16384-byte stack is unchanged from the stub: it matches the C++ task
//! and the smoke gate was tuned against the current memory envelope.

use crate::context::{lock, FirmwareContext, Guarded};
use crate::control::{self, Surface};
use crate::hal::wdt;
use crate::logi;
use crate::tasks::{delay_ms, EXECUTOR_TICK_MS};
use program_core::Plan;
use safety_core::units::Micros;

/// Apply a plan through the single belt path, optionally handing the belt back
/// afterwards.
///
/// THE ONE PLACE the executor's decisions become motion, called both by the
/// tick below and by the HTTP program endpoints (which already hold the
/// program lock, so they pass `g` in and the documented lock order is
/// preserved by the caller rather than re-established here).
///
/// A REFUSED MOTION is NOT retried. The controller has already recorded why in
/// the audit ring, and retrying a motion the safety layer refused is exactly
/// the behaviour that must not exist.
///
/// A DECLINED MODE TRANSITION is a different thing and IS asked again, by
/// `control::reassert` on the tick below. `request_emulate` declining because
/// the console frame is 1.6 s old is not the safety layer saying no to a
/// motion; it is the safety layer saying "not yet", and treating the two the
/// same cost a whole interval of a motionless belt under a running program.
pub fn apply_plan(
    g: &mut Guarded,
    plan: Plan,
    release_belt: bool,
    now: Micros,
) -> Result<usize, control::Reject> {
    let mut accepted = 0usize;
    for (speed, incline) in plan.commands() {
        control::command_executor(g, *speed, *incline, now)?;
        accepted += 1;
    }
    if release_belt {
        // The program is over — completed, stopped or reset. Release the
        // lease so a manual command can take the belt again; the belt is held
        // at zero in emulate until a console press hands it back (see
        // `control::release`). Without this the executor's `NoDeadline` lease
        // is held forever and no HTTP request could ever command the belt
        // after one workout.
        control::release(g, Surface::Executor, now);
    }
    Ok(accepted)
}

/// THE WHOLE MEANING OF STOP, under one safety-lock hold: the program's own
/// stop plan (zero and hand back the executor's lease), then the belt itself
/// for whichever surface still holds it ([`control::stop_belt`]).
///
/// Every Stop path calls this and nothing else: `POST /api/program/stop`,
/// `POST /api/reset`, the coach's `stop_treadmill` (all via
/// `net::program::drive_stop`) and the FTMS Control Point Stop. Two copies of
/// "stop" is how one of them came to start a relay transfer instead.
///
/// The caller holds the program lock (it produced `plan`), so the mandatory
/// `program` -> `guarded` order is the caller's. Returns whether the device is
/// now commanding no motion.
///
/// The plan is driven ONLY while the executor still owns the lease. Its zero
/// goes through `control::command`, which MINTS when ownership was lost (a
/// TREAD_OK drop or other safety stop the next tick has not yet noticed); from
/// Proxy that would take the lease and start an emulate entry just so the Stop
/// could abort it again. Without the lease the executor is not driving the
/// belt, and `stop_belt` deals with whoever is.
pub fn stop_program_and_belt(g: &mut Guarded, plan: Plan, now: Micros) -> bool {
    let executor_owns = control::owner(g, Surface::Executor)
        .identity()
        .is_some_and(|id| g.controller.owner() == Some(id));
    if executor_owns {
        let _ = apply_plan(g, plan, true, now);
    }
    control::stop_belt(g, now)
}

/// Apply a prepared Start/Resume plan as one safety transaction.
///
/// The first refusal aborts the plan, zeros/releases any executor ownership
/// created by the attempt, and is returned verbatim to the API tier. The
/// caller still holds the program lock and therefore commits lifecycle state
/// only after this returns `Ok`.
pub fn apply_program_entry(
    g: &mut Guarded,
    plan: Plan,
    now: Micros,
    kind: control::LeaseKind,
) -> Result<usize, control::Reject> {
    let mut accepted = 0usize;
    for (speed, incline) in plan.commands() {
        if let Err(reject) = control::command_program_entry(g, *speed, *incline, now, kind) {
            // ExitInProgress is a read-only preflight refusal. Disconnecting
            // its still-owning executor identity here would turn the required
            // gap-safe normal exit into an emergency stop. Every other error
            // may follow partial acquisition and must still be rolled back.
            if reject != control::Reject::ExitInProgress {
                control::rollback_program_entry(g, now);
            }
            return Err(reject);
        }
        accepted += 1;
    }
    Ok(accepted)
}

/// Treddy GATT variant of [`apply_program_entry`], binding the executor's
/// `AppDeadman` to `Via::Treddy(conn_handle)`.
#[cfg(feature = "ble")]
pub fn apply_program_entry_treddy(
    g: &mut Guarded,
    conn_handle: u16,
    plan: Plan,
    now: Micros,
    kind: control::LeaseKind,
) -> Result<usize, control::Reject> {
    let mut accepted = 0usize;
    for (speed, incline) in plan.commands() {
        if let Err(reject) =
            control::command_program_entry_treddy(g, conn_handle, *speed, *incline, now, kind)
        {
            if reject != control::Reject::ExitInProgress {
                control::rollback_program_entry(g, now);
            }
            return Err(reject);
        }
        accepted += 1;
    }
    Ok(accepted)
}

/// Sub-tick sleep slice for the 1 s executor cadence (precor-9_3x-1syw).
///
/// `CONFIG_ESP_TASK_WDT_TIMEOUT_S = 2` (2,000 ms) with `PANIC=y`, and a panic
/// here drops the relay mid-run. Sleeping a full `EXECUTOR_TICK_MS` (1,000 ms)
/// between WDT feeds burns half the watchdog budget before the tick even wakes
/// — on Board 1, `interval_exec` hit `task_wdt` 1,999 ms after its prior feed.
/// Tracking a fixed 1.000 Hz monotonic grid (`program_core::cadence`, phase 0)
/// while slicing each wait to `<= 500 ms` and feeding the WDT before each
/// slice AND again right after the wait completes (matching `net/session.rs`)
/// eliminates cumulative relative-sleep drift (`+1.6 ms/tick` measured on
/// Board 1) while preserving the exact 2 s stall-detection bound and giving
/// both wake scheduling (>= 1,500 ms) and post-wake tick work (2,000 ms) real
/// headroom.
const WDT_SLEEP_SLICE_MS: u32 = 500;
const TICK_PERIOD_US: i64 = EXECUTOR_TICK_MS as i64 * 1000;

const _: () = assert!(WDT_SLEEP_SLICE_MS > 0);
const _: () = assert!(WDT_SLEEP_SLICE_MS <= EXECUTOR_TICK_MS / 2);
const _: () = assert!(EXECUTOR_TICK_MS % WDT_SLEEP_SLICE_MS == 0);
const _: () = assert!(crate::tasks::ms_to_ticks(WDT_SLEEP_SLICE_MS) > 0);

pub fn run(ctx: &'static FirmwareContext) -> ! {
    if !wdt::subscribe_current_task() {
        wdt::abort(c"interval_exec: task WDT subscribe failed");
    }
    logi!("interval_executor task started (WDT-supervised)");
    #[cfg(feature = "qemu-test")]
    crate::qemu_test::register_executor_thread();

    let mut seconds: u32 = 0;
    // EDGE, not level: the belt is handed back on the tick where the program
    // STOPS running, not on every tick where no program is running. Otherwise
    // an idle device would take the safety lock once a second forever, for
    // nothing.
    let mut was_running = false;
    let mut last_deadline = Micros::new(
        program_core::cadence::initial_deadline(ctx.clock.now(), TICK_PERIOD_US, 0).get()
            - TICK_PERIOD_US,
    );

    loop {
        let deadline =
            program_core::cadence::next_deadline(last_deadline, ctx.clock.now(), TICK_PERIOD_US);
        while let Some(slice_ms) =
            program_core::cadence::sleep_slice_ms(ctx.clock.now(), deadline, WDT_SLEEP_SLICE_MS)
        {
            wdt::feed();
            delay_ms(slice_ms);
        }
        // FED AGAIN AFTER THE DELAY, matching `net/session.rs`: the full 2 s
        // watchdog budget belongs to tick work (`ctx.program`, `ctx.guarded`,
        // and the 5 s heartbeat log), not to the sleep that precedes it.
        wdt::feed();
        last_deadline = deadline;
        seconds = seconds.wrapping_add(1);

        #[cfg(feature = "qemu-test")]
        if crate::qemu_test::executor_held() {
            if seconds % 5 == 0 {
                logi!("heartbeat uptime={}s", seconds);
            }
            continue;
        }

        // ONE tick, decided and commanded atomically under both locks.
        //
        // `tick` reads the clock rather than counting ticks, so a late wake-up
        // (a starved task, a long serial burst, a slow TLS handshake on the
        // other core) costs nothing: the program still finishes on time. That
        // is the 59:18 fix from the Python, and it matters more here than it
        // did there.
        //
        // TWO READINGS, each taken under the lock that governs it, exactly as
        // `context::ProgramGuarded`: the program clock advances on the one
        // read once `program` is held, and every safety input (deadman,
        // ownership, plan, re-assert) decides on the one read once `guarded`
        // is held. A single reading from before the locks is older than a
        // console frame the serial task stamps while this tick waits for
        // them; its negative age is `console_stale`, an emergency stop of a
        // live belt (precor-9_3x-7cw9 R4-2).
        let mut interval_log = None;
        let mut ended_log = false;
        let mut p = lock(&ctx.program);
        let program_now = ctx.clock.now();

        // Test-shim barrier: a tick may have passed the cheap check above and
        // then blocked behind the shim while it acquired this lock and set
        // the hold. Recheck under the same lock before observing or mutating
        // program state so QTOK means all earlier ticks are drained.
        #[cfg(feature = "qemu-test")]
        if crate::qemu_test::executor_held() {
            drop(p);
            if seconds % 5 == 0 {
                logi!("heartbeat uptime={}s", seconds);
            }
            continue;
        }

        // Steady idle is program-lock-only. The safety lock is taken once on
        // the running→ended edge (a no-op if the endpoint already released
        // it), never once per second for an idle device.
        if !p.running() {
            let ended = was_running;
            was_running = false;
            drop(p);
            if ended {
                let mut g = lock(&ctx.guarded);
                let now = ctx.clock.now();
                control::release(&mut g, Surface::Executor, now);
                logi!("program: ended, belt released");
            }
            if seconds % 5 == 0 {
                logi!("heartbeat uptime={}s", seconds);
            }
            continue;
        }

        #[cfg(feature = "qemu-test")]
        crate::qemu_test::treddy_race_window(program_now, true);
        let mut g = lock(&ctx.guarded);
        let now = ctx.clock.now();

        // THE APP DEADMAN of an app-started manual run (`control::LeaseKind::
        // AppDeadman`). Checked here, every tick, because this task's own
        // boundary commands renew the CONTROLLER's lease and so cannot be
        // what keeps the run alive. An expiry drops the lease exactly as the
        // controller's own would, and the ownership check below then
        // safety-pauses the program.
        control::expire_app_deadman(&mut g, now);

        // OWNERSHIP LOSS IS A STICKY PROGRAM EVENT, not merely a failed belt
        // command. The remembered identity must still own the controller lease
        // before every tick. Console takeover sets the inhibit in the serial
        // task's existing guarded hold; other asynchronous lease losses are
        // detected here. In either case, set the interlock before touching the
        // program state so no later background command can reacquire.
        let executor_owns = control::owner(&g, Surface::Executor)
            .identity()
            .is_some_and(|id| g.controller.owner() == Some(id));
        let safety_blocked = p.running() && (g.executor_inhibited || !executor_owns);
        let mut safety_pause_log: Option<(usize, i64)> = None;
        let newly_paused = if safety_blocked {
            g.executor_inhibited = true;
            let changed = !p.paused();
            // READ, not taken: the stamp also says WHY the run is paused (a
            // console takeover, `net::program::route_motion`), and stays
            // until an accepted Start/Resume clears it with the inhibit. A
            // paused run never re-reads it as a pause instant (`changed`).
            let pause_at = g.executor_inhibited_at.unwrap_or(program_now);
            if changed {
                // Advance the wall-clock state to the exact takeover instant
                // before freezing it. Any boundary plan is intentionally
                // discarded: the takeover already stopped/released the belt.
                let _ = p.tick(pause_at);
            }
            let plan = p.pause_due_to_safety(pause_at);
            debug_assert!(plan.is_empty());
            was_running = p.running();
            if changed {
                safety_pause_log = Some((p.current_interval(), p.total_elapsed()));
            }
            changed
        } else {
            let plan = p.tick(program_now);
            let running = p.running();
            let ended = was_running && !running;
            was_running = running;

            if !plan.is_empty() || ended {
                let (current, elapsed) = (p.current_interval(), p.total_elapsed());
                let n = apply_plan(&mut g, plan, ended, now).unwrap_or(0);
                if !plan.is_empty() {
                    interval_log = Some((current, elapsed, n, plan.commands().len()));
                }
                ended_log = ended;
            }

            // WHAT THE PROGRAM WANTS RIGHT NOW, read from the program itself
            // rather than remembered from the last plan — because a program
            // can be started by HTTP, quick-start, or coach. A copy would be a
            // second fact that can disagree with the first.
            //
            // Paused is excluded: a paused program wants ZERO, which is what
            // the pause plan already commanded, and re-asserting the
            // interval's speed over it would un-pause the belt.
            if running && !p.paused() {
                if let Some((speed, incline)) = p.motion_of_current() {
                    // ASK AGAIN FOR A TRANSITION THAT DID NOT HAPPEN.
                    // `reassert` never mints a lease, and this guarded hold
                    // prevents console takeover from landing between the
                    // ownership check and the request.
                    control::reassert(&mut g, Surface::Executor, speed, incline, now);
                }
            }
            false
        };

        // The network notification is deliberately outside BOTH locks. The
        // queued work renders and writes on the HTTP task, so the executor
        // never blocks on a client and the non-network build never names net.
        drop(g);
        drop(p);
        if let Some((current, elapsed, accepted, commands)) = interval_log {
            logi!(
                "program: interval {} at {}s ({}/{} accepted)",
                current,
                elapsed,
                accepted,
                commands
            );
        }
        if ended_log {
            logi!("program: ended, belt released");
        }
        if let Some((iv, elapsed)) = safety_pause_log {
            crate::log::record_flight(crate::log::FlightEvent::SafetyPause {
                iv: iv.min(u8::MAX as usize) as u8,
                elapsed_s: elapsed.clamp(0, u16::MAX as i64) as u16,
            });
            crate::logw!("pgm:spause iv={} t={}s", iv, elapsed);
        }
        if newly_paused {
            #[cfg(feature = "net")]
            crate::net::ws::request_push();
        }
        #[cfg(feature = "ble")]
        if newly_paused || interval_log.is_some() || ended_log {
            crate::ble::treddy::request_push();
        }

        if seconds % 5 == 0 {
            // Cold-path liveness heartbeat on the debug console (UART0, never
            // the treadmill bus). qemu_smoke.sh parses these to prove >=15 s
            // of panic-free guest uptime.
            logi!("heartbeat uptime={}s", seconds);
        }
    }
}
