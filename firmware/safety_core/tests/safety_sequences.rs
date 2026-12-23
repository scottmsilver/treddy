//! Random operation sequences through the relay controller, checked after every
//! step against rules stated here independently of the implementation.
//!
//! Timestamps cluster on every safety deadline and 1 us either side of it. The
//! generator walks INTO the relay-transfer states: uniformly random operations
//! never satisfy all the entry conditions and would only ever test Proxy. The
//! coverage floors fail the test if that ever stops being true.

mod common;

use common::*;
use safety_core::safety::controller::{
    ConnectionIdentity, Feedback, SafeMode, SafetyController, Transport,
};
use safety_core::units::*;
use std::collections::BTreeMap;

/// xorshift64*: deterministic, so a failing seed reproduces.
struct Rng(u64);
impl Rng {
    fn below(&mut self, n: usize) -> usize {
        self.0 ^= self.0 >> 12;
        self.0 ^= self.0 << 25;
        self.0 ^= self.0 >> 27;
        (self.0.wrapping_mul(0x2545_F491_4F6C_DD1D) >> 32) as usize % n
    }
    fn one_in(&mut self, n: usize) -> bool {
        self.below(n) == 0
    }
    fn pick(&mut self, v: &[i64]) -> i64 {
        v[self.below(v.len())]
    }
}

#[derive(Clone, Copy, Debug)]
enum Op {
    Connect(i64),
    Acquire(i64),
    Heartbeat(i64),
    Motion(i64, i32, i32),
    Disconnect(i64),
    HandOver(i64),
    Console,
    RequestEmulate(i64, bool),
    Gap,
    Contacts(bool, bool),
    NormalExit(i64),
    TreadOk(bool),
    Tick,
    ClearFault(bool),
    ConsoleTakeover,
    EmergencyStop,
    Reset,
}

const BYPASS: (bool, bool) = (false, true);
const EMULATE: (bool, bool) = (true, false);
const BOTH_CLOSED: (bool, bool) = (false, false);
const BOTH_OPEN: (bool, bool) = (true, true);

/// Every deadline, 1 us either side, and ordinary gaps between them.
const STEPS: &[i64] = &[
    0, 1, 200, 999, 1_000, 1_001, 5_000, 9_999, 10_000, 10_001, 20_000, 49_999, 50_000, 50_001,
    100_000, 999_999, 1_000_000, 1_000_001, 1_499_999, 1_500_000, 1_500_001, 3_999_999, 4_000_000,
    4_000_001,
];

/// The contacts a working relay would report, sometimes replaced by a fault.
fn contacts(rng: &mut Rng, energised: bool, fault_one_in: usize) -> Op {
    let (nc, no) = if rng.one_in(fault_one_in) {
        [BYPASS, EMULATE, BOTH_CLOSED, BOTH_OPEN][rng.below(4)]
    } else if energised {
        EMULATE
    } else {
        BYPASS
    };
    Op::Contacts(nc, no)
}

