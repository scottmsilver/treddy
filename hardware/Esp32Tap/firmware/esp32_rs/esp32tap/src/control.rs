//! THE ONE PATH TO THE BELT.
//!
//! Two surfaces can command motion — an HTTP request and the interval
//! executor — and there is exactly one function that lets either of them do
//! it: [`command`]. Same clamps (the controller's), same lease, same
//! entry choreography, same `apply_outputs()`. Neither surface can reach
//! `SafetyController::command_motion` without coming through here, because
//! neither surface holds an identity of its own: the identities live in
//! `Guarded` and are minted only by this module.
//!
//! WHY IT IS NOT IN `net/api.rs`. The executor runs in every build; the
//! network tier is behind `feature = "net"`. If this logic lived in the HTTP
//! handler, a non-net build would need a second copy of it, and a second copy
//! is a second opinion about how the belt is commanded.
//!
//! WHY IT IS NOT IN `SafetyController`. The controller is what the
//! differential compares op-for-op against the C++ core and `safety_model.py`.
//! Lease bookkeeping and the auto-emulate policy have no counterpart there, so
//! putting them in would fork the compared behaviour — the same reasoning the
//! auto-emulate comment in `net/api.rs` already gives.
//!
//! # The lease, and why the identity is REUSED
//!
//! `SafetyController::connect` emergency-stops when a NEW generation arrives
//! for a connection that already owns the lease (`owner_superseded`): speed
//! zero, relay off, TX off, mode PROXY. That is correct for a genuinely new
//! socket replacing an old one — and catastrophic if a surface mints a fresh
//! generation per command, because then every command tears the relay down and
//! builds it back up.
//!
//! That is precisely what the first version of the HTTP handler did. It went
//! unnoticed because the only scenario covering it issues ONE request; the
//! second request would have relay-cycled the treadmill mid-stride. The
//! executor makes it unmissable — it commands on every interval boundary.
//!
//! So an identity is minted ONCE per session and reused while it still owns
//! the lease. A new generation is minted only when ownership has actually been
//! lost (an emergency stop, a console takeover, the other surface taking
//! over), which is exactly when a new connection is the honest description.

// COMPILER-ENFORCED unsafe containment: this module decides what the belt is
// told, so it may not contain a single unsafe token.
#![forbid(unsafe_code)]

use crate::context::Guarded;
use crate::logi;
use safety_core::hal::SerialOut;
use safety_core::safety::controller::{ConnectionIdentity, SafeMode, Transport};
use safety_core::units::{InclineHalfPct, Micros, SpeedTenths};

/// Identifies the HTTP tier as an owner.
pub const HTTP_HANDLE: i32 = 0x48_54_54_50; // "HTTP"

/// Identifies the interval executor as an owner.
///
/// NOT 1: the QEMU shim's scripted owner is `EXECUTOR:1` and scenarios S3/S5/S7
/// match `lease_acquired:EXECUTOR:1:` by prefix. A distinct handle keeps
/// `ConnectionIdentity::same_connection` false between the two, so the shim and
/// a running program can never be mistaken for each other in the audit ring.
pub const EXECUTOR_HANDLE: i32 = 2;

/// Which surface is asking. Also selects its owner state — passing the state
/// itself would need a second mutable borrow of `Guarded`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Surface {
    Http,
    Executor,
}

impl Surface {
    const fn base(self) -> (Transport, i32) {
        match self {
            Surface::Http => (Transport::Wss, HTTP_HANDLE),
            Surface::Executor => (Transport::Executor, EXECUTOR_HANDLE),
        }
    }
}

/// One surface's connection bookkeeping. Lives inside `Guarded`, so it is
/// unreachable without the safety lock — the same construction that puts
/// `SafetyIoImpl` in there.
#[derive(Clone, Copy, Debug)]
pub struct Owner {
    /// Monotonic, never reused. `i64` to match `Generation`.
    generation: i64,
    /// The identity currently in play, if any.
    current: Option<ConnectionIdentity>,
    /// Which transport last had a motion command accepted on this lease. Only
    /// the HTTP slot uses it: BLE shares that lease (see `ble::ftms::apply`),
    /// and this is what gives BLE a liveness of its own. See [`command_ble`].
    via: Via,
}

/// The transport behind the shared manual lease's latest accepted command.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Via {
    /// The app, over HTTP or the coach. Renewed by a connected `/ws` client.
    App,
    /// An FTMS Control Point write. Renewed by the BLE link while it is up.
    Ble,
}

impl Owner {
    pub const fn new() -> Self {
        Owner {
            generation: 0,
            current: None,
            via: Via::App,
        }
    }
    /// The identity this surface last minted, whether or not it still owns
    /// the lease. Read-only; used by the executor to ask the controller
    /// questions about its own session.
    pub fn identity(&self) -> Option<ConnectionIdentity> {
        self.current
    }
}

impl Default for Owner {
    fn default() -> Self {
        Self::new()
    }
}

