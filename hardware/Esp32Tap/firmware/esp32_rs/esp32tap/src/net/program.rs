//! The program endpoints — how a workout gets onto the device, and how a
//! human drives it once it is there.
//!
//! `GET /api/program`, `POST /api/program/{load,start,stop,pause,skip,prev,
//! extend,adjust-duration,quick-start}`. The contract is `python/server.py`'s,
//! endpoint for endpoint: every one of them answers with the SAME
//! `ProgramState.to_dict()` body the Pi returns, so the Android app cannot
//! tell which machine it is talking to.
//!
//! # `/api/program/load` is an addition, and it has to be
//!
//! The Pi's loader is `POST /api/program/generate`, which calls Gemini. There
//! is no Gemini here and there never will be — this device is standalone. So
//! the program arrives already-formed, as JSON, from whatever built it. `load`
//! stores it; `start` runs it. `start` also accepts a program body, so a
//! tablet can load-and-run in one request and then walk away, which is the
//! entire point.
//!
//! # Nothing here is needed to RUN a program
//!
//! These handlers put a program into `CTX.program` and take it out again.
//! Between those two acts the network is irrelevant: `tasks::interval_executor`
//! reads that same state on its own 1 s clock and commands the belt with no
//! reference to a socket, a session, or a connected client. Unplug the
//! Ethernet mid-workout and the workout finishes.
//!
//! # Bounded, at the door
//!
//! `reqbudget::admit` refuses a body larger than one slot BEFORE a byte is
//! parsed, and `program_core` cannot represent more than `MAX_INTERVALS`
//! intervals whatever the body says. The const assertion below ties the two
//! together so they cannot drift.

use crate::context::{lock, Guarded};
use crate::control::{self, LeaseKind, StopEpoch};
use crate::net::api::{
    parse_key_hundredths, read_body, reject_unexpected_body, respond, MAX_CMD_BODY,
};
use crate::tasks::interval_executor::{apply_plan, apply_program_entry, stop_program_and_belt};
use esp_idf_sys as sys;
use program_core::{json, Plan, Program, ProgramState};
use safety_core::units::{InclineHalfPct, Micros, SpeedTenths};
use safety_core::hal::SerialOut;

/// A program submission must fit one request slot, because admission refuses
/// anything larger before parsing. `program_core` derives its interval count
/// from this number; assert the two agree at COMPILE time so raising one
/// without the other is a build failure rather than a silent 413 on the
/// largest legitimate workout.
const _: () = assert!(program_core::MAX_PROGRAM_JSON_BYTES == reqbudget::SLOT_BYTES);

/// Response buffer for a program snapshot.
///
/// A stack buffer, not a heap one, and sized from the same derivation:
/// `max_program_json_bytes()` plus the fixed `to_dict()` envelope. The
/// serialiser writes through [`Sink`], which REFUSES to overflow, so a wrong
/// number here truncates into a 500 rather than smashing the stack — and the
/// assertion below makes a wrong number a build failure anyway.
pub(crate) const STATE_BUF: usize =
    program_core::model::max_program_json_bytes() + program_core::json::STATE_ENVELOPE_BYTES;

/// Worst-case stack this module puts on the httpd task, in bytes.
///
/// STATE_BUF ALONE IS NOT THE FRAME, and asserting on it alone was a guard
/// that measured the wrong quantity: it would still have passed if `Program`
/// grew to 8 KB. `post_impl` also holds the parsed body as an
/// `Option<Program>` BY VALUE and a `[u8; MAX_CMD_BODY]`, and `read_program`'s
/// own frame — which returns `Body::Parsed(Program)` by value — is live
/// underneath it, so the program is counted twice. Measured against the built
/// ELF, `post_handler` is the largest single frame in the image (4288 B), so
/// this is the number that matters, not the response buffer.
/// `record_loaded` runs INSIDE this frame (the history write happens before
/// the program lock is taken), so its own worst case is part of this number
/// rather than a separate budget. Leaving it out is what rebooted the device
/// the first time this tier ran — see that constant's note.
const POST_FRAME_BYTES: usize = STATE_BUF
    + 2 * core::mem::size_of::<Option<Program>>()
    + MAX_CMD_BODY
    + crate::net::records::HISTORY_WRITE_FRAME_BYTES;

/// Stack that must remain BELOW this module's frame for the code it calls.
///
/// Both `httpd_req_recv` (-> httpd_ssl_recv -> mbedtls_ssl_read) and `respond`
/// (-> httpd_resp_send -> httpd_ssl_send -> mbedtls_ssl_write) are called FROM
/// INSIDE `post_impl`'s frame, so the mbedtls record layer sits on top of it;
/// level-1 interrupts also run on the interrupted task's stack (see the note
/// in `context.rs`). Reserved, not hoped for.
const MBEDTLS_HEADROOM_BYTES: usize = 4096;

const _: () = assert!(
    POST_FRAME_BYTES + MBEDTLS_HEADROOM_BYTES < crate::net::http::HTTPD_STACK_BYTES as usize,
    "net::program's worst-case frame plus mbedtls headroom no longer fits the \
     httpd task stack — raise net::http::HTTPD_STACK_BYTES or box the parsed \
     program through a reqbudget slot instead of returning it by value"
);

/// A bounded `core::fmt::Write` sink. Overflow is an ERROR, never a truncation:
/// a half-written JSON body would be parsed by the app as a different workout.
struct Sink<'a> {
    buf: &'a mut [u8; STATE_BUF],
    len: usize,
    overflowed: bool,
}

impl core::fmt::Write for Sink<'_> {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        let b = s.as_bytes();
        if self.len + b.len() > self.buf.len() {
            self.overflowed = true;
            return Err(core::fmt::Error);
        }
        self.buf[self.len..self.len + b.len()].copy_from_slice(b);
        self.len += b.len();
        Ok(())
    }
}

/// Render the state body — the shared reply of EVERY endpoint here, exactly as
/// `server.py` returns `sess.prog.to_dict()` from all of them.
///
/// Takes the caller's buffer rather than returning one, and takes `&state`
/// rather than a copy: `ProgramState` is ~1.5 KB, and neither a copy of it nor
/// a second buffer belongs on the httpd task's stack alongside an
/// mbedtls handshake.
pub(crate) fn render_state(
    buf: &mut [u8; STATE_BUF],
    state: &ProgramState,
    lead: &str,
) -> Option<usize> {
    let mut sink = Sink {
        buf,
        len: 0,
        overflowed: false,
    };
    if json::write_state_at_with_lead(&mut sink, state, crate::CTX.clock.now(), lead).is_err()
        || sink.overflowed
    {
        return None;
    }
    Some(sink.len)
}

/// The lead every POST verb answers with.
///
/// `server.py` puts `"ok": True` on quick-start and resume only; the app types
/// quick-start as `GenericOkResponse`, whose `ok` has no kotlinx default, so
/// omitting it makes the app toast "Failed to start workout" while the belt
/// starts. Applying it to every verb rather than to the two the Pi decorates
/// costs 10 bytes and is invisible to a client that types the reply as a
/// program state (`ignoreUnknownKeys`); the alternative is a per-verb table of
/// which replies the Pi happens to wrap, which is a rule nobody could keep.
/// GET keeps the bare `to_dict()` shape.
const OK_LEAD: &str = r#""ok":true,"#;