/// `(delay since the previous op, op)`. `gen` is the connection generation the
/// sequence is using; a higher one supersedes the owner.
fn sequence(rng: &mut Rng) -> Vec<(i64, Op)> {
    let mut ops = Vec::new();
    let mut gen = 0;
    for _ in 0..3 {
        gen += 1;
        // Contacts at rest, a fresh console, and (after an earlier round's
        // fault) the 50 ms settle plus the 1 ms second sample, then a clear.
        ops.push((0, Op::TreadOk(true)));
        ops.push((rng.pick(&[49_999, 50_000, 50_001, 60_000]), contacts(rng, false, 12)));
        ops.push((rng.pick(&[999, 1_000, 1_001]), contacts(rng, false, 12)));
        ops.push((0, Op::Console));
        if rng.one_in(8) {
            ops.push((0, Op::TreadOk(false)));
        }
        if rng.one_in(8) {
            ops.push((rng.pick(&[1_499_999, 1_500_000]), Op::Tick));
        }
        ops.push((0, Op::ClearFault(!rng.one_in(8))));
        ops.push((0, Op::TreadOk(!rng.one_in(24))));
        ops.push((0, Op::Console));
        ops.push((0, Op::Connect(gen)));
        ops.push((0, Op::Acquire(gen)));

        ops.push((0, Op::RequestEmulate(gen, !rng.one_in(24))));
        if rng.one_in(12) {
            ops.push((rng.pick(&[0, 1, 5_000]), Op::ConsoleTakeover));
        }
        ops.push((rng.pick(&[20_000, 20_000, 100_000, 100_000, 999_999, 1_000_000]), Op::Gap));
        if rng.one_in(12) {
            ops.push((rng.pick(&[0, 1, 500]), Op::ConsoleTakeover));
        }
        ops.push((rng.pick(&[200, 1_000, 5_000, 9_000]), contacts(rng, true, 8)));
        ops.push((rng.pick(&[999, 1_000, 1_000, 1_001, 1_001]), contacts(rng, true, 8)));
        ops.push((0, Op::Motion(gen, 50, 10)));

        // Half the rounds go straight from a completed entry to the ending.
        let wander = if rng.one_in(2) { 0 } else { rng.below(24) };
        for _ in 0..wander {
            let dt = rng.pick(STEPS);
            if !rng.one_in(3) {
                ops.push((dt.min(1_000_000), Op::Console));
            }
            ops.push((dt, random_op(rng, gen)));
        }
        // End on a completed exit, an owner loss, a stop, or nothing.
        match rng.below(4) {
            0 => {
                ops.push((0, Op::NormalExit(gen)));
                ops.push((rng.pick(&[20_000, 999_999, 1_000_000]), Op::Gap));
                ops.push((200, contacts(rng, false, 8)));
                ops.push((rng.pick(&[999, 1_000, 1_001]), contacts(rng, false, 8)));
            }
            1 => {
                let lost = match rng.below(3) {
                    0 => (1_000, Op::Disconnect(gen)),
                    1 => (1_000, Op::HandOver(gen)),
                    _ => (1_000, Op::Connect(gen + 1)),
                };
                gen += 1;
                ops.push(lost);
                ops.push((100_000, Op::Console));
                ops.push((rng.pick(&[0, 1, 1_499_999, 1_500_000]), Op::ConsoleTakeover));
            }
            2 => {
                ops.push((0, Op::EmergencyStop));
                // Contacts that linger: fine inside 50 ms, a weld after it.
                ops.push((rng.pick(&[1, 700, 49_999, 50_000]), contacts(rng, true, 2)));
                ops.push((rng.pick(&[1, 1_000]), contacts(rng, false, 8)));
                ops.push((0, Op::ClearFault(true)));
            }
            _ => {}
        }
        ops.push((0, Op::EmergencyStop));
    }
    ops
}

fn random_op(rng: &mut Rng, gen: i64) -> Op {
    // Mostly the current owner, sometimes a stale or future one.
    let who = if rng.one_in(6) { gen + rng.below(3) as i64 - 1 } else { gen };
    match rng.below(22) {
        0..=4 => Op::Motion(
            who,
            rng.pick(&[0, 50, 120, 121, -1]) as i32,
            rng.pick(&[0, 10, 30, 31, -1]) as i32,
        ),
        5..=7 => Op::Heartbeat(who),
        8..=11 => contacts(rng, true, 12),
        12 => Op::Gap,
        13 => Op::NormalExit(who),
        14 => Op::Disconnect(who),
        15 => Op::HandOver(who),
        16 => Op::TreadOk(!rng.one_in(3)),
        17 => Op::RequestEmulate(who, true),
        18 => Op::ClearFault(true),
        19 => Op::ConsoleTakeover,
        20 if rng.one_in(3) => Op::Reset,
        _ => Op::Tick,
    }
}

/// What the test itself knows about the relay and contacts, from the outputs
/// and the inputs it supplied.
#[derive(Default)]
struct World {
    now: i64,
    energised_at: i64,
    released_at: Option<i64>,
    /// First of the current run of correct samples since the relay last moved.
    run_since: Option<i64>,
    run_seen_until: i64,
}

type Coverage = BTreeMap<String, u64>;

