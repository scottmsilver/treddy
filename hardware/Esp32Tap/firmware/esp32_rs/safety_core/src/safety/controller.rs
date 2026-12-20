//! `SafetyController` — Rust port of `safety/safety_controller.{h,cpp}`, which
//! is itself a line-faithful port of `firmware/safety_model.py` (the normative
//! executable contract).
//!
//! Every method mirrors its Python namesake and every event string is
//! byte-identical, so the controller vectors assert the same sequences in all three
//! implementations.
//!
//! # What the type system does here that C++ could not
//!
//! **`Phase` destroys stale transfer state by construction.** In C++ the
//! transfer is three independent fields — `mode_`,
//! `std::optional<int64_t> phase_deadline_`, and
//! `std::optional<int64_t> feedback_candidate_since_` — that EVERY emergency
//! path has to remember to clear. "A new emergency path forgot to clear the
//! deadline" is a whole live bug class. Here `self.phase = Phase::Proxy;`
//! destroys the deadline and the candidate together; they cannot outlive the
//! phase that owns them. `mode()` is a pure projection, so the vectors that
//! interrogate `mode()` are unchanged.
//!
//! Full typestate on the controller was considered and REJECTED: transitions
//! are driven by runtime deadlines, the vectors interrogate `mode()` directly,
//! and typestate would force type erasure at every call site for no verified
//! property.
//!
//! **`Option<Lease>` replaces a four-field invariant.** The C++ carries
//! `lease_valid_ / lease_owner_ / lease_expires_valid_ / lease_expires_at_`,
//! maintained by convention. `lease_expires_at()` returning `None` for an
//! EXECUTOR owner falls out of `LeaseExpiry::NoDeadline` rather than being
//! remembered.
//!
//! # What the type system does NOT do here — carried by the tests and harness
//!
//! Relay entry/exit ORDERING, the 10 ms feedback qualification window,
//! fail-closed on unknown feedback, `BOTH_CLOSED` as a latched fault in every
//! mode, `BOTH_OPEN` as transit-only, the exact-deadline-loses rule, the 1.5 s
//! console freshness, the 4 s lease and the clamps are all SEMANTIC invariants
//! no compiler checks.

use crate::fixed_str::FixedStr;
use crate::safety::constants::*;
use crate::units::*;

// --- transports and modes -------------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq, Debug, Hash)]
pub enum Transport {
    Wss,
    Ble,
    Executor,
}

impl Transport {
    /// Uppercase form used in `connected:`/`lease_acquired:` event text.
    pub const fn upper(self) -> &'static str {
        match self {
            Transport::Wss => "WSS",
            Transport::Ble => "BLE",
            Transport::Executor => "EXECUTOR",
        }
    }
    /// Lowercase form used in `ignored_<t>_drop` / `<t>_disconnect`.
    pub const fn lower(self) -> &'static str {
        match self {
            Transport::Wss => "wss",
            Transport::Ble => "ble",
            Transport::Executor => "executor",
        }
    }
}

/// The controller's externally observable mode. `as_str()` yields the exact
/// tokens the QEMU harness's `QTSTATE mode=` regex matches.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum SafeMode {
    Proxy,
    EntryWaitGap,
    EntryWaitFeedback,
    Emulating,
    ExitWaitGap,
    ExitWaitFeedback,
}

impl SafeMode {
    pub const fn as_str(self) -> &'static str {
        match self {
            SafeMode::Proxy => "PROXY",
            SafeMode::EntryWaitGap => "ENTRY_WAIT_GAP",
            SafeMode::EntryWaitFeedback => "ENTRY_WAIT_FEEDBACK",
            SafeMode::Emulating => "EMULATING",
            SafeMode::ExitWaitGap => "EXIT_WAIT_GAP",
            SafeMode::ExitWaitFeedback => "EXIT_WAIT_FEEDBACK",
        }
    }
}

/// Decoded state of K1's grounded dry-contact feedback pole.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Feedback {
    Unknown,
    /// NC closed, NO open.
    Bypass,
    /// NC open, NO closed.
    Emulate,
    /// Latched fault in EVERY mode.
    BothClosed,
    /// Break-before-make transit only; never qualifies a transfer.
    BothOpen,
}

/// `safety_model.py Feedback.from_gpio`. NC/NO are pulled up (R25/R26), so a
/// HIGH line means the contact is OPEN.
///
/// Takes `NcHigh`/`NoHigh` newtypes rather than two bare `bool`s: swapping the
/// arguments is exactly the silent inversion that would fail closed in the
/// WRONG direction (reading BYPASS as EMULATE).
pub fn feedback_from_gpio(nc_high: NcHigh, no_high: NoHigh) -> Feedback {
    match (nc_high.get(), no_high.get()) {
        (false, true) => Feedback::Bypass,
        (true, false) => Feedback::Emulate,
        (false, false) => Feedback::BothClosed,
        (true, true) => Feedback::BothOpen,
    }
}

// --- connection identity --------------------------------------------------

/// A connection handle plus a non-reusable generation.
///
/// PLAN D5 phase-1: integer handles stand in for WSS socket objects / BLE
/// conn_handles. `Generation` cannot hold a negative, so the C++
/// `connection_rejected:invalid_identity` state is unrepresentable HERE — the
/// rejection moves to the untrusted-boundary form
/// [`SafetyController::connect_raw`], covered by the Rust-only vector
/// `connect_raw_rejects_a_negative_generation`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct ConnectionIdentity {
    pub transport: Transport,
    pub handle: Handle,
    pub generation: Generation,
}

impl ConnectionIdentity {
    pub fn new(transport: Transport, handle: i32, generation: i64) -> Option<Self> {
        Some(ConnectionIdentity {
            transport,
            handle: Handle(handle),
            generation: Generation::new(generation)?,
        })
    }
    /// Same transport + handle, ignoring generation.
    pub fn same_connection(&self, other: &ConnectionIdentity) -> bool {
        self.transport == other.transport && self.handle == other.handle
    }
}

// --- lease ----------------------------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum LeaseExpiry {
    /// WSS/BLE: one 4 s total-silence deadline. No second timer, no grace.
    Manual(Micros),
    /// EXECUTOR: owns locally, no deadline.
    NoDeadline,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
struct Lease {
    owner: ConnectionIdentity,
    expiry: LeaseExpiry,
}

// --- transfer phase -------------------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum TransferPhase {
    WaitGap {
        deadline: Micros,
    },
    WaitFeedback {
        deadline: Micros,
        /// When the expected feedback was first seen continuously.
        candidate: Option<Micros>,
    },
}

impl TransferPhase {
    fn deadline(self) -> Micros {
        match self {
            TransferPhase::WaitGap { deadline } => deadline,
            TransferPhase::WaitFeedback { deadline, .. } => deadline,
        }
    }
}

/// The controller's phase. Owning the deadline and the feedback candidate
/// INSIDE the phase is what makes "forgot to clear it" unrepresentable.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Phase {
    Proxy,
    Emulating,
    Entry(TransferPhase),
    Exit(TransferPhase),
}

impl Phase {
    fn mode(self) -> SafeMode {
        match self {
            Phase::Proxy => SafeMode::Proxy,
            Phase::Emulating => SafeMode::Emulating,
            Phase::Entry(TransferPhase::WaitGap { .. }) => SafeMode::EntryWaitGap,
            Phase::Entry(TransferPhase::WaitFeedback { .. }) => SafeMode::EntryWaitFeedback,
            Phase::Exit(TransferPhase::WaitGap { .. }) => SafeMode::ExitWaitGap,
            Phase::Exit(TransferPhase::WaitFeedback { .. }) => SafeMode::ExitWaitFeedback,
        }
    }
    fn deadline(self) -> Option<Micros> {
        match self {
            Phase::Proxy | Phase::Emulating => None,
            Phase::Entry(t) | Phase::Exit(t) => Some(t.deadline()),
        }
    }
    /// Which feedback state would finish the transfer, if any. `None` outside
    /// the two `WaitFeedback` states — a timer tick can therefore never
    /// qualify anything.
    fn feedback_expected(self) -> Option<Feedback> {
        match self {
            Phase::Entry(TransferPhase::WaitFeedback { .. }) => Some(Feedback::Emulate),
            Phase::Exit(TransferPhase::WaitFeedback { .. }) => Some(Feedback::Bypass),
            _ => None,
        }
    }
    fn candidate(self) -> Option<Micros> {
        match self {
            Phase::Entry(TransferPhase::WaitFeedback { candidate, .. })
            | Phase::Exit(TransferPhase::WaitFeedback { candidate, .. }) => candidate,
            _ => None,
        }
    }
    fn set_candidate(&mut self, value: Option<Micros>) {
        match self {
            Phase::Entry(TransferPhase::WaitFeedback { candidate, .. })
            | Phase::Exit(TransferPhase::WaitFeedback { candidate, .. }) => *candidate = value,
            _ => {}
        }
    }
}

// --- output seam ----------------------------------------------------------