/// Lock, render into a stack buffer, RELEASE, then send.
///
/// The order matters and is the whole reason this is a function rather than
/// three lines at each call site: a chunked send blocks for up to
/// `send_wait_timeout` per flush, and the interval executor takes this same
/// lock every tick under a 2 s watchdog. Holding it across the socket write
/// would let a client that stops reading reboot the device.
pub(crate) fn respond_state(req: *mut sys::httpd_req_t, lead: &str) -> sys::esp_err_t {
    let mut buf = [0u8; STATE_BUF];
    let n = {
        let p = lock(&crate::CTX.program);
        render_state(&mut buf, &p, lead)
    };
    respond_rendered(req, &buf, n)
}

fn respond_rendered(req: *mut sys::httpd_req_t, buf: &[u8], n: Option<usize>) -> sys::esp_err_t {
    match n {
        Some(n) => respond(req, c"200 OK", &buf[..n]),
        None => respond(
            req,
            c"500 Internal Server Error",
            br#"{"ok":false,"error":"state too large to render"}"#,
        ),
    }
}

/// Run a plan produced by a program operation, under the safety lock.
///
/// Called with the PROGRAM lock already held — that is the mandatory order
/// (`program` then `guarded`, see `context.rs`) and the reason the decision
/// and the belt command cannot be interleaved with a concurrent tick.
pub(crate) fn drive(plan: Plan, release_belt: bool) -> Result<usize, control::Reject> {
    if plan.is_empty() && !release_belt {
        return Ok(0);
    }
    let now = crate::CTX.clock.now();
    let mut g = lock(&crate::CTX.guarded);
    apply_plan(&mut g, plan, release_belt, now)
}

/// Who is asking [`route_motion`] to move the belt.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum MotionOrigin {
    /// `POST /api/speed` / `POST /api/incline`.
    App,
    /// The coach's `set_speed` / `set_incline`, applied seconds after the
    /// turn was accepted (always with a fence).
    Coach,
    /// An FTMS Control Point SetTargetSpeed / SetTargetInclination while a
    /// program runs (`ble::ftms::apply_for`; with nothing running BLE keeps its
    /// own lease and never comes here). Pi parity: the daemon's write holds
    /// until the next interval, i.e. an override. It is NOT the app: it never
    /// renews an app deadman, and it never resumes a paused run.
    Ble,
}

/// Why [`route_motion`] did not move the belt.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum MotionReject {
    /// The fence's stop epoch is no longer the device's: a Stop, reset or
    /// console takeover happened after the deferred request was accepted.
    Stale,
    /// `control::command` refused, for its own reason.
    Control(control::Reject),
    /// A console press paused the running program: the belt is the person's
    /// on the console, and only an explicit Resume (the pause toggle or the
    /// coach's resume) takes it back. A motion is not a Resume (owner
    /// decision). Refused before anything is recorded or commanded.
    ConsoleHasBelt,
}

/// Whether a console takeover is why the executor is inhibited: the serial
/// task stamps `executor_inhibited_at` with the press, and only an accepted
/// Start/Resume clears it (with the inhibit). A deadman expiry, TREAD_OK loss
/// or a stale console inhibits the executor too, but leaves no stamp.
fn console_has_belt(g: &Guarded) -> bool {
    g.executor_inhibited && g.executor_inhibited_at.is_some()
}

/// App and coach motion: the ONE entry point for it (Pi-parity plan v2, hook
/// H5; semantics WP-A). `server.py::_apply_speed` / `_apply_incline`, rule
/// for rule:
///
/// * **Speed 0 is a Stop** (critic A1). It goes to the ONE stop path,
///   `stop_program_and_belt` -> `control::stop_belt`: the program (if any)
///   stops, the belt is zeroed and released, and the session recorder ends
///   the session as `user_stop` because nothing is live any more. It never
///   splits a "Seg N" at zero, and it never starts a relay transfer.
/// * **A program is running.** The motion is commanded through the
///   EXECUTOR's lease ([`control::command_program_motion`], which never
///   mints, so a lost lease answers "explicit resume required") and then
///   recorded: a MANUAL program is split (`ProgramState::split_for_manual`),
///   a STRUCTURED one gets a per-interval override that the next boundary
///   ends. The lease is unchanged, so an app-started run keeps its deadman.
///   While PAUSED an incline is recorded and nothing moves; a positive APP or
///   COACH speed is "go" and resumes the run at it. Not after a CONSOLE
///   TAKEOVER: then the belt is the person's on the console, a speed is
///   refused ([`MotionReject::ConsoleHasBelt`]) and only an explicit Resume
///   restarts the run (owner decision).
/// * **BLE** ([`MotionOrigin::Ble`], only while a program runs): the same
///   override/split under the executor's lease, which BLE never takes, never
///   renews and never mints. It does not renew an app deadman (BLE renews
///   only a lease BLE commanded), and it never resumes a paused run, whatever
///   paused it (`ExecutorInhibited`, "explicit resume required"): a peer
///   writing every second must not restart an app run the app abandoned.
/// * **Nothing is running and the speed is positive** -> `ensure_manual`:
///   a "60-Min Manual" program at that speed, started under the app's 4 s
///   deadman ([`LeaseKind::AppDeadman`]). Every workout has a program.
/// * **Incline with nothing running** -> the app's manual lease, exactly as
///   before: the Pi does not create a program for an incline either.
///
/// Values that would be written into a program are checked against the
/// program's own range (0.5-12 mph, 0-15 %) BEFORE anything changes, because
/// `program_core` clamps what it stores and a clamped command would run a
/// different speed than the one asked for. That is the only check here; the
/// controller still clamps and refuses on its own.
///
/// NOT FOR STOP OR PAUSE. Those go through `drive_stop` / `pause_transaction`
/// and must stay impossible to deny; the FTMS Stop/Pause opcode is
/// `ble::ftms::stop_the_belt`, never this. With NO program running an FTMS
/// write stays on `control::command_ftms` (BLE's own lease), so a BLE write
/// never creates a program.
///
/// `fence` is the stop epoch a DEFERRED request was accepted under (the
/// coach's). It is checked under the SAME guarded hold as everything that
/// follows, after due safety deadlines are advanced, so a Stop that lands
/// between the check and the command cannot be missed. With a relay fault
/// latched the fence is skipped and the controller's own refusal is the
/// answer (see `control::StopEpoch` on why the epoch moves continually then).
///
/// LOCK ORDER: `program`, then `guarded`, both held throughout, so the
/// decision, the command and the program edit are one atomic act against the
/// executor's tick. No caller may hold either lock when calling this.
pub(crate) fn route_motion(
    origin: MotionOrigin,
    speed: Option<SpeedTenths>,
    incline: Option<InclineHalfPct>,
    fence: Option<StopEpoch>,
) -> Result<(), MotionReject> {
    if control::PROXY_ONLY {
        return Err(MotionReject::Control(control::Reject::ProxyOnly));
    }
    let crate::context::ProgramGuarded { mut p, mut g, program_now, now } =
        crate::context::lock_program_guarded_at();
    route_motion_in(origin, &mut p, &mut g, speed, incline, fence, program_now, now)
}

