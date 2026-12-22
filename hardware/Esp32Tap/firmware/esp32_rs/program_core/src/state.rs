//! `ProgramState` — the 1 s tick loop, interval advance, pause/resume, skip,
//! prev, extend, adjust-duration and completion.
//!
//! THE WALL-CLOCK ALGORITHM IS LOAD-BEARING AND IS COPIED EXACTLY. Python's
//! `_tick_loop` does NOT count ticks; it recomputes elapsed time from a
//! monotonic clock on every tick:
//!
//! ```text
//! real_elapsed   = clock() - loop_start - pause_accumulated
//! total_elapsed  = int(real_elapsed)
//! interval_elapsed = total_elapsed - interval_start_elapsed
//! ```
//!
//! That is the fix for the "59:18" bug (`TestWallClockTiming`): a 1 s sleep
//! that actually takes 1.007 s makes a tick-counting engine finish a 60-minute
//! program 25 seconds late. On this device the same risk is larger, not
//! smaller — `vTaskDelay(1000)` on a loaded core-0 overshoots, and a
//! WDT-supervised task may be preempted by the 5 ms serial loop for a long
//! time. `Micros` comes from `esp_timer`, which does not drift with task
//! scheduling.
//!
//! ONE STRUCTURAL IMPROVEMENT over the Python. `_pause_start` is a `float`
//! with `0.0` as the "not paused" sentinel, and every reader has to remember
//! the `> 0` guard (`_effective_pause` does; a future reader might not). Here
//! it is an `Option<Micros>`, so "paused but no pause start" is
//! unrepresentable rather than merely unlikely.

use crate::model::{Interval, Program, MAX_INTERVALS, MAX_NAME, MIN_DURATION_S};
use safety_core::units::{InclineHalfPct, Micros, SpeedTenths};
use safety_core::FixedStr;

/// What kind of lease a running program holds the belt under (Pi-parity plan
/// v2, WP-A, section 4).
///
/// It lives on the PROGRAM, not on the controller, because it must survive a
/// pause and come back on Resume: a resumed app-started manual run is still an
/// app-started manual run. It is not part of [`Program`], so neither
/// `record::fingerprint` nor anything stored changes with it.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub enum LeaseKind {
    /// A loaded or structured workout: the executor's own lease, held until
    /// the program ends, whether or not anybody is watching. A workout
    /// survives the tablet walking away.
    #[default]
    NoDeadline,
    /// An app-started manual run (`ensure_manual`, Quick Start): the app's 4 s
    /// deadman, renewed only while the app is connected. These runs used to be
    /// app manual leases, and making them programs must not remove the deadman.
    AppDeadman,
}

/// The Pi's `MILESTONE_MESSAGES`, in order (25, 50, 75 %).
pub const MILESTONE_MESSAGES: [(u8, &str); 3] = [
    (25, "Quarter of the way done — strong start!"),
    (50, "Halfway there! You're killing it!"),
    (75, "Three quarters done — the finish line is in sight!"),
];

/// The Pi's `ENCOURAGEMENT_MESSAGES`, in order.
pub const CHEER_MESSAGES: [&str; 8] = [
    "Keep it up! You're doing great!",
    "Strong effort! Stay with it!",
    "Looking good! Keep pushing!",
    "You've got this! Stay strong!",
    "Nice work! Keep that pace!",
    "Crushing it! Don't stop now!",
    "Great form! Keep going!",
    "Almost there! Stay focused!",
];

/// `ProgramState._pending_encouragement`, as data rather than text: the
/// countdown's words depend on the next interval, and building the string
/// here would put a formatter in the tick. `json` renders it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Encouragement {
    /// One of [`MILESTONE_MESSAGES`], by its percentage.
    Milestone(u8),
    /// One of [`CHEER_MESSAGES`], by index.
    Cheer(u8),
    /// `<<N>>s til ...` (`minutes == false`) or `<<N>> minute(s) til ...`.
    /// `next` is `None` on the last interval ("til the end"); otherwise the
    /// next interval's speed and incline where they CHANGE (both `None`
    /// renders "til next section").
    Countdown {
        value: i64,
        minutes: bool,
        next: Option<(Option<SpeedTenths>, Option<InclineHalfPct>)>,
    },
}

/// The motion the caller must command, in order, through `SafetyController`.
///
/// AT MOST TWO, and that is not an arbitrary cap: the only operation that
/// produces two is `start()` over an already-running program, which is
/// Python's `await self.stop()` (→ `on_change(0, 0)`) followed by the new
/// program's first interval. Everything else produces zero or one. A fixed
/// array makes the "no allocation in the tick loop" guarantee structural.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub struct Plan {
    n: usize,
    cmds: [(SpeedTenths, InclineHalfPct); 2],
}

impl Plan {
    pub const fn none() -> Self {
        Plan {
            n: 0,
            cmds: [(SpeedTenths::ZERO, InclineHalfPct::ZERO); 2],
        }
    }
    pub const fn one(speed: SpeedTenths, incline: InclineHalfPct) -> Self {
        Plan {
            n: 1,
            cmds: [(speed, incline), (SpeedTenths::ZERO, InclineHalfPct::ZERO)],
        }
    }
    /// Stop-then-start. The zero is Python's `stop()` firing `on_change(0, 0)`.
    pub const fn zero_then(speed: SpeedTenths, incline: InclineHalfPct) -> Self {
        Plan {
            n: 2,
            cmds: [(SpeedTenths::ZERO, InclineHalfPct::ZERO), (speed, incline)],
        }
    }
    pub const fn zero() -> Self {
        Plan::one(SpeedTenths::ZERO, InclineHalfPct::ZERO)
    }
    pub fn is_empty(&self) -> bool {
        self.n == 0
    }
    pub fn commands(&self) -> &[(SpeedTenths, InclineHalfPct)] {
        &self.cmds[..self.n]
    }
}

/// A bounded, copyable program-entry transaction.
///
/// This deliberately contains only the proposed motion and lifecycle
/// metadata. In particular it does not contain [`Program`], so preparing a
/// Start/Resume on the HTTP task cannot put a program-sized clone on that
/// task's stack. The caller may attempt the plan through the safety controller
/// and commit this token only after every command was accepted.
#[derive(Clone, Copy, Debug)]
pub struct PreparedStart {
    plan: Plan,
    next: Lifecycle,
    kind: PreparedKind,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum PreparedKind {
    Start,
    Resume,
}

/// All mutable lifecycle fields, but never the loaded program.
#[derive(Clone, Copy, Debug)]
struct Lifecycle {
    running: bool,
    paused: bool,
    completed: bool,
    current_interval: usize,
    interval_elapsed: i64,
    total_elapsed: i64,
    loop_start: Micros,
    pause_accumulated: Micros,
    pause_start: Option<Micros>,
    interval_start_elapsed: i64,
}

impl PreparedStart {
    pub const fn plan(self) -> Plan {
        self.plan
    }
}

/// Port of `program_engine.ProgramState`.
#[derive(Clone, Copy, Debug)]
pub struct ProgramState {
    program: Option<Program>,
    running: bool,
    paused: bool,
    completed: bool,
    current_interval: usize,
    interval_elapsed: i64,
    total_elapsed: i64,
    // --- wall-clock timing fields, 1:1 with the Python ---
    loop_start: Micros,
    pause_accumulated: Micros,
    /// `Option`, not Python's `0.0` sentinel — see the module header.
    pause_start: Option<Micros>,
    interval_start_elapsed: i64,
    // --- Pi-parity (plan v2, WP-A) ---
    /// See [`LeaseKind`]. Set by the caller when a Start commits.
    lease_kind: LeaseKind,
    /// A STRUCTURED program's per-interval override: the motion an app or
    /// coach command asked for, held until the next interval boundary (the
    /// Pi just sets the hardware speed and the next boundary replaces it).
    /// Stored rather than only commanded so that Resume and the executor's
    /// re-assertion command what the user asked for, not the plan.
    override_motion: Option<(SpeedTenths, InclineHalfPct)>,
    /// `_encouragement_milestones`: bit 0 = 25 %, bit 1 = 50 %, bit 2 = 75 %.
    milestones: u8,
    /// `_last_encouragement_interval`.
    last_cheer_interval: i64,
    /// Which cheer comes next. Divergence: the Pi picks one at random; the
    /// tick has no random source, so they rotate in order.
    cheer_count: u8,
    /// `_pending_encouragement`, alive for ONE tick. The Pi drains it after a
    /// broadcast; here it is cleared by the next tick instead. It is not in the
    /// 44-byte Treddy state frame: a requested program (ProgJson) rendering
    /// includes it only while it is pending, and a repeat is harmless to a
    /// reader that ignores an equal value.
    encouragement: Option<Encouragement>,
}

impl Default for ProgramState {
    fn default() -> Self {
        Self::new()
    }
}

const SEC: i64 = 1_000_000;

impl ProgramState {
    pub const fn new() -> Self {
        ProgramState {
            program: None,
            running: false,
            paused: false,
            completed: false,
            current_interval: 0,
            interval_elapsed: 0,
            total_elapsed: 0,
            loop_start: Micros::ZERO,
            pause_accumulated: Micros::ZERO,
            pause_start: None,
            interval_start_elapsed: 0,
            lease_kind: LeaseKind::NoDeadline,
            override_motion: None,
            milestones: 0,
            last_cheer_interval: -3,
            cheer_count: 0,
            encouragement: None,
        }
    }

    // --- read-only surface ------------------------------------------------

    pub fn program(&self) -> Option<&Program> {
        self.program.as_ref()
    }
    pub fn running(&self) -> bool {
        self.running
    }
    pub fn paused(&self) -> bool {
        self.paused
    }
    pub fn completed(&self) -> bool {
        self.completed
    }
    pub fn current_interval(&self) -> usize {
        self.current_interval
    }
    pub fn interval_elapsed(&self) -> i64 {
        self.interval_elapsed
    }
    pub fn total_elapsed(&self) -> i64 {
        self.total_elapsed
    }