/// The controller's commanded output state, as ONE value.
///
/// The `SafetyIo` trait deliberately exposes `apply(OutputIntent)` and NOT
/// `set_relay_cmd`/`set_tx_enable`, so the tx-before-relay write order exists
/// at exactly one site instead of being a convention any caller can bypass
/// (in C++, `apply_outputs_locked()` is bypassable — the QEMU shim does
/// exactly that on its wrapper).
///
/// HONEST LIMIT: this makes the ordering single-sourced, NOT correct.
/// tx-before-relay is a semantic invariant no compiler checks; it stays
/// carried by boot-envelope case 2 and the S3 audit subsequence.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct OutputIntent {
    pub tx_enable: TxEnable,
    pub relay: RelayCmd,
}

// --- the controller -------------------------------------------------------

pub const MAX_ACTIVE_CONNECTIONS: usize = 8;
pub const MAX_TRACKED_GENERATIONS: usize = 16;
/// Slots in the audit ring, a rolling window of the newest events.
///
/// 64, down from 256 (bead rjlb), because it is ~6 KB of internal RAM per 64
/// slots on a board with no PSRAM where heap, not code, is what refuses a Stop
/// on a new connection, and the production image never reads the ring: no
/// route serves it. Its readers are the QEMU shim, which drains it to UART
/// every 100 ms (64 slots are ~6 s of console-frame traffic at the harness
/// pacer's 10 Hz), and the host tests. What must survive eviction is in the
/// critical log below, which this does not touch. Mirrored in the C++ core
/// (`safety_controller.h`), so difftest compares the same window.
pub const EVENT_CAPACITY: usize = 64;
pub const EVENT_MAX_LEN: usize = 95;

/// Slots in the SEPARATE, eviction-resistant critical-event log.
///
/// The 64-slot audit ring is a rolling window: at ~200 routine events/s it
/// wraps in about 0.3 s, so the `emergency:<reason>` record that says WHY the
/// machine stopped — the single most valuable line in the whole log — could be
/// flushed out by ordinary traffic before anything read it. A reviewer flagged
/// exactly that. Critical records are therefore ALSO copied here, where
/// routine traffic cannot touch them.
pub const CRITICAL_CAPACITY: usize = 16;

/// Is this audit event a fault/emergency record worth protecting from
/// eviction?
///
/// Deliberately narrow — it must stay a tiny fraction of the event stream, or
/// the critical log becomes just a second rolling window. These are the only
/// events the controller emits that record a SAFETY OUTCOME rather than a step:
///  * `emergency:<reason>` — every stop, from every path (this is the "why";
///    `watchdog_stall` and `reset` funnel through `emergency_stop` too);
///  * `hold_zero:<reason>` — the owner was lost while emulating and the belt
///    is now held at zero (the hand-back hold): the "why" of that stop;
///  * `entry_abort:no_gap` — the one fail-closed abort that is not an
///    `emergency:` line;
///  * `proxy_feedback_invalid` — latches a fault WITHOUT an emergency stop
///    (N24), so it has no `emergency:` twin to protect it;
///  * `fault_cleared` — the latch was lifted and emulate is available again.
///    Rare (an operator act, never routine traffic) and exactly the record an
///    investigation of a later stop needs.
///
/// `proxy_feedback_settling` and `fault_clear_refused:*` are deliberately NOT
/// critical: they change no safety state and can repeat every sample.
fn is_critical_event(text: &str) -> bool {
    text.starts_with("emergency:")
        || text.starts_with("hold_zero:")
        || text == "entry_abort:no_gap"
        || text == "proxy_feedback_invalid"
        || text == "fault_cleared"
}

pub type EventText = FixedStr<EVENT_MAX_LEN>;

#[derive(Clone, Copy)]
struct GenerationEntry {
    transport: Transport,
    handle: Handle,
    highest: i64,
}

pub struct SafetyController {
    phase: Phase,
    speed_tenths: SpeedTenths,
    incline_half_percent: InclineHalfPct,
    tread_ok: TreadOk,
    feedback: Feedback,
    fault_latched: bool,
    relay_cmd: RelayCmd,
    tx_enable: TxEnable,
    usb_pullup_enabled: bool,
    last_frame_at: Option<Micros>,
    /// When RELAY_CMD last went high -> low. Starts the release settle window
    /// (`RELAY_RELEASE_SETTLE_US`, N24). Deliberately survives reset-class
    /// stops: the contacts are still moving after a watchdog stall too.
    relay_released_at: Option<Micros>,
    /// When `feedback` was last OBSERVED; `None` while it is UNKNOWN. Lets
    /// `clear_fault` reject a bypass reading cached from before a release.
    feedback_observed_at: Option<Micros>,
    /// Start of the current unbroken run of OBSERVED bypass samples, and
    /// whether a later sample has seen it hold for `RELAY_FEEDBACK_STABLE_US`
    /// (N24). Broken by any non-bypass sample, by a relay release edge and by
    /// a reset-class stop, so a qualified run is always one observed after
    /// the last release. Read only by `clear_fault`.
    bypass_since: Option<Micros>,
    bypass_qualified: bool,

    lease: Option<Lease>,

    active: [Option<ConnectionIdentity>; MAX_ACTIVE_CONNECTIONS],
    active_count: usize,

    generations: [Option<GenerationEntry>; MAX_TRACKED_GENERATIONS],
    generation_count: usize,

    // Console-frame candidate scanner. 101 bytes exactly: the >100 check runs
    // AFTER the byte is stored, so index 100 is a real write.
    candidate: [u8; 101],
    candidate_len: usize,

    events: [EventText; EVENT_CAPACITY],
    event_total: u64,

    /// Eviction-resistant copies of the fault/emergency records (see
    /// [`CRITICAL_CAPACITY`]). Slot 0 holds the FIRST critical event since
    /// boot and is never overwritten — the first fault is usually the cause
    /// and everything after it the consequence. Slots `1..` are a rolling
    /// window of the most recent criticals, so a later, unrelated stop cannot
    /// hide the original one and a burst of stops cannot hide the newest.
    /// Absolute indexes are kept so [`SafetyController::event_at`] can serve a
    /// critical record that the main ring has already dropped.
    critical_idx: [u64; CRITICAL_CAPACITY],
    critical_txt: [EventText; CRITICAL_CAPACITY],
    /// Total critical events ever appended (monotonic, like `event_total`).
    critical_total: u64,

    /// PLAN normal-exit STEP 1 ("transmit and finish a complete zero frame")
    /// is owed and has not been transmitted yet.
    ///
    /// NOT part of the model's observable state and NOT compared by the
    /// differential: `safety_model.py` records step 1 as the audit event
    /// `send_and_finish_complete_zero_frame` and models no wire, so adding a
    /// wire obligation to the controller's compared state would be a fork.
    /// The obligation is DISCHARGED by the task layer (`emulate_cycle`), which
    /// is the only place that owns the motor writer.
    exit_zero_frame_owed: bool,

    /// The obligation has been CLAIMED by the writer but the frame is not yet
    /// finished on the wire. The exit-gap interlock must stay closed for this
    /// too: clearing on claim alone let the serial engine qualify the gap
    /// during the ~25-50 ms the burst spends transmitting at 9600 baud, so
    /// K1 could open mid-frame. Cleared only by `discharge_exit_zero_frame`,
    /// which the writer calls AFTER tx-done.
    exit_zero_frame_in_flight: bool,

    /// Bumped on every Proxy -> Emulating transition. NOT part of the model's
    /// observable state and NOT compared by the differential — it exists so a
    /// 100 ms sampler can tell "still session N" from "exited and re-entered
    /// since the last sample". See [`EmulateSessionId`].
    emulate_session: EmulateSessionId,
}

impl Default for SafetyController {
    fn default() -> Self {
        Self::new()
    }
}

impl SafetyController {
    pub const fn new() -> Self {
        SafetyController {
            phase: Phase::Proxy,
            speed_tenths: SpeedTenths::ZERO,
            incline_half_percent: InclineHalfPct::ZERO,
            // NOTE: tread_ok boots TRUE (case `boot_state_is_proxy_...`).
            tread_ok: TreadOk(true),
            // Boot feedback is UNKNOWN, NOT assumed bypass (N23).
            feedback: Feedback::Unknown,
            fault_latched: false,
            relay_cmd: RelayCmd(false),
            tx_enable: TxEnable(false),
            usb_pullup_enabled: false,
            last_frame_at: None,
            relay_released_at: None,
            feedback_observed_at: None,
            bypass_since: None,
            bypass_qualified: false,
            lease: None,
            active: [None; MAX_ACTIVE_CONNECTIONS],
            active_count: 0,
            generations: [None; MAX_TRACKED_GENERATIONS],
            generation_count: 0,
            candidate: [0u8; 101],
            candidate_len: 0,
            events: [FixedStr::new(); EVENT_CAPACITY],
            event_total: 0,
            critical_idx: [0u64; CRITICAL_CAPACITY],
            critical_txt: [FixedStr::new(); CRITICAL_CAPACITY],
            critical_total: 0,
            exit_zero_frame_owed: false,
            exit_zero_frame_in_flight: false,
            emulate_session: EmulateSessionId(0),
        }
    }

    // --- observable state (mirrors safety_model.py attributes) ------------

    pub fn mode(&self) -> SafeMode {
        self.phase.mode()
    }

