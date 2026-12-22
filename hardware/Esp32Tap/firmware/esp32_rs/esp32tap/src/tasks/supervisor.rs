//! The field supervisor: restart a device whose radio has wedged, but ONLY
//! while the belt is idle. (It was written for the coach, radio and httpd
//! tiers; the coach and httpd tiers were deleted, so only the radio is
//! supervised today. The text below keeps their reasoning as history.)
//!
//! # Why it exists
//!
//! The coach and BLE tiers are exempt from the task watchdog (see the matrix
//! in `tasks/mod.rs`): the watchdog's remedy is a reboot, a reboot drops the
//! relay, and neither tier is worth that mid-run. The cost the matrix states
//! plainly was "a wedged coach is NOT detected or recovered" (`POST /api/chat`
//! answers 429 forever) and "a wedged NimBLE host is NOT detected or
//! recovered" (Bluetooth goes quiet until a power cycle). The httpd worker is
//! the same: nothing restarts it. On a treadmill nobody power-cycles, that is
//! a device that degrades for good. This task recovers all three, by the one
//! remedy there is, at the one time it is harmless.
//!
//! # The stamps
//!
//! Each tier calls [`stamp`] from its own loop: the coach once per mailbox
//! poll (100 ms idle, and before each turn), the radio once per 1 s tick, and
//! httpd from the retired `net` tier's `/ws` push (that tier and the on-device
//! coach are gone; only the radio stamps today). A tier that has never stamped is NOT supervised, so a radio
//! that never came up (QEMU, a dead controller: `ble::run` parks without
//! stamping) or a server that never started costs nothing.
//!
//! A tier is STALE after [`STALE`] without a stamp. The bound is set by the
//! slowest legitimate gap: a coach turn is bounded by its 45 s `TURN_BUDGET`,
//! checked at every socket step that is itself bounded by a 15 s timeout
//! (in the retired coach), so a healthy coach could go ~60 s without polling.
//! Every httpd phase was bounded at 3 s, and the radio ticks every second. 180 s is three times the worst healthy gap. One gap is NOT bounded
//! by the coach: `esp_http_client_fetch_headers` applies its 15 s timeout per
//! read, so a server dribbling header bytes can hold a turn past 180 s. The
//! supervisor treats that as wedged, which from the user's side it is (every
//! message answers 429), and restarts only under the rule below.
//!
//! # NEVER WHILE THE BELT CAN MOVE
//!
//! A stale tier restarts the device only if, read under the program lock and
//! then the safety lock (the firmware's one lock order), ALL of these hold:
//!
//! * the controller is in Proxy (`SafeMode::Proxy`): not emulating, and not
//!   in any entry or exit phase. That covers a belt held at 0 in emulate (a
//!   lost owner, a Stop that has not been handed back): the relay is
//!   energised there and a reboot would release it under the console.
//! * the commanded speed is 0;
//! * no program is running (a paused program still counts as running);
//! * the console's last `hmph` is 0 or was never seen. In Proxy the stock
//!   console drives the motor through the bypass without taking any firmware
//!   lock, so "the firmware commands 0" says nothing about the belt; the
//!   serial engine's `KeyCache` holds what the console last sent;
//! * the motor's own report (`bus::observed`) is not a moving belt.
//!
//! and they have held at every check for [`SETTLE`], so a run that just ended
//! is finalised by the session recorder (1 s cadence) before the restart.
//! The restart is issued WITH BOTH LOCKS STILL HELD, so nothing can start the
//! belt between the check and the reset: every FIRMWARE path to the belt
//! takes the safety lock. The console's does not, and a press in the last
//! instant before the reset is not prevented. It is harmless, which is why
//! Proxy is the gate: the relay is already released, so the console reaches
//! the motor through K1's bypass contacts, which an ESP32 reset does not
//! touch; the device then boots into Proxy (see `main`).
//!
//! `bus::observed` is read BEFORE the locks, because its implementation is
//! another package's and must not be called under the safety lock. It can only
//! add a refusal; the Proxy check under the lock is what makes the restart safe.
//!
//! # Why this task is not WDT-supervised
//!
//! Its only action is a reboot, and the property it exists to keep is "never
//! a reboot with the belt moving". Subscribing it to the watchdog would add a
//! reboot path that skips that check (a starved supervisor would panic the
//! device mid-run). A stalled supervisor costs supervision and nothing else.
//! Its priority (4) is above the coach and the radio (3), so a tier spinning
//! at its own priority cannot starve the task that watches it.

// The tiers that stamp are behind `ble`; the safety-only image has none of
// them and does not spawn this task.
#![cfg_attr(not(feature = "ble"), allow(dead_code))]

