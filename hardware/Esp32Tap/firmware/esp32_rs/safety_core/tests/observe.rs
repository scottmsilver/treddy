//! Passive bus observation: decoding the motor's own `hmph`/`inc` reports.
//! Observation only: nothing here may reach the
//! safety controller.

mod common;

use common::*;
use safety_core::observe::*;
use safety_core::safety::controller::SafeMode;
use safety_core::units::{InclineHalfPct, SpeedTenths};

fn pair(k: &str, v: &str, ts: u32, cell: &ObsCell) {
    observe_motor_pair(k, v, ts, cell);
}

#[test]
fn motor_hmph_and_inc_decode_into_the_cell() {
    let cell = ObsCell::new();
    // 1.2 mph = 120 hundredths = 0x78; 5% = 10 half-percent = 0xA.
    pair("hmph", "78", 1000, &cell);
    pair("inc", "A", 1000, &cell);
    let o = cell.read(1500);
    assert_eq!(o.speed, Some(SpeedTenths::new(12)));
    assert_eq!(o.incline, Some(InclineHalfPct::new(10)));
    assert_eq!(
        o.both(),
        Some((SpeedTenths::new(12), InclineHalfPct::new(10)))
    );
}

#[test]
fn nothing_observed_is_none_and_both_needs_both() {
    let cell = ObsCell::new();
    assert_eq!(cell.read(0), Observed::default());
    pair("hmph", "78", 10, &cell);
    let o = cell.read(20);
    assert!(o.speed.is_some() && o.incline.is_none() && o.both().is_none());
}

#[test]
fn stale_readings_expire_independently_and_survive_clock_wrap() {
    let cell = ObsCell::new();
    pair("hmph", "78", 0, &cell);
    pair("inc", "A", 4000, &cell);
    assert!(cell.read(STALE_MS).speed.is_some());
    let o = cell.read(STALE_MS + 1);
    assert!(o.speed.is_none(), "speed is older than STALE_MS");
    assert!(o.incline.is_some(), "incline is still fresh");
    // u32 ms clock wrapping must not turn a fresh reading into a stale one.
    let near_wrap = u32::MAX - 100;
    pair("hmph", "78", near_wrap, &cell);
    assert!(cell.read(near_wrap.wrapping_add(500)).speed.is_some());
}

#[test]
fn undecodable_motor_values_never_publish() {
    let cell = ObsCell::new();
    for bad in ["", "ZZ", "FFFFFFFFFF", "1388F", "-1", "7 8"] {
        pair("hmph", bad, 1, &cell);
        pair("inc", bad, 1, &cell);
    }
    assert_eq!(cell.read(2), Observed::default());
}

#[test]
fn cell_is_never_torn_under_a_concurrent_single_writer() {
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    let cell = Arc::new(ObsCell::new());
    let stop = Arc::new(AtomicBool::new(false));
    let w = {
        let (cell, stop) = (cell.clone(), stop.clone());
        std::thread::spawn(move || {
            let mut i = 0u32;
            while !stop.load(Ordering::Relaxed) {
                // Writes are (speed, incline) = (v, v), so one publish pair is
                // a consistent snapshot; speed is written first, so a read
                // between the two sees (v, v-1) at worst, never garbage.
                let v = (i % 400) as i32;
                cell.publish_speed(SpeedTenths::new(v), 1000);
                cell.publish_incline(InclineHalfPct::new(v), 1000);
                i = i.wrapping_add(1);
            }
        })
    };
    let mut seen_pairs = 0u32;
    for _ in 0..200_000 {
        let o = cell.read(1000);
        if let Some((s, i)) = o.both() {
            seen_pairs += 1;
            let (s, i) = (s.get(), i.get());
            assert!(
                s == i || s == (i + 1) % 400,
                "torn: speed {s} incline {i}"
            );
        }
    }
    stop.store(true, Ordering::Relaxed);
    w.join().unwrap();
    assert!(seen_pairs > 0);
}