/// The proxy-only build (first treadmill contact, feature `proxy-only`). The
/// relay and the transmitter are compiled out in hal/gpio.rs and hal/pulse.rs,
/// so this board can never take the belt, and so nothing it says may imply it
/// did: every motion is refused with [`Reject::ProxyOnly`] and no program may
/// start ([`may_start_program`]). Otherwise a Stop or a speed change would be
/// acknowledged while the console goes on driving the belt (codex review).
pub const PROXY_ONLY: bool = cfg!(feature = "proxy-only");

/// What every surface says when [`PROXY_ONLY`] refuses it.
pub const PROXY_ONLY_REASON: &str = "this board only listens (proxy-only build); use the treadmill console";

/// Whether a workout may start: false in the proxy-only build, where the
/// timer would run while the console drives the belt. Every start path asks:
/// program start and quick-start, history resume, and the coach.
pub const fn may_start_program() -> bool {
    !PROXY_ONLY
}

/// Why a command could not be issued. Maps onto an HTTP status so a handler
/// cannot invent a different outcome.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Reject {
    /// A safety ownership loss suspended the background executor. Only a
    /// future explicit Start/Resume transaction may clear this interlock.
    ExecutorInhibited,
    /// The other surface holds the lease. While a program runs, the executor
    /// owns the belt and a manual command is refused rather than fighting it.
    NotOwner,
    /// The controller refused the motion: out of clamp, or a latched fault.
    /// It has already recorded WHY in the audit ring.
    Refused,
    /// A gap-safe normal exit is already in progress. Start/Resume must wait
    /// for it to finish; interrupting it would strand the new program after
    /// the old exit releases the relay and lease.
    ExitInProgress,
    /// `i64` generations exhausted. Unreachable (2^63 commands) and still
    /// handled, because unreachable is not the same as cannot-panic under
    /// `panic = "abort"`.
    GenerationExhausted,
    /// The proxy-only build: this board cannot drive the belt at all.
    ProxyOnly,
}

/// The STOP EPOCH: what a DEFERRED command is checked against before it may
/// move the belt (safety sweep M2/L2).
///
/// A coach turn is accepted by `POST /api/chat` and applied seconds later, up
/// to its 45 s budget, on another task. Whatever the user did in between — a
/// Stop, a reset, a console takeover — is more recent and more authoritative
/// than the request. Without this the reply's `set_speed` minted a fresh HTTP
/// lease and auto-entered emulate after the Stop, and its `resume_program`
/// cleared the sticky executor inhibit a takeover had set.
///
/// Two counters, both read under the safety lock:
///  * `stop_events` — every [`stop_belt`] (`POST /api/program/stop`,
///    `POST /api/reset`, the coach's own `stop_treadmill`, an FTMS Stop, a
///    BLE drop of a BLE-commanded belt), every user pause
///    ([`note_user_pause`]: the app's Stop on a running program), and every
///    [`release`] that hands an owned belt back (a program stopped, completed
///    or replaced, including the BLE Control Point's program Stop). A
///    normal-exit Stop records no emergency, so it needs its own count.
///  * `safety_records` — `SafetyController::critical_event_count()`: every
///    `emergency:<reason>` from every path (console takeover, TREAD_OK loss,
///    stale console, lease expiry, transfer faults, reset-class stops), plus
///    `entry_abort:no_gap`, `proxy_feedback_invalid` and `fault_cleared`.
///    Reading the controller's existing count keeps this out of the
///    differentially compared core and needs no hook in the serial engine.
///
/// It only ever moves forward, and "moved" is all anyone asks: equality.
/// A latched fault can re-log its record on every 5 ms sample, which moves
/// the epoch continually — harmless, because the controller then refuses all
/// motion anyway; callers that phrase the refusal check `fault_latched()`
/// first so the user hears the controller's answer, not "stale".
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct StopEpoch {
    stop_events: u64,
    safety_records: u64,
}

impl StopEpoch {
    /// Placeholder for a static initialiser; never compared as a real epoch.
    pub const BOOT: StopEpoch = StopEpoch {
        stop_events: 0,
        safety_records: 0,
    };
}

/// A user-initiated program pause (HTTP `POST /api/program/pause`, which is
/// the app's Stop button on a running program, or the coach's
/// `pause_program`) is a stop for every deferred command accepted before it.
/// Called by `net::program::pause_transaction` under the hold that zeroed the
/// belt. The executor's own safety pause needs no call: the ownership loss
/// behind it is already a `safety_records` event.
pub fn note_user_pause(g: &mut Guarded) {
    g.stop_events = g.stop_events.wrapping_add(1);
}

/// The device's stop epoch right now.
pub fn stop_epoch(g: &Guarded) -> StopEpoch {
    StopEpoch {
        stop_events: g.stop_events,
        safety_records: g.controller.critical_event_count(),
    }
}