    /// `Some(id)` exactly while EMULATING; `None` otherwise. The id changes on
    /// every entry, so a sampler that compares ids cannot miss an
    /// exit-and-re-entry that happened entirely between two samples.
    pub fn emulate_session(&self) -> Option<EmulateSessionId> {
        match self.phase {
            Phase::Emulating => Some(self.emulate_session),
            _ => None,
        }
    }
    pub fn speed_tenths(&self) -> SpeedTenths {
        self.speed_tenths
    }
    pub fn incline_half_percent(&self) -> InclineHalfPct {
        self.incline_half_percent
    }
    pub fn tread_ok(&self) -> TreadOk {
        self.tread_ok
    }
    pub fn feedback(&self) -> Feedback {
        self.feedback
    }
    pub fn fault_latched(&self) -> bool {
        self.fault_latched
    }
    pub fn relay_cmd(&self) -> RelayCmd {
        self.relay_cmd
    }
    pub fn tx_enable(&self) -> TxEnable {
        self.tx_enable
    }
    pub fn usb_pullup_enabled(&self) -> bool {
        self.usb_pullup_enabled
    }
    pub fn last_complete_console_frame_at(&self) -> Option<Micros> {
        self.last_frame_at
    }
    pub fn owner(&self) -> Option<ConnectionIdentity> {
        self.lease.map(|l| l.owner)
    }
    /// `None` for an EXECUTOR lease — it has no deadline.
    pub fn lease_expires_at(&self) -> Option<Micros> {
        match self.lease {
            Some(Lease {
                expiry: LeaseExpiry::Manual(t),
                ..
            }) => Some(t),
            _ => None,
        }
    }

    /// The commanded output state, as one value. See [`OutputIntent`].
    pub fn output_intent(&self) -> OutputIntent {
        OutputIntent {
            tx_enable: self.tx_enable,
            relay: self.relay_cmd,
        }
    }

    // --- event ring -------------------------------------------------------

    /// Total events ever appended; the ring keeps the newest `EVENT_CAPACITY`.
    pub fn event_count(&self) -> u64 {
        self.event_total
    }

    /// Absolute-indexed event text. `None` if evicted or out of range.
    ///
    /// A record the main ring has evicted is still served if it was CRITICAL
    /// and the critical log still holds it — so "why did the machine stop"
    /// survives a flood of routine traffic. Note this can only turn a `None`
    /// into a `Some`: no index that was readable before is readable
    /// differently now.
    pub fn event_at(&self, index: u64) -> Option<&str> {
        if index >= self.event_total {
            return None;
        }
        if self.event_total - index > EVENT_CAPACITY as u64 {
            return self.critical_event_at_index(index); // evicted from the ring
        }
        Some(self.events[(index % EVENT_CAPACITY as u64) as usize].as_str())
    }

    /// Total critical (fault/emergency) records ever appended.
    pub fn critical_event_count(&self) -> u64 {
        self.critical_total
    }