struct Seen {
    mode: SafeMode,
    relay: bool,
    speed: i32,
    incline: i32,
    fault: bool,
    owner: Option<ConnectionIdentity>,
    tread_ok: bool,
    feedback: Feedback,
    events: u64,
}

fn see(c: &SafetyController) -> Seen {
    Seen {
        mode: c.mode(),
        relay: c.relay_cmd().get(),
        speed: c.speed_tenths().get(),
        incline: c.incline_half_percent().get(),
        fault: c.fault_latched(),
        owner: c.owner(),
        tread_ok: c.tread_ok().get(),
        feedback: c.feedback(),
        events: c.event_count(),
    }
}

/// Apply one op and check every rule. `Err` names the broken rule.
fn step(
    c: &mut SafetyController,
    w: &mut World,
    transport: Transport,
    (dt, op): (i64, Op),
    cov: &mut Coverage,
) -> Result<(), String> {
    w.now += dt;
    let now = us(w.now);
    let id = |gen: i64| identity(transport, 7, gen.max(0));
    let before = see(c);
    let ok = match op {
        Op::Connect(g) => c.connect(&id(g)),
        Op::Acquire(g) => c.acquire(&id(g), now),
        Op::Heartbeat(g) => c.heartbeat(&id(g), now),
        Op::Motion(g, s, i) => c.command_motion(&id(g), tenths(s), half(i), now),
        Op::Disconnect(g) => c.disconnect(&id(g), now),
        Op::HandOver(g) => c.hand_over_lease(&id(g), "test", now),
        Op::Console => c.observe_console_bytes(b"[hmph:0000]", now) == 1,
        Op::RequestEmulate(g, idle_low) => c.request_emulate(&id(g), now, idle_low),
        Op::Gap => c.observe_interframe_gap(now),
        Op::Contacts(nc, no) => {
            c.observe_relay_feedback(NcHigh(nc), NoHigh(no), now);
            true
        }
        Op::NormalExit(g) => c.request_normal_exit(&id(g), now),
        Op::TreadOk(v) => {
            c.set_tread_ok(TreadOk(v), now);
            true
        }
        Op::Tick => {
            c.tick(now);
            true
        }
        Op::ClearFault(idle_low) => c.clear_fault(now, idle_low),
        Op::ConsoleTakeover => c.console_takeover(now),
        Op::EmergencyStop => {
            c.emergency_stop("test", now);
            true
        }
        Op::Reset => {
            c.reset(now, "reset");
            true
        }
    };
    let after = see(c);
    let events: Vec<String> = (before.events..after.events)
        .map(|i| c.event_at(i).unwrap_or("").to_string())
        .collect();
    for e in &events {
        *cov.entry(e.split("generation").next().unwrap().to_string()).or_default() += 1;
    }
    *cov.entry(format!("mode {}", after.mode.as_str())).or_default() += 1;
    let had = |e: &str| events.iter().any(|x| x == e);
    macro_rules! rule {
        ($cond:expr, $name:expr) => {
            if !$cond {
                return Err(format!("{} (events {events:?})", $name));
            }
        };
    }

    // --- the relay ---------------------------------------------------------
    let relay_modes = [SafeMode::EntryWaitFeedback, SafeMode::Emulating, SafeMode::ExitWaitGap];
    rule!(after.relay == relay_modes.contains(&after.mode), "relay state matches the mode");
    rule!(
        c.tx_enable().get() == (after.mode != SafeMode::Proxy),
        "transmitter is on exactly outside Proxy"
    );
    if !before.relay && after.relay {
        rule!(
            matches!(op, Op::Gap)
                && before.mode == SafeMode::EntryWaitGap
                && before.feedback == Feedback::Bypass
                && before.tread_ok
                && !before.fault,
            "the relay closes only from a healthy entry, in a gap"
        );
        w.energised_at = w.now;
        w.run_since = None;
    }
    if before.relay && !after.relay {
        // `connect` has no clock: a supersession records its release at t=0.
        w.released_at = Some(if matches!(op, Op::Connect(_)) { 0 } else { w.now });
        w.run_since = None;
    }
    if let Op::Contacts(nc, no) = op {
        let good = (nc, no) == if after.relay { EMULATE } else { BYPASS };
        if !good {
            w.run_since = None;
        } else if after.relay || w.released_at.map_or(true, |r| w.now > r) {
            w.run_since.get_or_insert(w.now);
            w.run_seen_until = w.now;
        }
    }
    let steady = w.run_since.map_or(0, |s| w.run_seen_until - s);
    if before.mode != SafeMode::Emulating && after.mode == SafeMode::Emulating {
        rule!(
            before.mode == SafeMode::EntryWaitFeedback
                && matches!(op, Op::Contacts(true, false))
                && steady >= 1_000
                && w.now - w.energised_at < 10_000,
            "driving starts only after 1 ms of good contacts, inside 10 ms"
        );
        *cov.entry("entry completed".into()).or_default() += 1;
    }

    // --- faults ------------------------------------------------------------
    rule!(!after.fault || after.mode == SafeMode::Proxy, "a latched fault means Proxy");
    if matches!(op, Op::Contacts(false, false)) {
        rule!(after.fault, "both contacts closed always latches a fault");
    }
    if let Op::Contacts(nc, no) = op {
        if (nc, no) != EMULATE {
            rule!(after.mode != SafeMode::Emulating, "wrong contacts end driving");
        }
        if before.mode == SafeMode::Proxy && (nc, no) != BYPASS && (nc, no) != BOTH_CLOSED {
            let settling = w.released_at.map_or(false, |r| w.now - r < 50_000);
            rule!(after.fault || settling, "a stuck contact latches after 50 ms");
            rule!(before.fault || !after.fault || !settling, "a releasing contact is no fault");
        }
    }
    if before.fault && !after.fault {
        rule!(
            matches!(op, Op::ClearFault(true))
                && ok
                && before.tread_ok
                && after.feedback == Feedback::Bypass
                && w.released_at.map_or(true, |r| w.run_seen_until - r >= 50_000)
                && steady >= 1_000,
            "a fault clears only when healthy and the relay is proven released"
        );
    }

    // --- motion ------------------------------------------------------------
    if after.speed != before.speed || after.incline != before.incline {
        let zeroed = after.speed == 0 && after.incline == 0;
        let commanded = matches!(op, Op::Motion(g, s, i)
            if ok && before.owner == Some(id(g)) && (after.speed, after.incline) == (s, i));
        rule!(zeroed || commanded, "only the owner's accepted command changes the speed");
    }
    rule!(
        (0..=120).contains(&after.speed) && (0..=30).contains(&after.incline),
        "speed and incline stay in range"
    );
    if after.mode == SafeMode::Emulating && after.owner.is_none() {
        rule!(after.speed == 0 && after.incline == 0, "a belt nobody owns is held at zero");
        *cov.entry("held at zero".into()).or_default() += 1;
    }
    if before.mode == SafeMode::Emulating && before.owner.is_some() && after.owner.is_none() {
        rule!(after.speed == 0 && after.incline == 0, "losing the owner stops the belt");
    }

    // --- stops and deadlines -----------------------------------------------
    match op {
        Op::TreadOk(false) | Op::EmergencyStop | Op::Reset => {
            rule!(after.mode == SafeMode::Proxy, "a stop releases the relay at once");
        }
        Op::ConsoleTakeover => {
            // The lease expiring in the same instant holds at zero instead;
            // the bus task has already run that deadline by then.
            rule!(
                after.mode == SafeMode::Proxy || had("hold_zero:lease_expired"),
                "a console press takes over"
            );
            rule!(!ok || after.fault == before.fault, "a console press is not a fault");
            if ok {
                *cov.entry(format!("takeover from {}", before.mode.as_str())).or_default() += 1;
                if before.mode == SafeMode::Emulating && before.owner.is_none() {
                    *cov.entry("takeover from hold".into()).or_default() += 1;
                }
            }
        }
        _ => {}
    }
    // `connect` has no clock. An expiring lease is the whole of its step; the
    // next one runs the other deadlines.
    if !matches!(op, Op::Connect(_)) && !had("hold_zero:lease_expired") {
        if let Some(expiry) = c.lease_expires_at() {
            rule!(expiry > now, "an expired lease does not survive");
            rule!(expiry <= now + us(4_000_000), "a lease lasts at most 4 s");
        }
        if after.mode != SafeMode::Proxy {
            let heard = c.last_complete_console_frame_at().map(|t| t.get());
            rule!(after.tread_ok, "TREAD_OK is required outside Proxy");
            rule!(
                heard.map_or(false, |t| w.now - t < 1_500_000),
                "a silent console ends control in 1.5 s"
            );
        }
        if after.mode == SafeMode::EntryWaitFeedback {
            rule!(w.now - w.energised_at < 10_000, "an unproven relay is released in 10 ms");
        }
    }
    if before.mode == SafeMode::ExitWaitFeedback && after.mode == SafeMode::Proxy && !after.fault {
        *cov.entry("exit completed".into()).or_default() += 1;
    }
    Ok(())
}