/// The safety rule: motor KV is display data. Drive the SAME controller script
/// twice, once with a motor tap shouting every kind of value (including a fake
/// "stop", fault-looking and out-of-range readings) between every step, and
/// require the controller to end in an identical observable state, event
/// count included.
fn run_script(with_motor_kv: bool) -> Vec<String> {
    let owner = default_identity();
    let mut c = connected_controller(&owner);
    let cell = ObsCell::new();
    let noise: [(&str, &str); 10] = [
        ("hmph", "0"),
        ("hmph", "FFFF"),
        ("hmph", "1388"),
        ("inc", "0"),
        ("inc", "1F4"),
        ("err", "1"),
        ("amps", "FF"),
        ("belt", "0"),
        ("lift", "ZZ"),
        ("hmph", "78"),
    ];
    let mut snap = Vec::new();
    let shout = |t: i64| {
        if with_motor_kv {
            for (k, v) in noise {
                observe_motor_pair(k, v, (t / 1000) as u32, &cell);
            }
        }
    };
    let take = |c: &safety_core::safety::controller::SafetyController,
                snap: &mut Vec<String>,
                tag: &str| {
        snap.push(format!(
            "{tag}|{:?}|{}|{}|{}|{}|{}|{}|{:?}|ev={}|crit={}",
            c.mode(),
            c.speed_tenths().get(),
            c.incline_half_percent().get(),
            c.relay_cmd().get(),
            c.fault_latched(),
            c.tx_enable().get(),
            c.owner().is_some(),
            c.lease_expires_at(),
            c.event_count(),
            c.critical_event_count(),
        ));
    };
    let mut t = 10 * MS;
    shout(t);
    take(&c, &mut snap, "connected");
    enter_emulate(&mut c, &owner, us(t));
    shout(t);
    take(&c, &mut snap, "emulating");
    t += 100 * MS;
    c.command_motion(&owner, tenths(30), half(4), us(t));
    shout(t);
    take(&c, &mut snap, "moving");
    t += 100 * MS;
    c.tick(us(t));
    shout(t);
    take(&c, &mut snap, "tick");
    t += 500 * MS;
    c.heartbeat(&owner, us(t));
    shout(t);
    take(&c, &mut snap, "heartbeat");
    t += 5 * S;
    c.tick(us(t)); // 4 s lease lapses
    shout(t);
    take(&c, &mut snap, "lapsed");
    assert!(c.owner().is_none() && c.speed_tenths().get() == 0, "script must reach the lease-lapse stop");
    let _ = SafeMode::Proxy;
    snap
}

#[test]
fn controller_state_is_identical_with_and_without_motor_kv() {
    let quiet = run_script(false);
    let noisy = run_script(true);
    assert_eq!(quiet, noisy);
}

#[test]
fn observe_module_cannot_name_the_safety_controller() {
    // Structural half of the rule above: the module that decodes motor KV has
    // no way to be handed a controller. (Comments excluded.)
    let src = include_str!("../src/observe.rs");
    let code: String = src
        .lines()
        .filter(|l| !l.trim_start().starts_with("//"))
        .collect::<Vec<_>>()
        .join("\n");
    for banned in ["controller", "SafetyController", "safety::"] {
        assert!(
            !code.contains(banned),
            "observe.rs must not reference `{banned}`"
        );
    }
}

/// A reader that samples the clock BEFORE the snapshot can see a stamp from
/// the future and call a brand-new reading stale. `read_at` samples after.
#[test]
fn read_at_samples_the_clock_after_the_snapshot() {
    let cell = ObsCell::new();
    cell.publish_speed(SpeedTenths::new(12), 10_000);
    let o = cell.read_at(|| 10_001);
    assert_eq!(o.speed, Some(SpeedTenths::new(12)));
    let mut called = false;
    let _ = cell.read_at(|| {
        called = true;
        10_001
    });
    assert!(called);
}

/// Board 1 (real motor): while the belt runs with the deck at the bottom the
/// motor reports `inc:FF`, a sentinel, not 127.5%. It must read as "no
/// reading", and it must clear an earlier value rather than leave it standing.
#[test]
fn motor_inc_sentinel_reads_as_no_reading() {
    let cell = ObsCell::new();
    pair("inc", "2", 1000, &cell);
    assert_eq!(cell.read(1100).incline, Some(InclineHalfPct::new(2)));
    pair("inc", "FF", 1200, &cell);
    assert_eq!(cell.read(1300).incline, None, "FF is a sentinel, not 127.5%");
    // Anything past the hardware guard is no reading too.
    pair("inc", "C7", 1400, &cell);
    assert_eq!(cell.read(1500).incline, None);
    // The hardware maximum itself is a real reading.
    pair("inc", "C6", 1600, &cell);
    assert_eq!(cell.read(1700).incline, Some(InclineHalfPct::ABS_MAX));
}