    /// The retained critical records, oldest slot first: `(absolute_index,
    /// text)`. Slot 0 is the first critical event since boot; the rest are the
    /// most recent ones. Yields at most [`CRITICAL_CAPACITY`] items.
    pub fn critical_events(&self) -> impl Iterator<Item = (u64, &str)> + '_ {
        let live = core::cmp::min(self.critical_total, CRITICAL_CAPACITY as u64) as usize;
        (0..live).map(move |s| (self.critical_idx[s], self.critical_txt[s].as_str()))
    }

    fn critical_event_at_index(&self, index: u64) -> Option<&str> {
        let live = core::cmp::min(self.critical_total, CRITICAL_CAPACITY as u64) as usize;
        for s in 0..live {
            if self.critical_idx[s] == index {
                return Some(self.critical_txt[s].as_str());
            }
        }
        None
    }

    /// Copy a critical record into the eviction-resistant log.
    ///
    /// Slot 0 is write-once (the first critical event since boot). Slots
    /// `1..CRITICAL_CAPACITY` are a rolling window over the rest.
    fn record_critical(&mut self, index: u64, text: EventText) {
        let slot = if self.critical_total == 0 {
            0
        } else {
            1 + ((self.critical_total - 1) % (CRITICAL_CAPACITY as u64 - 1)) as usize
        };
        self.critical_idx[slot] = index;
        self.critical_txt[slot] = text;
        self.critical_total += 1;
    }

    fn push_event(&mut self, text: &str) {
        self.push_event_owned(FixedStr::from_str_truncating(text));
    }

    fn push_event_owned(&mut self, text: EventText) {
        let slot = (self.event_total % EVENT_CAPACITY as u64) as usize;
        self.events[slot] = text;
        let index = self.event_total;
        self.event_total += 1;
        if is_critical_event(text.as_str()) {
            self.record_critical(index, text);
        }
    }

    fn push_event2(&mut self, prefix: &str, reason: &str) {
        let mut buf = EventText::new();
        buf.push_str(prefix);
        buf.push_str(reason);
        self.push_event_owned(buf);
    }

    /// Model format: `f"{prefix}:{transport}:{handle}:{generation}"`.
    fn push_connection_event(&mut self, prefix: &str, connection: &ConnectionIdentity) {
        let mut buf = EventText::new();
        buf.push_str(prefix);
        buf.push_str(":");
        buf.push_str(connection.transport.upper());
        buf.push_str(":");
        buf.push_i64(connection.handle.0 as i64);
        buf.push_str(":");
        buf.push_i64(connection.generation.get());
        self.push_event_owned(buf);
    }

    // --- connection bookkeeping -------------------------------------------

    fn highest_generation_for(&self, c: &ConnectionIdentity) -> i64 {
        for e in self.generations[..self.generation_count].iter().flatten() {
            if e.transport == c.transport && e.handle == c.handle {
                return e.highest;
            }
        }
        -1
    }

    fn set_highest_generation(&mut self, c: &ConnectionIdentity) -> bool {
        for e in self.generations[..self.generation_count].iter_mut().flatten() {
            if e.transport == c.transport && e.handle == c.handle {
                e.highest = c.generation.get();
                return true;
            }
        }
        if self.generation_count >= MAX_TRACKED_GENERATIONS {
            return false;
        }
        self.generations[self.generation_count] = Some(GenerationEntry {
            transport: c.transport,
            handle: c.handle,
            highest: c.generation.get(),
        });
        self.generation_count += 1;
        true
    }

    fn is_active(&self, c: &ConnectionIdentity) -> bool {
        self.active[..self.active_count]
            .iter()
            .flatten()
            .any(|a| a == c)
    }

    /// Read-only connection observation for integration diagnostics.
    ///
    /// Ownership is a separate fact (`owner()`); a failed acquisition can be
    /// connected without owning, which is exactly the state transactional
    /// application rollback must remove.
    pub fn is_connected(&self, connection: &ConnectionIdentity) -> bool {
        self.is_active(connection)
    }

    fn retain_active<F: Fn(&ConnectionIdentity) -> bool>(&mut self, keep: F) {
        let mut w = 0;
        for i in 0..self.active_count {
            if let Some(a) = self.active[i] {
                if keep(&a) {
                    self.active[w] = Some(a);
                    w += 1;
                }
            }
        }
        for slot in self.active[w..self.active_count].iter_mut() {
            *slot = None;
        }
        self.active_count = w;
    }

    // --- public operations (same names as safety_model.py) ----------------

    /// Register a connection. Returns false if the generation is stale, the
    /// tables are full, or (via [`Self::connect_raw`]) the identity is invalid.
    ///
    /// A HIGHER generation for the same concrete handle first removes every
    /// lower-generation active identity, and if a lower generation OWNED the
    /// lease, supersedes it with an emergency stop BEFORE registering. The new
    /// generation begins unowned (N3).
    pub fn connect(&mut self, connection: &ConnectionIdentity) -> bool {
        let highest = self.highest_generation_for(connection);
        if connection.generation.get() <= highest {
            self.push_event("connection_rejected:stale_generation");
            return false;
        }
        self.retain_active(|a| !a.same_connection(connection));
        if let Some(l) = self.lease {
            if l.owner.same_connection(connection)
                && l.owner.generation.get() < connection.generation.get()
            {
                // Model quirk carried for parity: `connect` takes no clock, so
                // the supersession path passes a HARDCODED zero timestamp.
                // Since `emergency_stop` timestamps the relay release, this
                // records a release at t=0, i.e. NO settle window at any real
                // time: a lingering contact after a supersession still latches
                // (fail-closed, as before the window existed).
                self.lose_owner("owner_superseded", Micros::ZERO);
            }
        }
        if self.active_count >= MAX_ACTIVE_CONNECTIONS || !self.set_highest_generation(connection) {
            // Fixed-capacity deviation from the unbounded Python model
            // (PROVENANCE deviation 1). Fail-safe: a refused connection can
            // never take a lease or energize the relay.
            self.push_event("connection_rejected:capacity");
            return false;
        }
        self.active[self.active_count] = Some(*connection);
        self.active_count += 1;
        self.push_connection_event("connected", connection);
        true
    }

    /// Boundary form of [`Self::connect`] that accepts a RAW generation and
    /// rejects a negative one with `connection_rejected:invalid_identity`.
    ///
    /// `Generation` makes an invalid identity unrepresentable inside the
    /// controller (an improvement over both C++, which returns false, and
    /// Python, which raises `ValueError`), but the REJECTING behaviour is
    /// still required at the untrusted boundary — so it lives here.
    ///
    /// RESERVED FOR M5. Nothing in the phase-1 firmware calls this: the only
    /// identity-construction site (the QEMU shim) builds a firmware-internal
    /// identity through `ConnectionIdentity::new` and handles `None`. It has
    /// no C++ twin to be 1:1 with — the C++ validates inside `connect()` — so
    /// it is covered by the Rust-only vector
    /// `connect_raw_rejects_a_negative_generation`, NOT by a ported case.
    pub fn connect_raw(&mut self, transport: Transport, handle: i32, generation: i64) -> bool {
        match ConnectionIdentity::new(transport, handle, generation) {
            Some(c) => self.connect(&c),
            None => {
                self.push_event("connection_rejected:invalid_identity");
                false
            }
        }
    }

    pub fn acquire(&mut self, connection: &ConnectionIdentity, now: Micros) -> bool {
        self.enforce_due_safety(now);
        if self.lease.is_some() {
            self.push_event("lease_rejected:already_owned");
            return false;
        }
        if !self.is_active(connection) {
            self.push_event("lease_rejected:not_connected");
            return false;
        }
        let expiry = if connection.transport == Transport::Executor {
            LeaseExpiry::NoDeadline
        } else {
            LeaseExpiry::Manual(now + MANUAL_LEASE_US)
        };
        self.lease = Some(Lease {
            owner: *connection,
            expiry,
        });
        self.push_connection_event("lease_acquired", connection);
        true
    }

    fn is_owner(&self, connection: &ConnectionIdentity) -> bool {
        matches!(self.lease, Some(l) if l.owner == *connection)
    }

    /// Expire when `now >= expires_at` — the EXACT deadline expires.
    fn expire_manual_lease(&mut self, now: Micros) -> bool {
        let expires_at = match self.lease {
            Some(Lease {
                expiry: LeaseExpiry::Manual(t),
                ..
            }) => t,
            _ => return false,
        };
        if now < expires_at {
            return false;
        }
        self.lose_owner("lease_expired", now);
        true
    }

    fn authorize_owner(
        &mut self,
        connection: &ConnectionIdentity,
        now: Micros,
        ignored_event: &str,
    ) -> bool {
        if self.enforce_due_safety(now) {
            return false;
        }
        if !self.is_owner(connection) {
            self.push_event(ignored_event);
            return false;
        }
        true
    }

    fn renew(&mut self, now: Micros) {
        if let Some(l) = self.lease.as_mut() {
            if l.owner.transport != Transport::Executor {
                l.expiry = LeaseExpiry::Manual(now + MANUAL_LEASE_US);
            }
        }
    }

    pub fn heartbeat(&mut self, connection: &ConnectionIdentity, now: Micros) -> bool {
        if !self.authorize_owner(connection, now, "ignored_non_owner_heartbeat") {
            return false;
        }
        self.renew(now);
        self.push_event("owner_heartbeat");
        true
    }

    /// Motion clamps are applied WHOLESALE: an out-of-range speed or incline
    /// rejects the entire command with no partial application (N28).
    pub fn command_motion(
        &mut self,
        connection: &ConnectionIdentity,
        speed_tenths: SpeedTenths,
        incline_half_percent: InclineHalfPct,
        now: Micros,
    ) -> bool {
        if !self.authorize_owner(connection, now, "ignored_non_owner_motion") {
            return false;
        }
        if speed_tenths.get() < 0 || speed_tenths.get() > SPEED_MAX_TENTHS.get() {
            self.push_event("motion_rejected:speed_range");
            return false;
        }
        if incline_half_percent.get() < 0
            || incline_half_percent.get() > INCLINE_APP_MAX_HALF.get()
        {
            self.push_event("motion_rejected:incline_range");
            return false;
        }
        self.speed_tenths = speed_tenths;
        self.incline_half_percent = incline_half_percent;
        self.renew(now);
        self.push_event("owner_motion");
        true
    }

    pub fn disconnect(&mut self, connection: &ConnectionIdentity, now: Micros) -> bool {
        self.enforce_due_safety(now);
        self.retain_active(|a| a != connection);
        if !self.is_owner(connection) {
            self.push_event("ignored_non_owner_disconnect");
            return false;
        }
        self.lose_owner("owner_disconnect", now);
        true
    }

    /// A transport-wide drop kills the lease only if the OWNER is on that
    /// transport; otherwise `ignored_<transport>_drop` (N6).
    pub fn disconnect_transport(&mut self, transport: Transport, now: Micros) -> bool {
        self.enforce_due_safety(now);
        self.retain_active(|a| a.transport != transport);
        let owner_on_transport = matches!(self.lease, Some(l) if l.owner.transport == transport);
        if !owner_on_transport {
            let mut buf = EventText::new();
            buf.push_str("ignored_");
            buf.push_str(transport.lower());
            buf.push_str("_drop");
            self.push_event_owned(buf);
            return false;
        }
        let mut reason = EventText::new();
        reason.push_str(transport.lower());
        reason.push_str("_disconnect");
        self.lose_owner(reason.as_str(), now);
        true
    }

    /// Consume console bytes, timestamping ONLY syntactically complete frames.
    ///
    /// Returns 0 AND CONSUMES NOTHING when `enforce_due_safety` fires — the
    /// bytes are dropped, not buffered (case 1.7/16 asserts `== 0`).
    ///
    /// Frame pattern (N8): `\[[A-Za-z][A-Za-z0-9_]{0,31}:[\x20-\x7e]{0,64}\]`.
    /// `[` restarts the candidate; a non-printable byte clears it; a candidate
    /// over 100 bytes is discarded.
    pub fn observe_console_bytes(&mut self, data: &[u8], now: Micros) -> i32 {
        if self.enforce_due_safety(now) {
            return 0;
        }
        let mut complete = 0i32;
        for &byte in data {
            if byte == b'[' {
                self.candidate[0] = byte;
                self.candidate_len = 1;
                continue;
            }
            if self.candidate_len == 0 {
                continue;
            }
            if !(0x20..=0x7E).contains(&byte) {
                self.candidate_len = 0;
                continue;
            }
            self.candidate[self.candidate_len] = byte;
            self.candidate_len += 1;
            if self.candidate_len > 100 {
                self.candidate_len = 0;
                continue;
            }
            if byte != b']' {
                continue;
            }

            let content_len = self.candidate_len - 2;
            let mut content = [0u8; 101];
            content[..content_len].copy_from_slice(&self.candidate[1..1 + content_len]);
            let content = &content[..content_len];
            self.candidate_len = 0;

            let Some(colon) = content.iter().position(|&c| c == b':') else {
                continue;
            };
            let key = &content[..colon];
            let value = &content[colon + 1..];
            if key.is_empty() || key.len() > 32 {
                continue;
            }
            let first = key[0];
            if !first.is_ascii_alphabetic() {
                continue;
            }
            if !key[1..]
                .iter()
                .all(|&c| c.is_ascii_alphanumeric() || c == b'_')
            {
                continue;
            }
            if value.len() > 64 {
                continue;
            }
            // Value bytes are printable by construction; the model's
            // [\x20-\x7e] class adds no further constraint.

            self.last_frame_at = Some(now);
            complete += 1;
            self.push_event("complete_console_frame");
        }
        complete
    }

    /// `0 <= now - ts < CONSOLE_FRESH_US`. A frame at EXACTLY 1.5 s is stale.
    ///
    /// Public read-only so STATE_NOTIFY's `STATE_FLAG_CONSOLE_FRESH` reports
    /// this exact rule (bd precor-9_3x-2bxg). A caller must sample `now` under
    /// the lock that holds the controller: an earlier reading can be older than
    /// a frame stamped meanwhile, and that negative age reads as stale.
    pub fn console_is_fresh(&self, now: Micros) -> bool {
        let Some(ts) = self.last_frame_at else {
            return false;
        };
        let age = now - ts;
        age >= Micros::ZERO && age < CONSOLE_FRESH_US
    }

    /// Emulate entry. The SIX preconditions are evaluated in this NORMATIVE
    /// order: not_owner -> not_proxy -> fault_latched -> tread_not_ok ->
    /// feedback_not_bypass -> console_not_fresh -> uart_not_idle_low.
    pub fn request_emulate(
        &mut self,
        connection: &ConnectionIdentity,
        now: Micros,
        uart_idle_low: bool,
    ) -> bool {
        if !self.authorize_owner(connection, now, "entry_rejected:not_owner") {
            return false;
        }
        if self.phase.mode() != SafeMode::Proxy || self.relay_cmd.get() || self.tx_enable.get() {
            self.push_event("entry_rejected:not_proxy");
            return false;
        }
        if self.fault_latched {
            self.push_event("entry_rejected:fault_latched");
            return false;
        }
        if !self.tread_ok.get() {
            self.push_event("entry_rejected:tread_not_ok");
            return false;
        }
        if self.feedback != Feedback::Bypass {
            self.push_event("entry_rejected:feedback_not_bypass");
            return false;
        }
        if !self.console_is_fresh(now) {
            self.push_event("entry_rejected:console_not_fresh");
            return false;
        }
        if !uart_idle_low {
            self.push_event("entry_rejected:uart_not_idle_low");
            return false;
        }

        self.speed_tenths = SpeedTenths::ZERO;
        self.incline_half_percent = InclineHalfPct::ZERO;
        // These five are BATCH-EMITTED INTENT MARKERS, not evidence: they are
        // all pushed here in one go, so "configure_inverted_uart" does not
        // attest that a UART was reconfigured. The real actuation evidence is
        // relay_cmd_on -> feedback_candidate -> feedback_emulate_stable plus
        // the io_relay/io_tx boundary levels. Emitted at the same point as C++
        // because S3 keys on them; do not reorder.
        self.push_event("command_zero");
        self.push_event("configure_inverted_uart");
        self.push_event("verify_physical_idle_low");
        self.push_event("tx_enable_on");
        self.push_event("wait_entry_gap");
        // TX_ENABLE asserted WITHOUT sending a byte (N12).
        self.tx_enable = TxEnable(true);
        self.phase = Phase::Entry(TransferPhase::WaitGap {
            deadline: now + TRANSFER_GAP_DEADLINE_US,
        });
        self.renew(now);
        true
    }

    pub fn observe_interframe_gap(&mut self, now: Micros) -> bool {
        if self.enforce_due_safety(now) {
            return false;
        }
        match self.phase {
            Phase::Entry(TransferPhase::WaitGap { .. }) => {
                if self.feedback != Feedback::Bypass {
                    self.fault_latched = true;
                    self.emergency_stop("entry_feedback_changed_before_transfer", now);
                    return false;
                }
                self.relay_cmd = RelayCmd(true);
                self.phase = Phase::Entry(TransferPhase::WaitFeedback {
                    deadline: now + RELAY_FEEDBACK_DEADLINE_US,
                    candidate: None,
                });
                self.push_event("relay_cmd_on");
                true
            }
            Phase::Exit(TransferPhase::WaitGap { .. }) => {
                if self.feedback != Feedback::Emulate {
                    self.fault_latched = true;
                    self.emergency_stop("exit_feedback_changed_before_transfer", now);
                    return false;
                }
                self.deassert_relay(now);
                self.phase = Phase::Exit(TransferPhase::WaitFeedback {
                    deadline: now + RELAY_FEEDBACK_DEADLINE_US,
                    candidate: None,
                });
                // GUEST-SIDE ORDERING FACT. Whether PLAN step 1 finished
                // before step 3 cannot be decided host-side: the audit log and
                // the motor-TX capture are independently buffered channels, so
                // their arrival order does not reflect guest order. Record the
                // answer here, where both facts are known at the same instant.
                #[cfg(feature = "exit-ordering-audit")]
                if self.exit_zero_frame_in_flight || self.exit_zero_frame_owed {
                    self.push_event("relay_cmd_off:zero_frame_unfinished");
                } else {
                    self.push_event("relay_cmd_off:zero_frame_done");
                }
                self.push_event("relay_cmd_off");
                true
            }
            _ => false,
        }
    }

    fn finish_feedback_transfer(&mut self) {
        match self.phase {
            Phase::Entry(TransferPhase::WaitFeedback { .. }) => {
                self.phase = Phase::Emulating;
                // The ONLY transition into Emulating, so the ONLY place the
                // session id may advance.
                self.emulate_session = self.emulate_session.next();
                self.push_event("feedback_emulate_stable");
                self.push_event("send_first_complete_zero_frame");
            }
            Phase::Exit(TransferPhase::WaitFeedback { .. }) => {
                self.phase = Phase::Proxy;
                self.push_event("feedback_bypass_stable");
                self.push_event("tx_enable_off");
                self.tx_enable = TxEnable(false);
                self.release_lease(true);
            }
            _ => {}
        }
    }

    /// D4: qualification requires `since + STABLE_US <= now` AND
    /// `since + STABLE_US < deadline`. A sample at the EXACT 10 ms deadline
    /// fails closed, and a timer tick alone never reaches here — only
    /// `observe_relay_feedback` samples do.
    fn qualify_feedback(&mut self, now: Micros) -> bool {
        let (Some(expected), Some(deadline), Some(since)) = (
            self.phase.feedback_expected(),
            self.phase.deadline(),
            self.phase.candidate(),
        ) else {
            return false;
        };
        let qualification_time = since + RELAY_FEEDBACK_STABLE_US;
        if self.feedback == expected && qualification_time <= now && qualification_time < deadline {
            self.finish_feedback_transfer();
            return true;
        }
        false
    }

    pub fn observe_relay_feedback(
        &mut self,
        nc_high: NcHigh,
        no_high: NoHigh,
        now: Micros,
    ) -> Feedback {
        self.enforce_due_safety(now);
        let feedback = feedback_from_gpio(nc_high, no_high);
        self.feedback = feedback;
        self.feedback_observed_at = Some(now);
        if feedback == Feedback::Bypass {
            match self.bypass_since {
                // A run starts only on a sample taken strictly AFTER the last
                // release. The due-safety pass at the top of this call may
                // itself have just released the relay, and the sample the
                // caller supplied was read before that release happened.
                None if self.relay_released_at.map_or(true, |r| now > r) => {
                    self.bypass_since = Some(now);
                    self.bypass_qualified = false;
                }
                None => {}
                Some(since) if !self.bypass_qualified && now >= since => {
                    // Signed ordering proves a non-negative mathematical
                    // delta; bit-equivalent unsigned subtraction represents
                    // its entire i64 input domain without overflow.
                    let elapsed = (now.get() as u64).wrapping_sub(since.get() as u64);
                    self.bypass_qualified = elapsed >= RELAY_FEEDBACK_STABLE_US.get() as u64;
                }
                Some(_) => {}
            }
        } else {
            self.break_bypass_run();
        }
        if feedback == Feedback::BothClosed {
            // BOTH_CLOSED is an immediate latched fault in EVERY mode (N21).
            self.fault_latched = true;
            self.emergency_stop("relay_feedback_both_closed", now);
            return feedback;
        }

        if let Some(expected) = self.phase.feedback_expected() {
            if feedback == expected {
                if self.phase.candidate().is_none() {
                    self.phase.set_candidate(Some(now));
                    self.push_event("feedback_candidate");
                }
                self.qualify_feedback(now);
            } else {
                // BOTH_OPEN lands here: it resets the candidate and never
                // qualifies a transfer (N22).
                self.phase.set_candidate(None);
                self.push_event("feedback_transition");
            }
        } else {
            match self.phase.mode() {
                SafeMode::EntryWaitGap if feedback != Feedback::Bypass => {
                    self.fault_latched = true;
                    self.emergency_stop("entry_feedback_changed_before_gap", now);
                }
                SafeMode::ExitWaitGap if feedback != Feedback::Emulate => {
                    self.fault_latched = true;
                    self.emergency_stop("exit_feedback_changed_before_gap", now);
                }
                SafeMode::Emulating if feedback != Feedback::Emulate => {
                    self.fault_latched = true;
                    self.emergency_stop("relay_feedback_invalid", now);
                }
                SafeMode::Proxy if feedback != Feedback::Bypass => {
                    // Latches a fault but does NOT emergency-stop and does NOT
                    // change mode (N24) — unless the relay was de-asserted less
                    // than RELAY_RELEASE_SETTLE_US ago and the contacts are
                    // still physically releasing.
                    if self.relay_settling(now) {
                        self.push_event("proxy_feedback_settling");
                    } else {
                        self.fault_latched = true;
                        self.push_event("proxy_feedback_invalid");
                    }
                }
                _ => {}
            }
        }
        feedback
    }

    /// `0 <= now - released_at < RELAY_RELEASE_SETTLE_US`. The EXACT deadline
    /// is not settling: it loses, like every deadline (N7).
    fn relay_settling(&self, now: Micros) -> bool {
        let Some(released) = self.relay_released_at else {
            return false;
        };
        let age = now - released;
        age >= Micros::ZERO && age < RELAY_RELEASE_SETTLE_US
    }

    /// The current feedback sample was taken at or after the settle deadline
    /// of the last release, so it reflects the released contacts rather than
    /// a reading cached from before (or during) the release.
    fn feedback_sampled_after_settle(&self) -> bool {
        let Some(released) = self.relay_released_at else {
            return true;
        };
        matches!(self.feedback_observed_at, Some(t) if t >= released + RELAY_RELEASE_SETTLE_US)
    }

    /// Drop RELAY_CMD, starting the release settle window on a real edge.
    fn deassert_relay(&mut self, now: Micros) {
        if self.relay_cmd.get() {
            self.relay_released_at = Some(now);
            self.break_bypass_run();
        }
        self.relay_cmd = RelayCmd(false);
    }

    fn break_bypass_run(&mut self) {
        self.bypass_since = None;
        self.bypass_qualified = false;
    }

    /// Clear a latched fault once the relay is PROVEN released (N24). The ONE
    /// fault-recovery path; it never enters Emulate (that is a separate
    /// `request_emulate` with its own preconditions).
    ///
    /// Advances due safety first (N7); when that reports handled (a stop
    /// fired) it returns false and the stop is its only record. Then the
    /// refusals, in this NORMATIVE order: not_proxy -> feedback_not_bypass ->
    /// settling -> bypass_not_qualified -> tread_not_ok -> console_not_fresh
    /// -> uart_not_idle_low -> not_latched.
    ///
    /// * `feedback_not_bypass` is judged on the last OBSERVED sample, so
    ///   UNKNOWN after a reset-class stop refuses, and a welded or otherwise
    ///   non-bypass relay stays latched.
    /// * `settling` covers both a release less than `RELAY_RELEASE_SETTLE_US`
    ///   ago and a bypass sample taken before that deadline (cached from
    ///   before the release, or from a contact still bouncing).
    /// * `bypass_not_qualified`: the bypass run, begun after the last release,
    ///   has not yet been seen by a later sample to hold for
    ///   `RELAY_FEEDBACK_STABLE_US`. One sample is not proof.
    /// * the three health refusals are emulate entry's own, so a fault is
    ///   never acknowledged while the machine it protects is unhealthy.
    pub fn clear_fault(&mut self, now: Micros, uart_idle_low: bool) -> bool {
        if self.enforce_due_safety(now) {
            return false;
        }
        if self.phase.mode() != SafeMode::Proxy || self.relay_cmd.get() || self.tx_enable.get() {
            self.push_event("fault_clear_refused:not_proxy");
            return false;
        }
        if self.feedback != Feedback::Bypass {
            self.push_event("fault_clear_refused:feedback_not_bypass");
            return false;
        }
        if self.relay_settling(now) || !self.feedback_sampled_after_settle() {
            self.push_event("fault_clear_refused:settling");
            return false;
        }
        if self.bypass_since.is_none() || !self.bypass_qualified {
            self.push_event("fault_clear_refused:bypass_not_qualified");
            return false;
        }
        if !self.tread_ok.get() {
            self.push_event("fault_clear_refused:tread_not_ok");
            return false;
        }
        if !self.console_is_fresh(now) {
            self.push_event("fault_clear_refused:console_not_fresh");
            return false;
        }
        if !uart_idle_low {
            self.push_event("fault_clear_refused:uart_not_idle_low");
            return false;
        }
        if !self.fault_latched {
            self.push_event("fault_clear_refused:not_latched");
            return false;
        }
        self.fault_latched = false;
        self.push_event("fault_cleared");
        true
    }

    pub fn request_normal_exit(&mut self, connection: &ConnectionIdentity, now: Micros) -> bool {
        if !self.authorize_owner(connection, now, "exit_rejected:not_owner") {
            return false;
        }
        if self.phase.mode() != SafeMode::Emulating {
            self.push_event("exit_rejected:not_emulating");
            return false;
        }
        self.push_event("send_and_finish_complete_zero_frame");
        self.push_event("wait_exit_gap");
        // PLAN normal exit is ordered 1) transmit and finish a complete zero
        // frame, 2) wait for a capture-qualified gap, 3) deassert RELAY_CMD.
        // The model records step 1 as the event above and stops there; the
        // firmware owes an actual frame on the wire, and it must FINISH before
        // the gap may be qualified, or the relay would open while the motor
        // was still being commanded the old speed.
        self.exit_zero_frame_owed = true;
        self.speed_tenths = SpeedTenths::ZERO;
        self.incline_half_percent = InclineHalfPct::ZERO;
        self.phase = Phase::Exit(TransferPhase::WaitGap {
            deadline: now + TRANSFER_GAP_DEADLINE_US,
        });
        true
    }

    /// PLAN normal-exit step 1 is owed and not yet on the wire.
    ///
    /// The serial engine must NOT qualify the exit gap while this is true —
    /// that is step 2, and step 1 has to finish first. This gates only the
    /// engine's VOLUNTARY gap observation: every fail-closed path
    /// (`enforce_due_safety`, TREAD_OK loss, console staleness, lease expiry,
    /// emergency stop, the 1 s exit-gap deadline itself) is untouched and
    /// still releases the relay immediately, exactly as PLAN N19 requires.
    /// A stuck writer therefore costs at most the 1 s gap deadline, after
    /// which the relay drops without waiting for the frame.
    pub fn exit_zero_frame_owed(&self) -> bool {
        // In flight counts as outstanding: PLAN step 1 says transmit AND
        // FINISH, so the interlock must hold until tx-done, not until claim.
        self.exit_zero_frame_owed || self.exit_zero_frame_in_flight
    }

    /// Claim the obligation to transmit PLAN normal-exit step 1. Returns the
    /// token EXACTLY ONCE per exit request; the holder must actually transmit
    /// and finish a complete zero frame.
    ///
    /// Same unforgeable-token pattern as [`SafetyTimeoutFired`]: the caller
    /// cannot manufacture one, so "the frame was owed" and "the frame was
    /// claimed" cannot drift apart.
    pub fn take_exit_zero_frame(&mut self) -> Option<ExitZeroFrameOwed> {
        if !self.exit_zero_frame_owed {
            return None;
        }
        self.exit_zero_frame_owed = false;
        self.exit_zero_frame_in_flight = true;
        Some(ExitZeroFrameOwed(()))
    }

    /// Discharge PLAN normal-exit step 1 — call ONLY after the complete zero
    /// frame has FINISHED on the wire (tx-done). Consumes the unforgeable
    /// token, so it cannot be called without having claimed the obligation.
    ///
    /// Until this runs, `exit_zero_frame_owed()` keeps reporting true and the
    /// serial engine refuses to qualify the exit gap, which is what makes
    /// step 1 genuinely precede step 3 instead of racing it. This is fail-safe,
    /// not fail-blocking: the controller's own 1 s exit-gap deadline still
    /// fires and opens K1 regardless (N19), so a wedged writer costs at most
    /// that deadline.
    pub fn discharge_exit_zero_frame(&mut self, _proof: ExitZeroFrameOwed) {
        self.exit_zero_frame_in_flight = false;
    }

    /// A console button press: the console's own `hmph`/`inc` value CHANGED
    /// (sweep M5, PLAN "Hand-back hold"). Detecting the change is the task
    /// layer's job (`mode::console_value_changed`); this is what it means.
    ///
    /// Whenever the device is driving, or entering or leaving control of, the
    /// belt (any mode but Proxy, or RELAY_CMD/TX_ENABLE still asserted), the
    /// human takes over at once: `emergency:console_takeover`, which releases
    /// K1, drops the lease and latches nothing. That includes an entry still
    /// in flight, so a press during the entry window can no longer be absorbed
    /// as the new baseline, and the hand-back hold, which only a press ends.
    /// In Proxy the console already drives the belt: nothing changes and
    /// nothing is logged. Like every timed operation it advances due safety
    /// first and returns false when that fired a stop.
    pub fn console_takeover(&mut self, now: Micros) -> bool {
        if self.enforce_due_safety(now) {
            return false;
        }
        if self.phase.mode() == SafeMode::Proxy && !self.relay_cmd.get() && !self.tx_enable.get() {
            return false;
        }
        self.emergency_stop("console_takeover", now);
        true
    }

    /// FORK EXTENSION (no `safety_model.py` counterpart). Record that the
    /// task-layer console KV buffer had to resynchronise past an unterminated
    /// frame (see `crate::parse_buf`). Observable ONLY as an audit line: it
    /// changes no motion, mode, relay, lease or fault state, so it cannot make
    /// the machine less safe, and it turns a previously silent, permanent loss
    /// of the console-takeover interlock into something a log shows.
    pub fn note_console_parse_resync(&mut self) {
        self.push_event("console_parse_resync");
    }

    /// FORK EXTENSION (no `safety_model.py` counterpart). A DELIBERATE
    /// hand-over of the lease by its owner, so another surface can take the
    /// belt (bd precor-9_3x-6qs4: the tablet takes over from an FTMS app).
    /// [`disconnect`](Self::disconnect) records every release as an owner
    /// LOSS, and in Proxy that is `emergency:owner_disconnect`: an intended
    /// takeover would read as a safety incident. This records it as what it
    /// is, and is otherwise exactly the state `disconnect` leaves:
    ///
    /// * EMULATING: the hand-back hold (`lose_owner`): zero motion, K1 stays
    ///   closed, lease released, `hold_zero:<reason>`. The next owner commands
    ///   the held belt directly.
    /// * PROXY with K1 and TX already released (an idle lease, e.g. one a
    ///   refused command minted): zero motion, lease released SILENTLY,
    ///   `lease_handover:<reason>`. Nothing physical changes, so it is not a
    ///   critical record. What `emergency_stop` would add here (relay off,
    ///   TX off, phase Proxy) is already true.
    /// * Any TRANSFER phase (entry or exit in flight): refused, nothing
    ///   changes. An entry is moving K1, and only the safety path
    ///   (`disconnect`) may abort it; a normal exit must finish.
    ///
    /// Like every timed operation it advances due safety first: a deadline
    /// that fires wins, and there is nothing left to hand over. Returns
    /// whether the lease was handed over; false changes nothing beyond what a
    /// due deadline did.
    pub fn hand_over_lease(
        &mut self,
        connection: &ConnectionIdentity,
        reason: &str,
        now: Micros,
    ) -> bool {
        if self.enforce_due_safety(now) {
            return false;
        }
        if !self.is_owner(connection) {
            return false;
        }
        match self.phase {
            Phase::Emulating => {
                self.retain_active(|a| a != connection);
                self.lose_owner(reason, now);
                true
            }
            Phase::Proxy if !self.relay_cmd.get() && !self.tx_enable.get() => {
                self.retain_active(|a| a != connection);
                self.speed_tenths = SpeedTenths::ZERO;
                self.incline_half_percent = InclineHalfPct::ZERO;
                self.exit_zero_frame_owed = false;
                self.exit_zero_frame_in_flight = false;
                self.release_lease(false);
                self.push_event2("lease_handover:", reason);
                true
            }
            _ => false,
        }
    }

    /// FORK EXTENSION (no `safety_model.py` counterpart). Record a takeover
    /// and its outcome as `takeover:<what>:<outcome>` (bd precor-9_3x-6qs4).
    /// Observable ONLY as an audit line: it changes no motion, mode, relay,
    /// lease or fault state, and the `takeover:` prefix is never critical.
    pub fn note_takeover(&mut self, what: &str, outcome: &str) {
        let mut buf = EventText::new();
        buf.push_str("takeover:");
        buf.push_str(what);
        buf.push_str(":");
        buf.push_str(outcome);
        self.push_event_owned(buf);
    }

    /// TREAD_OK loss is HARDWARE permission loss: immediate, never waits for a
    /// gap (N20).
    pub fn set_tread_ok(&mut self, value: TreadOk, now: Micros) {
        self.enforce_due_safety(now);
        self.tread_ok = value;
        if !self.tread_ok.get()
            && (self.phase.mode() != SafeMode::Proxy
                || self.relay_cmd.get()
                || self.tx_enable.get())
        {
            self.emergency_stop("tread_not_ok", now);
        }
    }

    /// GPIO7 is ACTIVE-LOW: the native-USB D+ pull-up is enabled only when the
    /// level is LOW. Defaults detached (N27).
    ///
    /// Takes the raw LEVEL (`level_high`), matching the C++ `set_vbus_present_n`
    /// — the sole inversion site.
    pub fn set_vbus_present_n(&mut self, level_high: bool) {
        self.usb_pullup_enabled = !level_high;
        if self.usb_pullup_enabled {
            self.push_event("usb_attach");
        } else {
            self.push_event("usb_detach");
        }
    }

    pub fn tick(&mut self, now: Micros) {
        self.enforce_due_safety(now);
    }

    /// Advance EVERY due safety deadline before accepting timed input (N7).
    /// An input at an exact deadline LOSES to the deadline.
    ///
    /// Returns true if the call was "handled" (i.e. the caller must not
    /// consume or mutate anything).
    fn enforce_due_safety(&mut self, now: Micros) -> bool {
        if self.expire_manual_lease(now) {
            return true;
        }
        if self.phase.mode() != SafeMode::Proxy {
            if !self.tread_ok.get() {
                self.emergency_stop("tread_not_ok", now);
                return true;
            }
            if !self.console_is_fresh(now) {
                self.emergency_stop("console_stale", now);
                return true;
            }
        }
        // D4: a deadline is due when now >= deadline.
        let Some(deadline) = self.phase.deadline() else {
            return false;
        };
        if now < deadline {
            return false;
        }
        match self.phase {
            Phase::Entry(TransferPhase::WaitGap { .. }) => {
                // K1 is never moved on this path (N16).
                self.emergency_stop("entry_no_gap", now);
                self.push_event("entry_abort:no_gap");
                true
            }
            Phase::Entry(TransferPhase::WaitFeedback { .. }) => {
                self.fault_latched = true;
                self.emergency_stop("entry_feedback_timeout", now);
                true
            }
            Phase::Exit(TransferPhase::WaitGap { .. }) => {
                // At the exit-gap deadline, deassert RELAY_CMD IMMEDIATELY —
                // remaining in Emulate is less safe (N19). This is the one
                // deadline branch that does NOT report "handled".
                self.push_event("exit_gap_timeout");
                self.deassert_relay(now);
                self.phase = Phase::Exit(TransferPhase::WaitFeedback {
                    deadline: now + RELAY_FEEDBACK_DEADLINE_US,
                    candidate: None,
                });
                self.push_event("relay_cmd_off");
                false
            }
            Phase::Exit(TransferPhase::WaitFeedback { .. }) => {
                self.fault_latched = true;
                self.emergency_stop("exit_feedback_timeout", now);
                true
            }
            _ => false,
        }
    }

    fn release_lease(&mut self, log: bool) {
        self.lease = None;
        if log {
            self.push_event("lease_released");
        }
    }

    /// FORK EXTENSION — no counterpart in `safety_model.py` (PROVENANCE
    /// deviation 4). Zeroes commanded motion WITHOUT touching mode, lease,
    /// relay or feedback. Called when the emulate cycle's 3-hour inactivity
    /// timeout fires, so the authoritative state can never keep reporting
    /// stale nonzero motion after the wire has been zeroed.
    ///
    /// Strictly monotonic toward safe: it only ever lowers motion to zero.
    ///
    /// Requires a [`SafetyTimeoutFired`] token, so it cannot be called without
    /// having actually observed the timeout — the C++ equivalent takes a plain
    /// `bool` that any caller can pass `true`.
    pub fn safety_timeout_zero_motion(&mut self, _proof: SafetyTimeoutFired, _now: Micros) {
        if self.speed_tenths.is_zero() && self.incline_half_percent.is_zero() {
            return;
        }
        self.speed_tenths = SpeedTenths::ZERO;
        self.incline_half_percent = InclineHalfPct::ZERO;
        self.push_event("safety_timeout_zero_motion");
    }

    /// The lease owner is gone: its 4 s lease expired, it disconnected, its
    /// transport dropped, or a newer generation superseded it.
    ///
    /// HAND-BACK HOLD (sweep H4, owner decision). While EMULATING the console
    /// is still transmitting its own last setpoint, so releasing K1 to the
    /// copper bridge would hand the motor that stale speed and restart the
    /// belt after a Stop. Instead the belt is HELD: speed and incline zero,
    /// the lease released silently, K1, TX and the emulate session kept, and
    /// `hold_zero:<reason>` recorded. The emulate cycle keeps transmitting
    /// zero frames. Only a console press (`console_takeover`), a fault, a
    /// stale console or TREAD_OK loss leaves the hold; a new owner may command
    /// a held belt directly.
    ///
    /// Anywhere else (Proxy, a transfer in flight) it is the emergency stop it
    /// always was: zero + Proxy.
    fn lose_owner(&mut self, reason: &str, now: Micros) {
        if self.phase != Phase::Emulating {
            self.emergency_stop(reason, now);
            return;
        }
        self.speed_tenths = SpeedTenths::ZERO;
        self.incline_half_percent = InclineHalfPct::ZERO;
        self.release_lease(false);
        self.push_event2("hold_zero:", reason);
    }

    /// Exactly: speed 0, incline 0, relay off, TX off, mode PROXY, phase
    /// deadline and feedback candidate cleared, lease released SILENTLY,
    /// append `emergency:<reason>` (N25).
    ///
    /// `now` timestamps the relay de-assertion, which starts the release
    /// settle window if the relay was actually energised.
    pub fn emergency_stop(&mut self, reason: &str, now: Micros) {
        self.speed_tenths = SpeedTenths::ZERO;
        self.incline_half_percent = InclineHalfPct::ZERO;
        self.deassert_relay(now);
        self.tx_enable = TxEnable(false);
        // Assigning the phase destroys the deadline AND the feedback candidate
        // together — they cannot be left behind.
        self.phase = Phase::Proxy;
        // An emergency abandons a normal exit in progress: the belt is already
        // zeroed and TX_ENABLE is already deasserted, so a "polite" zero frame
        // is both impossible and pointless. Clearing it here is what stops the
        // obligation leaking into a LATER emulate session.
        self.exit_zero_frame_owed = false;
        self.exit_zero_frame_in_flight = false;
        self.release_lease(false);
        self.push_event2("emergency:", reason);
    }

    pub fn watchdog_stall(&mut self, now: Micros) {
        self.reset_class_stop("watchdog", now);
    }

    pub fn reset(&mut self, now: Micros, reason: &str) {
        self.reset_class_stop(reason, now);
    }

    /// Reset-class stops additionally clear all active connections, the
    /// console candidate and timestamp, set feedback UNKNOWN, and disable the
    /// USB pull-up. The GENERATION MAP SURVIVES, so a stale identity still
    /// cannot reconnect (N26).
    fn reset_class_stop(&mut self, reason: &str, now: Micros) {
        self.emergency_stop(reason, now);
        self.active = [None; MAX_ACTIVE_CONNECTIONS];
        self.active_count = 0;
        self.candidate_len = 0;
        self.last_frame_at = None;
        self.feedback = Feedback::Unknown;
        self.feedback_observed_at = None;
        self.break_bypass_run();
        self.usb_pullup_enabled = false;
    }
}

