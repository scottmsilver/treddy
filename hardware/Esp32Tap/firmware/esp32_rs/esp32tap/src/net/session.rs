//! The session recorder — what turns a workout into a run record.
//!
//! One WDT-supervised 1 s task. It watches the belt and the program, keeps the
//! four metrics `python/workout_session.py` keeps, and writes them to flash:
//! a record once the session passes 5 s, a checkpoint every 30 s carrying
//! `end_reason: "in_progress"`, and a finalisation with the real reason.
//!
//! # Why it is not part of the interval executor
//!
//! Because that task promises never to touch flash, and the promise is
//! load-bearing: it is the task that keeps the belt moving to the plan, and a
//! 4 KB sector erase inside its tick would put flash latency on the path
//! between "this interval is over" and "the motor is told". So the recorder is
//! a separate, lower-priority task in the network tier, and the executor
//! remains unable to name flash at all.
//!
//! # Why it is not part of the HTTP tier either
//!
//! Because a run must be recorded whether or not anybody is connected. The
//! whole point of this device is that a workout survives the tablet walking
//! away; a checkpoint that only happened when a client polled would lose
//! exactly the runs that prove it.
//!
//! # Integer metrics
//!
//! `workout_session.py` accumulates floats. Here every accumulator is an
//! integer in a fine unit and the division happens once, at write time, so the
//! numbers are reproducible and there is no float in the loop. The ACSM
//! equation is ported term for term; see [`Metrics::tick`].
//!
//! # `disconnect` is the safety side ending a session
//!
//! The Pi ends a session `disconnect` when its client's WebSocket drops. This
//! device's sessions do not depend on a client, so the equivalent here is the
//! OWNER going away under a moving belt: a latched fault, a stale console, an
//! emergency stop or a lease loss, i.e. the safety controller cutting the belt
//! with no user Stop recorded (`program_core::metrics::safety_cut`). A user
//! Stop is `user_stop`; a finished program is `program_complete`.
//!
//! # One session across a pause and a hold at zero
//!
//! `live` is `moving || running` (`metrics::session_live`): a user-paused run
//! and a run whose owner was lost (the belt held at 0 until a console press)
//! stay ONE session, and the next Resume does not start another.

use crate::context::{lock, FirmwareContext};
use crate::hal::wdt;
use crate::net::store::{self, Which};
use crate::tasks::delay_ms;
use program_core::metrics::{self, Metrics};
use program_core::record::{EndReason, Run};
use safety_core::FixedStr;
use std::sync::Mutex;

/// `_RUN_SAVE_INTERVAL` in `python/server.py`.
const CHECKPOINT_S: u32 = 30;
/// `server.py` creates no record for a session shorter than this.
const MIN_RUN_S: u32 = 5;

const TICK_MS: u32 = 1000;
// The app's leases are renewed once per tick; the /ws silence window
// (`reqbudget::conn::APP_SILENCE_US`) counts on that period.
const _: () = assert!(reqbudget::conn::APP_RENEW_PERIOD_US == TICK_MS as i64 * 1000);

/// This task's stack, in bytes. Named here rather than at the spawn site so
/// the frame below can be asserted against it at COMPILE time.
///
/// MEASURED, NOT CHOSEN: at 6144 this task overflowed and rebooted the device
/// on one read-modify-write of a stored entry, and a reboot drops the relay.
///
/// THE WEBSOCKET FRAMES ARE NOT IN THIS BUDGET, and that is a consequence of
/// where they are rendered rather than an omission: [`push_frames`] runs on the
/// HTTPD task (see `net::ws`), so its ~2.7 KB of buffers is asserted against
/// `net::http::HTTPD_STACK_BYTES` below. This task only asks.
pub const STACK_BYTES: usize = 12_288;

/// Worst-case frame: the progress write holds one decoded `Entry` while the
/// store hands back another, plus this task's own state, plus slack for the
/// call frames the compiler adds. Level-1 interrupts run on the interrupted
/// task's stack, so the reserve below is not spare.
const FRAME_BYTES: usize = core::mem::size_of::<Session>()
    + 2 * core::mem::size_of::<program_core::record::Entry>()
    + core::mem::size_of::<program_core::record::Head>()
    + core::mem::size_of::<program_core::Program>()
    + 1024;