    /// Live `(interval_elapsed, total_elapsed)` at `now`, without mutating
    /// interval transitions (which remain `interval_executor`'s sole job).
    ///
    /// Stopped, paused, and completed programs stay frozen at their stored
    /// counters. While running and unpaused, reads `elapsed_at(now)` so a
    /// state report (formerly a `/ws` push or `GET /api/program`) never emits a stale duplicate second
    /// if it lands slightly before `interval_executor`'s tick, clamping
    /// `interval_elapsed` to `[self.interval_elapsed, current_duration]` so
    /// the rendered fields stay monotonic and self-consistent right up to an
    /// interval boundary.
    pub fn live_elapsed(&self, now: Micros) -> (i64, i64) {
        if !self.running || self.paused || self.completed {
            return (self.interval_elapsed, self.total_elapsed);
        }
        let live_total = self.elapsed_at(now).max(self.total_elapsed);
        let raw_iv = live_total.saturating_sub(self.interval_start_elapsed);
        let iv_elapsed = match self.current_iv() {
            Some(iv) => raw_iv.min(iv.duration_s() as i64),
            None => raw_iv,
        }
        .max(self.interval_elapsed);
        let total_elapsed = self
            .interval_start_elapsed
            .saturating_add(iv_elapsed)
            .max(self.total_elapsed);
        (iv_elapsed, total_elapsed)
    }
    pub fn total_duration(&self) -> i64 {
        self.program.as_ref().map_or(0, Program::total_duration_s)
    }
    /// `ProgramState.is_manual`.
    pub fn is_manual(&self) -> bool {
        self.program.as_ref().is_some_and(|p| p.manual)
    }

    /// `ProgramState.current_iv` — `None` past the end.
    pub fn current_iv(&self) -> Option<&Interval> {
        self.program.as_ref()?.get(self.current_interval)
    }

    fn cumulative_at(&self, idx: usize) -> i64 {
        self.program.as_ref().map_or(0, |p| p.cumulative_at(idx))
    }

    /// The motion the CURRENT interval wants, in the units the belt path takes.
    ///
    /// PUBLIC because the interval executor needs to be able to re-assert it:
    /// `control::command` only ATTEMPTS the emulate transition and
    /// `request_emulate` can decline it (a console frame older than 1.5 s is
    /// enough), and a plan is produced only at interval BOUNDARIES — so without
    /// a way to ask "what does the program want right now?" one declined
    /// transition cost the whole interval. This is the same pair every `Plan`
    /// this state machine emits is built from, so the executor re-asserts the
    /// program's own intent rather than a remembered copy of it.
    ///
    /// A structured program's override (see [`Self::set_override`]) is what
    /// the current interval wants while it lasts.
    pub fn motion_of_current(&self) -> Option<(SpeedTenths, InclineHalfPct)> {
        let iv = self.current_iv()?;
        Some(self.override_motion.unwrap_or((iv.speed, iv.incline)))
    }

    /// See [`LeaseKind`].
    pub fn lease_kind(&self) -> LeaseKind {
        self.lease_kind
    }

    /// Record the lease a Start committed under. [`Self::load`] resets it.
    pub fn set_lease_kind(&mut self, kind: LeaseKind) {
        self.lease_kind = kind;
    }

    /// The lease an entry (Start, Resume, history resume) must take, given
    /// what the caller asked for: the STRICTEST of the request, the kind this
    /// program already ran under, and [`LeaseKind::AppDeadman`] for any
    /// MANUAL program. A manual run answers to the app however it was
    /// entered (posted to `/api/program/start`, resumed from history), and an
    /// entry can never weaken a deadman the program already had.
    pub fn entry_lease_kind(&self, requested: LeaseKind) -> LeaseKind {
        if requested == LeaseKind::AppDeadman
            || self.lease_kind == LeaseKind::AppDeadman
            || self.is_manual()
        {
            LeaseKind::AppDeadman
        } else {
            LeaseKind::NoDeadline
        }
    }

    /// The encouragement produced by the latest tick, if any.
    pub fn encouragement(&self) -> Option<Encouragement> {
        self.encouragement
    }

    /// Which milestones have been announced or skipped past (bit 0 = 25 %).
    pub fn milestones_passed(&self) -> u8 {
        self.milestones
    }

    // --- lifecycle --------------------------------------------------------

    /// `ProgramState.load` — replaces the program and resets every counter.
    ///
    /// Note it does NOT zero the belt: Python's `load` calls `_cancel_task`,
    /// not `stop`. A load while a program runs leaves the belt where it is
    /// until `start` (whose first act is `stop`) or an explicit `stop`.
    pub fn load(&mut self, program: Program) {
        *self = ProgramState::new();
        self.program = Some(program);
    }

    /// `ProgramState.start`. `resume_interval`/`resume_elapsed` default to 0.
    ///
    /// Returns the zero-then-first-interval plan when a program was already
    /// running (Python's internal `await self.stop()`), otherwise just the
    /// first interval.
    pub fn start(&mut self, now: Micros, resume_interval: usize, resume_elapsed: i64) -> Plan {
        let prepared = self.prepare_start(now, resume_interval, resume_elapsed);
        let plan = prepared.plan();
        self.commit_start(prepared);
        plan
    }

    /// Prepare `start` without changing a byte of lifecycle state.
    pub fn prepare_start(
        &self,
        now: Micros,
        resume_interval: usize,
        resume_elapsed: i64,
    ) -> PreparedStart {
        let was_running = self.running;
        let Some(program) = self.program.as_ref() else {
            // `stop()` still ran inside Python's `start()` before the
            // `if not self.program: return`, so a running-but-cleared state
            // still zeroes the belt.
            let mut next = self.lifecycle();
            next.running = false;
            next.paused = false;
            return PreparedStart {
                plan: if was_running {
                    Plan::zero()
                } else {
                    Plan::none()
                },
                next,
                kind: PreparedKind::Start,
            };
        };

        let resume_interval = resume_interval.min(program.len());
        let resume_elapsed = resume_elapsed.max(0);
        let cumulative = self.cumulative_at(resume_interval);
        let next = Lifecycle {
            running: true,
            paused: false,
            completed: false,
            current_interval: resume_interval,
            interval_elapsed: resume_elapsed - cumulative,
            total_elapsed: resume_elapsed,
            loop_start: Micros::new(now.get().saturating_sub(resume_elapsed * SEC)),
            pause_accumulated: Micros::ZERO,
            pause_start: None,
            interval_start_elapsed: cumulative,
        };
        let motion = program
            .get(resume_interval)
            .map(|iv| (iv.speed, iv.incline));
        let plan = match motion {
            Some((s, i)) if was_running => Plan::zero_then(s, i),
            Some((s, i)) => Plan::one(s, i),
            // Resuming past the end: the belt still has to be zeroed if it was
            // moving. Python emits nothing here, because `stop()` already did.
            None if was_running => Plan::zero(),
            None => Plan::none(),
        };
        PreparedStart {
            plan,
            next,
            kind: PreparedKind::Start,
        }
    }

    /// Commit a previously prepared Start exactly once, after safety accepts.
    pub fn commit_start(&mut self, prepared: PreparedStart) {
        debug_assert_eq!(prepared.kind, PreparedKind::Start);
        self.apply_lifecycle(prepared.next);
        self.override_motion = None;
        self.milestones = 0;
        self.last_cheer_interval = -3;
        self.encouragement = None;
        self.mark_passed_milestones();
    }

    /// `ProgramState.stop` — zeroes the belt IF it was running.
    pub fn stop(&mut self) -> Plan {
        let was_running = self.running;
        self.running = false;
        self.paused = false;
        self.encouragement = None;
        if was_running {
            Plan::zero()
        } else {
            Plan::none()
        }
    }

    /// `ProgramState.reset` — stop, clear the program, clear `completed`.
    pub fn reset(&mut self) -> Plan {
        let was_running = self.running;
        *self = ProgramState::new();
        if was_running {
            Plan::zero()
        } else {
            Plan::none()
        }
    }

    /// `ProgramState._finish` — the program ran out of intervals.
    fn finish(&mut self) -> Plan {
        self.running = false;
        self.paused = false;
        self.completed = true;
        self.encouragement = None;
        Plan::zero()
    }

    // --- transport controls ----------------------------------------------

    /// Pause after the safety layer has already taken the belt away.
    ///
    /// Unlike [`Self::toggle_pause`], this is idempotent and emits no motion:
    /// the event that calls it has already released the relay and ownership.
    /// Keeping the current interval and elapsed counters intact lets a later,
    /// explicit resume continue from the point where control was lost.
    pub fn pause_due_to_safety(&mut self, now: Micros) -> Plan {
        if self.running && !self.paused {
            self.paused = true;
            self.pause_start = Some(now);
            self.encouragement = None;
        }
        Plan::none()
    }

    /// `ProgramState.toggle_pause`, PLUS `server.py::_apply_pause_toggle`.
    ///
    /// DELIBERATE MERGE, and the only place two Python files become one here.
    /// `ProgramState.toggle_pause` emits no motion on the way IN, because on
    /// the Pi the belt is zeroed a layer up:
    ///
    /// ```python
    /// if sess.prog.paused:
    ///     state["_paused_speed"] = state["emu_speed"]
    ///     state["emu_speed"] = 0
    ///     await _hw_set_speed(0)          # incline is NOT touched
    /// ```
    ///
    /// There is no layer up on this device. Splitting "pause" across two
    /// components so that one of them can forget to stop the belt is exactly
    /// the failure this port should not inherit, so pausing returns
    /// `(0, current incline)` — speed to zero, incline held, matching the Pi
    /// byte for byte in effect.
    pub fn toggle_pause(&mut self, now: Micros) -> Plan {
        if !self.paused {
            return self.commit_pause(now);
        } else {
            let prepared = self.prepare_resume(now);
            let plan = prepared.plan();
            self.commit_resume(prepared);
            plan
        }
    }

    /// Describe the pause command without marking the program paused.
    pub fn prepare_pause(&self) -> Plan {
        match self.motion_of_current() {
            Some((_, incline)) if self.running && !self.paused => {
                Plan::one(SpeedTenths::ZERO, incline)
            }
            _ => Plan::none(),
        }
    }

    /// Commit the pause after its zero-speed command was accepted.
    pub fn commit_pause(&mut self, now: Micros) -> Plan {
        let plan = self.prepare_pause();
        if self.running && !self.paused {
            self.paused = true;
            self.pause_start = Some(now);
            self.encouragement = None;
        }
        plan
    }

    /// Prepare the resume half of `toggle_pause` without changing timestamps.
    pub fn prepare_resume(&self, now: Micros) -> PreparedStart {
        let mut next = self.lifecycle();
        let plan = if self.paused {
            next.paused = false;
            if let Some(started) = self.pause_start {
                next.pause_accumulated = self.pause_accumulated + (now - started);
            }
            next.pause_start = None;
            if self.running {
                self.motion_of_current()
                    .map_or_else(Plan::none, |(s, i)| Plan::one(s, i))
            } else {
                Plan::none()
            }
        } else {
            Plan::none()
        };
        PreparedStart {
            plan,
            next,
            kind: PreparedKind::Resume,
        }
    }