/// Proof that the emulate cycle's 3-hour timeout actually fired.
///
/// Private constructor, not `Copy`, not `Default` — the ONLY way to obtain one
/// is [`crate::cycle::EmulationCycle::consume_safety_timeout`], so the
/// mode -> controller back-mirror cannot be invoked speculatively. The C++
/// equivalent is a `bool` any caller can pass `true`.
#[derive(Debug)]
pub struct SafetyTimeoutFired(());

impl SafetyTimeoutFired {
    pub(crate) fn new() -> Self {
        SafetyTimeoutFired(())
    }

    /// TEST-HARNESS ONLY. `safety_timeout_zero_motion` is the one
    /// fork-extension with no `safety_model.py` counterpart, and the token
    /// (rightly) made it the one controller method the C++ differential could
    /// not drive. This mint is gated behind the `test-mint` cargo feature,
    /// which ONLY `difftest` enables — the firmware crate does not, so the
    /// token stays unforgeable in the shipped image and the differential still
    /// covers the method.
    #[cfg(feature = "test-mint")]
    pub fn mint_for_differential_test() -> Self {
        SafetyTimeoutFired(())
    }
}

/// Proof that PLAN normal-exit step 1 was CLAIMED by the task that owns the
/// motor writer.
///
/// Private constructor; obtainable only from
/// [`SafetyController::take_exit_zero_frame`], and only once per exit request.
#[derive(Debug)]
pub struct ExitZeroFrameOwed(());

