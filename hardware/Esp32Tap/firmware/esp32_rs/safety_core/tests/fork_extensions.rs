//! Host coverage for the Rust-only HARDENING extensions.
//!
//! Deliberately a SEPARATE file from the seven 1:1 ported suites: nothing here
//! has a C++ or `safety_model.py` twin, so putting these cases in
//! `safety_controller.rs` would make `check_case_parity.py` count extras it
//! has to be told to ignore. Keeping them out means the 153/153 parity number
//! keeps meaning exactly what it says.
//!
//! Covered:
//!   1. the eviction-resistant critical-event log (a routine-traffic flood
//!      must not be able to erase WHY the machine stopped);
//!   2. `ParseBuf`'s bounded wedge recovery (an unterminated `[` must not be
//!      able to permanently kill the console-takeover interlock);
//!   3. the deliberate lease hand-over and its takeover record (bd
//!      precor-9_3x-6qs4: a Treddy taking a belt an FTMS peer holds is not an
//!      owner loss and must not read as a safety incident).

use safety_core::kv::kv_parse;
use safety_core::parse_buf::{ParseBuf, MAX_FRAME_BYTES};
use safety_core::safety::controller::{
    ConnectionIdentity, SafeMode, SafetyController, Transport, CRITICAL_CAPACITY, EVENT_CAPACITY,
};
use safety_core::units::*;

// ── 1. critical-event retention ─────────────────────────────────────

/// Push enough routine events to wrap the `EVENT_CAPACITY` ring several times.
fn flood_routine(c: &mut SafetyController, n: usize) {
    // `set_vbus_present_n` emits exactly one usb_attach/usb_detach per call
    // and touches nothing else — the cheapest pure-noise generator there is,
    // and the real source of the flood the reviewer described (the serial task
    // used to call it every 5 ms before it was edge-detected).
    for i in 0..n {
        c.set_vbus_present_n(i % 2 == 0);
    }
}

#[test]
fn emergency_record_survives_a_routine_flood_that_wraps_the_ring() {
    let mut c = SafetyController::new();

    c.emergency_stop("tread_not_ok", Micros::new(1_000));
    let idx = c.event_count() - 1;
    assert_eq!(c.event_at(idx), Some("emergency:tread_not_ok"));
    assert_eq!(c.critical_event_count(), 1);

    // Wrap the main ring more than four times.
    flood_routine(&mut c, EVENT_CAPACITY * 4 + 7);

    // The main ring has certainly evicted it...
    assert!(c.event_count() - idx > EVENT_CAPACITY as u64);
    // ...and it is STILL readable, which is the whole point.
    assert_eq!(
        c.event_at(idx),
        Some("emergency:tread_not_ok"),
        "routine traffic evicted the record of why the machine stopped"
    );
    assert!(c
        .critical_events()
        .any(|(i, t)| i == idx && t == "emergency:tread_not_ok"));
}

#[test]
fn the_first_critical_event_is_never_overwritten_by_later_ones() {
    let mut c = SafetyController::new();
    c.emergency_stop("brownout", Micros::ZERO);
    let first = c.event_count() - 1;

    // Far more critical events than the log has slots.
    for i in 0..(CRITICAL_CAPACITY as i64 * 5) {
        c.emergency_stop("explicit_emergency_stop", Micros::new(i));
    }
    let last = c.event_count() - 1;
    flood_routine(&mut c, EVENT_CAPACITY * 2);

    // Slot 0: the FIRST cause, still there.
    assert_eq!(
        c.event_at(first),
        Some("emergency:brownout"),
        "the first fault — usually the cause, with everything after it a \
         consequence — was overwritten"
    );
    // Rolling slots: the most recent one, still there.
    assert_eq!(c.event_at(last), Some("emergency:explicit_emergency_stop"));
    assert_eq!(c.critical_event_count() as usize, 1 + CRITICAL_CAPACITY * 5);
    assert_eq!(c.critical_events().count(), CRITICAL_CAPACITY);
}

#[test]
fn non_emergency_fault_latches_are_retained_too() {
    // `proxy_feedback_invalid` latches a fault WITHOUT an emergency stop
    // (N24), so it has no `emergency:` twin protecting it.
    let mut c = SafetyController::new();
    c.observe_relay_feedback(NcHigh(true), NoHigh(false), Micros::ZERO); // EMULATE while PROXY
    let idx = c.event_count() - 1;
    assert_eq!(c.event_at(idx), Some("proxy_feedback_invalid"));
    assert!(c.fault_latched());

    flood_routine(&mut c, EVENT_CAPACITY * 3);
    assert_eq!(c.event_at(idx), Some("proxy_feedback_invalid"));
}