    /// Commit a previously prepared Resume exactly once, after safety accepts.
    pub fn commit_resume(&mut self, prepared: PreparedStart) {
        debug_assert_eq!(prepared.kind, PreparedKind::Resume);
        self.apply_lifecycle(prepared.next);
    }

    fn lifecycle(&self) -> Lifecycle {
        Lifecycle {
            running: self.running,
            paused: self.paused,
            completed: self.completed,
            current_interval: self.current_interval,
            interval_elapsed: self.interval_elapsed,
            total_elapsed: self.total_elapsed,
            loop_start: self.loop_start,
            pause_accumulated: self.pause_accumulated,
            pause_start: self.pause_start,
            interval_start_elapsed: self.interval_start_elapsed,
        }
    }

    fn apply_lifecycle(&mut self, next: Lifecycle) {
        self.running = next.running;
        self.paused = next.paused;
        self.completed = next.completed;
        self.current_interval = next.current_interval;
        self.interval_elapsed = next.interval_elapsed;
        self.total_elapsed = next.total_elapsed;
        self.loop_start = next.loop_start;
        self.pause_accumulated = next.pause_accumulated;
        self.pause_start = next.pause_start;
        self.interval_start_elapsed = next.interval_start_elapsed;
    }

    /// `ProgramState._effective_pause` — accumulated plus any in-progress
    /// pause. Getting this wrong is the regression `TestSkipWhilePaused`
    /// pins: skipping during a pause without it makes the timer jump on
    /// resume.
    fn effective_pause(&self, now: Micros) -> Micros {
        match self.pause_start {
            Some(started) if self.paused => self.pause_accumulated + (now - started),
            _ => self.pause_accumulated,
        }
    }

    /// Whole seconds of program time at `now` — the tick's own formula, with
    /// any in-progress pause excluded. The tick updates `total_elapsed` only
    /// once a second; a skip or a split asks for the time NOW.
    fn elapsed_at(&self, now: Micros) -> i64 {
        (now.get() - self.loop_start.get() - self.effective_pause(now).get()) / SEC
    }

    /// Re-anchor the clock so that `total_elapsed` reads exactly `target`.
    fn seek(&mut self, now: Micros, target: i64) {
        self.loop_start = Micros::new(
            now.get()
                .saturating_sub(self.effective_pause(now).get())
                .saturating_sub(target * SEC),
        );
        self.interval_start_elapsed = target;
        self.total_elapsed = target;
        self.interval_elapsed = 0;
    }

    /// The motion a reposition (skip/prev) owes the belt: the new interval's,
    /// unless the program is PAUSED. A paused belt is held at zero, and a
    /// skip or prev during the pause only moves the cursor; the motion
    /// arrives with the explicit Resume (`prepare_resume` re-commands the
    /// current interval). Returning the motion here is what let Next on a
    /// paused workout start the belt at the next interval's speed while the
    /// program, and the app, still said paused (sweep H2). This is a
    /// deliberate departure from Python, whose `skip`/`prev` call
    /// `on_change` regardless of `paused`.
    fn reposition_plan(&self) -> Plan {
        match self.motion_of_current() {
            Some((s, i)) if !self.paused => Plan::one(s, i),
            _ => Plan::none(),
        }
    }

    /// `ProgramState.skip`. While paused it repositions only; see
    /// [`Self::reposition_plan`].
    ///
    /// PROGRAM TIME IS REAL TIME. The interval being left is first cut down to
    /// the time actually spent in it ([`Interval::truncate_to`]: at least 1 s,
    /// never longer than planned), so every later boundary slides earlier and
    /// the clock does not jump over time that was never run. `total_duration`
    /// shrinks by what was skipped.
    pub fn skip(&mut self, now: Micros) -> Plan {
        if !self.running {
            return Plan::none();
        }
        let start = self.interval_start_elapsed;
        let ran = self.elapsed_at(now) - start;
        let idx = self.current_interval;
        let mut kept = 0;
        if let Some(iv) = self.program.as_mut().and_then(|p| p.get_mut(idx)) {
            iv.truncate_to(ran);
            kept = iv.duration_s() as i64;
        }
        self.override_motion = None;
        self.current_interval += 1;
        if self.motion_of_current().is_none() {
            // Skipping the last interval FINISHES the program, paused or not:
            // the finish plan is zero, never motion. Python leaves
            // `current_interval == len` here; so do we.
            return self.finish();
        }
        // Anchored where the interval left actually STARTED plus what it now
        // lasts, not at `cumulative_at`: after a late boundary (a starved
        // tick anchors the next interval at the real elapsed time) the two
        // differ, and the cumulative seek rewound the clock by the overrun.
        // On a punctual run they are equal, which is Python's arithmetic.
        let target = start + kept;
        self.seek(now, target);
        // `total_duration` just shrank, so the same clock is a larger share of
        // the workout: do not announce milestones it has already swept past.
        self.mark_passed_milestones();
        self.reposition_plan()
    }

    /// `ProgramState.prev`. At the first interval it RESTARTS it rather than
    /// doing nothing — `test_prev_at_first_stays` pins that. While paused it
    /// repositions only; see [`Self::reposition_plan`].
    pub fn prev(&mut self, now: Micros) -> Plan {
        if !self.running {
            return Plan::none();
        }
        if self.current_interval > 0 {
            self.current_interval -= 1;
        }
        self.override_motion = None;
        let target = self.cumulative_at(self.current_interval);
        self.seek(now, target);
        self.reposition_plan()
    }

    /// `ProgramState.extend_current` — add or subtract seconds from the
    /// CURRENT interval. Returns `false` when there is nothing to extend.
    ///
    /// No `Plan`: changing a duration does not change the commanded motion.
    pub fn extend_current(&mut self, seconds: i64) -> bool {
        if !self.running {
            return false;
        }
        let idx = self.current_interval;
        let Some(program) = self.program.as_mut() else {
            return false;
        };
        let Some(iv) = program.get_mut(idx) else {
            return false;
        };
        let new_dur = (iv.duration_s() as i64).saturating_add(seconds);
        iv.set_duration_s(new_dur);
        true
    }

    /// `ProgramState.adjust_duration` — add or remove time from a MANUAL
    /// program's LAST interval. Manual-only, exactly as in Python.
    pub fn adjust_duration(&mut self, delta_seconds: i64) -> bool {
        if !self.running || !self.is_manual() {
            return false;
        }
        let Some(program) = self.program.as_mut() else {
            return false;
        };
        let Some(last) = program.last_mut() else {
            return false;
        };
        let new_dur = (last.duration_s() as i64).saturating_add(delta_seconds);
        last.set_duration_s(new_dur);
        true
    }

    /// `ProgramState.split_for_manual` — record a course change in a running
    /// MANUAL program: the current segment is trimmed to the time it has run
    /// and a new segment, "Seg N", runs the rest of it at the new setting.
    ///
    /// Returns whether the program now records `(speed, incline)` as the
    /// current motion. `false` (structured or stopped program, or the segment
    /// is about to end anyway) tells the caller to fall back to an override,
    /// so a command is never dropped silently.
    ///
    /// Divergences from the Pi, all in the direction of a truthful record:
    ///  * The new segment is anchored where the old one stopped. The Pi leaves
    ///    `_interval_start_elapsed` behind, so its new segment ends early by
    ///    the time the old one had already run.
    ///  * A change inside the segment's first second edits it IN PLACE. The
    ///    Pi trims to `max(1, elapsed)`, so rapid chevron presses each spent
    ///    an interval slot on a 1 s segment.
    ///  * Bounded: when the program is full, the two OLDEST completed segments
    ///    are merged ([`Program::merge_with_next`]) rather than refusing or
    ///    growing (plan v2 section 4.7). Total time and the clock are kept.
    ///
    /// While PAUSED the change is recorded and nothing is commanded; Resume
    /// applies it (the same rule as skip/prev, sweep H2). No `Plan` either way:
    /// the caller commands the motion through the safety path.
    pub fn split_for_manual(
        &mut self,
        now: Micros,
        speed: SpeedTenths,
        incline: InclineHalfPct,
    ) -> bool {
        if !self.running || !self.is_manual() {
            return false;
        }
        let ran = self.elapsed_at(now) - self.interval_start_elapsed;
        let start = self.interval_start_elapsed;
        let mut idx = self.current_interval;
        let Some(program) = self.program.as_mut() else {
            return false;
        };
        let Some(cur) = program.get(idx).copied() else {
            return false;
        };
        // Clamped exactly as a stored interval is, so "the same" is judged on
        // what would be stored.
        let want = Interval::new("", MIN_DURATION_S, speed, incline);
        if (cur.speed, cur.incline) == (want.speed, want.incline) {
            self.override_motion = None;
            return true;
        }
        if ran <= 0 {
            if let Some(iv) = program.get_mut(idx) {
                iv.speed = want.speed;
                iv.incline = want.incline;
            }
            self.override_motion = None;
            return true;
        }
        let remaining = cur.duration_s() as i64 - ran;
        if remaining < 1 {
            return false;
        }
        if program.len() >= MAX_INTERVALS {
            // Only segments BEFORE the current one are history and may merge.
            let merged = (0..idx.saturating_sub(1)).any(|j| program.merge_with_next(j));
            if !merged {
                return false;
            }
            idx -= 1;
        }
        let mut name: FixedStr<MAX_NAME> = FixedStr::new();
        name.push_str("Seg ");
        name.push_i64(idx as i64 + 2);
        let mut seg = Interval::new(
            name.as_str(),
            remaining.clamp(MIN_DURATION_S as i64, u32::MAX as i64) as u32,
            speed,
            incline,
        );
        seg.truncate_to(remaining);
        if let Some(iv) = program.get_mut(idx) {
            iv.truncate_to(ran);
        }
        if !program.insert(idx + 1, seg) {
            return false;
        }
        self.current_interval = idx + 1;
        self.interval_start_elapsed = start + ran;
        self.interval_elapsed = 0;
        self.override_motion = None;
        true
    }

    /// Override a STRUCTURED program's current interval until its next
    /// boundary (see `override_motion`). Values are clamped as a stored
    /// interval's are. Returns `false` when no program is running.
    pub fn set_override(&mut self, speed: SpeedTenths, incline: InclineHalfPct) -> bool {
        if !self.running || self.current_iv().is_none() {
            return false;
        }
        let want = Interval::new("", MIN_DURATION_S, speed, incline);
        self.override_motion = Some((want.speed, want.incline));
        true
    }