/// FORK EXTENSION regression (bd precor-9_3x-6qs4; codex 6b re-review,
/// check A). [`SafetyController::hand_over_lease`] must leave the controller
/// EXACTLY where the owner-loss path it stands in for (`disconnect` of the
/// owner) leaves it, audit trail aside: the hand-over is a different RECORD
/// (`lease_handover:` / `hold_zero:<reason>` and the wrapper's
/// `takeover:<what>:<outcome>` from [`SafetyController::note_takeover`],
/// instead of `emergency:` / `hold_zero:owner_disconnect`), never a different
/// state. Compared field by field over the whole struct, from identical
/// starting states, for both takeover outcomes.
///
/// In-crate because the comparison must reach private fields; neither method
/// has a C++ twin for `difftest` to diff against.
#[cfg(test)]
mod hand_over_equivalence {
    use super::*;

    /// EVERY field of the controller except the audit trail (`events`,
    /// `event_total`, `critical_*`). The destructure names each field and has
    /// no `..`, so a field added later fails to compile here until it is
    /// classified.
    fn non_audit_state(c: &SafetyController) -> String {
        let SafetyController {
            phase,
            speed_tenths,
            incline_half_percent,
            tread_ok,
            feedback,
            fault_latched,
            relay_cmd,
            tx_enable,
            usb_pullup_enabled,
            last_frame_at,
            relay_released_at,
            feedback_observed_at,
            bypass_since,
            bypass_qualified,
            lease,
            active,
            active_count,
            generations,
            generation_count,
            candidate,
            candidate_len,
            events: _,
            event_total: _,
            critical_idx: _,
            critical_txt: _,
            critical_total: _,
            exit_zero_frame_owed,
            exit_zero_frame_in_flight,
            emulate_session,
        } = c;
        let generations: Vec<_> = generations
            .iter()
            .map(|g| g.map(|e| (e.transport, e.handle, e.highest)))
            .collect();
        format!(
            "phase={phase:?}\nspeed_tenths={speed_tenths:?}\n\
incline_half_percent={incline_half_percent:?}\ntread_ok={tread_ok:?}\nfeedback={feedback:?}\n\
fault_latched={fault_latched}\nrelay_cmd={relay_cmd:?}\ntx_enable={tx_enable:?}\n\
usb_pullup_enabled={usb_pullup_enabled}\nlast_frame_at={last_frame_at:?}\n\
relay_released_at={relay_released_at:?}\nfeedback_observed_at={feedback_observed_at:?}\n\
bypass_since={bypass_since:?}\nbypass_qualified={bypass_qualified}\nlease={lease:?}\n\
active={active:?}\nactive_count={active_count}\ngenerations={generations:?}\n\
generation_count={generation_count}\ncandidate={candidate:?}\ncandidate_len={candidate_len}\n\
exit_zero_frame_owed={exit_zero_frame_owed}\nexit_zero_frame_in_flight={exit_zero_frame_in_flight}\n\
emulate_session={emulate_session:?}"
        )
    }

