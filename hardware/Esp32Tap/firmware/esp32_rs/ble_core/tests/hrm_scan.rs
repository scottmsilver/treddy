//! The HRM central's pure decisions: the scan list (name merging across the
//! advertisement and the scan response), the reconnect backoff ladder, and the
//! on-flash record of the chosen strap. Pi-parity gaps #30, #31, #45.

use ble_core::backoff::{Backoff, LADDER, MAX_WAIT_SECS};
use ble_core::peer::{Addr, STRAP_RECORD_LEN};
use ble_core::scan::{ScanList, MAX_DEVICES, MAX_ORPHANS};

fn a(n: u8) -> Addr {
    Addr::new([n, 0, 0, 0, 0, 0xC0], 1)
}

// ---------------------------------------------------------------------------
// #45 — a name that arrives in a DIFFERENT packet from the Heart Rate UUID
// ---------------------------------------------------------------------------

#[test]
fn a_name_in_the_scan_response_lands_on_the_device_the_advert_listed() {
    let mut l = ScanList::new();
    l.observe(a(1), b"", -60, true); // ADV_IND: HR uuid, no name
    assert_eq!(l.found, 1);
    assert_eq!(l.devices[0].name.as_str(), "");
    l.observe(a(1), b"Polar H10", -61, false); // SCAN_RSP: name, no uuid
    assert_eq!(l.found, 1, "a scan response must not add a second entry");
    assert_eq!(l.devices[0].name.as_str(), "Polar H10");
    assert_eq!(l.devices[0].rssi, -61);
}

#[test]
fn a_name_that_arrives_before_the_uuid_is_not_lost() {
    let mut l = ScanList::new();
    l.observe(a(2), b"Wahoo TICKR", -70, false); // name first, no HR uuid
    assert_eq!(l.found, 0, "a device that never offered Heart Rate is not listed");
    l.observe(a(2), b"", -69, true); // later packet carries the uuid
    assert_eq!(l.found, 1);
    assert_eq!(l.devices[0].name.as_str(), "Wahoo TICKR");
}

#[test]
fn a_nameless_packet_never_erases_a_known_name() {
    let mut l = ScanList::new();
    l.observe(a(3), b"Garmin HRM", -50, true);
    l.observe(a(3), b"", -52, true);
    assert_eq!(l.devices[0].name.as_str(), "Garmin HRM");
    assert_eq!(l.devices[0].rssi, -52);
}

#[test]
fn something_that_is_not_a_heart_rate_device_is_never_listed() {
    let mut l = ScanList::new();
    for i in 0..50u8 {
        l.observe(a(i), b"A TV", -80, false);
    }
    assert_eq!(l.found, 0);
}

#[test]
fn the_orphan_names_are_bounded_and_the_oldest_is_replaced() {
    let mut l = ScanList::new();
    for i in 0..(MAX_ORPHANS as u8 + 3) {
        l.observe(a(i), b"X", -80, false);
    }
    // The newest one still merges; the very first has been pushed out.
    l.observe(a(MAX_ORPHANS as u8 + 2), b"", -80, true);
    assert_eq!(l.devices[0].name.as_str(), "X");
    l.observe(a(0), b"", -80, true);
    assert_eq!(l.devices[1].name.as_str(), "");
}

#[test]
fn the_list_is_bounded_and_clear_empties_it() {
    let mut l = ScanList::new();
    for i in 0..(MAX_DEVICES as u8 + 4) {
        l.observe(a(i), b"s", -60, true);
    }
    assert_eq!(l.found, MAX_DEVICES);
    l.clear();
    assert_eq!(l.found, 0);
    // orphans cleared too: a stale name must not attach to a later device
    let mut l = ScanList::new();
    l.observe(a(9), b"Old", -60, false);
    l.clear();
    l.observe(a(9), b"", -60, true);
    assert_eq!(l.devices[0].name.as_str(), "");
}

#[test]
fn a_hostile_name_is_sanitised_on_the_orphan_path_too() {
    let mut l = ScanList::new();
    l.observe(a(4), br#"a"b\c"#, -60, false);
    l.observe(a(4), b"", -60, true);
    assert_eq!(l.devices[0].name.as_str(), "a.b.c");
}

// ---------------------------------------------------------------------------
// #31 — reconnect/scan backoff
// ---------------------------------------------------------------------------

/// The ticks between consecutive permitted attempts, for `n` attempts.
fn gaps(b: &mut Backoff, n: usize) -> Vec<u32> {
    let mut out = vec![];
    let mut since = 0u32;
    let mut first = true;
    while out.len() < n {
        since += 1;
        if b.poll() {
            if !first {
                out.push(since);
            }
            first = false;
            since = 0;
        }
    }
    out
}

#[test]
fn the_first_attempt_is_immediate() {
    let mut b = Backoff::new();
    assert!(b.poll());
}

#[test]
fn the_ladder_widens_and_stops_at_thirty_seconds() {
    let mut b = Backoff::new();
    // wait of W idle ticks between attempts => the (W+1)th poll fires
    assert_eq!(gaps(&mut b, 8), vec![2, 3, 5, 9, 17, 31, 31, 31]);
    assert_eq!(*LADDER.last().unwrap(), MAX_WAIT_SECS);
    assert_eq!(MAX_WAIT_SECS, 30);
}

#[test]
fn reset_makes_the_next_poll_immediate_and_restarts_the_ladder() {
    let mut b = Backoff::new();
    let _ = gaps(&mut b, 6);
    b.reset();
    assert!(b.poll(), "a scan the user asked for must not wait");
    // attempt 1 was the poll above (wait 1); gaps() swallows attempt 2, then
    // measures the waits that follow it: 2 idle ticks, then 4.
    assert_eq!(gaps(&mut b, 2), vec![3, 5]);
}

// ---------------------------------------------------------------------------
// #30 — the strap record in NVS
// ---------------------------------------------------------------------------

#[test]
fn a_record_round_trips() {
    let x = Addr::new([1, 2, 3, 4, 5, 6], 1);
    let rec = x.to_record();
    assert_eq!(rec.len(), STRAP_RECORD_LEN);
    assert_eq!(Addr::from_record(&rec), Some(x));
}

#[test]
fn forget_is_a_record_too() {
    let rec = Addr::NONE.to_record();
    assert_eq!(Addr::from_record(&rec), Some(Addr::NONE));
}

#[test]
fn a_record_is_total_over_garbage() {
    assert_eq!(Addr::from_record(&[]), None);
    assert_eq!(Addr::from_record(&[1; 3]), None);
    let mut rec = Addr::new([1; 6], 1).to_record();
    rec[0] = 9; // unknown version
    assert_eq!(Addr::from_record(&rec), None);
    let mut rec = Addr::new([1; 6], 1).to_record();
    rec[2] = 200; // impossible address type
    assert_eq!(Addr::from_record(&rec), None);
    let mut rec = Addr::new([1; 6], 1).to_record();
    rec[1] = 2; // neither present nor absent
    assert_eq!(Addr::from_record(&rec), None);
    let rec = Addr::new([1; 6], 1).to_record();
    let mut long = rec.to_vec();
    long.push(0);
    assert_eq!(Addr::from_record(&long), None);
}