    /// `ProgramState.add_intervals` — append to the loaded program (the
    /// coach's `add_time`). ALL OR NOTHING: `false`, and nothing added, when
    /// there is no program or the intervals would not fit [`MAX_INTERVALS`].
    /// The Pi has no bound; a partial append would run a different workout
    /// than the one asked for.
    pub fn add_intervals(&mut self, intervals: &[Interval]) -> bool {
        let Some(program) = self.program.as_mut() else {
            return false;
        };
        if program.len() + intervals.len() > MAX_INTERVALS {
            return false;
        }
        for iv in intervals {
            program.push(*iv);
        }
        true
    }

    // --- encouragement ----------------------------------------------------

    /// `ProgramState._mark_passed_milestones`.
    fn mark_passed_milestones(&mut self) {
        let td = self.total_duration();
        if td <= 0 {
            return;
        }
        for (bit, (pct, _)) in MILESTONE_MESSAGES.iter().enumerate() {
            if self.total_elapsed.saturating_mul(100) >= (*pct as i64) * td {
                self.milestones |= 1 << bit;
            }
        }
    }

    /// `ProgramState._check_encouragement`, term for term: a milestone first,
    /// then a cheer every three intervals, then the interval countdown
    /// (structured programs only).
    fn check_encouragement(&mut self) {
        if !self.running {
            return;
        }
        let Some(program) = self.program.as_ref() else {
            return;
        };
        let td = program.total_duration_s();
        if td <= 0 {
            return;
        }
        for (bit, (pct, _)) in MILESTONE_MESSAGES.iter().enumerate() {
            if self.total_elapsed.saturating_mul(100) >= (*pct as i64) * td
                && self.milestones & (1 << bit) == 0
            {
                self.milestones |= 1 << bit;
                self.encouragement = Some(Encouragement::Milestone(*pct));
                return;
            }
        }
        let ci = self.current_interval as i64;
        if ci - self.last_cheer_interval >= 3 && self.interval_elapsed == 0 && ci > 0 {
            self.last_cheer_interval = ci;
            self.encouragement = Some(Encouragement::Cheer(
                self.cheer_count % CHEER_MESSAGES.len() as u8,
            ));
            self.cheer_count = self.cheer_count.wrapping_add(1);
            return;
        }
        if program.manual {
            return;
        }
        let Some(iv) = program.get(self.current_interval) else {
            return;
        };
        let remaining = iv.duration_s() as i64 - self.interval_elapsed;
        // Against what the belt is doing NOW, an override included.
        let (cur_speed, cur_incline) = self.override_motion.unwrap_or((iv.speed, iv.incline));
        let next = program.get(self.current_interval + 1).map(|n| {
            (
                (n.speed != cur_speed).then_some(n.speed),
                (n.incline != cur_incline).then_some(n.incline),
            )
        });
        if remaining <= 30 {
            if remaining >= 1 {
                self.encouragement = Some(Encouragement::Countdown {
                    value: remaining,
                    minutes: false,
                    next,
                });
            }
        } else if remaining <= 610 {
            // Ten seconds early, so the message lands on the minute mark.
            let adjusted = remaining - 10;
            if adjusted > 0 && adjusted % 60 == 0 {
                self.encouragement = Some(Encouragement::Countdown {
                    value: adjusted / 60,
                    minutes: true,
                    next,
                });
            }
        }
    }

    // --- the tick ---------------------------------------------------------

    /// One 1 s tick. Call it once per second; it does not care how punctual
    /// the caller is, because it reads the clock rather than counting.
    ///
    /// This is the body of Python's `_tick_loop` AFTER `await asyncio.sleep(1)`.
    pub fn tick(&mut self, now: Micros) -> Plan {
        // An encouragement lives for exactly one tick (see the field).
        self.encouragement = None;
        if !self.running {
            return Plan::none();
        }
        if self.paused {
            // Python broadcasts and `continue`s: time passes, elapsed does not.
            return Plan::none();
        }

        let real_elapsed = now.get() - self.loop_start.get() - self.pause_accumulated.get();
        // Python's `int(real_elapsed)` truncates toward zero; so does this.
        self.total_elapsed = real_elapsed / SEC;
        self.interval_elapsed = self.total_elapsed - self.interval_start_elapsed;

        let Some(iv) = self.current_iv() else {
            return self.finish();
        };
        let duration = iv.duration_s() as i64;

        if self.interval_elapsed >= duration {
            self.current_interval += 1;
            // NOT `cumulative_at(current_interval)`: Python anchors the next
            // interval at the ACTUAL elapsed time, so a late tick shortens the
            // interval that ran long instead of pushing every later interval
            // out. Copying `cumulative_at` here would reintroduce drift.
            self.interval_start_elapsed = self.total_elapsed;
            self.interval_elapsed = 0;
            // The boundary ends a structured program's override.
            self.override_motion = None;
            let plan = match self.motion_of_current() {
                Some((s, i)) => Plan::one(s, i),
                // Python `break`s after `_finish`: no encouragement check.
                None => return self.finish(),
            };
            self.check_encouragement();
            return plan;
        }

        self.check_encouragement();
        Plan::none()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::tests::fixture;
    use crate::model::{Interval, Program, MAX_DURATION_S, MIN_DURATION_S};

    fn at(secs: i64) -> Micros {
        Micros::from_secs(secs)
    }

    fn loaded() -> ProgramState {
        let mut s = ProgramState::new();
        s.load(fixture());
        s
    }

    fn cmds(p: Plan) -> Vec<(i32, i32)> {
        p.commands()
            .iter()
            .map(|(s, i)| (s.get(), i.get()))
            .collect()
    }

    /// Drive `tick` once per second from `from` to `to`, inclusive of `to`,
    /// collecting every plan. Mirrors the Python tests' `mock_sleep` loop.
    fn run_secs(s: &mut ProgramState, from: i64, to: i64) -> Vec<(i64, Plan)> {
        let mut out = Vec::new();
        for t in from..=to {
            let p = s.tick(at(t));
            if !p.is_empty() {
                out.push((t, p));
            }
        }
        out
    }

    // --- TestLoadProgram --------------------------------------------------

    #[test]
    fn test_load_program() {
        let s = loaded();
        assert!(s.program().is_some());
        assert!(!s.running());
        assert_eq!(s.current_interval(), 0);
    }

    #[test]
    fn test_load_resets_previous() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.tick(at(100));
        assert!(s.total_elapsed() > 0);
        let mut fresh = Program::new("New", false);
        fresh.push(Interval::new(
            "A",
            60,
            SpeedTenths::new(30),
            InclineHalfPct::ZERO,
        ));
        s.load(fresh);
        assert_eq!(s.program().unwrap().name.as_str(), "New");
        assert!(!s.running());
        assert_eq!(s.current_interval(), 0);
        assert_eq!(s.total_elapsed(), 0);
    }

    // --- TestStart --------------------------------------------------------

    #[test]
    fn test_start_begins_execution() {
        let mut s = loaded();
        // Python: on_change.call_args_list[0].args == (2.0, 0)
        assert_eq!(cmds(s.start(at(0), 0, 0)), vec![(20, 0)]);
        assert!(s.running());
    }

    #[test]
    fn test_start_without_program_is_noop() {
        let mut s = ProgramState::new();
        assert_eq!(cmds(s.start(at(0), 0, 0)), Vec::<(i32, i32)>::new());
        assert!(!s.running());
    }

    #[test]
    fn test_start_stops_previous() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        // The second start()'s internal stop() zeroes first.
        assert_eq!(cmds(s.start(at(5), 0, 0)), vec![(0, 0), (20, 0)]);
    }