    fn id(handle: i32) -> ConnectionIdentity {
        ConnectionIdentity::new(Transport::Wss, handle, 1).unwrap()
    }

    fn t(us: i64) -> Micros {
        Micros::new(us)
    }

    /// `owner` holds the manual lease in Proxy, relay open; a bystander is
    /// connected too, so the active list has something to keep.
    fn idle_proxy(owner: &ConnectionIdentity) -> SafetyController {
        let mut c = SafetyController::new();
        c.observe_relay_feedback(NcHigh(false), NoHigh(true), Micros::ZERO); // BYPASS
        assert!(c.connect(&id(7)));
        assert!(c.connect(owner));
        assert!(c.acquire(owner, Micros::ZERO));
        c.observe_console_bytes(b"[hmph:0000]", t(1_000));
        c
    }

    /// The same lease with a nonzero command waiting on it in Proxy.
    fn proxy_with_motion(owner: &ConnectionIdentity) -> SafetyController {
        let mut c = idle_proxy(owner);
        assert!(c.command_motion(owner, SpeedTenths::new(30), InclineHalfPct::new(4), t(2_000)));
        c
    }

    /// An idle Proxy lease taken after an earlier session ended in a relay
    /// release: the settle window, the bypass run and the emulate session
    /// counter all carry history.
    fn proxy_after_a_session(owner: &ConnectionIdentity) -> SafetyController {
        let first = id(3);
        let mut c = moving_belt(&first);
        assert!(c.console_takeover(t(160_000)));
        assert_eq!(c.mode(), SafeMode::Proxy);
        c.observe_relay_feedback(NcHigh(false), NoHigh(true), t(170_000));
        c.observe_relay_feedback(NcHigh(false), NoHigh(true), t(190_000));
        assert!(c.connect(owner));
        assert!(c.acquire(owner, t(200_000)));
        c.observe_console_bytes(b"[hmph:0000]", t(201_000));
        c
    }