const _: () = assert!(
    FRAME_BYTES + 2048 < STACK_BYTES,
    "the session recorder's frame plus interrupt reserve no longer fits its \
     stack — raise net::session::STACK_BYTES"
);

/// Stack [`push_frames`] puts on the HTTPD task: the four rendered frames plus
/// the call frames around them.
const PUSH_FRAME_BYTES: usize = crate::net::program::STATE_BUF
    + crate::net::api::STATUS_BUF
    + SESSION_BUF
    + crate::net::hrm::HR_FRAME_BUF
    + crate::net::hrm::SCAN_FRAME_BUF
    + crate::net::coach::WS_FRAME_BUF
    + crate::bus::KV_FRAME_BUF
    + CONNECTION_FRAME_BUF
    + 512;

const _: () = assert!(
    PUSH_FRAME_BYTES + 4096 < crate::net::http::HTTPD_STACK_BYTES as usize,
    "the WebSocket push frame plus mbedtls headroom no longer fits the httpd \
     task stack — raise net::http::HTTPD_STACK_BYTES"
);

// ---------------------------------------------------------------------------
// The live push. See `net::ws` for why it is here and not in a fifth task.
// ---------------------------------------------------------------------------

/// Bytes a `session` frame renders into. Measured longest (six-digit elapsed,
/// three-decimal distance) is ~140; the writer below REFUSES to overflow, so a
/// wrong number here truncates into a dropped frame rather than smashing the
/// stack.
const SESSION_BUF: usize = 256;

struct FrameBuf {
    b: [u8; SESSION_BUF],
    n: usize,
}

impl core::fmt::Write for FrameBuf {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        let x = s.as_bytes();
        if self.n + x.len() > SESSION_BUF {
            return Err(core::fmt::Error);
        }
        self.b[self.n..self.n + x.len()].copy_from_slice(x);
        self.n += x.len();
        Ok(())
    }
}

/// What a `session` frame needs, published for the httpd task to render.
///
/// A FIXED-SIZE VALUE BEHIND A LOCK, not a rendered buffer handed across: the
/// push runs on the httpd task (see `net::ws`) and this task keeps advancing
/// while it does, so a shared BUFFER would be a second writer to the bytes IDF
/// is reading. Six integers copied under a lock cannot be half-written.
#[derive(Clone, Copy, Default)]
struct Snapshot {
    active: bool,
    elapsed_s: u32,
    distance_milli: u32,
    vert_feet_tenths: u32,
    calories_tenths: u32,
    end_reason: Option<EndReason>,
}

static SNAPSHOT: Mutex<Snapshot> = Mutex::new(Snapshot {
    active: false,
    elapsed_s: 0,
    distance_milli: 0,
    vert_feet_tenths: 0,
    calories_tenths: 0,
    end_reason: None,
});

fn publish(s: &Session, active: bool, reason: Option<EndReason>) {
    let mut r = Run::new("", "", false);
    s.metrics.write_into(&mut r);
    *lock(&SNAPSHOT) = Snapshot {
        active,
        elapsed_s: r.elapsed_s,
        distance_milli: r.distance_milli,
        vert_feet_tenths: r.vert_feet_tenths,
        calories_tenths: r.calories_tenths,
        end_reason: reason,
    };
}