#[test]
fn fault_clear_is_retained_but_settling_and_refusals_are_not() {
    // `fault_cleared` re-enables emulate after a fault: the record a later
    // investigation needs. The settle and refusal lines can repeat every
    // sample, so promoting them would turn the critical log into a second
    // rolling window.
    let mut c = SafetyController::new();
    let id = ConnectionIdentity::new(Transport::Wss, 1, 1).unwrap();
    c.observe_relay_feedback(NcHigh(false), NoHigh(true), Micros::ZERO); // BYPASS
    c.connect(&id);
    c.acquire(&id, Micros::ZERO);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    assert!(c.request_emulate(&id, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(Micros::new(100_000)));
    c.observe_relay_feedback(NcHigh(true), NoHigh(false), Micros::new(105_000));
    c.observe_relay_feedback(NcHigh(true), NoHigh(false), Micros::new(106_000));
    assert_eq!(c.mode(), SafeMode::Emulating);

    // BOTH_CLOSED latches and releases at 200 ms.
    c.observe_relay_feedback(NcHigh(false), NoHigh(false), Micros::new(200_000));
    let before = c.critical_event_count();
    c.observe_relay_feedback(NcHigh(true), NoHigh(true), Micros::new(201_000)); // settling
    c.observe_relay_feedback(NcHigh(false), NoHigh(true), Micros::new(202_000)); // BYPASS
    assert!(!c.clear_fault(Micros::new(203_000), true)); // refused: settling
    assert_eq!(
        c.critical_event_count(),
        before,
        "a settle or refusal line was classified as critical"
    );

    c.observe_relay_feedback(NcHigh(false), NoHigh(true), Micros::new(250_000)); // post-settle BYPASS
    assert!(c.clear_fault(Micros::new(250_000), true));
    let idx = c.event_count() - 1;
    assert_eq!(c.event_at(idx), Some("fault_cleared"));
    assert_eq!(c.critical_event_count(), before + 1);
    flood_routine(&mut c, EVENT_CAPACITY * 3);
    assert_eq!(c.event_at(idx), Some("fault_cleared"));
}

#[test]
fn routine_events_are_never_promoted_into_the_critical_log() {
    // If the classifier were loose the critical log would just become a second
    // rolling window and protect nothing.
    let mut c = SafetyController::new();
    let id = ConnectionIdentity::new(Transport::Wss, 1, 1).unwrap();
    c.connect(&id);
    c.acquire(&id, Micros::ZERO);
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    flood_routine(&mut c, 500);
    assert_eq!(
        c.critical_event_count(),
        0,
        "a routine event was classified as critical"
    );
}

// ── 1b. feedback window: bounded on a STUCK clock ───────────────────

/// A window IO whose monotonic clock never advances, and whose relay never
/// reports the expected feedback — the exact condition under which the
/// controller's own 10 ms deadline can NEVER fire.
struct StuckClockIo {
    polls: u32,
    applied: Vec<safety_core::safety::controller::OutputIntent>,
}

impl safety_core::safety::FeedbackWindowIo for StuckClockIo {
    fn now(&self) -> Micros {
        Micros::new(12_345) // frozen
    }
    fn nc(&self) -> NcHigh {
        NcHigh(false) // BYPASS while the entry wants EMULATE
    }
    fn no(&self) -> NoHigh {
        NoHigh(true)
    }
    fn tread_ok(&self) -> TreadOk {
        TreadOk(true)
    }
    fn apply(&mut self, intent: safety_core::safety::controller::OutputIntent) {
        self.applied.push(intent);
    }
    fn delay(&mut self) {
        self.polls += 1;
    }
}

#[test]
fn the_feedback_window_fails_closed_on_a_stuck_clock_instead_of_spinning() {
    use safety_core::safety::{run_feedback_window, MAX_WINDOW_POLLS};

    // Drive a real entry to ENTRY_WAIT_FEEDBACK at t = 12_345 µs, so the
    // window's frozen clock equals the moment the deadline was armed.
    let mut c = SafetyController::new();
    let now = Micros::new(12_345);
    c.observe_relay_feedback(NcHigh(false), NoHigh(true), now); // BYPASS
    let id = ConnectionIdentity::new(Transport::Executor, 1, 1).unwrap();
    assert!(c.connect(&id));
    assert!(c.acquire(&id, now));
    c.observe_console_bytes(b"[hmph:0000]", now);
    assert!(c.request_emulate(&id, now, true));
    assert!(c.observe_interframe_gap(now));
    assert_eq!(c.mode(), SafeMode::EntryWaitFeedback);
    assert!(c.relay_cmd().get(), "precondition: the coil is energized");

    let mut io = StuckClockIo {
        polls: 0,
        applied: Vec::new(),
    };
    // Before the iteration cap this call did not terminate at all: the clock
    // never reaches the deadline and the feedback never qualifies, so the loop
    // spun with the relay CLOSED and the safety mutex held until the 2 s task
    // WDT panicked the whole device — the "recovery path" nothing validated.
    run_feedback_window(&mut c, &mut io);

    assert!(
        io.polls <= MAX_WINDOW_POLLS,
        "window polled {} times, cap is {MAX_WINDOW_POLLS}",
        io.polls
    );
    assert_eq!(c.mode(), SafeMode::Proxy, "the window did not fail closed");
    assert!(!c.relay_cmd().get(), "the relay was left energized");
    assert!(!c.tx_enable().get(), "TX_ENABLE was left asserted");
    assert!(c.speed_tenths().is_zero() && c.incline_half_percent().is_zero());
    assert_eq!(
        c.event_at(c.event_count() - 1),
        Some("emergency:feedback_window_stalled")
    );
    // And the LAST thing pushed to hardware is the released state.
    let last = io.applied.last().copied().expect("outputs were applied");
    assert!(!last.relay.get() && !last.tx_enable.get());
}

// ── 2. ParseBuf wedge recovery ──────────────────────────────────────

type Buf = ParseBuf<4096>;

/// One serial-engine iteration: append, parse, consume, resync.
fn feed(buf: &mut Buf, bytes: &[u8]) -> usize {
    let mut pairs = [safety_core::kv::KvPair::empty(); 32];
    buf.append(bytes);
    let r = kv_parse(buf.as_slice(), &mut pairs);
    buf.consume(r.consumed);
    buf.resync_if_wedged(r.consumed);
    r.n
}

#[test]
fn an_unterminated_bracket_does_not_wedge_the_parser_forever() {
    let mut buf = Buf::new();

    // Line noise: a bare `[` that never closes.
    assert_eq!(feed(&mut buf, b"["), 0);

    // Then a very long run of bytes with no `]`, as a corrupted burst would
    // produce. Under the old buffer `consumed` stays 0, the buffer fills to
    // 4096 and every later byte is dropped.
    for _ in 0..200 {
        feed(&mut buf, b"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx");
    }
    assert!(buf.resync_count() > 0, "the wedge was never detected");
    assert_eq!(buf.overflow_drop_count(), 0, "bytes were silently dropped");

    // THE PROPERTY: a real console frame still parses afterwards. Without the
    // fix this returns 0 for the rest of the power cycle, and with it the
    // console-takeover interlock is dead.
    assert_eq!(feed(&mut buf, b"[hmph:C8]"), 1);
}

#[test]
fn resync_lands_on_the_last_frame_start_in_the_window() {
    let mut buf = Buf::new();
    // A stale opener plus a long unterminated run: the wedge condition.
    let mut noise = Vec::from(&b"["[..]);
    noise.extend(core::iter::repeat(b'y').take(MAX_FRAME_BYTES));
    assert_eq!(feed(&mut buf, &noise), 0);
    assert_eq!(buf.resync_count(), 1);
    assert!(buf.is_empty(), "no `[` in the window, so the buffer should clear");

    // A REAL frame arriving after the recovery parses normally.
    assert_eq!(feed(&mut buf, b"[inc:1E]"), 1);

    // And a `[` that is still inside the window is KEPT across a recovery:
    // the frame it opens completes on the next read.
    let mut buf = Buf::new();
    let mut noise = Vec::from(&b"["[..]);
    noise.extend(core::iter::repeat(b'y').take(MAX_FRAME_BYTES));
    noise.extend_from_slice(b"[hmph:C8");
    assert_eq!(feed(&mut buf, &noise), 0);
    assert_eq!(buf.resync_count(), 1);
    assert_eq!(buf.as_slice(), b"[hmph:C8");
    assert_eq!(feed(&mut buf, b"]"), 1, "the surviving partial frame did not complete");
}

#[test]
fn a_legitimately_partial_frame_is_never_discarded() {
    // The Postel behaviour that makes the wedge possible is also REQUIRED: a
    // frame split across two UART reads must survive. Any recovery that fires
    // early would break it, so this is the guard on the guard.
    let mut buf = Buf::new();
    assert_eq!(feed(&mut buf, b"[hmph:"), 0);
    assert_eq!(feed(&mut buf, b"78]"), 1);
    assert_eq!(buf.resync_count(), 0);

    // A partial of the LONGEST shape kv_parse can still accept (content must
    // be < KV_FIELD_SIZE, so `[` + 63 + `]`) survives arriving one byte at a
    // time, with a wedge-triggering amount of garbage already behind it.
    let mut buf = Buf::new();
    feed(&mut buf, &vec![b'z'; MAX_FRAME_BYTES * 2]); // no `[` at all: harmless
    let mut partial = Vec::from(&b"[k:"[..]);
    partial.extend(core::iter::repeat(b'v').take(60));
    assert_eq!(partial.len(), 63);
    for b in &partial {
        feed(&mut buf, &[*b]);
    }
    assert_eq!(feed(&mut buf, b"]"), 1, "a still-valid partial frame was discarded");
}

#[test]
fn the_buffer_can_never_fill_with_unconsumable_bytes() {
    // Adversarial: brackets that never close, forever.
    let mut buf = Buf::new();
    for _ in 0..2_000 {
        feed(&mut buf, b"[[[[[[[[[[[[[[[[");
    }
    assert!(
        buf.len() <= MAX_FRAME_BYTES,
        "buffer grew to {} bytes of unconsumable input",
        buf.len()
    );
    assert_eq!(buf.overflow_drop_count(), 0);

    // Recovery is to a BOUNDED buffer, not to an empty one: the retained
    // leading `[`s are swallowed by the first frame that closes them (that is
    // `kv_parse`'s own documented behaviour, unchanged here), and the very
    // next frame parses. What must never happen — and did, before the fix —
    // is that NO later frame ever parses again.
    feed(&mut buf, b"[hmph:C8]");
    assert_eq!(feed(&mut buf, b"[hmph:C8]"), 1);
    assert!(buf.is_empty());
}

// ── 3. deliberate lease hand-over (bd precor-9_3x-6qs4) ─────────────

/// A controller whose manual (`Wss`) lease is held by `id`, in Proxy.
fn proxy_owned(id: &ConnectionIdentity) -> SafetyController {
    let mut c = SafetyController::new();
    c.observe_relay_feedback(NcHigh(false), NoHigh(true), Micros::ZERO); // BYPASS
    assert!(c.connect(id));
    assert!(c.acquire(id, Micros::ZERO));
    c.observe_console_bytes(b"[hmph:0000]", Micros::ZERO);
    c
}

/// The same, carried through the full gap-safe entry to Emulating.
fn emulating_owned(id: &ConnectionIdentity) -> SafetyController {
    let mut c = proxy_owned(id);
    assert!(c.request_emulate(id, Micros::ZERO, true));
    assert!(c.observe_interframe_gap(Micros::new(100_000)));
    c.observe_relay_feedback(NcHigh(true), NoHigh(false), Micros::new(105_000));
    c.observe_relay_feedback(NcHigh(true), NoHigh(false), Micros::new(106_000));
    assert_eq!(c.mode(), SafeMode::Emulating);
    c
}

fn events_since(c: &SafetyController, idx: u64) -> Vec<String> {
    (idx..c.event_count())
        .filter_map(|i| c.event_at(i).map(str::to_owned))
        .collect()
}

#[test]
fn a_hand_over_of_an_idle_proxy_lease_is_not_an_emergency() {
    let id = ConnectionIdentity::new(Transport::Wss, 0x4854_5450, 1).unwrap();
    let mut c = proxy_owned(&id);
    let now = Micros::new(200_000);
    let idx = c.event_count();
    let critical = c.critical_event_count();

    assert!(c.hand_over_lease(&id, "treddy_takeover", now));

    assert_eq!(c.owner(), None, "the lease was not released");
    assert!(!c.is_connected(&id), "the old identity stayed registered");
    assert_eq!(c.mode(), SafeMode::Proxy);
    assert!(!c.relay_cmd().get() && !c.tx_enable().get());
    assert!(c.speed_tenths().is_zero() && c.incline_half_percent().is_zero());
    assert!(!c.fault_latched());
    assert_eq!(events_since(&c, idx), vec!["lease_handover:treddy_takeover"]);
    assert_eq!(
        c.critical_event_count(),
        critical,
        "a deliberate hand-over was recorded as a safety incident"
    );
    // The lease is free for the next owner.
    let next = ConnectionIdentity::new(Transport::Wss, 2, 1).unwrap();
    assert!(c.connect(&next) && c.acquire(&next, now));
}

#[test]
fn a_hand_over_of_a_moving_belt_is_the_hand_back_hold_with_its_reason() {
    let id = ConnectionIdentity::new(Transport::Wss, 0x4854_5450, 1).unwrap();
    let mut c = emulating_owned(&id);
    let now = Micros::new(150_000);
    c.observe_console_bytes(b"[hmph:0000]", now);
    assert!(c.command_motion(&id, SpeedTenths::new(30), InclineHalfPct::new(4), now));
    let idx = c.event_count();

    assert!(c.hand_over_lease(&id, "treddy_takeover", now));

    assert_eq!(c.owner(), None);
    assert!(!c.is_connected(&id));
    // Held at zero in emulate, K1 closed: the new owner commands the held
    // belt without a relay transfer.
    assert_eq!(c.mode(), SafeMode::Emulating);
    assert!(c.relay_cmd().get());
    assert!(c.speed_tenths().is_zero() && c.incline_half_percent().is_zero());
    let ev = events_since(&c, idx);
    assert_eq!(ev, vec!["hold_zero:treddy_takeover"]);
    assert!(!ev.iter().any(|e| e.starts_with("emergency:")));
    let next = ConnectionIdentity::new(Transport::Wss, 2, 1).unwrap();
    assert!(c.connect(&next) && c.acquire(&next, now));
    assert!(c.command_motion(&next, SpeedTenths::new(40), InclineHalfPct::ZERO, now));
    assert_eq!(c.mode(), SafeMode::Emulating);
}

#[test]
fn a_hand_over_refuses_a_transfer_phase_and_changes_nothing() {
    // Entry in flight: K1 is moving. The caller falls back to the safety
    // path (`disconnect`), which aborts the transfer and says so.
    let id = ConnectionIdentity::new(Transport::Wss, 1, 1).unwrap();
    let mut c = proxy_owned(&id);
    assert!(c.request_emulate(&id, Micros::ZERO, true));
    assert_eq!(c.mode(), SafeMode::EntryWaitGap);
    let idx = c.event_count();
    assert!(!c.hand_over_lease(&id, "treddy_takeover", Micros::new(10_000)));
    assert_eq!(c.owner(), Some(id));
    assert_eq!(c.mode(), SafeMode::EntryWaitGap);
    assert!(events_since(&c, idx).is_empty());

    // A normal exit in flight: never interrupted.
    let mut c = emulating_owned(&id);
    let now = Micros::new(150_000);
    c.observe_console_bytes(b"[hmph:0000]", now);
    assert!(c.request_normal_exit(&id, now));
    assert_eq!(c.mode(), SafeMode::ExitWaitGap);
    let idx = c.event_count();
    assert!(!c.hand_over_lease(&id, "treddy_takeover", now));
    assert_eq!(c.owner(), Some(id));
    assert_eq!(c.mode(), SafeMode::ExitWaitGap);
    assert!(events_since(&c, idx).is_empty());
}

#[test]
fn only_the_owner_can_hand_over() {
    let id = ConnectionIdentity::new(Transport::Wss, 1, 1).unwrap();
    let other = ConnectionIdentity::new(Transport::Wss, 2, 1).unwrap();
    let mut c = proxy_owned(&id);
    assert!(c.connect(&other));
    let idx = c.event_count();
    assert!(!c.hand_over_lease(&other, "treddy_takeover", Micros::new(1_000)));
    assert_eq!(c.owner(), Some(id));
    assert!(events_since(&c, idx).is_empty());
}

#[test]
fn a_hand_over_never_beats_a_due_safety_deadline() {
    // The manual lease's 4 s deadline is due: it expires (the controller's
    // own record) and there is nothing left to hand over.
    let id = ConnectionIdentity::new(Transport::Wss, 1, 1).unwrap();
    let mut c = proxy_owned(&id);
    let late = Micros::new(4_000_000);
    assert!(!c.hand_over_lease(&id, "treddy_takeover", late));
    assert_eq!(c.owner(), None);
    let idx = c.event_count() - 1;
    assert_eq!(c.event_at(idx), Some("emergency:lease_expired"));
}

#[test]
fn the_takeover_record_is_routine_and_names_its_outcome() {
    let mut c = SafetyController::new();
    let critical = c.critical_event_count();
    c.note_takeover("treddy_from_ftms", "accepted");
    c.note_takeover("treddy_from_ftms", "refused:not_owner");
    let n = c.event_count();
    assert_eq!(c.event_at(n - 2), Some("takeover:treddy_from_ftms:accepted"));
    assert_eq!(c.event_at(n - 1), Some("takeover:treddy_from_ftms:refused:not_owner"));
    assert_eq!(c.critical_event_count(), critical);
    assert!(c.owner().is_none() && c.mode() == SafeMode::Proxy);
}