/// The stop epoch after every DUE safety deadline has been advanced.
///
/// `acquire` and `command_motion` advance due deadlines themselves before
/// they act (N7), so an epoch read without this could be compared, pass, and
/// then move inside the very call it was meant to guard — a lease expiry or an
/// entry-gap timeout fired by the acquisition, immediately followed by a new
/// grant. Advancing first puts that emergency on the right side of the check.
pub fn stop_epoch_after_due(g: &mut Guarded, now: Micros) -> StopEpoch {
    g.controller.tick(now);
    // A deadline that fired may have stopped the belt: the outputs follow the
    // controller here exactly as they do after every command.
    g.apply_outputs();
    stop_epoch(g)
}

/// Require the NEXT program entry to happen in `accepted`.
///
/// A deferred Start/Resume cannot hold the safety lock across
/// `start_transaction`/`resume_transaction` (they take it themselves), so it
/// arms this fence instead and the entry checks it inside its own guarded
/// hold — atomic with the acquisition, with no window for a takeover between
/// the check and the relay. The caller MUST hold the program lock from arming
/// to [`clear_program_entry_fence`]: every program entry needs that lock, so
/// no other entry can consume the fence.
pub fn fence_program_entry(g: &mut Guarded, accepted: StopEpoch) {
    g.program_entry_fence = Some(accepted);
}

/// Disarm the fence (a refusal before [`command_program_entry`] leaves it
/// armed) and return whether IT refused the entry.
///
/// The fence's own verdict, not a second epoch comparison afterwards: a
/// refused entry rolls back through `disconnect`, which records
/// `emergency:owner_disconnect` and so moves the epoch itself.
pub fn clear_program_entry_fence(g: &mut Guarded) -> bool {
    g.program_entry_fence = None;
    core::mem::take(&mut g.program_entry_fence_tripped)
}

fn owner_mut(g: &mut Guarded, surface: Surface) -> &mut Owner {
    match surface {
        Surface::Http => &mut g.http_owner,
        Surface::Executor => &mut g.executor_owner,
    }
}

pub fn owner(g: &Guarded, surface: Surface) -> &Owner {
    match surface {
        Surface::Http => &g.http_owner,
        Surface::Executor => &g.executor_owner,
    }
}

/// Return an identity that owns the lease right now, taking it if necessary.
fn hold_lease(
    g: &mut Guarded,
    surface: Surface,
    now: Micros,
    allow_inhibited_executor: bool,
) -> Result<ConnectionIdentity, Reject> {
    if surface == Surface::Executor && g.executor_inhibited && !allow_inhibited_executor {
        return Err(Reject::ExecutorInhibited);
    }

    // Still ours? Reuse it. This is the branch that keeps a running program
    // from relay-cycling the treadmill once a second — see the module header.
    if let Some(id) = owner(g, surface).identity() {
        if g.controller.owner() == Some(id) {
            return Ok(id);
        }
    }

    // ONLY START/RESUME MAY MINT AN EXECUTOR GENERATION (sweep L2). The
    // executor's lease is `NoDeadline` and is lost only to a safety stop, a
    // takeover or a release. Only the console takeover sets the sticky
    // inhibit at once; after TREAD_OK loss or a stale console it stays clear
    // until the next 1 s tick notices, and in that window a Skip minted a new
    // generation and restarted the belt at the next interval (a Stop or Pause
    // started a relay transfer at 0 mph). An ordinary executor command that
    // no longer owns the lease is therefore one minted under an older epoch:
    // refused, with the explicit-resume answer the tick would give a second
    // later.
    if surface == Surface::Executor && !allow_inhibited_executor {
        return Err(Reject::ExecutorInhibited);
    }

    let (transport, handle) = surface.base();
    let next = owner(g, surface)
        .generation
        .checked_add(1)
        .ok_or(Reject::GenerationExhausted)?;
    let id = ConnectionIdentity::new(transport, handle, next).ok_or(Reject::GenerationExhausted)?;
    {
        let o = owner_mut(g, surface);
        o.generation = next;
        o.current = Some(id);
    }
    if !g.controller.connect(&id) || !g.controller.acquire(&id, now) {
        // The controller recorded the reason. Most commonly: the OTHER surface
        // holds the lease (`lease_rejected:already_owned`).
        return Err(Reject::NotOwner);
    }
    Ok(id)
}

/// Command speed and incline as `surface`, through the full safety path.
///
/// Returns `Ok(())` only when the controller ACCEPTED the motion. The caller
/// never pre-validates: deciding whether a motion is safe is the controller's
/// job, and a caller that helpfully checked first would be a second opinion.
///
/// An HTTP-surface command through here is the APP's (an HTTP request or the
/// coach), so an open `/ws` may keep its lease alive; a BLE Control Point uses
/// [`command_ble`] instead.
pub fn command(
    g: &mut Guarded,
    surface: Surface,
    speed: SpeedTenths,
    incline: InclineHalfPct,
    now: Micros,
) -> Result<(), Reject> {
    command_via(g, surface, Via::App, speed, incline, now)
}