/// [`route_motion`] inside the program and guarded holds the caller already
/// has, for `ble::ftms::apply_for`, which decides "is a program running?" and
/// commands under the same holds. Both readings must be taken inside them
/// ([`crate::context::ProgramGuarded`]): `program_now` is what a recorded
/// motion commits to the program clock, `now` is the safety decision time.
#[allow(clippy::too_many_arguments)]
pub(crate) fn route_motion_in(
    origin: MotionOrigin,
    p: &mut ProgramState,
    g: &mut Guarded,
    speed: Option<SpeedTenths>,
    incline: Option<InclineHalfPct>,
    fence: Option<StopEpoch>,
    program_now: Micros,
    now: Micros,
) -> Result<(), MotionReject> {
    if control::PROXY_ONLY {
        return Err(MotionReject::Control(control::Reject::ProxyOnly));
    }
    // BLE DURING A CONSOLE TAKEOVER HOLD: refused outright, a zero target
    // included. The device is not driving (the console is), so a zero stops
    // nothing; ending the held program would only let the peer's next
    // positive write take the belt on its own lease without a Resume (codex).
    // The FTMS Stop opcode (`ble::ftms::stop_the_belt`) is the undeniable
    // stop and never comes here.
    if origin == MotionOrigin::Ble && p.running() && console_has_belt(g) {
        return Err(MotionReject::ConsoleHasBelt);
    }
    // Owner decision #3: FTMS is read-only during active Treddy-owned programs
    // unless `ftms_override_allowed` is enabled. FTMS `STOP` (speed == 0) is
    // always honored below.
    if origin == MotionOrigin::Ble
        && speed != Some(SpeedTenths::ZERO)
        && p.running()
        && control::executor_is_treddy(g)
        && !crate::session_runtime::ftms_override_allowed()
    {
        return Err(MotionReject::Control(control::Reject::NotOwner));
    }
    // A zero is a Stop, and a Stop is never stale and never denied: applying
    // one late can only stop a belt, so the fence does not apply to it.
    if speed == Some(SpeedTenths::ZERO) {
        let plan = p.stop();
        return if stop_program_and_belt(g, plan, now) {
            Ok(())
        } else {
            Err(MotionReject::Control(control::Reject::Refused))
        };
    }

    // An app deadman that ran out is a stop that happened BEFORE this
    // request is judged: record it first, so a fenced (coach) request
    // accepted before it is stale rather than restarting the run.
    control::expire_app_deadman(g, now);
    if let Some(accepted) = fence {
        let epoch = control::stop_epoch_after_due(g, now);
        if !g.controller.fault_latched() && epoch != accepted {
            return Err(MotionReject::Stale);
        }
    }

    if p.running() {
        // A CONSOLE TAKEOVER paused it: the belt is the person's. No speed
        // from anyone, and nothing at all from BLE, may take it back; an
        // app incline is still only recorded (below), as for any pause.
        // Checked before the range so the answer is the true reason. Also
        // covers the up-to-1 s before the executor's tick marks it paused.
        if console_has_belt(g) && (speed.is_some() || origin == MotionOrigin::Ble) {
            return Err(MotionReject::ConsoleHasBelt);
        }
        let (cur_speed, cur_incline) = p.motion_of_current().unwrap_or((
            g.controller.speed_tenths(),
            g.controller.incline_half_percent(),
        ));
        let sp = speed.unwrap_or(cur_speed);
        let inc = incline.unwrap_or(cur_incline);
        if !in_program_range(sp, inc) {
            return Err(MotionReject::Control(control::Reject::Refused));
        }
        if p.paused() {
            // BLE never resumes a run (see the doc above): explicit resume
            // required, and nothing is recorded or commanded.
            if origin == MotionOrigin::Ble {
                return Err(MotionReject::Control(control::Reject::ExecutorInhibited));
            }
            // An incline alone is recorded and does not start a held belt.
            if speed.is_none() {
                record_motion(p, program_now, sp, inc);
                return Ok(());
            }
            // A POSITIVE SPEED IS "GO": it resumes the paused run, through
            // the ordinary entry (fenced above, refused by a latched fault,
            // re-minting the program's own lease kind), and then commands
            // and records the new setting below, in the same hold. That is
            // the Pi (`_apply_speed` while paused drives the belt) and what
            // an app speed did here before WP-A after any safety stop or
            // deadman expiry: a new command takes the held belt. Resumed
            // FIRST, so a refused entry leaves the workout unchanged.
            resume_transaction_in(p, g, now, LeaseKind::AppDeadman)
                .map_err(MotionReject::Control)?;
        }
        // Only the APP's own command is evidence the app is there. A coach
        // reply runs up to 45 s after the turn was accepted, so it must not
        // extend the deadman from the time it happens to run; a BLE peer is
        // not the app at all (the app deadman answers to the app only).
        let renew = origin == MotionOrigin::App;
        control::command_program_motion(g, sp, inc, now, renew)
            .map_err(MotionReject::Control)?;
        record_motion(p, program_now, sp, inc);
        return Ok(());
    }

    // BLE with nothing running keeps its own lease (`control::command_ftms`,
    // decided by the caller under these same holds) and never creates a
    // program. Refused rather than routed, should a caller ever get it wrong.
    if origin == MotionOrigin::Ble {
        return Err(MotionReject::Control(control::Reject::NotOwner));
    }

    match speed {
        Some(sp) => {
            let inc = incline.unwrap_or_else(|| g.controller.incline_half_percent());
            if !in_program_range(sp, inc) {
                return Err(MotionReject::Control(control::Reject::Refused));
            }
            ensure_manual(p, g, sp, inc, now).map_err(MotionReject::Control)
        }
        None => {
            let sp = g.controller.speed_tenths();
            let inc = incline.unwrap_or_else(|| g.controller.incline_half_percent());
            control::command(g, sp, inc, now)
                .map_err(MotionReject::Control)
        }
    }
}

/// Record an app/coach motion in the running program: a manual run is split,
/// and a split that cannot record it (the segment ends this second, or a
/// structured program) falls back to the override, so it is never dropped.
fn record_motion(p: &mut ProgramState, now: Micros, speed: SpeedTenths, incline: InclineHalfPct) {
    if !p.split_for_manual(now, speed, incline) {
        p.set_override(speed, incline);
    }
}