/// Render the `session` frame — `WorkoutSession.to_dict()`, field for field.
///
/// `wall_started_at` is `""`, and that is the Pi's own value for a session that
/// has not started rather than an invention: this device has no RTC and no
/// SNTP, so any ISO timestamp here would be a number computed from uptime and
/// presented as a date. The Kotlin model types it `String` with NO default, so
/// it must be PRESENT — an omission throws MissingFieldException and kills the
/// whole frame — but nothing in the app renders it.
///
/// `end_reason` is `String?`; `null` while a session is live is what the Pi
/// sends too.
fn render_session(s: &Snapshot) -> FrameBuf {
    use core::fmt::Write;
    let mut b = FrameBuf {
        b: [0u8; SESSION_BUF],
        n: 0,
    };
    let _ = write!(
        b,
        r#"{{"type":"session","active":{},"elapsed":{}.0,"distance":{}.{:03},"vert_feet":{}.{},"calories":{}.{},"wall_started_at":""#,
        s.active,
        s.elapsed_s,
        s.distance_milli / 1000,
        s.distance_milli % 1000,
        s.vert_feet_tenths / 10,
        s.vert_feet_tenths % 10,
        s.calories_tenths / 10,
        s.calories_tenths % 10,
    );
    let _ = match s.end_reason {
        Some(x) => write!(b, r#"","end_reason":"{}"}}"#, x.as_str()),
        None => b.write_str(r#"","end_reason":null}"#),
    };
    b
}

/// Bytes `GET /api/session` renders into.
pub(crate) const SESSION_JSON_BUF: usize = SESSION_BUF;

/// `GET /api/session` (handler in `net::debug`): the Pi answers it with
/// `WorkoutSession.to_dict()`, which is exactly the `session` frame. One
/// renderer, so the two cannot drift. Returns the body length.
pub(crate) fn render_session_json(out: &mut [u8; SESSION_JSON_BUF]) -> usize {
    let f = render_session(&lock(&SNAPSHOT));
    out[..f.n].copy_from_slice(&f.b[..f.n]);
    f.n
}

/// Bytes the `/ws` `connection` frame renders into:
/// `{"type":"connection","connected":false}` is 40.
const CONNECTION_FRAME_BUF: usize = 48;

/// The last treadmill-connected value a `connection` frame told clients about;
/// `None` until one has been sent, and reset by every new `/ws` handshake so a
/// client that joins during an outage is told, not left with the greeting's
/// `true`.
static LAST_CONN: Mutex<Option<bool>> = Mutex::new(None);

/// A new `/ws` client completed its handshake: make the next push carry the
/// `connection` truth, and ask for that push now rather than at the next 1 s
/// tick. The greeting (`connected:true`) is sent by `net::http`.
pub fn on_ws_connect() {
    *lock(&LAST_CONN) = None;
    crate::net::ws::request_push();
}

/// The Pi's `{"type":"connection","connected":<bool>}` frame, rendered on a
/// treadmill connect/disconnect EDGE only (`connected` is the console-frame
/// freshness `net::api::treadmill_connected` reports).
fn write_connection_frame<W: core::fmt::Write>(out: &mut W) -> core::fmt::Result {
    write_connection_if_changed(out, crate::net::api::treadmill_connected())
}

fn write_connection_if_changed<W: core::fmt::Write>(
    out: &mut W,
    connected: bool,
) -> core::fmt::Result {
    let mut last = lock(&LAST_CONN);
    if *last == Some(connected) {
        return Ok(());
    }
    *last = Some(connected);
    write!(out, r#"{{"type":"connection","connected":{}}}"#, connected)
}

/// Register the session routes. Registers nothing: `GET /api/session` is
/// registered by `net::debug` (WP-D), which renders it through
/// [`render_session_json`] — one route, one renderer. `main` still calls this.
pub fn register(_handle: esp_idf_sys::httpd_handle_t) -> Result<(), esp_idf_sys::esp_err_t> {
    Ok(())
}

/// Push `status`, `program` and `session` down every open WebSocket.
///
/// RUNS ON THE HTTPD TASK, invoked by `net::ws`'s queued work item — never on
/// the recorder. See that module: sending from a second task raced the server's
/// own session teardown over one mbedtls context, intermittently.
///
/// THE APP HAS NO OTHER SOURCE for any of this. Its program-endpoint calls
/// discard their response bodies entirely, so without these three frames the
/// belt moves and the Running screen does not.
///
/// Rendered under the locks, sent OUTSIDE them, exactly as every HTTP handler
/// here does it: a frame send blocks for up to `send_wait_timeout` per socket,
/// and the interval executor takes the program lock every tick under a 2 s
/// watchdog. A program that cannot be rendered is SKIPPED rather than sent
/// truncated — half a workout would decode as a different one.
pub fn push_frames() {
    if !crate::net::ws::any_client() {
        return;
    }
    let mut status = [0u8; crate::net::api::STATUS_BUF];
    let status_n = crate::net::api::render_status(&mut status, "");

    let mut prog = [0u8; crate::net::program::STATE_BUF];
    let prog_n = {
        let p = lock(&crate::CTX.program);
        crate::net::program::render_state(&mut prog, &p, "")
    }
    .unwrap_or(0);

    let sess = render_session(&lock(&SNAPSHOT));

    // The `hr` frame. SENT UNCONDITIONALLY, including when nothing is
    // connected: `TreadmillViewModel.handleMessage` writes `heartRate` from
    // this message, so a device that only ever sent it while a strap was
    // attached would leave the last live bpm frozen on screen after the strap
    // walked away. Zero bpm is what every consumer already reads as "no
    // reading" (`heartRate > 0` gates all three Kotlin call sites).
    let mut hrf = [0u8; crate::net::hrm::HR_FRAME_BUF];
    let hr_n = crate::net::hrm::render_ws(&mut hrf);

    // THE COACH FRAME IS SENT ONCE PER ANSWER, NOT ONCE PER SECOND, and that is
    // the whole reason this static exists. Unlike status/program/session/hr —
    // which are STATE, and where re-sending the same value is how a client that
    // connected late catches up — a coach reply is an EVENT. Repeating it every
    // tick would make the app's chat transcript grow by one identical line a
    // second, forever, and would spend ~900 bytes of the single httpd worker's
    // send budget on nothing.
    //
    // WHICH LATE CLIENTS STILL GET IT, precisely, because "once" alone would be
    // misleading: the counter only advances when a frame is actually SENT, and
    // `push_frames` returns early when no socket is open. So a client that
    // connects after an answer landed with nobody listening DOES receive it, on
    // the next tick. A client that joins a conversation somebody else was
    // already watching does not, and reads it from `GET /api/chat` — which is
    // why that endpoint exists as well as the push.
    //
    // PER CLIENT since bd wxcs: each `/ws` records the newest turn it was
    // actually sent (`WsLiveness::wants`), so a client the push skips this tick
    // (its send buffer full) is sent the turn on a later one; and a client
    // that connects counts as having the newest turn delivered to anyone
    // (`ws::event_marks`).
    let mut coach: FixedStr<{ crate::net::coach::WS_FRAME_BUF }> = FixedStr::new();
    let (turn, coach_n) = if crate::net::ws::wants_any(reqbudget::conn::EVENT_COACH, crate::net::coach::published_turn()) {
        crate::net::coach::render_ws(&mut coach)
    } else {
        (0, 0)
    };
    // `profile_changed`, owed the same way (`net::profile::announce`). Heap.
    let gen = crate::net::profile::generation();
    let profile = if crate::net::ws::wants_any(reqbudget::conn::EVENT_PROFILE, gen) {
        crate::net::profile::pending_event(gen)
    } else {
        None
    };

    // The Pi-parity frames (plan v2, H7), each sized by its owner and counted
    // in `PUSH_FRAME_BYTES` above:
    //  * `kv` frames, the Debug screen's live motor/console feed (WP-C,
    //    `crate::bus`);
    //  * the HRM `scan_result` the app's device picker waits for (WP-G,
    //    `net::hrm`);
    //  * the `connection` frame on a treadmill connect/disconnect edge (WP-B,
    //    here; `net::api::treadmill_connected` is the answer to edge-detect).
    let mut kv: FixedStr<{ crate::bus::KV_FRAME_BUF }> = FixedStr::new();
    let _ = crate::bus::write_kv_frames(&mut kv);
    let mut scan: FixedStr<{ crate::net::hrm::SCAN_FRAME_BUF }> = FixedStr::new();
    let _ = crate::net::hrm::write_scan_result(&mut scan);
    let mut conn: FixedStr<CONNECTION_FRAME_BUF> = FixedStr::new();
    let _ = write_connection_frame(&mut conn);

    // ONE call, so the frames share one budget and one enumeration.
    const MAX_FRAMES: usize = 7 + crate::bus::KV_FRAMES_PER_PUSH;
    let mut frames: [&[u8]; MAX_FRAMES] = [&[]; MAX_FRAMES];
    let mut k = 0;
    // EDGES FIRST (codex, bd wxcs): `scan_result` and `connection` are
    // consumed when rendered, so they go in the first record, where a push
    // that has to stop part-way for a slow client still carries them.
    if !scan.is_empty() {
        frames[k] = scan.as_bytes();
        k += 1;
    }
    if !conn.is_empty() {
        frames[k] = conn.as_bytes();
        k += 1;
    }
    frames[k] = &status[..status_n];
    k += 1;
    if let n @ 1.. = prog_n {
        frames[k] = &prog[..n];
        k += 1;
    }
    frames[k] = &sess.b[..sess.n];
    k += 1;
    frames[k] = &hrf[..hr_n];
    k += 1;
    // `bus` renders up to KV_FRAMES_PER_PUSH frames, newline separated; each
    // is its own WebSocket message (the app decodes one JSON per message).
    for f in kv.as_bytes().split(|b| *b == b'\n').filter(|f| !f.is_empty()) {
        frames[k] = f;
        k += 1;
    }
    let mut events: [crate::net::ws::Event<'_>; 2] = [
        crate::net::ws::Event { kind: reqbudget::conn::EVENT_COACH, id: 0, bytes: &[] },
        crate::net::ws::Event { kind: reqbudget::conn::EVENT_PROFILE, id: 0, bytes: &[] },
    ];
    let mut e = 0;
    if coach_n > 0 {
        events[e] = crate::net::ws::Event { kind: reqbudget::conn::EVENT_COACH, id: turn, bytes: coach.as_bytes() };
        e += 1;
    }
    if let Some(p) = profile.as_deref() {
        events[e] = crate::net::ws::Event { kind: reqbudget::conn::EVENT_PROFILE, id: gen, bytes: p };
        e += 1;
    }
    crate::net::ws::send_all(&frames[..k], &events[..e]);
}

/// Distance in METRES and workout elapsed in seconds, for FTMS Treadmill Data.
///
/// The recorder keeps distance in thousandths of a MILE (`distance_milli`,
/// which is what `record.rs` renders as `x.xx mi` and what the app's session
/// frame carries); FTMS's Total Distance field is metres. The conversion is
/// `ble_core`'s and host-tested — doing it here with a hand-written constant
/// is how a treadmill ends up reporting 1.6x its real distance to Zwift.
///
/// Elapsed SATURATES at `u16::MAX` (18h12m) rather than wrapping: a workout
/// that long is not going to happen, and a wrap would send a client an elapsed
/// time that went backwards.
pub fn ftms_metrics() -> (u32, u16) {
    let s = *lock(&SNAPSHOT);
    (
        ble_core::ftms::miles_milli_to_meters(s.distance_milli),
        s.elapsed_s.min(u16::MAX as u32) as u16,
    )
}

/// The history entry the loaded program came from, so its progress can be
/// written back. Empty when the running program did not come from the store
/// (a quick start, or a program POSTed straight to `/api/program/start`).
static CURRENT_HISTORY: Mutex<FixedStr<{ program_core::record::MAX_ID }>> =
    Mutex::new(FixedStr::new());

pub fn set_current(id: &FixedStr<{ program_core::record::MAX_ID }>) {
    *lock(&CURRENT_HISTORY) = *id;
}

/// Read the current history id. THE CALLER MUST HOLD THE PROGRAM LOCK — the id
/// and the loaded program are one fact, and reading them separately let a
/// checkpoint write one program's progress into the other's entry. The lock
/// order is `program` then this; nothing takes this and then wants `program`.
fn current_locked() -> FixedStr<{ program_core::record::MAX_ID }> {
    *lock(&CURRENT_HISTORY)
}

/// A session in flight. Nothing here is resident when no session is running
/// except the struct itself, which is fixed size.
struct Session {
    metrics: Metrics,
    /// Slot position of this session's run record, once it has one.
    run_pos: Option<usize>,
    id: FixedStr<{ program_core::record::MAX_ID }>,
    program_name: FixedStr<{ program_core::MAX_PROGRAM_NAME }>,
    /// `record::fingerprint` of the program this session is running, captured
    /// when it starts. It is what lets a history entry or a saved workout find
    /// this run afterwards — `program_fingerprint` on the Pi — and it CANNOT be
    /// the program's name: a rename would orphan every run of it.
    program_fp: u64,
    is_manual: bool,
    last_checkpoint_s: u32,
    /// Set once the safety side cut the belt under this session; decides
    /// `disconnect` versus `user_stop` when it ends.
    cut_by_safety: bool,
}

impl Session {
    fn new() -> Session {
        Session {
            metrics: Metrics::new(),
            run_pos: None,
            id: FixedStr::new(),
            program_name: FixedStr::new(),
            program_fp: 0,
            is_manual: false,
            last_checkpoint_s: 0,
            cut_by_safety: false,
        }
    }

    fn run(&self, reason: EndReason, completed: bool) -> Run {
        let mut r = Run::new(self.id.as_str(), self.program_name.as_str(), self.is_manual);
        r.fp = self.program_fp;
        r.end_reason = reason;
        r.program_completed = completed;
        self.metrics.write_into(&mut r);
        r
    }
}

/// Write the run record — creating, checkpointing or finalising it.
///
/// A checkpoint REWRITES THE SAME SLOT (`put_run(Some(pos), …)`). Appending
/// instead would consume the whole 4-slot ring in two minutes of 30-second
/// checkpoints and evict every earlier run, which is the defect this shape
/// exists to prevent.
fn persist(s: &mut Session, reason: EndReason, completed: bool) -> bool {
    // Every slot in flight, or no store. The CALLER retries; reporting success
    // here would leave a finalised run stuck at `in_progress` forever.
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        return false;
    };
    store::with(|st| {
        let buf = lease.buf();
        if s.run_pos.is_none() {
            s.id = st.next_run_id();
        }
        let rec = s.run(reason, completed);
        if !st.put_run(s.run_pos, &rec, buf) {
            return false;
        }
        // Re-find rather than assume: `append` chooses the slot and a replace
        // re-sequences it, so the position that means "this record" is only
        // knowable by looking.
        s.run_pos = st.find_run(rec.id.as_str(), buf);
        s.run_pos.is_some()
    })
    .unwrap_or(false)
}

/// Write the running program's progress back into its history entry, so
/// `/api/programs/history/{id}/resume` can pick the session up where it
/// stopped and `completed` can gate it.
///
/// The program's CURRENT shape (after manual splits and extensions) is handed
/// to `records::write_back_program` FIRST, and the progress fields are then
/// written over whatever that left, so neither write loses the other.
fn persist_progress(
    id: &FixedStr<{ program_core::record::MAX_ID }>,
    program: Option<&program_core::Program>,
    interval: u32,
    elapsed_s: u32,
    completed: bool,
) {
    if id.is_empty() {
        return;
    }
    if let Some(p) = program {
        let _ = crate::net::records::write_back_program(id.as_str(), p);
    }
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        return;
    };
    store::with(|st| {
        let buf = lease.buf();
        if let Some((pos, mut e)) = st.find(Which::History, id.as_str(), buf) {
            e.last_interval = interval;
            e.last_elapsed_s = elapsed_s;
            e.completed = completed;
            st.put(Which::History, Some(pos), &e, buf);
        }
    });
}

pub fn run(ctx: &'static FirmwareContext) -> ! {
    if !wdt::subscribe_current_task() {
        wdt::abort(c"session: task WDT subscribe failed");
    }
    crate::logi!("session recorder started (WDT-supervised)");

    let mut s = Session::new();
    let mut active = false;
    // A finalisation that has not reached flash yet. It is RETRIED every tick
    // until it lands: the budget pool can be momentarily full, and giving up
    // after one attempt would leave a finished run reading `in_progress`
    // forever — which is exactly the state a reader cannot distinguish from a
    // crash mid-workout.
    let mut pending_final: Option<(EndReason, bool)> = None;
    // Why the session that just ended ended, carried into the LAST `session`
    // frame and no further. The Pi's own `to_dict()` reports `end_reason`
    // alongside `active: false`, which is how the app's Running screen knows
    // to run its completion transition rather than just going quiet.
    let mut final_reason: Option<EndReason> = None;
    // Wall time of the previous tick, for the MEASURED dt (the Pi's
    // `now - last_tick`). Taken every loop, active or not, so a session's
    // first tick spans one loop and not the whole idle time before it.
    let mut last_now = ctx.clock.now();
    // The previous tick's belt speed and safety counters, for `safety_cut`.
    let mut prev_speed = 0i32;
    let mut prev_paused = false;
    // One past the newest critical event already seen, by controller event index.
    let mut deadman_seen: u32 = lock(&ctx.guarded).app_deadman_expiries;
    let mut crit_next: u64 = lock(&ctx.guarded)
        .controller
        .critical_events()
        .map(|(i, _)| i + 1)
        .max()
        .unwrap_or(0);

    loop {
        wdt::feed();
        delay_ms(TICK_MS);
        // FED AGAIN AFTER THE DELAY, and this is arithmetic rather than
        // belt-and-braces. The budget is CONFIG_ESP_TASK_WDT_TIMEOUT_S = 2 with
        // PANIC=y, and a panic here is a reboot, which drops the relay mid-run.
        // Feeding only at the top of the loop spent HALF the budget on the
        // delay before any work began, leaving ~1000 ms for a tick that can
        // perform TWO read-modify-writes (`persist` and `persist_progress`, and
        // both again at session end) — each a 4 KB sector erase, datasheet
        // worst case ~400 ms on the W25Q/GD25Q-class parts, before any wait on
        // the STORES mutex behind an HTTP handler doing its own erase. 800 ms
        // of work inside a 1000 ms remainder is not a margin. `wdt::feed()` is
        // one register write; the full 2 s belongs to the work, not to the
        // sleep that precedes it.
        wdt::feed();

        // KEEP THE APP'S MANUAL LEASE ALIVE while it is connected (bd
        // precor-9_3x-3yk; the why and the limit are on
        // `control::keep_http_lease`, reached through `keep_app_leases`). An open /ws is necessary, not
        // sufficient: that function renews only a lease the APP last commanded
        // and only while it is driving the belt (not a BLE peer's lease, not a
        // lease left in Proxy by a refused entry). Once a second against a 4 s lease, and
        // before anything below can spend this tick on a flash write. Only the
        // safety lock is taken, and released before the program lock below.
        // An open /ws the app is heard on, not merely an open one (bd 8hri).
        if crate::net::ws::any_live_client() {
            let mut g = lock(&ctx.guarded);
            crate::control::keep_app_leases(&mut g, ctx.clock.now());
        }

        // Program first, then the safety lock — the firmware's one mandatory
        // lock order. The history id is read INSIDE the program hold, so it
        // and the program it describes are one snapshot. Both locks are
        // released before any flash is touched, so a sector erase never
        // happens under either.
        let (running, paused, completed, interval, prog_elapsed, name, fp, manual, hist_id, prog) = {
            let p = lock(&ctx.program);
            (
                p.running(),
                p.paused(),
                p.completed(),
                p.current_interval() as u32,
                p.total_elapsed() as u32,
                p.program().map(|x| x.name),
                // Folded HERE, under the lock, rather than by copying the
                // ~900-byte `Program` out to fold it later.
                p.program().map(program_core::record::fingerprint).unwrap_or(0),
                p.is_manual(),
                current_locked(),
                // The program's current shape, copied (~1 KB, `Copy`) so it
                // can be written back after the lock is released.
                p.program().copied(),
            )
        };
        let now = ctx.clock.now();
        let (speed_tenths, incline_half, safety_recorded, fault, app_left) = {
            let g = lock(&ctx.guarded);
            // Critical records NEW since the last tick, other than the owner
            // handing the belt back on purpose (`metrics::is_owner_release`).
            let mut recorded = false;
            for (idx, text) in g.controller.critical_events() {
                if idx >= crit_next {
                    recorded |= !metrics::is_owner_release(text);
                    crit_next = crit_next.max(idx + 1);
                }
            }
            // An app deadman that ran out is recorded with the owner-release
            // text (`hold_zero:owner_disconnect`) when an executor boundary
            // had pushed the controller's own lease later. The app going away
            // ends the run `disconnect` whatever the belt was doing, so this
            // marks the session directly rather than through `safety_cut`'s
            // moving-to-zero test.
            let app_left = g.app_deadman_expiries != deadman_seen;
            deadman_seen = g.app_deadman_expiries;
            (
                g.controller.speed_tenths().get(),
                g.controller.incline_half_percent().get(),
                recorded,
                g.controller.fault_latched(),
                app_left,
            )
        };
        let dt_ms = ((now - last_now).get() / 1000).clamp(0, u32::MAX as i64) as u32;
        last_now = now;
        let cut = metrics::safety_cut(prev_speed, speed_tenths, safety_recorded, fault);
        prev_speed = speed_tenths;

        let moving = speed_tenths > 0;
        // ONE session across a user pause and a hold at zero.
        let live = metrics::session_live(moving, running);

        // Retry a finalisation that could not be written last tick, before
        // anything else can start a new session on top of it.
        if let Some((reason, done)) = pending_final {
            if persist(&mut s, reason, done) {
                pending_final = None;
            }
        }

        if live && !active && pending_final.is_none() {
            // A new session. Everything about the previous one is gone —
            // there is no accumulation across runs to leak.
            s = Session::new();
            s.program_name = name.unwrap_or_else(FixedStr::new);
            s.program_fp = fp;
            s.is_manual = manual;
            active = true;
            final_reason = None;
        }

        // A Resume after a safety pause is the user taking the run back: what
        // ends the session next is theirs, not the earlier cut. `running` is
        // required: a program that ENDED also clears `paused`, and that is the
        // safety pause finishing, not a Resume.
        if active && running && prev_paused && !paused {
            s.cut_by_safety = false;
        }
        prev_paused = paused;
        if active && (cut || app_left) {
            s.cut_by_safety = true;
        }

        if active && live {
            s.metrics.tick(
                dt_ms,
                paused,
                speed_tenths,
                incline_half,
                crate::net::profile::current().weight_grams(),
            );

            let elapsed_s = s.metrics.elapsed_s();
            let due = elapsed_s >= MIN_RUN_S
                && (s.run_pos.is_none() || elapsed_s - s.last_checkpoint_s >= CHECKPOINT_S);
            if due {
                // The checkpoint clock advances only on a WRITE THAT LANDED.
                // Advancing it first meant a failed write waited another 30 s
                // to be retried, which contradicted the comment that said the
                // next tick would try again.
                if persist(&mut s, EndReason::InProgress, false) {
                    s.last_checkpoint_s = elapsed_s;
                }
                if running {
                    persist_progress(&hist_id, prog.as_ref(), interval, prog_elapsed, false);
                }
            }
        }

        if active && !live {
            active = false;
            let reason = metrics::end_reason(completed, s.cut_by_safety);
            final_reason = Some(reason);
            crate::logi!("session: ended {} (safety cut: {})", reason.as_str(), s.cut_by_safety);
            // A session that never reached the floor never existed, exactly as
            // on the Pi: `_save_run_record` is a no-op without a row.
            if s.run_pos.is_some() {
                if !persist(&mut s, reason, completed) {
                    pending_final = Some((reason, completed));
                }
            }
            persist_progress(&hist_id, prog.as_ref(), interval, prog_elapsed, completed);
            if completed {
                // The program is over; a later load starts a fresh history
                // entry, and this one must not keep receiving progress. Under
                // the PROGRAM lock, like every other write to this id.
                let _p = lock(&ctx.program);
                *lock(&CURRENT_HISTORY) = FixedStr::new();
            }
        }

        // LAST, after every lock is released and every flash write is done.
        // This only PUBLISHES and ASKS — the frames are rendered and sent on
        // the httpd task (see `net::ws`), so nothing here can block on a
        // network write and nothing here is a second writer to a TLS session.
        publish(&s, active, final_reason);
        crate::net::ws::request_push();
    }
}