/// [`command`] for an FTMS Control Point write.
///
/// The SAME lease as the app (`Surface::Http`; `ble::ftms::apply` says why),
/// but an accepted write marks BLE as the transport the belt now answers to:
/// from then on the BLE link, not `/ws`, keeps the lease alive
/// ([`keep_ble_lease`]), and losing the link stops the belt
/// ([`ble_link_lost`]). PLAN's lease table: "BLE manual | BLE drop | zero +
/// Proxy"; "WSS drop | no effect". Before this, an idle tablet on `/ws`
/// renewed a phone's BLE-commanded belt forever after the phone left, and an
/// FTMS-only run with no app was stopped 4 s after every write (safety sweep
/// M4).
pub fn command_ble(
    g: &mut Guarded,
    speed: SpeedTenths,
    incline: InclineHalfPct,
    now: Micros,
) -> Result<(), Reject> {
    // FTMS INCLINE ABOVE THE APPLICATION RANGE CLAMPS TO IT (owner decision,
    // Pi parity): the daemon clamps an out-of-range SetTargetInclination to
    // 15% and answers SUCCESS, and a Zwift/Kinomap grade above 15% is a
    // normal terrain value. The clamp lives HERE, in the command path, and not
    // in `ble_core` (which converts faithfully and stays clamp-free), so it is
    // the same `INCLINE_APP_MAX` the HTTP surface is refused at. SPEED is NOT
    // clamped: an out-of-range speed stays refused (INVALID_PARAM).
    let incline = incline.min(InclineHalfPct::APP_MAX);
    command_via(g, Surface::Http, Via::Ble, speed, incline, now)
}

fn command_via(
    g: &mut Guarded,
    surface: Surface,
    via: Via,
    speed: SpeedTenths,
    incline: InclineHalfPct,
    now: Micros,
) -> Result<(), Reject> {
    if PROXY_ONLY {
        return Err(Reject::ProxyOnly);
    }
    // NOTHING MOVES THE BELT DURING A NORMAL EXIT. The exiting owner still
    // holds the lease, so `command_motion` would accept, and the emulate cycle
    // would put that motion on the wire until K1 opens; the exit then
    // completes into Proxy with the motion still recorded. That is a queued
    // `POST /api/speed` or Control Point write undoing the Stop that began the
    // exit. Refused before `hold_lease`, so no owner state changes (the same
    // rule `command_program_entry` already applies to Start/Resume).
    if matches!(
        g.controller.mode(),
        SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback
    ) {
        return Err(Reject::ExitInProgress);
    }
    let minted_before = owner(g, surface).generation;
    let id = hold_lease(g, surface, now, false)?;
    // ONE RECORD of who commanded the shared manual lease last (`via`): an
    // app command after a BLE one makes it renewable by /ws again, and vice
    // versa. A FRESH lease answers to the transport that minted it, even when
    // the command is then refused: the lease outlives the refusal (at zero, in
    // Proxy), and inheriting the previous lease's `via` let an open /ws renew
    // a BLE-minted one forever (codex review). On a lease that was already
    // ours, only an ACCEPTED command moves the liveness: an out-of-range BLE
    // write must not cost an app run its renewal, nor an out-of-range app
    // write adopt a BLE run.
    if owner(g, surface).generation != minted_before {
        owner_mut(g, surface).via = via;
    }
    command_as(g, surface, &id, speed, incline, now)?;
    owner_mut(g, surface).via = via;
    Ok(())
}

/// The HTTP-slot identity and the transport that last commanded it, when that
/// slot owns the belt RIGHT NOW; `None` otherwise.
fn manual_lease(g: &Guarded) -> Option<(ConnectionIdentity, Via)> {
    let o = owner(g, Surface::Http);
    let id = o.identity()?;
    (g.controller.owner() == Some(id)).then_some((id, o.via))
}

/// What kind of lease a program entry asks for (Pi-parity plan v2, WP-A).
///
/// WP0 CONTRACT HOOK: threaded through every program-entry path
/// ([`command_program_entry`], `interval_executor::apply_program_entry`,
/// `net::program::{start_transaction, resume_transaction}`) so the deadman
/// work changes only `control.rs`, `net/program.rs` and the executor. Only
/// [`LeaseKind::NoDeadline`] exists today, and it is exactly the executor
/// lease every entry already takes (`Transport::Executor`, which the
/// controller grants with no deadline). WP-A adds `AppDeadman` for
/// app-started manual runs, which keep the 4 s lease `/ws` renews.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum LeaseKind {
    /// The executor's own lease: no deadline, held until the program ends.
    NoDeadline,
}