    #[test]
    fn preparing_start_is_small_copyable_and_does_not_mutate_state() {
        fn assert_copy<T: Copy>() {}
        assert_copy::<PreparedStart>();
        assert!(
            core::mem::size_of::<PreparedStart>() < core::mem::size_of::<Program>(),
            "the transaction token must not copy the ~1.5 KB Program onto the HTTP stack"
        );

        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.tick(at(7));
        s.toggle_pause(at(7));
        let before = (
            s.running(),
            s.paused(),
            s.current_interval(),
            s.interval_elapsed(),
            s.total_elapsed(),
            s.pause_start,
            s.pause_accumulated,
        );

        let prepared = s.prepare_start(at(20), 1, 60);
        assert_eq!(
            (
                s.running(),
                s.paused(),
                s.current_interval(),
                s.interval_elapsed(),
                s.total_elapsed(),
                s.pause_start,
                s.pause_accumulated,
            ),
            before,
            "prepare_start must be read-only"
        );
        assert_eq!(cmds(prepared.plan()), vec![(0, 0), (60, 6)]);

        s.commit_start(prepared);
        assert!(s.running());
        assert!(!s.paused());
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.total_elapsed(), 60);
        assert_eq!(s.pause_start, None);
    }

    // --- TestTick ---------------------------------------------------------

    #[test]
    fn test_tick_advances_elapsed() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.tick(at(1));
        assert_eq!(s.total_elapsed(), 1);
        s.tick(at(2));
        assert_eq!(s.total_elapsed(), 2);
        assert_eq!(s.interval_elapsed(), 2);
    }

    #[test]
    fn intervals_advance_and_command_the_next_motion() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        let events = run_secs(&mut s, 1, 59);
        assert!(events.is_empty(), "no advance before 60 s: {events:?}");
        // Warmup(60) ends -> Run(6.0 mph, 3%)
        assert_eq!(cmds(s.tick(at(60))), vec![(60, 6)]);
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.interval_elapsed(), 0);
        // Run(120) ends at 180 -> Cooldown
        let evs = run_secs(&mut s, 61, 180);
        assert_eq!(evs.len(), 1);
        assert_eq!(evs[0].0, 180);
        assert_eq!(cmds(evs[0].1), vec![(20, 0)]);
        assert_eq!(s.current_interval(), 2);
    }

    // --- TestPause --------------------------------------------------------

    #[test]
    fn test_pause_stops_progress() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 2);
        assert_eq!(s.total_elapsed(), 2);
        s.toggle_pause(at(2));
        // Ticks 3..5 are paused: time passes, elapsed does not.
        run_secs(&mut s, 3, 5);
        assert_eq!(s.total_elapsed(), 2, "paused ticks must not advance");
    }

    #[test]
    fn test_toggle_pause() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.toggle_pause(at(0));
        assert!(s.paused());
        s.toggle_pause(at(1));
        assert!(!s.paused());
    }

    #[test]
    fn pause_zeroes_speed_and_holds_incline_then_resume_restores_both() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.skip(at(1)); // Run: 6.0 mph, 3% incline
                       // `server.py::_apply_pause_toggle` zeroes speed and leaves incline.
        assert_eq!(cmds(s.toggle_pause(at(5))), vec![(0, 6)]);
        assert_eq!(cmds(s.toggle_pause(at(15))), vec![(60, 6)]);
    }

    #[test]
    fn preparing_pause_keeps_running_state_until_the_zero_is_accepted() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.skip(at(1));
        let plan = s.prepare_pause();
        assert_eq!(cmds(plan), vec![(0, 6)]);
        assert!(s.running());
        assert!(!s.paused(), "a refused zero must not be reported as paused");

        assert_eq!(s.commit_pause(at(5)), plan);
        assert!(s.running());
        assert!(s.paused());
    }

    #[test]
    fn preparing_resume_does_not_mutate_pause_or_elapsed_timestamps() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 8);
        s.toggle_pause(at(8));
        let before = (
            s.running(),
            s.paused(),
            s.interval_elapsed(),
            s.total_elapsed(),
            s.pause_start,
            s.pause_accumulated,
        );

        let prepared = s.prepare_resume(at(23));
        assert_eq!(
            (
                s.running(),
                s.paused(),
                s.interval_elapsed(),
                s.total_elapsed(),
                s.pause_start,
                s.pause_accumulated,
            ),
            before,
            "prepare_resume must be read-only"
        );
        assert_eq!(cmds(prepared.plan()), vec![(20, 0)]);

        s.commit_resume(prepared);
        assert!(s.running());
        assert!(!s.paused());
        assert_eq!(s.total_elapsed(), 8);
        assert_eq!(s.pause_start, None);
        assert_eq!(s.pause_accumulated, at(15));
        s.tick(at(24));
        assert_eq!(s.total_elapsed(), 9);
    }

    #[test]
    fn pausing_a_program_that_is_not_running_commands_nothing() {
        let mut s = loaded();
        assert!(s.prepare_pause().is_empty());
        assert!(s.commit_pause(at(0)).is_empty());
        assert!(!s.running());
        assert!(
            !s.paused(),
            "Pause on a stopped program is a semantic no-op"
        );
    }

    #[test]
    fn a_pause_does_not_consume_program_time() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 10);
        s.toggle_pause(at(10));
        run_secs(&mut s, 11, 40); // 30 s of pause
        s.toggle_pause(at(40));
        run_secs(&mut s, 41, 45);
        // 10 s before the pause + 5 s after == 15 s of program time.
        assert_eq!(s.total_elapsed(), 15);
    }

    #[test]
    fn safety_pause_is_sticky_and_preserves_the_program_position() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 12);
        let before = (
            s.current_interval(),
            s.interval_elapsed(),
            s.total_elapsed(),
        );

        assert!(
            s.pause_due_to_safety(at(12)).is_empty(),
            "the safety path already stopped the belt"
        );
        assert!(s.running());
        assert!(s.paused());
        assert_eq!(
            (
                s.current_interval(),
                s.interval_elapsed(),
                s.total_elapsed(),
            ),
            before
        );

        assert!(s.pause_due_to_safety(at(50)).is_empty());
        assert!(s.paused(), "a repeated safety pause must never resume");
        assert!(s.tick(at(50)).is_empty());
        assert_eq!(
            (
                s.current_interval(),
                s.interval_elapsed(),
                s.total_elapsed(),
            ),
            before,
            "neither repeated pauses nor ticks may advance a safety-paused program"
        );
    }

    #[test]
    fn safety_pause_only_changes_a_running_unpaused_program() {
        let mut stopped = loaded();
        assert!(stopped.pause_due_to_safety(at(5)).is_empty());
        assert!(!stopped.paused());

        let mut already_paused = loaded();
        already_paused.start(at(0), 0, 0);
        already_paused.toggle_pause(at(5));
        assert!(already_paused.pause_due_to_safety(at(10)).is_empty());
        assert!(already_paused.paused());
        already_paused.toggle_pause(at(20));
        already_paused.tick(at(21));
        assert_eq!(
            already_paused.total_elapsed(),
            6,
            "an idempotent safety pause must not replace the original pause timestamp"
        );
    }

    // --- TestSkip ---------------------------------------------------------

    #[test]
    fn test_skip_advances_interval() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        assert_eq!(cmds(s.skip(at(1))), vec![(60, 6)]);
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.interval_elapsed(), 0);
    }

    /// `TestSkip.test_skip_does_not_jump_total_elapsed`: skip truncates the
    /// interval being left instead of fast-forwarding the clock.
    #[test]
    fn test_skip_does_not_jump_total_elapsed() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.skip(at(1));
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.total_elapsed(), 1);
        assert_eq!(s.interval_elapsed(), 0);
    }

    #[test]
    fn test_skip_last_finishes() {
        let mut p = Program::new("one", false);
        p.push(Interval::new(
            "Only",
            60,
            SpeedTenths::new(30),
            InclineHalfPct::ZERO,
        ));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        assert_eq!(
            cmds(s.skip(at(1))),
            vec![(0, 0)],
            "finishing zeroes the belt"
        );
        assert!(s.completed());
        assert!(!s.running());
    }

    #[test]
    fn test_skip_when_not_running_is_noop() {
        let mut s = loaded();
        assert!(s.skip(at(1)).is_empty());
        assert_eq!(s.current_interval(), 0);
    }

    // --- TestPrev ---------------------------------------------------------

    #[test]
    fn test_prev_goes_back() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.skip(at(1));
        assert_eq!(cmds(s.prev(at(2))), vec![(20, 0)]);
        assert_eq!(s.current_interval(), 0);
        assert_eq!(s.interval_elapsed(), 0);
    }

    #[test]
    fn test_prev_at_first_stays() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 15);
        assert_eq!(cmds(s.prev(at(15))), vec![(20, 0)], "restarts the interval");
        assert_eq!(s.current_interval(), 0);
        assert_eq!(s.interval_elapsed(), 0);
        assert_eq!(s.total_elapsed(), 0);
    }

    #[test]
    fn test_prev_rewinds_total_elapsed() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.start(at(0), 2, 180); // at Cooldown, cumulative 180
        assert_eq!(s.current_interval(), 2);
        s.prev(at(3));
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.total_elapsed(), 60);
        assert_eq!(s.interval_elapsed(), 0);
    }

    #[test]
    fn test_prev_when_not_running_is_noop() {
        let mut s = loaded();
        assert!(s.prev(at(1)).is_empty());
    }

    #[test]
    fn test_skip_then_prev_roundtrip() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.skip(at(1));
        assert_eq!(s.current_interval(), 1);
        s.prev(at(2));
        assert_eq!(s.current_interval(), 0);
        assert_eq!(s.interval_elapsed(), 0);
    }

    // --- TestSkipWhilePaused (the regression) -----------------------------

    #[test]
    fn test_skip_while_paused_preserves_timing() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 10);
        s.toggle_pause(at(10)); // pause at t=10
        s.skip(at(15)); // skip 5 s INTO the pause
        run_secs(&mut s, 16, 20);
        s.toggle_pause(at(20)); // resume after 10 s of pause
        run_secs(&mut s, 21, 25);

        assert_eq!(s.current_interval(), 1);
        // Warmup truncated to the 10 s it ran, + 5 non-paused seconds. The
        // 10 s of pause must NOT be counted; without `effective_pause` in
        // `seek` (and in the truncation) they would be.
        assert_eq!(s.total_elapsed(), 15);
    }

    #[test]
    fn test_prev_while_paused_preserves_timing() {
        let mut s = loaded();
        // `TestSkipWhilePaused.test_prev_while_paused_preserves_timing`:
        // interval 2 at 200 s.
        s.start(at(0), 2, 180);
        run_secs(&mut s, 1, 20);
        s.toggle_pause(at(20));
        s.prev(at(30)); // 10 s into the pause
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.total_elapsed(), 60);
        assert_eq!(s.interval_elapsed(), 0);
        s.toggle_pause(at(30));
        // Immediately after resume the clock must read exactly the seek target.
        s.tick(at(30));
        assert_eq!(s.total_elapsed(), 60);
    }

    // --- Skip/Prev while paused only REPOSITION (sweep H2) ----------------
    //
    // A paused belt is held at zero. Skip and Prev move the cursor; they must
    // not command the new interval's motion, or the belt starts at the next
    // interval's speed while the program (and the app) still report paused.
    // The motion arrives with the explicit Resume, and only then.

    #[test]
    fn skip_while_paused_repositions_without_commanding_motion() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 10);
        assert_eq!(cmds(s.toggle_pause(at(10))), vec![(0, 0)]);
        assert!(
            s.skip(at(15)).is_empty(),
            "a skip during a pause must not drive the belt"
        );
        assert!(s.running() && s.paused(), "the program stays paused");
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.total_elapsed(), 10, "Warmup truncated to the 10 s run");
        assert_eq!(s.interval_elapsed(), 0);
        assert!(s.tick(at(16)).is_empty(), "a paused tick stays silent");
        // Resume is what commands the interval skipped to.
        assert_eq!(cmds(s.toggle_pause(at(20))), vec![(60, 6)]);
    }

    #[test]
    fn prev_while_paused_repositions_without_commanding_motion() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.skip(at(1)); // interval 1 (6.0 mph)
        run_secs(&mut s, 2, 10);
        s.toggle_pause(at(10));
        assert!(
            s.prev(at(12)).is_empty(),
            "a prev during a pause must not drive the belt"
        );
        assert!(s.running() && s.paused());
        assert_eq!(s.current_interval(), 0);
        assert_eq!(s.total_elapsed(), 0);
        assert_eq!(cmds(s.toggle_pause(at(14))), vec![(20, 0)]);
    }

    #[test]
    fn skip_and_prev_while_safety_paused_command_nothing() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        run_secs(&mut s, 1, 5);
        assert!(s.pause_due_to_safety(at(5)).is_empty());
        assert!(s.skip(at(6)).is_empty());
        assert_eq!(s.current_interval(), 1);
        assert!(s.prev(at(7)).is_empty());
        assert_eq!(s.current_interval(), 0);
        assert!(s.paused(), "repositioning never resumes");
    }

    #[test]
    fn skip_past_the_last_interval_while_paused_still_finishes_at_zero() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        s.skip(at(1));
        s.skip(at(2)); // last interval
        s.toggle_pause(at(3));
        assert_eq!(
            cmds(s.skip(at(4))),
            vec![(0, 0)],
            "finishing commands only zero, never motion"
        );
        assert!(s.completed() && !s.running() && !s.paused());
    }

    // --- TestExtend -------------------------------------------------------

    #[test]
    fn test_extend_adds_time() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        assert!(s.extend_current(30));
        assert_eq!(s.current_iv().unwrap().duration_s(), 90);
    }

    #[test]
    fn test_extend_minimum_clamp() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        assert!(s.extend_current(-100));
        assert_eq!(s.current_iv().unwrap().duration_s(), MIN_DURATION_S);
    }

    #[test]
    fn test_extend_when_not_running() {
        let mut s = loaded();
        assert!(!s.extend_current(30));
    }

    #[test]
    fn extend_saturates_rather_than_overflowing() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        assert!(s.extend_current(i64::MAX));
        assert_eq!(s.current_iv().unwrap().duration_s(), MAX_DURATION_S);
    }

    // --- adjust-duration --------------------------------------------------

    #[test]
    fn adjust_duration_is_manual_only() {
        let mut s = loaded(); // manual = false
        s.start(at(0), 0, 0);
        assert!(!s.adjust_duration(60), "structured programs refuse");

        let mut manual = Program::new("Manual", true);
        manual.push(Interval::new(
            "Seg 1",
            600,
            SpeedTenths::new(30),
            InclineHalfPct::ZERO,
        ));
        let mut m = ProgramState::new();
        m.load(manual);
        m.start(at(0), 0, 0);
        assert!(m.adjust_duration(300));
        assert_eq!(m.program().unwrap().intervals()[0].duration_s(), 900);
        assert!(m.adjust_duration(-100_000));
        assert_eq!(
            m.program().unwrap().intervals()[0].duration_s(),
            MIN_DURATION_S
        );
    }

    #[test]
    fn adjust_duration_when_not_running() {
        let mut manual = Program::new("Manual", true);
        manual.push(Interval::new(
            "Seg 1",
            600,
            SpeedTenths::new(30),
            InclineHalfPct::ZERO,
        ));
        let mut m = ProgramState::new();
        m.load(manual);
        assert!(!m.adjust_duration(60));
    }

    // --- TestStop ---------------------------------------------------------

    #[test]
    fn test_stop_resets() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        assert_eq!(cmds(s.stop()), vec![(0, 0)]);
        assert!(!s.running());
    }

    #[test]
    fn test_stop_when_not_running() {
        let mut s = loaded();
        assert!(
            s.stop().is_empty(),
            "no belt command if nothing was running"
        );
    }

    #[test]
    fn reset_clears_the_program_and_zeroes_if_running() {
        let mut s = loaded();
        s.start(at(0), 0, 0);
        assert_eq!(cmds(s.reset()), vec![(0, 0)]);
        assert!(s.program().is_none());
        assert!(!s.completed());
    }

    // --- TestWallClockTiming ---------------------------------------------

    #[test]
    fn test_10s_program_completes_at_10() {
        let mut p = Program::new("t", false);
        p.push(Interval::new(
            "Test",
            10,
            SpeedTenths::new(30),
            InclineHalfPct::ZERO,
        ));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        let evs = run_secs(&mut s, 1, 12);
        assert!(s.completed());
        assert_eq!(s.total_elapsed(), 10);
        assert_eq!(evs.len(), 1);
        assert_eq!(cmds(evs[0].1), vec![(0, 0)]);
    }

    #[test]
    fn test_drift_resilience() {
        // 1.007 s per tick — the realistic overshoot from the Python test.
        let mut p = Program::new("t", false);
        p.push(Interval::new(
            "Test",
            10,
            SpeedTenths::new(30),
            InclineHalfPct::ZERO,
        ));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(Micros::ZERO, 0, 0);
        let mut t = 0i64;
        for _ in 0..12 {
            t += 1_007_000;
            s.tick(Micros::new(t));
            if s.completed() {
                break;
            }
        }
        assert!(s.completed());
        assert_eq!(
            s.total_elapsed(),
            10,
            "wall-clock timing must absorb sleep overshoot"
        );
    }

    #[test]
    fn a_long_stall_advances_one_interval_and_restarts_its_clock() {
        // A WDT-supervised task CAN be starved for seconds by the 5 ms serial
        // loop, so ONE tick may cover several intervals' worth of wall time.
        //
        // Python advances exactly ONE interval per tick and anchors the new
        // one at the ACTUAL elapsed time (`_interval_start_elapsed =
        // self.total_elapsed`), so the interval that was starved through gets
        // its full duration starting now rather than being skipped. That is
        // the safe direction: a stall must never fast-forward a user through a
        // hard interval they never ran. Pinned here because the obvious
        // "catch up" implementation (`cumulative_at`) does the opposite.
        let mut s = loaded();
        s.start(at(0), 0, 0);
        assert_eq!(cmds(s.tick(at(500))), vec![(60, 6)], "Warmup -> Run");
        assert!(s.tick(at(501)).is_empty(), "Run just started; 120 s to go");
        assert_eq!(s.interval_elapsed(), 1);
        assert!(s.tick(at(619)).is_empty());
        assert_eq!(cmds(s.tick(at(620))), vec![(20, 0)], "Run -> Cooldown");
        assert_eq!(cmds(s.tick(at(680))), vec![(0, 0)], "Cooldown -> finish");
        assert!(s.completed());
    }

    // --- TestResumeFromPosition ------------------------------------------

    #[test]
    fn test_start_from_resume_position() {
        let mut s = loaded();
        assert_eq!(cmds(s.start(at(0), 1, 60)), vec![(60, 6)]);
        assert_eq!(s.current_interval(), 1);
        run_secs(&mut s, 1, 3);
        assert_eq!(s.total_elapsed(), 63);
    }

    #[test]
    fn test_resume_at_zero_is_normal_start() {
        let mut s = loaded();
        assert_eq!(cmds(s.start(at(0), 0, 0)), vec![(20, 0)]);
        assert_eq!(s.current_interval(), 0);
    }

    #[test]
    fn resume_past_the_end_is_clamped_not_out_of_bounds() {
        let mut s = loaded();
        // A client (or a corrupt saved position) asking to resume interval 99.
        let plan = s.start(at(0), 99, 10_000);
        assert!(plan.is_empty());
        assert_eq!(s.current_interval(), 3, "clamped to len(), not 99");
        // ...and the next tick finishes rather than indexing past the end.
        assert_eq!(cmds(s.tick(at(1))), vec![(0, 0)]);
        assert!(s.completed());
    }

    // --- properties -------------------------------------------------------

    #[test]
    fn test_total_duration() {
        assert_eq!(loaded().total_duration(), 240);
        assert_eq!(ProgramState::new().total_duration(), 0);
    }

    #[test]
    fn test_current_iv() {
        let s = loaded();
        assert_eq!(s.current_iv().unwrap().name.as_str(), "Warmup");
        assert!(ProgramState::new().current_iv().is_none());
    }

    #[test]
    fn an_empty_program_finishes_on_the_first_tick() {
        let mut s = ProgramState::new();
        s.load(Program::new("empty", false));
        assert!(s.start(at(0), 0, 0).is_empty());
        assert_eq!(cmds(s.tick(at(1))), vec![(0, 0)]);
        assert!(s.completed());
    }

    #[test]
    fn ticking_with_no_program_never_commands_anything() {
        let mut s = ProgramState::new();
        for t in 0..100 {
            assert!(s.tick(at(t)).is_empty());
        }
    }
}