#[test]
fn random_sequences_never_break_a_safety_rule() {
    let mut rng = Rng(0xD3_0000_0000_0004);
    let mut cov = Coverage::new();
    for n in 0..24_000 {
        let transport = [Transport::Wss, Transport::Ble, Transport::Executor][n % 3];
        let ops = sequence(&mut rng);
        let (mut c, mut w) = (SafetyController::new(), World::default());
        for (i, op) in ops.iter().enumerate() {
            if let Err(rule) = step(&mut c, &mut w, transport, *op, &mut cov) {
                let from = i.saturating_sub(12);
                panic!(
                    "sequence {n} ({transport:?}) step {i} at {} us broke: {rule}\nlast ops: {:#?}",
                    w.now,
                    &ops[from..=i]
                );
            }
        }
    }

    // Floors well under what the generator reaches, so they fail when it stops
    // reaching a state and not on a small change to it.
    let floors: &[(&str, u64)] = &[
        ("mode PROXY", 1_000),
        ("mode ENTRY_WAIT_GAP", 1_000),
        ("mode ENTRY_WAIT_FEEDBACK", 1_000),
        ("mode EMULATING", 1_000),
        ("mode EXIT_WAIT_GAP", 500),
        ("mode EXIT_WAIT_FEEDBACK", 500),
        ("entry completed", 1_000),
        ("exit completed", 500),
        ("held at zero", 1_000),
        ("owner_motion", 1_000),
        ("takeover from ENTRY_WAIT_GAP", 100),
        ("takeover from ENTRY_WAIT_FEEDBACK", 100),
        ("takeover from hold", 100),
        ("hold_zero:lease_expired", 100),
        ("hold_zero:owner_disconnect", 100),
        ("hold_zero:owner_superseded", 100),
        ("hold_zero:test", 100),
        ("emergency:tread_not_ok", 100),
        ("emergency:console_stale", 100),
        ("emergency:entry_no_gap", 100),
        ("emergency:entry_feedback_timeout", 100),
        ("emergency:relay_feedback_both_closed", 100),
        ("emergency:relay_feedback_invalid", 100),
        ("exit_gap_timeout", 100),
        ("proxy_feedback_settling", 100),
        ("proxy_feedback_invalid", 100),
        ("fault_cleared", 100),
        ("fault_clear_refused:not_proxy", 100),
        ("fault_clear_refused:feedback_not_bypass", 100),
        ("fault_clear_refused:settling", 100),
        ("fault_clear_refused:bypass_not_qualified", 100),
        ("fault_clear_refused:tread_not_ok", 100),
        ("fault_clear_refused:console_not_fresh", 100),
        ("fault_clear_refused:uart_not_idle_low", 100),
        ("fault_clear_refused:not_latched", 100),
    ];
    let low: Vec<_> = floors
        .iter()
        .map(|(k, floor)| (*k, cov.get(*k).copied().unwrap_or(0), *floor))
        .filter(|(_, got, floor)| got < floor)
        .collect();
    assert!(low.is_empty(), "states no longer reached (name, got, floor): {low:?}");
}