/// Start/Resume-only executor command.
///
/// The sticky inhibit is deliberately *tested through*, not cleared first.
/// The surrounding transaction clears it only after every plan command has
/// been accepted. Keeping this bypass private to a Start/Resume command
/// prevents an ordinary executor tick from reopening the acquisition window.
///
/// It does NOT acknowledge a latched relay fault: that is `POST /api/reset`
/// (`SafetyController::clear_fault`) and nothing else, so a Start against a
/// latched fault is refused like any other entry.
pub fn command_program_entry(
    g: &mut Guarded,
    speed: SpeedTenths,
    incline: InclineHalfPct,
    now: Micros,
    kind: LeaseKind,
) -> Result<(), Reject> {
    // One kind today, and it is the lease `hold_lease(Surface::Executor, ..)`
    // has always minted. Exhaustive so a new kind must decide here.
    match kind {
        LeaseKind::NoDeadline => {}
    }
    if PROXY_ONLY {
        return Err(Reject::ProxyOnly);
    }
    // An exiting controller still owns the executor lease, so
    // `command_motion` alone would accept. That is not a safe entry: the
    // already-committed exit will subsequently open K1 and release the lease.
    // Refuse before `hold_lease` so this outcome mutates no owner state and
    // never cancels or short-circuits the fail-safe exit choreography.
    if matches!(
        g.controller.mode(),
        SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback
    ) {
        return Err(Reject::ExitInProgress);
    }
    // A DEFERRED entry (the coach) must still be in the epoch it was asked
    // for. Consumed by the first entry command; checked before `hold_lease`,
    // so a stale entry takes no lease and never touches the relay. With a
    // fault latched the entry is refused below by the controller itself, for
    // its own reason (see `StopEpoch` on why the epoch moves then).
    if let Some(accepted) = g.program_entry_fence.take() {
        if stop_epoch_after_due(g, now) != accepted && !g.controller.fault_latched() {
            g.program_entry_fence_tripped = true;
            return Err(Reject::Refused);
        }
    }
    let id = hold_lease(g, Surface::Executor, now, true)?;
    command_as(g, Surface::Executor, &id, speed, incline, now)
}

/// Remove any executor ownership created by a failed Start/Resume attempt.
///
/// This touches no other surface: a failed program acquisition must not leave
/// a hidden owner, but neither may it disconnect an unrelated manual owner.
pub fn rollback_program_entry(g: &mut Guarded, now: Micros) {
    let Some(id) = owner(g, Surface::Executor).identity() else {
        return;
    };
    let owns = g.controller.owner() == Some(id);
    if owns && g.controller.mode() == SafeMode::Emulating {
        let _ = command_as(
            g,
            Surface::Executor,
            &id,
            SpeedTenths::ZERO,
            InclineHalfPct::ZERO,
            now,
        );
    }
    // `disconnect` removes the active identity even when it is not the lease
    // owner. That non-owner case is the ownership-conflict hole: connect
    // succeeded, acquire failed, and the attempted identity otherwise stayed
    // active forever. If it DOES own, disconnect releases at once: an entry
    // still in flight is aborted, and an EMULATING belt is held at zero
    // (the hand-back hold, see `release`).
    let _ = g.controller.disconnect(&id, now);
    owner_mut(g, Surface::Executor).current = None;
    g.apply_outputs();
}

#[cfg(feature = "qemu-test")]
pub struct ProgramOwnerDebug {
    pub generation: i64,
    pub current: bool,
    pub active: bool,
    pub owns: bool,
}

/// QEMU-only observation of transaction cleanup; never part of production.
#[cfg(feature = "qemu-test")]
pub fn program_owner_debug(g: &Guarded) -> ProgramOwnerDebug {
    let owner = owner(g, Surface::Executor);
    let id = owner.identity();
    ProgramOwnerDebug {
        generation: owner.generation,
        current: id.is_some(),
        active: id.is_some_and(|id| g.controller.is_connected(&id)),
        owns: id.is_some_and(|id| g.controller.owner() == Some(id)),
    }
}