/// Pi-parity plan v2, WP-A: skip truncation, `split_for_manual`, the
/// structured per-interval override, `add_intervals`, the lease kind and the
/// encouragement field. Ported from `python/tests/test_program_engine.py`
/// where the Pi has a test; the rest pin this port's stated divergences.
#[cfg(test)]
mod parity_tests {
    use super::*;
    use crate::model::{Interval, Program, MAX_INTERVALS};

    fn at(secs: i64) -> Micros {
        Micros::from_secs(secs)
    }
    fn cmds(p: Plan) -> Vec<(i32, i32)> {
        p.commands()
            .iter()
            .map(|(s, i)| (s.get(), i.get()))
            .collect()
    }
    fn durations(s: &ProgramState) -> Vec<u32> {
        s.program()
            .unwrap()
            .intervals()
            .iter()
            .map(|iv| iv.duration_s())
            .collect()
    }
    fn iv(name: &str, d: u32, sp: i32, inc: i32) -> Interval {
        Interval::new(name, d, SpeedTenths::new(sp), InclineHalfPct::new(inc))
    }
    /// `TestSkipRebasesTimeline.two_min_prog`: A(30s, 2.0, 0), B(30s, 4.0,
    /// 10%), C(60s, 4.0, 15%).
    fn two_min() -> ProgramState {
        let mut p = Program::new("two", false);
        p.push(iv("A", 30, 20, 0));
        p.push(iv("B", 30, 40, 20));
        p.push(iv("C", 60, 40, 30));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        s
    }
    fn manual(minutes: u32, sp: i32, inc: i32) -> ProgramState {
        let mut p = Program::new("60-Min Manual", true);
        p.push(iv("Seg 1", minutes * 60, sp, inc));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        s
    }
    fn tick_to(s: &mut ProgramState, from: i64, to: i64) {
        for t in from..=to {
            s.tick(at(t));
        }
    }

    // --- skip truncation (`TestSkipRebasesTimeline`) ----------------------

    #[test]
    fn skip_shifts_remaining_boundaries_earlier() {
        let mut s = two_min();
        assert_eq!(s.total_duration(), 120);
        tick_to(&mut s, 1, 10);
        assert_eq!(cmds(s.skip(at(10))), vec![(40, 20)]);
        assert_eq!(durations(&s), vec![10, 30, 60], "A is as long as it ran");
        assert_eq!(s.program().unwrap().cumulative_at(1), 10);
        assert_eq!(s.program().unwrap().cumulative_at(2), 40);
        assert_eq!(s.total_duration(), 100);
        assert_eq!(s.total_elapsed(), 10, "the workout clock does not jump");
        assert_eq!(s.interval_elapsed(), 0);
        // ...and the clock keeps running from there with no seam.
        s.tick(at(15));
        assert_eq!(s.total_elapsed(), 15);
        assert_eq!(s.interval_elapsed(), 5);
    }