use crate::context::{lock, FirmwareContext};
#[cfg(feature = "qemu-test")]
use core::sync::atomic::AtomicBool;
use core::sync::atomic::{AtomicU32, Ordering};
use safety_core::safety::controller::SafeMode;
use safety_core::units::Micros;
use std::sync::Mutex;

/// Who is reporting in.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Tier {
    /// `ble::run`, once per 1 s tick.
    Ble,
    /// The retired `net` tier's `/ws` push (httpd). Nothing stamps it now, so
    /// it is never supervised; `QT sup_wedge httpd` answers `tier_absent`.
    WsPush,
    /// NimBLE host task (`ble_hs`, prio 21), via its 1 s `ble_npl_callout`
    /// calling [`note_ble_host_alive`]. Tracked via an atomic uptime stamp
    /// rather than `STAMPS` so `ble_hs` never blocks on a mutex.
    BleHost,
}

const MUTEX_TIERS: [Tier; 2] = [Tier::Ble, Tier::WsPush];
#[cfg(feature = "qemu-test")]
const ALL_TIERS: [Tier; 3] = [Tier::Ble, Tier::WsPush, Tier::BleHost];

impl Tier {
    const fn name(self) -> &'static str {
        match self {
            Tier::Ble => "ble",
            Tier::WsPush => "httpd",
            Tier::BleHost => "ble_hs",
        }
    }
}

/// How long a tier may go without stamping before it counts as wedged.
pub const STALE: Micros = Micros::from_secs(180);

/// How long the belt must have been idle, at every check, before a restart.
pub const SETTLE: Micros = Micros::from_secs(10);

/// The check cadence.
const CHECK_MS: u32 = 1000;

/// Spawn parameters (`main.rs`; `tools/check_wdt_chain.py` holds them against
/// the matrix in `tasks/mod.rs`).
pub const STACK_BYTES: usize = 4096;
pub const PRIORITY: u8 = 4;

struct Stamps {
    /// Last stamp per mutex-tracked tier (`Ble`, `WsPush`); `None` = never stamped.
    last: [Option<Micros>; 2],
    /// Test image only: tiers `QT sup_wedge` froze. Their stamps are ignored.
    #[cfg(feature = "qemu-test")]
    wedged: [bool; 2],
}

static STAMPS: Mutex<Stamps> = Mutex::new(Stamps {
    last: [None; 2],
    #[cfg(feature = "qemu-test")]
    wedged: [false; 2],
});

/// Uptime seconds of the latest `ble_hs` 1 s callout heartbeat (`0` = never stamped).
static BLE_HOST_ALIVE_S: AtomicU32 = AtomicU32::new(0);
#[cfg(feature = "qemu-test")]
static BLE_HOST_WEDGED: AtomicBool = AtomicBool::new(false);

/// Lock-free heartbeat stamp for the NimBLE host task (`ble_hs`, prio 21),
/// called from its 1 s `ble_npl_callout`. Never takes a mutex.
#[allow(dead_code)]
pub fn note_ble_host_alive() {
    #[cfg(feature = "qemu-test")]
    if BLE_HOST_WEDGED.load(Ordering::Relaxed) {
        return;
    }
    let secs = ((crate::CTX.clock.now().get() / 1_000_000).max(1)).min(u32::MAX as i64) as u32;
    BLE_HOST_ALIVE_S.store(secs, Ordering::Relaxed);
}

/// "This tier is still running." Cheap: one uncontended lock and a store.
pub fn stamp(tier: Tier) {
    if tier == Tier::BleHost {
        note_ble_host_alive();
        return;
    }
    let now = crate::CTX.clock.now();
    let mut s = lock(&STAMPS);
    #[cfg(feature = "qemu-test")]
    if s.wedged[tier as usize] {
        return;
    }
    s.last[tier as usize] = Some(now);
}

/// TEST IMAGE ONLY: make `tier` look wedged, as if it stopped stamping
/// [`STALE`] ago, and ignore its stamps from now on. Arms a tier that never
/// stamped, so the supervisor's decision can be exercised for any tier.
#[cfg(feature = "qemu-test")]
pub fn wedge(tier: Tier) {
    if tier == Tier::BleHost {
        BLE_HOST_WEDGED.store(true, Ordering::Relaxed);
        return;
    }
    let now = crate::CTX.clock.now();
    let mut s = lock(&STAMPS);
    s.wedged[tier as usize] = true;
    s.last[tier as usize] = Some(now - STALE - Micros::from_secs(1));
}

/// Parse a tier name as the log and `QT sup_wedge` spell it.
#[cfg(feature = "qemu-test")]
pub fn tier_named(name: &str) -> Option<Tier> {
    ALL_TIERS.into_iter().find(|t| t.name() == name)
}