/// Whether a motion may be written into a program as asked: the range a
/// stored interval holds without clamping (`program_core::model`).
fn in_program_range(speed: SpeedTenths, incline: InclineHalfPct) -> bool {
    use program_core::model::{MAX_INCLINE_HALF, MAX_SPEED_TENTHS, MIN_SPEED_TENTHS};
    (MIN_SPEED_TENTHS..=MAX_SPEED_TENTHS).contains(&speed.get())
        && (0..=MAX_INCLINE_HALF).contains(&incline.get())
}

/// `workout_session.py::ensure_manual`: load a "60-Min Manual" program at
/// `speed`/`incline` and start it under the app deadman, in the caller's
/// program and guarded holds.
///
/// A manual lease the app (an incline command) or a BLE peer holds is handed
/// to the program first: `control::release` is the hand-back hold, so the
/// program then commands the held belt directly, without a relay transfer.
/// Not during a normal exit, which must finish first (releasing into it would
/// turn it into an emergency stop); the entry would refuse it anyway.
///
/// Like Quick Start it writes no history entry (the Pi's `ensure_manual` does
/// not), and it CLEARS the current one, because it replaces the loaded
/// program: otherwise the session recorder would checkpoint this run into
/// whatever was loaded before it.
///
/// NEVER INLINED: it builds a ~1 KB `Program` on the stack, and
/// `route_motion_in` also runs on the NimBLE host task (an FTMS write during a
/// program), which never reaches this branch and must not reserve its frame.
#[inline(never)]
fn ensure_manual(
    p: &mut ProgramState,
    g: &mut Guarded,
    speed: SpeedTenths,
    incline: InclineHalfPct,
    now: Micros,
) -> Result<(), control::Reject> {
    take_manual_lease(g, now)?;
    crate::net::session::set_current(&safety_core::FixedStr::new());
    p.load(manual_program(speed, incline, 60));
    start_transaction_in(p, g, now, 0, 0, LeaseKind::AppDeadman)
}

/// Hand a manual lease (the app's incline, or a BLE peer's) to the app-started
/// run about to begin: `ensure_manual` and Quick Start. A no-op when no
/// manual lease holds the belt. Refused during a normal exit, which must
/// finish first.
fn take_manual_lease(g: &mut Guarded, now: Micros) -> Result<(), control::Reject> {
    use safety_core::safety::controller::SafeMode;
    if matches!(
        g.controller.mode(),
        SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback
    ) {
        return Err(control::Reject::ExitInProgress);
    }
    control::release(g, control::Surface::Http, now);
    Ok(())
}

/// Prepare, safely enter, then commit a program Start under program→guarded.
///
/// `kind` is the lease the program will run under ([`LeaseKind`]), recorded
/// on the program when the Start commits so a later Resume re-mints it. A
/// restart of the SAME program keeps a stricter kind it already had, and a
/// MANUAL program always takes the app deadman however it is entered (posted
/// to `/api/program/start`, or resumed from history): a manual run answers to
/// the app (`ProgramState::entry_lease_kind`).
pub(crate) fn start_transaction(
    p: &mut ProgramState,
    now: Micros,
    resume_interval: usize,
    resume_elapsed: i64,
    kind: LeaseKind,
) -> Result<(), control::Reject> {
    let mut g = lock(&crate::CTX.guarded);
    start_transaction_in(p, &mut g, now, resume_interval, resume_elapsed, kind)
}

/// [`start_transaction`] inside a guarded hold the caller already has, for
/// [`route_motion`], whose checks and entry must be one hold.
fn start_transaction_in(
    p: &mut ProgramState,
    g: &mut Guarded,
    now: Micros,
    resume_interval: usize,
    resume_elapsed: i64,
    kind: LeaseKind,
) -> Result<(), control::Reject> {
    let prepared = p.prepare_start(now, resume_interval, resume_elapsed);
    if prepared.plan().is_empty() {
        return Err(control::Reject::Refused);
    }
    let kind = p.entry_lease_kind(kind);
    match apply_program_entry(g, prepared.plan(), now, kind) {
        Ok(_) => {
            // The accepted acquisition and sticky-inhibit clear are one
            // guarded act. No ordinary executor tick can observe a gap.
            g.executor_inhibited = false;
            g.executor_inhibited_at = None;
            p.commit_start(prepared);
            p.set_lease_kind(kind);
            Ok(())
        }
        Err(reject) => {
            g.executor_inhibited = true;
            Err(reject)
        }
    }
}

/// Resume a safety/user-paused program with the same atomic entry contract.
///
/// The lease re-minted is the strictest of `kind`, the program's own and the
/// deadman every MANUAL program takes ([`ProgramState::entry_lease_kind`]): a
/// Resume, from the app or the coach, can never turn an app-started manual
/// run into one that outlives the app.
pub(crate) fn resume_transaction(
    p: &mut ProgramState,
    now: Micros,
    kind: LeaseKind,
) -> Result<(), control::Reject> {
    let mut g = lock(&crate::CTX.guarded);
    resume_transaction_in(p, &mut g, now, kind)
}