    #[test]
    fn skip_leaves_a_one_second_stub() {
        let mut s = two_min();
        s.skip(at(0));
        assert_eq!(durations(&s)[0], 1, "below MIN_DURATION: a record, not a plan");
        assert_eq!(s.total_elapsed(), 1);
    }

    #[test]
    fn skip_does_not_stretch_a_long_interval() {
        let mut s = two_min();
        // A late tick: 45 s of wall time inside a 30 s interval, before the
        // tick that would have advanced it.
        assert_eq!(cmds(s.skip(at(45))), vec![(40, 20)]);
        assert_eq!(durations(&s)[0], 30);
        assert_eq!(s.total_duration(), 120);
    }

    #[test]
    fn skipping_last_interval_records_actual_length() {
        let mut s = two_min();
        s.skip(at(10)); // A -> 10
        s.skip(at(30)); // B -> 20
        assert_eq!(s.current_interval(), 2);
        assert_eq!(cmds(s.skip(at(50))), vec![(0, 0)]);
        assert!(s.completed());
        assert_eq!(s.total_duration(), 50, "ending early records what was run");
    }

    #[test]
    fn skip_while_paused_truncates_to_the_time_run_before_the_pause() {
        let mut s = two_min();
        tick_to(&mut s, 1, 10);
        s.toggle_pause(at(10));
        assert!(s.skip(at(25)).is_empty(), "a paused skip only repositions");
        assert_eq!(durations(&s)[0], 10, "the 15 s of pause are not run time");
        assert_eq!(s.total_elapsed(), 10);
        s.toggle_pause(at(30));
        s.tick(at(35));
        assert_eq!(s.total_elapsed(), 15);
    }

    #[test]
    fn skip_does_not_replay_milestones_it_jumped_past() {
        let mut s = two_min();
        s.skip(at(10)); // 10 of 100: nothing passed
        assert_eq!(s.milestones_passed(), 0);
        s.skip(at(30)); // 30 of 90: past the quarter
        assert_eq!(s.total_duration(), 90);
        assert_eq!(s.milestones_passed(), 0b001, "25 marked, 50 not");
        s.tick(at(31));
        assert!(
            s.encouragement().is_none_or(|e| !matches!(e, Encouragement::Milestone(_))),
            "no quarter-way announcement after skipping past it: {:?}",
            s.encouragement()
        );
    }

    // --- split_for_manual (`server.py::_apply_speed` on a manual run) -----

    #[test]
    fn split_trims_the_current_segment_and_runs_the_rest_at_the_new_setting() {
        let mut s = manual(60, 30, 0);
        tick_to(&mut s, 1, 120);
        assert!(s.split_for_manual(at(120), SpeedTenths::new(45), InclineHalfPct::new(4)));
        let p = s.program().unwrap();
        assert_eq!(p.len(), 2);
        assert_eq!(p.intervals()[0].duration_s(), 120, "Seg 1 is what was run");
        assert_eq!(p.intervals()[1].name.as_str(), "Seg 2");
        assert_eq!(p.intervals()[1].duration_s(), 3600 - 120);
        assert_eq!((p.intervals()[1].speed.get(), p.intervals()[1].incline.get()), (45, 4));
        assert_eq!(s.current_interval(), 1);
        assert_eq!(s.interval_elapsed(), 0);
        assert_eq!(s.total_duration(), 3600, "a split never changes the total");
        assert_eq!(s.motion_of_current(), Some((SpeedTenths::new(45), InclineHalfPct::new(4))));
        // The NEW segment is anchored where the old one stopped, so it runs
        // its full remainder: no seam in the clock, no early boundary (the
        // Pi's split leaves `_interval_start_elapsed` behind and ends the new
        // segment early by the time already run; this port does not).
        s.tick(at(121));
        assert_eq!(s.total_elapsed(), 121);
        assert_eq!(s.interval_elapsed(), 1);
        assert!(s.tick(at(3599)).is_empty());
        assert_eq!(cmds(s.tick(at(3600))), vec![(0, 0)], "finishes on time");
    }

    #[test]
    fn split_with_the_same_setting_changes_nothing() {
        let mut s = manual(60, 30, 0);
        tick_to(&mut s, 1, 30);
        assert!(s.split_for_manual(at(30), SpeedTenths::new(30), InclineHalfPct::ZERO));
        assert_eq!(s.program().unwrap().len(), 1);
    }

    #[test]
    fn split_in_the_first_second_of_a_segment_edits_it_in_place() {
        // Divergence from the Pi, whose split trims to max(1, elapsed) and so
        // spends one of MAX_INTERVALS slots on a 1 s segment per chevron press
        // inside the same second.
        let mut s = manual(60, 30, 0);
        tick_to(&mut s, 1, 30);
        assert!(s.split_for_manual(at(30), SpeedTenths::new(35), InclineHalfPct::ZERO));
        assert!(s.split_for_manual(at(30), SpeedTenths::new(40), InclineHalfPct::ZERO));
        let p = s.program().unwrap();
        assert_eq!(p.len(), 2, "the second press edits the segment the first made");
        assert_eq!(p.intervals()[1].speed.get(), 40);
        assert_eq!(s.total_duration(), 3600);
    }

    #[test]
    fn split_refuses_structured_and_stopped_programs() {
        let mut st = two_min();
        assert!(!st.split_for_manual(at(5), SpeedTenths::new(50), InclineHalfPct::ZERO));
        let mut stopped = manual(60, 30, 0);
        stopped.stop();
        assert!(!stopped.split_for_manual(at(5), SpeedTenths::new(50), InclineHalfPct::ZERO));
    }

    #[test]
    fn a_full_manual_program_merges_its_oldest_completed_segments() {
        // Plan v2 section 4.7: never refuse and never grow; merge the oldest
        // completed segments into one. Total duration and the clock are kept.
        let mut s = manual(60, 30, 0);
        let mut t = 0;
        for k in 0..(MAX_INTERVALS as i32 + 6) {
            t += 10;
            tick_to(&mut s, t - 9, t);
            // Alternate between two settings so every press is a real change.
            let (sp, inc) = if k % 2 == 0 { (41, 2) } else { (31, 5) };
            assert!(
                s.split_for_manual(at(t), SpeedTenths::new(sp), InclineHalfPct::new(inc)),
                "press {k} was dropped"
            );
            let p = s.program().unwrap();
            assert!(p.len() <= MAX_INTERVALS);
            assert_eq!(s.total_duration(), 3600, "press {k}");
            assert_eq!(p.cumulative_at(s.current_interval()), t, "press {k}");
            assert_eq!(s.total_elapsed(), t);
        }
        assert_eq!(s.program().unwrap().len(), MAX_INTERVALS);
        // The merged head keeps the time-weighted course and the clock reads on.
        s.tick(at(t + 3));
        assert_eq!(s.total_elapsed(), t + 3);
        assert_eq!(s.interval_elapsed(), 3);
    }

    #[test]
    fn split_while_paused_records_without_commanding_and_resume_applies_it() {
        let mut s = manual(60, 30, 0);
        tick_to(&mut s, 1, 20);
        s.toggle_pause(at(20));
        assert!(s.split_for_manual(at(25), SpeedTenths::new(50), InclineHalfPct::new(2)));
        assert_eq!(durations(&s)[0], 20, "pause time is not run time");
        assert_eq!(cmds(s.toggle_pause(at(30))), vec![(50, 2)]);
    }

    // --- per-interval override (structured programs) ----------------------

    #[test]
    fn an_override_holds_until_the_next_boundary() {
        let mut s = two_min();
        tick_to(&mut s, 1, 5);
        assert!(s.set_override(SpeedTenths::new(55), InclineHalfPct::new(3)));
        assert_eq!(s.motion_of_current(), Some((SpeedTenths::new(55), InclineHalfPct::new(3))));
        // The program it overrides is not rewritten.
        assert_eq!(s.program().unwrap().intervals()[0].speed.get(), 20);
        // Pause holds the overridden incline; resume restores the override.
        assert_eq!(cmds(s.toggle_pause(at(6))), vec![(0, 3)]);
        assert_eq!(cmds(s.toggle_pause(at(8))), vec![(55, 3)]);
        // The boundary ends it: B's own motion.
        assert_eq!(cmds(s.tick(at(32))), vec![(40, 20)]);
        assert_eq!(s.motion_of_current(), Some((SpeedTenths::new(40), InclineHalfPct::new(20))));
    }

    #[test]
    fn skip_prev_and_start_clear_an_override() {
        let mut s = two_min();
        s.set_override(SpeedTenths::new(55), InclineHalfPct::ZERO);
        s.skip(at(3));
        assert_eq!(s.motion_of_current().unwrap().0.get(), 40);
        s.set_override(SpeedTenths::new(55), InclineHalfPct::ZERO);
        s.prev(at(4));
        assert_eq!(s.motion_of_current().unwrap().0.get(), 20);
        s.set_override(SpeedTenths::new(55), InclineHalfPct::ZERO);
        s.start(at(5), 0, 0);
        assert_eq!(s.motion_of_current().unwrap().0.get(), 20);
    }

    #[test]
    fn no_override_without_a_running_program() {
        let mut s = ProgramState::new();
        assert!(!s.set_override(SpeedTenths::new(55), InclineHalfPct::ZERO));
        let mut done = two_min();
        done.stop();
        assert!(!done.set_override(SpeedTenths::new(55), InclineHalfPct::ZERO));
    }

    // --- add_intervals (`TestAddIntervals`) -------------------------------

    #[test]
    fn add_intervals_appends() {
        let mut s = two_min();
        assert!(s.add_intervals(&[iv("Extra", 120, 999, 99)]));
        let p = s.program().unwrap();
        assert_eq!(p.len(), 4);
        assert_eq!(p.intervals()[3].speed.get(), 120, "clamped, as validate_interval does");
        assert_eq!(p.intervals()[3].incline.get(), 30);
        assert_eq!(s.total_duration(), 240);
    }

    #[test]
    fn add_intervals_without_program() {
        let mut s = ProgramState::new();
        assert!(!s.add_intervals(&[iv("X", 60, 30, 0)]));
    }

    #[test]
    fn add_intervals_that_do_not_fit_add_none() {
        let mut s = two_min();
        let many = [iv("X", 60, 30, 0); MAX_INTERVALS];
        assert!(!s.add_intervals(&many), "all or nothing, never a silent partial");
        assert_eq!(s.program().unwrap().len(), 3);
    }

    // --- lease kind -------------------------------------------------------