/// The motion + auto-emulate choreography for an identity that ALREADY owns
/// the lease.
///
/// Split out of [`command`] so [`reassert`] can reuse it without going through
/// `hold_lease` — the difference between the two callers is exactly whether a
/// new generation may be minted, and everything after that must stay one copy.
fn command_as(
    g: &mut Guarded,
    surface: Surface,
    id: &ConnectionIdentity,
    speed: SpeedTenths,
    incline: InclineHalfPct,
    now: Micros,
) -> Result<(), Reject> {
    let id = *id;
    if !g.controller.command_motion(&id, speed, incline, now) {
        g.apply_outputs();
        return Err(Reject::Refused);
    }

    // AUTO-EMULATE, mirroring the Pi. CLAUDE.md: "Speed/incline command
    // received -> auto-enables emulate mode", and that logic lives below the
    // application tier precisely so a mode transition does not depend on the
    // application tier being alive.
    //
    // It is an ATTEMPT, never a demand: `request_emulate` enforces every
    // precondition itself (TREAD_OK, BYPASS feedback, a fresh console, a
    // qualified gap, idle-low TX, no latched fault). If any fails it refuses,
    // records why, and we stay in Proxy — the safe state.
    if g.controller.mode() == SafeMode::Proxy {
        let idle_low = g.console_uart.tx_idle_low();
        if g.controller.request_emulate(&id, now, idle_low) {
            // RE-ASSERT THE INTENT. `request_emulate` sets commanded motion to
            // ZERO — PLAN "enter at zero", correct and non-negotiable — which
            // discards the motion accepted three lines above. Nothing else
            // re-sends it, so before this line a single `POST /api/speed 3.0`
            // from PROXY entered emulate and then left the belt at ZERO: the
            // user's command was silently swallowed and only a SECOND request
            // moved the belt.
            //
            // The interval executor made it undeniable — a program whose first
            // interval is ten minutes long would have stood still for ten
            // minutes — but the defect was already there on the HTTP path.
            // `test_http_entry.py` did not catch it because it asserts only
            // that the first frames are zeros, which is true either way.
            //
            // PLAN STEP 6 IS NOT WEAKENED BY THIS. The zero-frame guarantee is
            // enforced by the emulate CYCLE's entry gate, which arms on the
            // rising edge of a new `EmulateSessionId` and refuses to transmit
            // anything but a complete zero frame first — not by whatever
            // happens to be in `speed_tenths`. The scenario asserts the first
            // `[hmph:...]` on the wire after the transfer is `[hmph:0]` with a
            // nonzero speed commanded, which is exactly this case.
            let _ = g.controller.command_motion(&id, speed, incline, now);
            logi!("control: {} auto-entered emulate", surface_name(surface));
        } else {
            // `command_motion` accepted an application value, but Proxy means
            // it cannot reach the motor. Keep the advertised command as
            // truthful as the result: roll it back through the same owner and
            // report the rejected entry to the caller.
            let _ = g
                .controller
                .command_motion(&id, SpeedTenths::ZERO, InclineHalfPct::ZERO, now);
            g.apply_outputs();
            return Err(Reject::Refused);
        }
    }

    g.apply_outputs();
    Ok(())
}

/// Keep the HTTP surface's lease alive while the app is connected.
///
/// A manual command holds the belt under `LeaseExpiry::Manual(now + 4 s)`,
/// renewed by an accepted command or by `heartbeat()`. The app sends neither
/// while a user walks, so on the real treadmill one `POST /api/speed` ran the
/// belt for ~4.5 s and dropped to Proxy (bd precor-9_3x-3yk). The owner's
/// decision: the device renews the lease itself, once a second, for as long
/// as at least one `/ws` client is connected (net/session.rs). The app holds
/// `/ws` open for its whole life, so the belt keeps running while it is there
/// and stops within the 4 s lease once every app connection has closed (held
/// at zero in emulate, see [`release`]).
///
/// HONEST LIMIT: "connected" is the device's view of the socket. A tablet that
/// vanishes without closing it (power loss, out of range) keeps the socket
/// open until a send to it times out, and until then the lease is renewed: no
/// worse than the Pi, whose server heartbeats `treadmill_io` regardless of any
/// app. The console, a Stop and the emulate cycle's 3-hour cap still apply.
///
/// WHAT IS RENEWED, exactly (safety sweep R4, M4). All three must hold:
///
/// * the HTTP identity holds the lease RIGHT NOW: nothing here can mint, take
///   or extend a lease somebody else owns;
/// * the last command under it was the APP's ([`command`]), not a BLE Control
///   Point's ([`command_ble`]). That lease answers to the BLE link
///   ([`keep_ble_lease`], [`ble_link_lost`]); the app's socket is no evidence
///   a phone on Bluetooth is still in range (M4);
/// * the controller is not in Proxy, i.e. the lease is actually driving the
///   belt or moving it across K1. An entry refused by the controller leaves
///   the lease in Proxy over a belt the console drives; renewing that kept it
///   forever and refused every program start NotOwner while the app was open
///   (L3). It now lapses on the 4 s deadline, as it did before 3yk.
///
/// Returns whether a lease was renewed.
pub fn keep_http_lease(g: &mut Guarded, now: Micros) -> bool {
    keep_manual_lease(g, Via::App, now)
}

/// Every lease the app's `/ws` keeps alive, renewed once a second by
/// `net::session` while at least one `/ws` client is connected.
///
/// WP0 CONTRACT HOOK: today exactly [`keep_http_lease`]. WP-A adds the
/// executor's deadman lease for app-started manual runs here, so the session
/// task never needs to know which leases exist.
pub fn keep_app_leases(g: &mut Guarded, now: Micros) -> bool {
    keep_http_lease(g, now)
}