/// [`resume_transaction`] inside a guarded hold the caller already has.
fn resume_transaction_in(
    p: &mut ProgramState,
    g: &mut Guarded,
    now: Micros,
    kind: LeaseKind,
) -> Result<(), control::Reject> {
    let prepared = p.prepare_resume(now);
    if prepared.plan().is_empty() {
        return Err(control::Reject::Refused);
    }
    let kind = p.entry_lease_kind(kind);
    match apply_program_entry(g, prepared.plan(), now, kind) {
        Ok(_) => {
            g.executor_inhibited = false;
            g.executor_inhibited_at = None;
            p.commit_resume(prepared);
            Ok(())
        }
        Err(reject) => {
            g.executor_inhibited = true;
            Err(reject)
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum PauseOutcome {
    Paused,
    NotRunning,
}

/// Pause only after the zero-speed command was accepted.
///
/// `NotRunning` is a Pi-level semantic no-op, not a safety rejection. Keeping
/// it outside `control::Reject` lets HTTP preserve the existing 200/ok:false
/// contract while genuine controller refusals remain 409.
pub(crate) fn pause_transaction(
    p: &mut ProgramState,
    now: Micros,
) -> Result<PauseOutcome, control::Reject> {
    if !p.running() {
        return Ok(PauseOutcome::NotRunning);
    }
    let plan = p.prepare_pause();
    let mut g = lock(&crate::CTX.guarded);
    if let Err(reject) = apply_plan(&mut g, plan, false, now) {
        let executor_owns = control::owner(&g, control::Surface::Executor)
            .identity()
            .is_some_and(|id| g.controller.owner() == Some(id));
        let motion_already_zero = g.controller.mode() == safety_core::safety::controller::SafeMode::Proxy
            || g.controller.speed_tenths().is_zero();
        if !executor_owns && motion_already_zero {
            g.executor_inhibited = true;
            let pause_at = g.executor_inhibited_at.unwrap_or(now);
            if !p.paused() {
                let _ = p.tick(pause_at);
            }
            let _ = p.pause_due_to_safety(pause_at);
            control::note_user_pause(&mut g);
            let mode_code = crate::log::safe_mode_code(g.controller.mode());
            let iv = p.current_interval().min(u8::MAX as usize) as u8;
            drop(g);
            crate::log::record_flight(crate::log::FlightEvent::PauseSync {
                mode: mode_code,
                iv,
            });
            crate::logw!("pgm:psync");
            return Ok(PauseOutcome::Paused);
        }
        return Err(reject);
    }
    // The app's Stop on a running program IS this pause, and the executor
    // keeps its lease through it, so neither `stop_belt` nor `release` runs:
    // without this a coach Resume/Start accepted before the press restarted
    // the belt (sweep M2, integration review). Same guarded hold as the zero.
    control::note_user_pause(&mut g);
    p.commit_pause(now);
    Ok(PauseOutcome::Paused)
}

/// The WHOLE meaning of Stop: the program's plan, and then the belt itself.
///
/// ONE function so `POST /api/program/stop` and the coach's `stop_treadmill`
/// cannot drift. Before this existed, both drove `ProgramState::stop()`'s plan
/// and nothing else — which is empty when no program is running, so a manually
/// commanded belt kept its speed and the coach's transcript still said
/// "treadmill stopped".
///
/// Called with the PROGRAM lock held, like [`drive`], and takes the safety lock
/// ONCE for both halves so nothing can command the belt in between.
///
/// Returns whether the belt is now commanded to zero.
/// The answer to a Stop (or the app's pause-as-Stop) that left motion
/// commanded.
const STOP_FAILED_BODY: &[u8] =
    br#"{"ok":false,"error":"the belt could not be stopped; use the treadmill console"}"#;

pub(crate) fn drive_stop(plan: Plan) -> bool {
    let now = crate::CTX.clock.now();
    let mut g = lock(&crate::CTX.guarded);
    crate::tasks::interval_executor::stop_program_and_belt(&mut g, plan, now)
}

// ---------------------------------------------------------------------------
// Body reading for the program-sized endpoints.
//
// `net::api::read_body` caps at 128 bytes, which is right for `{"value":3.0}`
// and far too small for a workout. This one admits a full slot and reads into
// it. The lease is HELD across the parse — unlike the small path, which copies
// out and releases immediately — because the parse reads directly from the
// slot and never copies the body a second time.
// ---------------------------------------------------------------------------

/// Outcome of reading a program body. `Answered` means the refusal has already
/// been sent.
enum Body {
    Parsed(Program),
    Answered,
    /// No body at all — `POST /api/program/start` with nothing in it.
    Empty,
}

/// SAFETY-FREE apart from the two FFI calls it makes; see each site.
fn read_program(req: *mut sys::httpd_req_t) -> Body {
    // SAFETY: reading a scalar field of a live request.
    let declared = unsafe { (*req).content_len };
    if declared == 0 {
        return Body::Empty;
    }

    // ADMISSION FIRST — nothing is read before the budget says yes. A body
    // that will not fit a slot is 413 before a byte is parsed.
    let mut lease = match reqbudget::admit(declared) {
        Ok(l) => l,
        Err(reqbudget::Refusal::TooLarge) => {
            crate::net::api::respond_and_close(
                req,
                c"413 Payload Too Large",
                br#"{"ok":false,"error":"program too large"}"#,
            );
            return Body::Answered;
        }
        Err(reqbudget::Refusal::Busy) => {
            crate::net::api::respond_and_close(
                req,
                c"503 Service Unavailable",
                br#"{"ok":false,"error":"server busy"}"#,
            );
            return Body::Answered;
        }
    };

    // The WHOLE read is bounded, not each recv — see `net::api::Deadline`. A
    // program body is the largest thing this server accepts, so it is also the
    // easiest one to dribble.
    let deadline = crate::net::api::Deadline::start();
    let mut got = 0usize;
    while got < declared {
        if deadline.expired() {
            crate::net::api::abandon_body(req);
            return Body::Answered;
        }
        let buf = lease.buf();
        // SAFETY: `buf` is a live exclusive borrow of a slot that admission
        // proved is at least `declared` bytes; IDF writes at most the length
        // we pass, at an offset inside it.
        let n = unsafe {
            sys::httpd_req_recv(
                req,
                buf.as_mut_ptr().add(got) as *mut core::ffi::c_char,
                declared - got,
            )
        };
        if n <= 0 {
            crate::net::api::respond_and_close(
                req,
                c"400 Bad Request",
                br#"{"ok":false,"error":"short body"}"#,
            );
            return Body::Answered;
        }
        got += n as usize;
    }

    match json::parse_program(&lease.buf()[..got]) {
        Ok(p) => Body::Parsed(p),
        Err(e) => {
            let msg: &[u8] = match e {
                json::ParseError::TooManyIntervals => {
                    br#"{"ok":false,"error":"too many intervals"}"#
                }
                json::ParseError::NoIntervals => {
                    br#"{"ok":false,"error":"program has no intervals"}"#
                }
                json::ParseError::MissingField => {
                    br#"{"ok":false,"error":"interval missing duration, speed or incline"}"#
                }
                json::ParseError::NumberOutOfRange => {
                    br#"{"ok":false,"error":"number out of range"}"#
                }
                json::ParseError::Malformed => br#"{"ok":false,"error":"malformed program"}"#,
            };
            respond(req, c"400 Bad Request", msg);
            Body::Answered
        }
    }
}

// ---------------------------------------------------------------------------
// Handlers. `user_ctx` selects the verb so nine POST routes share one function
// — the same trick `motion_handler` uses for speed vs incline.
// ---------------------------------------------------------------------------

const V_LOAD: usize = 0;
const V_START: usize = 1;
const V_STOP: usize = 2;
const V_PAUSE: usize = 3;
const V_SKIP: usize = 4;
const V_PREV: usize = 5;
const V_EXTEND: usize = 6;
const V_ADJUST: usize = 7;
const V_QUICK: usize = 8;
const V_RESET: usize = 9;

// THE TWO IDF ENTRY POINTS ARE THIN ON PURPOSE.
//
// `check_unsafe_budget.py` attributes every source line of an
// `unsafe extern "C" fn` to the unsafe budget, and that is the right rule: the
// whole body of such a function runs with the compiler's guarantees relaxed.
// So each one below does the minimum an IDF callback must — read the one raw
// field it needs — and hands off to a SAFE function. The logic that decides
// what happens to the belt is not inside an unsafe region.

/// GET /api/program.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn get_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    get_impl(req)
}

/// Every POST verb; `user_ctx` selects which.
///
/// SAFETY: `req` is live for the call. Reading `user_ctx` reads a scalar field
/// this module itself set at registration; nothing derived from `req` is
/// retained.
unsafe extern "C" fn post_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    post_impl(req, (*req).user_ctx as usize)
}

fn get_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut buf = [0u8; STATE_BUF];
    let n = {
        let p = lock(&crate::CTX.program);
        render_state(&mut buf, &p, "")
    };
    respond_rendered(req, &buf, n)
}