/// The stalest supervised tier past [`STALE`], and how long it has been quiet.
fn stale(now: Micros) -> Option<(Tier, Micros)> {
    let mut best = {
        let s = lock(&STAMPS);
        MUTEX_TIERS
            .into_iter()
            .filter_map(|t| s.last[t as usize].map(|at| (t, now - at)))
            .filter(|&(_, quiet)| quiet > STALE)
            .max_by_key(|&(_, quiet)| quiet)
    };

    let ble_host_quiet = {
        #[cfg(feature = "qemu-test")]
        let wedged = BLE_HOST_WEDGED.load(Ordering::Relaxed);
        #[cfg(not(feature = "qemu-test"))]
        let wedged = false;

        if wedged {
            Some(STALE + Micros::from_secs(1))
        } else {
            let last_s = BLE_HOST_ALIVE_S.load(Ordering::Relaxed);
            if last_s == 0 {
                None
            } else {
                let now_s = (now.get() / 1_000_000).clamp(0, u32::MAX as i64) as u32;
                let quiet = Micros::from_secs(now_s.saturating_sub(last_s) as i64);
                (quiet > STALE).then_some(quiet)
            }
        }
    };

    if let Some(quiet) = ble_host_quiet {
        if best.is_none_or(|(_, bq)| quiet > bq) {
            best = Some((Tier::BleHost, quiet));
        }
    }
    best
}

/// Whether the console may be commanding a moving belt. `heard` = any console
/// byte since boot; `hmph` = its last `hmph` value (hex, mph x 100). Only two
/// answers permit a restart: no console at all, or a last `hmph` of zeros.
/// Anything else refuses, including a console that talks but whose `hmph` is
/// empty (`[hmph]` stores an empty value) or not plain hex.
fn console_commands_motion(heard: bool, hmph: &str) -> bool {
    heard && (hmph.is_empty() || !hmph.bytes().all(|b| b == b'0'))
}

/// Why a restart is refused right now, or `None` if the belt is idle.
fn refusal(
    program_running: bool,
    mode: SafeMode,
    speed_tenths: i32,
    console_moving: bool,
    observed_moving: bool,
) -> Option<&'static str> {
    if mode != SafeMode::Proxy {
        Some("the controller is emulating")
    } else if speed_tenths != 0 {
        Some("the belt is commanded to move")
    } else if program_running {
        Some("a program is running")
    } else if console_moving {
        Some("the console is commanding a moving belt")
    } else if observed_moving {
        Some("the motor reports a moving belt")
    } else {
        None
    }
}

pub fn run(ctx: &'static FirmwareContext) -> ! {
    // NO `wdt::subscribe_current_task()`: see the module header.
    crate::logi!("supervisor task started (not WDT-supervised; see tasks/supervisor.rs)");
    let mut idle_since: Option<Micros> = None;
    let mut refused: Option<&'static str> = None;
    loop {
        crate::tasks::delay_ms(CHECK_MS);
        let now = ctx.clock.now();
        let Some((tier, quiet)) = stale(now) else {
            idle_since = None;
            refused = None;
            continue;
        };
        let observed_moving = crate::bus::observed().is_some_and(|(speed, _)| speed.get() != 0);
        // Program first, then the safety lock — the one mandatory lock order.
        let p = lock(&ctx.program);
        let g = lock(&ctx.guarded);
        let why = refusal(
            p.running(),
            g.controller.mode(),
            g.controller.speed_tenths().get(),
            console_commands_motion(g.last_console_rx != Micros::ZERO, g.key_cache.peek("hmph").as_str()),
            observed_moving,
        );
        match why {
            None => {
                let since = *idle_since.get_or_insert(now);
                // Re-read under both locks: a stamp that landed while this
                // task waited for them means the tier is alive after all.
                if now - since >= SETTLE && stale(ctx.clock.now()).is_some() {
                    // EXACT PREFIX: test_supervisor.py waits on it. Both locks
                    // are still held: nothing can reach the belt before the
                    // reset, and the 50 ms UART drain is spent in Proxy.
                    crate::logw!(
                        "supervisor: {} quiet for {} s with the belt idle; restarting",
                        tier.name(),
                        quiet.get() / 1_000_000
                    );
                    crate::tasks::delay_ms(50);
                    esp_idf_hal::reset::restart();
                }
            }
            Some(reason) => {
                idle_since = None;
                drop(g);
                drop(p);
                // Once per reason, not once a second.
                if refused != why {
                    refused = why;
                    // EXACT PREFIX: test_supervisor.py waits on it.
                    crate::logw!(
                        "supervisor: {} quiet for {} s; NOT restarting: {}",
                        tier.name(),
                        quiet.get() / 1_000_000,
                        reason
                    );
                }
            }
        }
    }
}