/// Keep a BLE-commanded lease alive while the BLE peer is connected.
///
/// The BLE task calls it once a second while it holds a connection
/// (`ble::ftms::tick`). The link is BLE's liveness: the controller's link
/// supervision drops a peer that goes silent, and the drop then stops the belt
/// ([`ble_link_lost`]). A stalled BLE task stops renewing, and the 4 s lease
/// stops the belt. Renews only a lease that is held now, was last commanded
/// over BLE, and is driving the belt: a lease left at zero in Proxy by a
/// refused entry only blocks everyone else, so it is allowed to expire.
///
/// HONEST LIMIT: the connection handle is the BLE task's cached view, updated
/// by events the NimBLE host task dispatches. A host task that stalls without
/// a reset stops delivering the disconnect, and this keeps renewing (codex
/// review). Closing that needs the renewal to run ON the host task (a NimBLE
/// callout), which needs a radio to test; until then the console, a Stop, the
/// app and the emulate cycle's 3-hour cap still apply.
pub fn keep_ble_lease(g: &mut Guarded, now: Micros) -> bool {
    if g.controller.mode() == SafeMode::Proxy {
        return false;
    }
    keep_manual_lease(g, Via::Ble, now)
}

fn keep_manual_lease(g: &mut Guarded, via: Via, now: Micros) -> bool {
    let Some((id, last)) = manual_lease(g) else {
        return false;
    };
    // Proxy: see `keep_http_lease` (L3); the same holds for a BLE lease.
    if last != via || g.controller.mode() == SafeMode::Proxy {
        return false;
    }
    let renewed = g.controller.heartbeat(&id, now);
    // `heartbeat` advances every due deadline before it renews (N7), and a
    // deadline that fired may have stopped the belt: the outputs follow the
    // controller here exactly as they do after every command.
    g.apply_outputs();
    renewed
}

/// Give up the belt: the owner goes away, and the controller decides what
/// that means (`SafetyController::disconnect`).
///
/// Called when a program ends (completed, stopped or reset) and by Stop.
/// Without it the executor's `NoDeadline` lease would be held forever and no
/// HTTP request could ever command the belt again.
///
/// * EMULATING: the HAND-BACK HOLD (safety sweep H4, owner decision). The
///   belt is held at zero in emulate, K1 stays closed and the lease is
///   released. It is NOT handed back to the console: the console is still
///   transmitting its own last setpoint, so releasing K1 used to restart the
///   belt at that speed after the user was told it had stopped. A console
///   button press (`console_takeover`) hands it back; a new owner may command
///   the held belt directly, without a relay transfer.
/// * PROXY: nominal. The relay is already open, so this only zeroes commanded
///   motion and releases ownership (`emergency:owner_disconnect`).
/// * An ENTRY still in flight is aborted the same way: zero, relay off, TX
///   off, lease released. A Stop during the entry gap used to answer as done
///   while the transfer went on to complete with the pre-Stop motion (codex,
///   merge review).
///
/// The PLAN normal exit (`request_normal_exit`) is no longer used here: it is
/// precisely the hand-back to a stale console setpoint the hold replaces.
///
/// A no-op unless this surface actually owns the lease right now, so calling
/// it twice, or after a fail-closed stop already took the belt away, is safe.
/// The identity is kept: `hold_lease`'s reuse check (`controller.owner() ==
/// Some(id)`) is the single source of truth, and the lease is gone, so the
/// next command mints a fresh generation against a free lease.
pub fn release(g: &mut Guarded, surface: Surface, now: Micros) -> bool {
    let Some(id) = owner(g, surface).identity() else {
        return false;
    };
    if g.controller.owner() != Some(id) {
        return false;
    }
    // Handing an owned belt back is a stop for every deferred command accepted
    // before it ([`StopEpoch`]).
    g.stop_events = g.stop_events.wrapping_add(1);
    let released = g.controller.disconnect(&id, now);
    g.apply_outputs();
    released
}

/// Ask AGAIN for a mode transition that did not happen — without taking the
/// belt from anyone.
///
/// # The silence this exists to remove
///
/// [`command`] ATTEMPTS auto-emulate, and `request_emulate` enforces six
/// preconditions of its own; a console frame older than 1.5 s fails one of
/// them, and a 1.5 s gap in a stimulus is not exotic. The interval executor
/// commands only at interval BOUNDARIES, so a single refusal used to leave the
/// belt motionless for the whole interval — up to `MAX_DURATION_S` — while
/// `GET /api/program` reported `running: true` and nothing anywhere said why.
///
/// MEASURED, not argued. Under load a start produced exactly:
/// `connected:EXECUTOR:2:1` -> `lease_acquired:EXECUTOR:2:1` -> `owner_motion`
/// -> `entry_rejected:console_not_fresh`, and then 25 s of nothing with ZERO
/// bytes on the motor UART. That is the worst failure mode this firmware has:
/// a device that looks healthy from every surface and does not move.
///
/// # Why this is not the console-takeover defect
///
/// It refuses unless `surface` STILL OWNS the lease, and it never calls
/// [`hold_lease`]. A console takeover emergency-stops, which DROPS the lease —
/// so the moment the human takes the belt this returns false and stops asking.
/// Re-acquiring would be a running program reclaiming the belt from the person
/// standing on it, which is the one thing it must never do.
///
/// Returns whether the caller should keep asking.
pub fn reassert(
    g: &mut Guarded,
    surface: Surface,
    speed: SpeedTenths,
    incline: InclineHalfPct,
    now: Micros,
) -> bool {
    let Some(id) = owner(g, surface).identity() else {
        return false;
    };
    if g.controller.owner() != Some(id) {
        return false;
    }
    // Emulating, or a transfer already in flight: the transition either
    // happened or is happening, and there is nothing to ask for.
    if g.controller.mode() != SafeMode::Proxy {
        return false;
    }
    command_as(g, surface, &id, speed, incline, now).is_ok()
}