fn post_impl(req: *mut sys::httpd_req_t, verb: usize) -> sys::esp_err_t {
    // The app's stop lane: never closed to make room for another session.
    if matches!(verb, V_STOP | V_PAUSE) {
        crate::net::http::mark_stop_lane(req);
    }
    // These actions have no body in the Pi/app contract. Reject and close a
    // declared body before any program or belt effect; an ordinary response
    // would leave IDF purging it on the sole worker with only a per-recv
    // timeout, which a one-byte dribbler can refresh forever.
    if matches!(verb, V_STOP | V_PAUSE | V_SKIP | V_PREV | V_RESET) && reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let pause_action = if verb == V_PAUSE {
        let mut uri = [0u8; 128];
        let Some(uri_n) = crate::net::debug::request_uri(req, &mut uri) else {
            return respond(
                req,
                c"400 Bad Request",
                br#"{"ok":false,"error":"request URI too long"}"#,
            );
        };
        match crate::net::debug::parse_pause_action_query(&uri[..uri_n]) {
            Some(a) => a,
            None => {
                return respond(
                    req,
                    c"400 Bad Request",
                    br#"{"ok":false,"error":"action must be pause or resume"}"#,
                );
            }
        }
    } else {
        crate::net::debug::PauseAction::Toggle
    };
    // The proxy-only build: a workout timer may not run while the console
    // drives the belt. Refused before the body is read or anything is loaded.
    if !crate::control::may_start_program() && matches!(verb, V_START | V_QUICK) {
        return respond(req, c"409 Conflict", crate::net::api::PROXY_ONLY_BODY);
    }

    // Bodies are read BEFORE the program lock is taken. `httpd_req_recv` can
    // block on a dribbling client for up to `recv_wait_timeout`, and holding
    // the program lock across that would stall the interval executor — the one
    // task that must never wait on the network.
    let program = match verb {
        V_LOAD | V_START => match read_program(req) {
            Body::Answered => return sys::ESP_OK,
            Body::Parsed(p) => Some(p),
            Body::Empty => None,
        },
        _ => None,
    };

    // `server.py::_add_to_history` — every program that is LOADED is
    // remembered, not only ones that are saved. Done here, before the program
    // lock is taken, so a 4 KB sector erase never sits inside the critical
    // section the interval executor contends for.
    //
    // Quick Start is deliberately excluded, exactly as on the Pi:
    // `ensure_manual` does not write history, and a lobby full of "Quick
    // Start" entries would evict the workouts the user actually built.
    let history_id = program
        .as_ref()
        .and_then(|p| crate::net::records::record_loaded(p, ""));

    // Small-body verbs read their scalar exactly the way `/api/speed` does.
    let mut small_buf = [0u8; MAX_CMD_BODY];
    let small_len = match verb {
        V_EXTEND | V_ADJUST | V_QUICK => match read_body(req, &mut small_buf) {
            Some(n) => n,
            None => return sys::ESP_OK, // already answered
        },
        _ => 0,
    };
    let small = &small_buf[..small_len];

    if verb == V_LOAD && program.is_none() {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"no program in body"}"#,
        );
    }

    // WHICH VERBS REPLACE THE LOADED PROGRAM. This is the question the history
    // id has to be republished against, and answering it by "did a history
    // write happen?" was a defect rather than a shortcut: Quick Start reads no
    // program body, so `record_loaded` was never called, `set_current` was
    // never called either, and CURRENT_HISTORY still named the program that
    // was LOADED BEFORE IT. The session recorder then checkpointed the Quick
    // Start's interval, elapsed time and `completed` into that entry —
    // MEASURED: a 1-minute Quick Start marked an untouched 60-minute program
    // completed, which refuses `/resume` for it forever. The same hole swallows
    // a genuinely new program whenever `record_loaded` returns None (the
    // reqbudget pool momentarily full, or the ring write failed).
    //
    // So it is an ELSE, not an omission: a verb that replaces the program
    // publishes the new id or CLEARS it. `V_START` WITHOUT a body deliberately
    // does not, because it does not replace anything — it starts what
    // `/api/programs/history/{id}/load` just installed, and clearing there
    // would throw away the entry the run is supposed to be written back to.
    let replaces_program =
        matches!(verb, V_LOAD | V_QUICK | V_RESET) || (verb == V_START && program.is_some());

    let now = crate::CTX.clock.now();
    let mut p = lock(&crate::CTX.program);
    // UNDER THE PROGRAM LOCK, in the same hold as the `load` below. The
    // session recorder reads the program and this id together while holding
    // the same lock, so it can never write one program's progress into the
    // other's history entry.
    if replaces_program {
        match history_id.as_ref() {
            Some(id) => crate::net::session::set_current(id),
            None => crate::net::session::set_current(&safety_core::FixedStr::new()),
        }
    }

    let (plan, release_belt, error): (Plan, bool, Option<&[u8]>) = match verb {
        V_LOAD => {
            // Loading over a RUNNING program stops it first, belt and all.
            // Python's `load` only cancels the task; here the belt is ours to
            // stop and leaving it moving under a program that no longer exists
            // is not a state this device will hold.
            let stop = p.stop();
            p.load(program.expect("checked above"));
            (stop, !stop.is_empty(), None)
        }
        V_START => {
            if let Some(prog) = program {
                p.load(prog);
            }
            if p.program().is_none() {
                (
                    Plan::none(),
                    false,
                    Some(br#"{"ok":false,"error":"No program loaded"}"#),
                )
            } else {
                if let Err(reject) = start_transaction(&mut p, now, 0, 0, LeaseKind::AppDeadman) {
                    drop(p);
                    return respond_reject(req, reject);
                }
                (Plan::none(), false, None)
            }
        }
        V_STOP => {
            let plan = p.stop();
            (plan, true, None)
        }
        // `server.py::api_reset`: stop, clear the program, zero the belt.
        V_RESET => (p.reset(), true, None),
        V_PAUSE => {
            use crate::net::debug::PauseAction;
            let result = match pause_action {
                PauseAction::Pause => {
                    if p.running() && p.paused() {
                        Ok(PauseOutcome::Paused)
                    } else {
                        pause_transaction(&mut p, now)
                    }
                }
                PauseAction::Resume => {
                    if p.running() && !p.paused() {
                        Ok(PauseOutcome::Paused)
                    } else if p.paused() {
                        resume_transaction(&mut p, now, LeaseKind::AppDeadman)
                            .map(|()| PauseOutcome::Paused)
                    } else {
                        drop(p);
                        return respond(
                            req,
                            c"200 OK",
                            br#"{"ok":false,"error":"No paused program"}"#,
                        );
                    }
                }
                PauseAction::Toggle => {
                    if p.paused() {
                        resume_transaction(&mut p, now, LeaseKind::AppDeadman)
                            .map(|()| PauseOutcome::Paused)
                    } else {
                        pause_transaction(&mut p, now)
                    }
                }
            };
            match result {
                Ok(PauseOutcome::Paused) => {}
                Ok(PauseOutcome::NotRunning) => {
                    // NO PROGRAM TO PAUSE STILL OWES THE BELT A STOP (sweep
                    // H1). The app's Stop button sends THIS verb, and with no
                    // program running it was a no-op: a manual belt
                    // (`/api/speed`, BLE) kept its speed while the connected
                    // /ws client renewed its lease every second, indefinitely.
                    // The Pi's `_apply_pause_toggle` always ends in
                    // `_hw_set_speed(0)`, so this does what Stop does, through
                    // the same function. The body keeps its 200 `ok:false`
                    // shape: no program was paused, and the app ignores it.
                    // Like V_STOP/V_RESET, a Stop that left motion commanded
                    // never answers as if it worked (safety sweep H3).
                    let stopped = drive_stop(Plan::none());
                    drop(p);
                    if !stopped {
                        return respond(req, c"409 Conflict", STOP_FAILED_BODY);
                    }
                    return respond(
                        req,
                        c"200 OK",
                        br#"{"ok":false,"error":"No program running"}"#,
                    );
                }
                Err(reject) => {
                    drop(p);
                    return respond_reject(req, reject);
                }
            }
            (Plan::none(), false, None)
        }
        V_SKIP => {
            let plan = p.skip(now);
            let ended = !p.running();
            (plan, ended, None)
        }
        V_PREV => (p.prev(now), false, None),
        V_EXTEND => {
            let ok = parse_seconds(small, b"seconds").is_some_and(|s| p.extend_current(s));
            if ok {
                (Plan::none(), false, None)
            } else {
                (
                    Plan::none(),
                    false,
                    Some(br#"{"ok":false,"error":"No program running"}"#),
                )
            }
        }
        V_ADJUST => {
            let ok = parse_seconds(small, b"delta_seconds").is_some_and(|s| p.adjust_duration(s));
            if ok {
                (Plan::none(), false, None)
            } else {
                (
                    Plan::none(),
                    false,
                    Some(br#"{"ok":false,"error":"No manual program running"}"#),
                )
            }
        }
        V_QUICK => {
            // `server.py::api_quick_start` -> `sess.ensure_manual()`: one
            // manual interval, started immediately. Defaults match the Pi's
            // `QuickStartRequest` (3.0 mph, 0%, 60 min).
            //
            // THE STOP PLAN IS DRIVEN WITHOUT RELEASING THE BELT, and that is
            // load-bearing. `release_belt=true` here reached
            // `control::release` -> `request_normal_exit`, putting the
            // controller in ExitWaitGap; the new program's plan was then driven
            // IN THE SAME LOCK HOLD, and `control::command` accepted it (it was
            // still the lease owner) but did NOT re-enter emulate, because that
            // only happens from Proxy. The exit then ran to completion, dropped
            // the relay and released the lease, and nothing re-commanded — so a
            // 60-minute Quick Start reported `running:true` at 2.0 mph over a
            // dead belt for an hour, with /api/status advertising a speed the
            // motor was never given.
            //
            // Zeroing via the stop plan is all that is wanted here: the new
            // program's own start plan re-commands under the SAME lease three
            // lines later, which is exactly why V_START never had this bug. If
            // a release is ever wanted it must COMPLETE (mode back to Proxy)
            // before the replacement plan is driven.
            let stop = p.stop();
            if !stop.is_empty() {
                let _ = drive(stop, false);
            }
            p.load(quick_program(small));
            // App-started and manual: the app's 4 s deadman, exactly as the
            // `/api/speed` run `ensure_manual` builds (owner decision), and it
            // takes the belt from an app or BLE manual lease the same way.
            let started = {
                let mut g = lock(&crate::CTX.guarded);
                // Read inside the hold, as every other entry does: a stamp
                // taken before the lock wait can be older than a console
                // frame the serial task recorded meanwhile.
                let now = crate::CTX.clock.now();
                take_manual_lease(&mut g, now).and_then(|()| {
                    start_transaction_in(&mut p, &mut g, now, 0, 0, LeaseKind::AppDeadman)
                })
            };
            if let Err(reject) = started {
                drop(p);
                return respond_reject(req, reject);
            }
            (Plan::none(), false, None)
        }
        _ => (
            Plan::none(),
            false,
            Some(br#"{"ok":false,"error":"unknown verb"}"#),
        ),
    };

    if let Some(msg) = error {
        // `server.py` answers 200 with `{"ok": false, "error": ...}` for these
        // (no program loaded, nothing running, not manual). Keep that shape:
        // the app already handles it, and a 4xx here would be a new contract.
        drop(p);
        return respond(req, c"200 OK", msg);
    }

    // STOP IS THE ONE VERB THAT ALSO OWES THE BELT. Every other verb drives
    // its plan; Stop drives its plan AND zeroes whatever surface still holds
    // the belt, because with no program running the plan is empty and a
    // manually commanded belt kept its speed through a Stop that answered 200.
    // The coach's `stop_treadmill` calls the same function.
    if verb == V_STOP || verb == V_RESET {
        // The answer is what HAPPENED (safety sweep H3): a Stop or Reset that
        // left motion commanded must not answer 200 / `{"ok":true}`.
        if !drive_stop(plan) {
            drop(p);
            return respond(req, c"409 Conflict", STOP_FAILED_BODY);
        }
    } else {
        let _ = drive(plan, release_belt);
    }
    if verb == V_RESET {
        drop(p);
        crate::log::record_flight(crate::log::FlightEvent::Prog {
            verb: 6,
            running: false,
            paused: false,
            iv: 0,
        });
        return respond_reset(req);
    }
    let mut buf = [0u8; STATE_BUF];
    let n = render_state(&mut buf, &p, OK_LEAD);
    let (out_running, out_paused, out_iv) = (
        p.running(),
        p.paused(),
        p.current_interval().min(u8::MAX as usize) as u8,
    );
    drop(p);
    let fverb = match verb {
        V_START => 1,
        V_STOP => 2,
        V_PAUSE => {
            if out_paused {
                3
            } else {
                4
            }
        }
        V_QUICK => 5,
        V_SKIP => 7,
        V_PREV => 8,
        V_EXTEND => 9,
        _ => 0,
    };
    if fverb != 0 {
        crate::log::record_flight(crate::log::FlightEvent::Prog {
            verb: fverb,
            running: out_running,
            paused: out_paused,
            iv: out_iv,
        });
    }
    if matches!(verb, V_START | V_STOP | V_PAUSE | V_QUICK) {
        let vname = match verb {
            V_START => "start",
            V_STOP => "stop",
            V_PAUSE => if out_paused { "pause" } else { "resume" },
            V_QUICK => "quick",
            _ => "other",
        };
        crate::logi!(
            "pgm:{} r={} p={}",
            vname,
            out_running as u8,
            out_paused as u8
        );
    }
    respond_rendered(req, &buf, n)
}

/// The rest of `POST /api/reset`: after the stop, clear a latched relay fault
/// so the device can drive again without a power cycle (bd precor-9_3x-3yk).
///
/// This is the ONLY way a latched fault is acknowledged; no motion command,
/// Start or Resume clears one. The controller decides whether that is safe:
/// `clear_fault` refuses unless the device is in Proxy, outside the release
/// settle window, with the contacts OBSERVED at rest by a qualified bypass
/// run begun after the release, and the machine passes emulate entry's own
/// health checks (TREAD_OK, a fresh console, an idle-low TX line). A welded
/// relay therefore stays latched, and the answer says so rather than
/// reporting a reset that did not happen. The success body is the Pi's,
/// `{"ok": true}`.
fn respond_reset(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let cleared = {
        let mut g = lock(&crate::CTX.guarded);
        // Read INSIDE the hold: a timestamp taken before waiting for the lock
        // could be older than a feedback sample another task recorded
        // meanwhile (codex). It would fail safe, but the order should be right.
        let now = crate::CTX.clock.now();
        let ok = !g.controller.fault_latched() || {
            let idle_low = g.console_uart.tx_idle_low();
            g.controller.clear_fault(now, idle_low)
        };
        g.apply_outputs();
        ok
    };
    if cleared {
        respond(req, c"200 OK", br#"{"ok":true}"#)
    } else {
        respond(
            req,
            c"409 Conflict",
            br#"{"ok":false,"error":"a relay fault is latched and cannot be cleared yet: the contacts are not confirmed at rest or the treadmill is not ready"}"#,
        )
    }
}

pub(crate) fn respond_reject(
    req: *mut sys::httpd_req_t,
    reject: control::Reject,
) -> sys::esp_err_t {
    let (rcode, tag, body): (u8, &str, &[u8]) = match reject {
        control::Reject::NotOwner => (
            1,
            "not_owner",
            br#"{"ok":false,"error":"belt is owned by another control surface"}"#,
        ),
        control::Reject::ExecutorInhibited => (
            2,
            "inhibited",
            br#"{"ok":false,"error":"program executor is safety-paused"}"#,
        ),
        control::Reject::Refused => (
            3,
            "refused",
            br#"{"ok":false,"error":"rejected by safety controller"}"#,
        ),
        control::Reject::ExitInProgress => (
            4,
            "exiting",
            br#"{"ok":false,"error":"normal safety exit is still in progress"}"#,
        ),
        control::Reject::GenerationExhausted => (
            5,
            "gen_exhaust",
            br#"{"ok":false,"error":"control generation exhausted"}"#,
        ),
        control::Reject::ProxyOnly => (6, "proxy_only", crate::net::api::PROXY_ONLY_BODY),
    };
    crate::log::record_flight(crate::log::FlightEvent::Http409 {
        surface: 1,
        reject: rcode,
    });
    crate::logw!("409:{}", tag);
    respond(req, c"409 Conflict", body)
}

/// `{"seconds": -30}` / `{"delta_seconds": 300}`.
///
/// Reuses the value scanner from `/api/speed` by looking for the key first, so
/// there is one number parser on the small-body path rather than two.
fn parse_seconds(body: &[u8], key: &[u8]) -> Option<i64> {
    // Through the SHARED, ANCHORED key scanner. Finding the bare bytes meant
    // `seconds` matched inside `delta_seconds`, so a body aimed at
    // `/adjust-duration` also satisfied `/extend`.
    let hundredths = parse_key_hundredths(body, key)?;
    // Clamp to the Pi's own bound (`Field(ge=-3600, le=3600)`) so a hostile
    // body cannot ask for a year.
    Some((hundredths as i64 / 100).clamp(-3600, 3600))
}

/// `sess.ensure_manual()` — the single-interval free-run program.
fn quick_program(body: &[u8]) -> Program {
    let speed = find_number(body, b"speed").unwrap_or(300); // 3.00 mph
    let incline = find_number(body, b"incline").unwrap_or(0);
    let minutes = find_number(body, b"duration_minutes").unwrap_or(60_00) / 100;
    manual_program(
        SpeedTenths::new(speed / 10),
        InclineHalfPct::new(incline / 50),
        minutes.clamp(1, 300) as u32,
    )
}

/// `workout_session.py::ensure_manual`'s program: `"{N}-Min Manual"`, one
/// manual segment `"Seg 1"` (#40: the Pi never called it "Quick Start").
fn manual_program(speed: SpeedTenths, incline: InclineHalfPct, minutes: u32) -> Program {
    let mut name: safety_core::FixedStr<{ program_core::MAX_PROGRAM_NAME }> =
        safety_core::FixedStr::new();
    name.push_i64(minutes as i64);
    name.push_str("-Min Manual");
    let mut p = Program::new(name.as_str(), true);
    p.push(program_core::Interval::new("Seg 1", minutes * 60, speed, incline));
    p
}

fn find_number(body: &[u8], key: &[u8]) -> Option<i32> {
    // ONE number scanner in the firmware, and it is the anchored one. The
    // unanchored copy that used to live here matched a key inside a VALUE and
    // matched `speed` inside a longer key.
    parse_key_hundredths(body, key)
}

/// Register every program route on the already-started server.
pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    // SAFETY: a type alias only. IDF handlers are `unsafe extern "C"` by
    // signature; naming that type lets the table below hold them uniformly and
    // introduces no unsafe operation of its own.
    type H = unsafe extern "C" fn(*mut sys::httpd_req_t) -> sys::esp_err_t;
    let routes: [(&core::ffi::CStr, u32, H, usize); 11] = [
        (c"/api/program", sys::http_method_HTTP_GET, get_handler, usize::MAX),
        (c"/api/program/load", sys::http_method_HTTP_POST, post_handler, V_LOAD),
        (c"/api/program/start", sys::http_method_HTTP_POST, post_handler, V_START),
        (c"/api/program/stop", sys::http_method_HTTP_POST, post_handler, V_STOP),
        (c"/api/reset", sys::http_method_HTTP_POST, post_handler, V_RESET),
        (c"/api/program/pause", sys::http_method_HTTP_POST, post_handler, V_PAUSE),
        (c"/api/program/skip", sys::http_method_HTTP_POST, post_handler, V_SKIP),
        (c"/api/program/prev", sys::http_method_HTTP_POST, post_handler, V_PREV),
        (c"/api/program/extend", sys::http_method_HTTP_POST, post_handler, V_EXTEND),
        (c"/api/program/adjust-duration", sys::http_method_HTTP_POST, post_handler, V_ADJUST),
        (c"/api/program/quick-start", sys::http_method_HTTP_POST, post_handler, V_QUICK),
    ];
    for (path, method, handler, ctx) in routes {
        let uri = sys::httpd_uri_t {
            uri: path.as_ptr(),
            method,
            handler: Some(handler),
            user_ctx: if ctx == usize::MAX {
                core::ptr::null_mut()
            } else {
                ctx as *mut core::ffi::c_void
            },
            is_websocket: false,
            handle_ws_control_frames: false,
            supported_subprotocol: core::ptr::null(),
        };
        let err = crate::net::http::register_uri(handle, &uri);
        if err != sys::ESP_OK {
            return Err(err);
        }
    }
    Ok(())
}