    #[test]
    fn the_lease_kind_belongs_to_the_program_and_load_resets_it() {
        let mut s = manual(60, 30, 0);
        assert_eq!(s.lease_kind(), LeaseKind::NoDeadline);
        s.set_lease_kind(LeaseKind::AppDeadman);
        s.toggle_pause(at(3));
        s.toggle_pause(at(4));
        assert_eq!(s.lease_kind(), LeaseKind::AppDeadman, "pause/resume keep it");
        s.load(Program::new("next", false));
        assert_eq!(s.lease_kind(), LeaseKind::NoDeadline);
    }

    #[test]
    fn a_manual_program_always_enters_under_the_app_deadman() {
        // codex H1: a manual program posted to /api/program/start, or resumed
        // from history, must not outlive the app just because its entry path
        // asked for NoDeadline.
        let mut m = ProgramState::new();
        m.load(manual(60, 30, 0).program().copied().unwrap());
        assert_eq!(m.entry_lease_kind(LeaseKind::NoDeadline), LeaseKind::AppDeadman);
        let s = two_min();
        assert_eq!(s.entry_lease_kind(LeaseKind::NoDeadline), LeaseKind::NoDeadline);
        assert_eq!(s.entry_lease_kind(LeaseKind::AppDeadman), LeaseKind::AppDeadman);
        let mut kept = two_min();
        kept.set_lease_kind(LeaseKind::AppDeadman);
        assert_eq!(
            kept.entry_lease_kind(LeaseKind::NoDeadline),
            LeaseKind::AppDeadman,
            "a resume or restart can never weaken the kind"
        );
    }

    #[test]
    fn skip_after_a_late_boundary_does_not_rewind_the_clock() {
        // codex M3: a starved tick advanced A at 45 s (planned 30), so B was
        // anchored at 45. Skipping B at 50 must leave the clock at 50, not
        // rewind it to the cumulative 30 + 5.
        let mut s = two_min();
        assert_eq!(cmds(s.tick(at(45))), vec![(40, 20)]);
        s.skip(at(50));
        assert_eq!(s.current_interval(), 2);
        assert_eq!(s.total_elapsed(), 50);
        s.tick(at(51));
        assert_eq!(s.total_elapsed(), 51);
        assert_eq!(s.interval_elapsed(), 1);
    }

    #[test]
    fn stop_and_pause_clear_a_pending_encouragement() {
        let mut s = ProgramState::new();
        s.load(crate::model::tests::fixture());
        s.start(at(0), 0, 0);
        tick_to(&mut s, 1, 60);
        assert!(s.encouragement().is_some());
        s.stop();
        assert!(s.encouragement().is_none(), "a stopped program keeps no cue");
        let mut p = ProgramState::new();
        p.load(crate::model::tests::fixture());
        p.start(at(0), 0, 0);
        tick_to(&mut p, 1, 60);
        p.toggle_pause(at(60));
        assert!(p.encouragement().is_none(), "a paused program keeps no cue");
    }

    #[test]
    fn the_countdown_compares_against_the_overridden_motion() {
        // codex L: an override at B's own speed means the boundary changes
        // nothing in speed; an override elsewhere means it does.
        let mut p = Program::new("cd", false);
        p.push(iv("Run", 120, 50, 4));
        p.push(iv("Next", 60, 50, 0));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        tick_to(&mut s, 1, 5);
        s.set_override(SpeedTenths::new(70), InclineHalfPct::new(4));
        tick_to(&mut s, 6, 91);
        assert_eq!(encouragement_text(&s).as_deref(), Some("<<29>>s til 5mph and 0%"));
    }

    // --- encouragement (`TestEncouragement`, `TestIntervalCountdown`) -----

    fn encouragement_text(s: &ProgramState) -> Option<String> {
        let mut out = String::new();
        crate::json::write_encouragement(&mut out, s.encouragement()?).unwrap();
        Some(out)
    }

    #[test]
    fn milestones_fire_at_25_50_and_75_percent() {
        let mut s = ProgramState::new();
        s.load(crate::model::tests::fixture()); // 240 s
        s.start(at(0), 0, 0);
        let mut seen = Vec::new();
        for t in 1..=240 {
            s.tick(at(t));
            if let Some(Encouragement::Milestone(m)) = s.encouragement() {
                seen.push((t, m));
            }
        }
        assert_eq!(seen, vec![(60, 25), (120, 50), (180, 75)]);
    }

    #[test]
    fn an_encouragement_lives_for_one_tick() {
        let mut s = ProgramState::new();
        s.load(crate::model::tests::fixture());
        s.start(at(0), 0, 0);
        tick_to(&mut s, 1, 60);
        assert!(encouragement_text(&s).unwrap().to_lowercase().contains("quarter"));
        s.tick(at(61));
        assert!(s.encouragement().is_none());
    }

    #[test]
    fn countdown_shows_next_speed_and_incline() {
        let mut p = Program::new("cd", false);
        p.push(iv("Run", 120, 50, 4));
        p.push(iv("Cooldown", 60, 20, 0));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        let mut texts = Vec::new();
        for t in 1..=119 {
            s.tick(at(t));
            if let Some(e) = s.encouragement() {
                if matches!(e, Encouragement::Countdown { .. }) {
                    texts.push((t, encouragement_text(&s).unwrap()));
                }
            }
        }
        // t=90 is the 50 % milestone, which outranks a countdown (as on the Pi).
        assert!(texts.contains(&(91, "<<29>>s til 2mph and 0%".to_string())), "{texts:?}");
        assert!(texts.contains(&(119, "<<1>>s til 2mph and 0%".to_string())), "{texts:?}");
        assert!(texts.contains(&(50, "<<1>> minute til 2mph and 0%".to_string())), "{texts:?}");
    }

    #[test]
    fn countdown_says_til_the_end_on_the_last_interval_and_nothing_for_manual() {
        let mut p = Program::new("cd", false);
        p.push(iv("Only", 300, 50, 4));
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        tick_to(&mut s, 1, 50);
        assert_eq!(encouragement_text(&s).as_deref(), Some("<<4>> minutes til the end"));

        let mut m = manual(60, 30, 0);
        let mut any = Vec::new();
        for t in 3500..=3599 {
            m.tick(at(t));
            if let Some(Encouragement::Countdown { .. }) = m.encouragement() {
                any.push(t);
            }
        }
        assert!(any.is_empty(), "manual programs have no countdown: {any:?}");
    }

    #[test]
    fn every_third_interval_gets_a_message() {
        // 13 x 10 s, so no milestone (32.5 / 65 / 97.5 s) lands on a boundary
        // and outranks the cheer there.
        let mut p = Program::new("many", false);
        for _ in 0..13 {
            p.push(iv("I", 10, 30, 0));
        }
        let mut s = ProgramState::new();
        s.load(p);
        s.start(at(0), 0, 0);
        let mut at_boundary = Vec::new();
        for t in 1..=129 {
            s.tick(at(t));
            if let Some(Encouragement::Cheer(_)) = s.encouragement() {
                at_boundary.push(s.current_interval());
            }
        }
        // `_last_encouragement_interval` starts at -3, so the Pi's first
        // cheer is at interval 1, then every third.
        assert_eq!(at_boundary, vec![1, 4, 7, 10]);
    }

    #[test]
    fn nothing_while_paused_or_stopped() {
        let mut s = ProgramState::new();
        s.load(crate::model::tests::fixture());
        s.start(at(0), 0, 0);
        tick_to(&mut s, 1, 59);
        s.toggle_pause(at(59));
        tick_to(&mut s, 60, 200);
        assert!(s.encouragement().is_none());
        assert_eq!(s.milestones_passed(), 0);
    }

    #[test]
    fn the_state_body_carries_encouragement_only_when_pending() {
        let mut s = ProgramState::new();
        s.load(crate::model::tests::fixture());
        s.start(at(0), 0, 0);
        tick_to(&mut s, 1, 20); // 40 s left of Warmup: no countdown, no milestone
        let mut quiet = String::new();
        crate::json::write_state(&mut quiet, &s).unwrap();
        assert!(!quiet.contains("encouragement"), "{quiet}");
        tick_to(&mut s, 21, 60);
        let mut loud = String::new();
        crate::json::write_state(&mut loud, &s).unwrap();
        assert!(
            loud.ends_with(r#","encouragement":"Quarter of the way done — strong start!"}"#),
            "{loud}"
        );
        assert!(loud.len() <= crate::model::max_program_json_bytes() + crate::json::STATE_ENVELOPE_BYTES);
    }

    #[test]
    fn live_elapsed_advances_between_executor_ticks_and_freezes_when_not_running() {
        let mut s = ProgramState::new();
        s.load(crate::model::tests::fixture()); // Warmup 60 s, Main 120 s, Cooldown 60 s
        s.start(at(0), 0, 0);
        s.tick(at(4));
        assert_eq!((s.interval_elapsed(), s.total_elapsed()), (4, 4));

        // A state read landing at 5.05 s before the executor's 5 s tick must see
        // (5, 5), not stale (4, 4), so consecutive 1 Hz reads never repeat a second.
        assert_eq!(s.live_elapsed(Micros::new(5_050_000)), (5, 5));

        // Right past an interval boundary before tick() advances current_interval,
        // live_elapsed clamps to the current interval's duration without exceeding it
        // or mutating current_interval.
        assert_eq!(s.live_elapsed(Micros::new(62_500_000)), (60, 60));
        assert_eq!(s.current_interval(), 0);

        // Once paused, live_elapsed freezes at the paused position regardless of clock.
        s.tick(at(10));
        s.toggle_pause(at(10));
        assert_eq!(s.live_elapsed(at(45)), (10, 10));

        // After stopping, live_elapsed stays frozen at the stopped values (10, 10).
        s.stop();
        assert_eq!(s.live_elapsed(at(99)), (s.interval_elapsed(), s.total_elapsed()));
        assert_eq!(s.live_elapsed(at(99)), (10, 10));
    }

    #[test]
    fn live_elapsed_does_not_rewind_when_interval_is_shortened_below_elapsed() {
        let mut s = ProgramState::new();
        s.load(crate::model::tests::fixture()); // Warmup 60 s
        s.start(at(0), 0, 0);
        s.tick(at(40));
        assert_eq!((s.interval_elapsed(), s.total_elapsed()), (40, 40));

        // Shortening interval 0 from 60 s to 20 s while already at 40 s must
        // never rewind live_elapsed below the stored (40, 40) before the next
        // executor tick advances to interval 1.
        assert!(s.extend_current(-40));
        assert_eq!(s.live_elapsed(Micros::new(40_500_000)), (40, 40));
    }
}