/// STOP MEANS STOP — for whichever surface actually holds the belt.
///
/// `ProgramState::stop()` describes what the PROGRAM wants, and when no program
/// is running that description is EMPTY. An empty plan through `apply_plan`
/// releases the EXECUTOR's lease and touches nothing else, so a belt commanded
/// manually — `POST /api/speed`, a BLE Control Point write, the coach's
/// `stop_treadmill` — kept its speed and its relay through a Stop the user was
/// told had succeeded. `python/server.py::_apply_stop` has always done
/// `_hw_set_speed(0)` unconditionally; this is that half, and it is HERE rather
/// than in a handler because the HTTP endpoint and the coach must not be able
/// to mean two different things by "stop".
///
/// Zeroing goes through [`command`] like everything else — same clamps, same
/// lease, same `apply_outputs` — and then the lease is released ([`release`]:
/// the belt is held at zero until a console press) so the next owner does
/// not have to wait for a deadman.
///
/// THE POST-CONDITION, in every mode (safety sweep R1): the owning surface's
/// commanded speed is zero, and the belt is released (Proxy) or on its way
/// there. Entry phases are aborted by `release` (disconnect: K1 has not
/// closed). An exit already in flight is left to finish, but a motion the
/// still-owning surface had accepted DURING it is zeroed first: before this,
/// a queued `POST /api/speed` landing mid-exit survived a second Stop, which
/// then answered as if it had worked.
///
/// Returns whether the device is now commanding no motion (zero speed, or
/// Proxy, where the console drives the motor), so a caller can tell the user
/// what actually happened instead of what was asked for.
pub fn stop_belt(g: &mut Guarded, now: Micros) -> bool {
    // A Stop makes every deferred command accepted before it stale
    // ([`StopEpoch`]), whether or not anything was moving.
    g.stop_events = g.stop_events.wrapping_add(1);
    // Only a surface that OWNS the belt right now is touched. Commanding as a
    // surface that does not own it would mint a fresh generation against a
    // lease somebody else holds — churn, an audit line, and no effect.
    for surface in [Surface::Executor, Surface::Http] {
        let Some(id) = owner(g, surface).identity() else {
            continue;
        };
        if g.controller.owner() != Some(id) {
            continue;
        }
        let mode = g.controller.mode();
        let exiting = matches!(mode, SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback);
        // ZERO IN EVERY MODE BUT PROXY, through `command_as` (never `command`,
        // which could mint). Proxy is excluded because `command_as` ATTEMPTS
        // auto-emulate there, and a STOP must never START A RELAY TRANSFER for
        // a belt the console is driving; `release` zeroes that case itself
        // (`disconnect`). Outside Proxy `command_as` never enters emulate.
        // During an exit both axes are zeroed, as the exit itself does;
        // `command` refuses motion there, so this is defence in depth.
        if mode != SafeMode::Proxy {
            let inc = if exiting {
                InclineHalfPct::ZERO
            } else {
                g.controller.incline_half_percent()
            };
            let _ = command_as(g, surface, &id, SpeedTenths::ZERO, inc, now);
        }
        // An exit in flight releases the lease when it completes; asking for a
        // second one is refused (`exit_rejected:not_emulating`) and is noise.
        if !exiting {
            release(g, surface, now);
        }
    }
    g.controller.mode() == SafeMode::Proxy || g.controller.speed_tenths() == SpeedTenths::ZERO
}

/// The FTMS peer's link is gone (GAP disconnect, or the host reset).
///
/// If BLE commanded the belt last, this is that owner leaving: Stop, exactly
/// as [`stop_belt`] does it, so the hand-back is the same one a Stop gets. A
/// belt the app commanded last is left alone, and so is a running program
/// (RF loss does not end the executor's lease, PLAN). Returns whether the belt
/// was stopped.
pub fn ble_link_lost(g: &mut Guarded, now: Micros) -> bool {
    match manual_lease(g) {
        Some((_, Via::Ble)) => {
            logi!("control: BLE peer gone, stopping the belt it commanded");
            stop_belt(g, now)
        }
        _ => false,
    }
}

const fn surface_name(s: Surface) -> &'static str {
    match s {
        Surface::Http => "http",
        Surface::Executor => "executor",
    }
}