    /// `owner` driving the belt in Emulating, through the full gap-safe entry.
    fn moving_belt(owner: &ConnectionIdentity) -> SafetyController {
        let mut c = idle_proxy(owner);
        assert!(c.request_emulate(owner, t(2_000), true));
        assert!(c.observe_interframe_gap(t(100_000)));
        c.observe_relay_feedback(NcHigh(true), NoHigh(false), t(105_000));
        c.observe_relay_feedback(NcHigh(true), NoHigh(false), t(106_000));
        assert_eq!(c.mode(), SafeMode::Emulating);
        c.observe_console_bytes(b"[hmph:0000]", t(150_000));
        assert!(c.command_motion(owner, SpeedTenths::new(30), InclineHalfPct::new(4), t(150_000)));
        c
    }

    /// The takeover outcomes the BLE wrapper records after a hand-over
    /// (`control::treddy_takeover`): accepted, and refused with its reason.
    const OUTCOMES: [&str; 2] = ["accepted", "refused:not_owner"];

    /// For each takeover outcome: hand over on one copy and record the
    /// takeover (`note_takeover`), as the BLE wrapper does; disconnect the
    /// owner on an identical other; compare. Then drive both on identically
    /// and compare again.
    fn assert_equivalent(start: fn(&ConnectionIdentity) -> SafetyController, now: Micros) {
        for outcome in OUTCOMES {
            let owner = id(0x4854_5450);
            let mut handed = start(&owner);
            let mut lost = start(&owner);
            assert_eq!(non_audit_state(&handed), non_audit_state(&lost), "the two starts differ");
            assert!(handed.hand_over_lease(&owner, "treddy_takeover", now));
            handed.note_takeover("treddy_from_ftms", outcome);
            assert!(lost.disconnect(&owner, now));
            assert_eq!(
                non_audit_state(&handed),
                non_audit_state(&lost),
                "hand_over_lease + note_takeover({outcome}) left a state the owner-loss path does not"
            );
            // And they behave alike after: the next owner takes the lease and
            // commands motion on both.
            let next = id(2);
            for c in [&mut handed, &mut lost] {
                assert!(c.connect(&next) && c.acquire(&next, now));
                c.observe_console_bytes(b"[hmph:0000]", now + t(1_000));
                assert!(c.command_motion(
                    &next,
                    SpeedTenths::new(40),
                    InclineHalfPct::ZERO,
                    now + t(1_000)
                ));
            }
            assert_eq!(
                non_audit_state(&handed),
                non_audit_state(&lost),
                "they diverged afterwards ({outcome})"
            );
        }
    }

    #[test]
    fn an_idle_proxy_hand_over_is_state_equivalent_to_owner_loss() {
        assert_equivalent(idle_proxy, t(200_000));
    }

    #[test]
    fn a_proxy_hand_over_with_a_waiting_command_is_state_equivalent_to_owner_loss() {
        assert_equivalent(proxy_with_motion, t(200_000));
    }

    #[test]
    fn a_proxy_hand_over_after_a_relay_release_is_state_equivalent_to_owner_loss() {
        assert_equivalent(proxy_after_a_session, t(400_000));
    }

    #[test]
    fn a_moving_belt_hand_over_is_state_equivalent_to_owner_loss() {
        assert_equivalent(moving_belt, t(200_000));
    }
}
