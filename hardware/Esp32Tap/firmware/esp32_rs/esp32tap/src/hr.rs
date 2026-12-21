/*!
 * Heart rate, as the app sees it.
 *
 * ONE fixed-size record behind one lock. The BLE central
 * (`crate::ble::central`) is the only writer; the Treddy service
 * (`crate::ble::treddy`) is the reader, and it also posts the app's HRM
 * scan/connect/forget commands here ([`post`]).
 *
 * # Why this is compiled in EVERY build, radio or no radio
 *
 * The Pi answers its `/api/hrm` whether or not `hrm-daemon` is running —
 * "graceful degradation: if hrm-daemon isn't running, server.py continues
 * without HR" (CLAUDE.md). The same holds here: a missing HR state is not the
 * same as "no heart rate", so the Treddy service must always have something to
 * report (the `/api/hrm` route this once served went with the network tier). So the state lives here, outside the `ble`
 * feature, and reads as disconnected when nothing is filling it.
 *
 * # Memory
 *
 * Every field is a fixed-size array and the scan list is [`MAX_DEVICES`]
 * entries. A device that would be the seventh is DROPPED, not appended:
 * anyone with a laptop can advertise a thousand names, and a list that grew
 * with what it heard would be an unbounded allocation driven by a stranger.
 *
 * # The peer's bytes are sanitised BEFORE they get here
 *
 * `FixedName` and `Addr` are `ble_core::peer`'s — pure, host-tested, and the
 * place a strap's advertised name is made safe to put inside a JSON string.
 * They are not re-implemented here, because the copy in the firmware would be
 * reachable only through a radio QEMU does not have.
 */

// COMPILER-ENFORCED: this module holds a peer's bytes and renders them into
// JSON. There is no reason for it to contain `unsafe`, and `forbid` (unlike
// the crate root's `deny`) cannot be lifted by an inner `allow`.
#![forbid(unsafe_code)]

use crate::context::lock;
use ble_core::hrm::HrReading;
use std::sync::Mutex;

pub use ble_core::peer::{Addr, FixedName, ADDR_TEXT_LEN};

pub use ble_core::scan::{Device, ScanList, MAX_DEVICES};

/// Everything the app can learn about heart rate on this device.
pub struct State {
    pub reading: HrReading,
    pub device_name: FixedName,
    pub device_addr: Addr,
    pub scanning: bool,
    /// The bounded scan list (and the names parked for devices that have not
    /// yet offered Heart Rate). `scan.found` entries of `scan.devices` are live.
    pub scan: ScanList,
    /// LEGACY: a scan finished and nobody has collected it. It fed the
    /// retired `/ws` `scan_result` frame and has no BLE consumer today (no
    /// `take_scan_pending` exists). A Treddy app instead polls `HrmJson` and
    /// reads `scanning`: `false` means the list is a finished scan, `true` a
    /// partial one (`test_ble_hrm.py`).
    pub scan_pending: bool,
    /// The strap the user picked, remembered across disconnects so the central
    /// re-connects without asking again. Cleared by `forget`.
    ///
    /// PERSISTED ONLY ON AN EXPLICIT select/forget (`ble::strap`), exactly as
    /// the Pi's `hrm_config.json` is written: a strap the central auto-picked
    /// (the one-device rule) lives in RAM until the user chooses one, so a
    /// neighbour's strap is never written to flash on the user's behalf and an
    /// ordinary connect costs no flash erase.
    pub saved: Addr,
    /// What flash currently holds (`None` = unknown: nothing loaded yet, or the
    /// last write FAILED and may have left either value), so re-selecting the same strap writes
    /// nothing (a flash write must be worth its erase).
    pub persisted: Option<Addr>,
}

impl State {
    const fn new() -> State {
        State {
            reading: HrReading::NONE,
            device_name: FixedName::EMPTY,
            device_addr: Addr::NONE,
            scanning: false,
            scan: ScanList::new(),
            scan_pending: false,
            saved: Addr::NONE,
            persisted: None,
        }
    }
}

static STATE: Mutex<State> = Mutex::new(State::new());

/// Run `f` against the shared state. The ONLY door.
pub fn with<R>(f: impl FnOnce(&mut State) -> R) -> R {
    f(&mut lock(&STATE))
}

// ---------------------------------------------------------------------------
// Writer side — the BLE central
// ---------------------------------------------------------------------------

/// A measurement notification arrived. `payload` is the raw ATT value.
///
/// Parsing is `ble_core`'s, byte for byte the Pi daemon's, so a strap that
/// worked against the Pi reads the same here.
pub fn on_measurement(payload: &[u8]) {
    with(|s| s.reading = s.reading.updated(payload));
}

/// The link dropped. Zeroes the bpm — the sentinel every UI in this project
/// already treats as "no reading" (`heartRate > 0` gates all three Kotlin call
/// sites) — and forgets the connected device, exactly as the Pi daemon's
/// `mark_disconnected` does. `saved` is deliberately kept: a strap that walks
/// out of range should be re-connected to, not re-chosen.
pub fn on_disconnected() {
    with(|s| {
        s.reading = s.reading.disconnected();
        s.device_name = FixedName::EMPTY;
        s.device_addr = Addr::NONE;
    });
}

/// A link came up.
pub fn on_connected(addr: Addr, name: &[u8]) {
    with(|s| {
        s.reading = HrReading {
            bpm: ble_core::hrm::BPM_NONE,
            connected: true,
        };
        s.device_addr = addr;
        s.device_name.set(name);
        s.saved = addr;
    });
}

/// Record one received packet. See `ble_core::scan::ScanList::observe`: the
/// name and the Heart Rate UUID may arrive in different packets, so a packet
/// that is not an HR offer still contributes its name.
pub fn on_scan_result(addr: Addr, name: &[u8], rssi: i8, offers_hr: bool) {
    with(|s| s.scan.observe(addr, name, rssi, offers_hr));
}

/// A scan started (clearing the previous results) or finished. A finish sets
/// the legacy `scan_pending` flag; the app learns the scan is done by polling
/// `HrmJson` for `scanning == false`.
pub fn set_scanning(on: bool) {
    with(|s| {
        if on {
            s.scan.clear();
            // The previous result nobody collected is SUPERSEDED: leaving it
            // owed would render it from this scan's partial list.
            s.scan_pending = false;
        } else if s.scanning {
            s.scan_pending = true;
        }
        s.scanning = on;
    });
}

// ---------------------------------------------------------------------------
// Command mailbox — the app asks, the central acts
// ---------------------------------------------------------------------------

/// What the app has asked the central to do.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Command {
    Connect(Addr),
    Forget,
    Scan,
}

/// ONE slot. A newer request REPLACES an older one rather than queueing behind
/// it, so the memory is constant no matter how many times a button is tapped —
/// and "latest wins" is the honest reading of a user's intent anyway.
static PENDING: Mutex<Option<Command>> = Mutex::new(None);

pub fn post(cmd: Command) {
    *lock(&PENDING) = Some(cmd);
}

pub fn take() -> Option<Command> {
    lock(&PENDING).take()
}

// ---------------------------------------------------------------------------
// Rendering — one place, so the reports to the app cannot diverge
// ---------------------------------------------------------------------------

/// A snapshot copied out under the lock, so rendering never holds it.
#[derive(Clone, Copy)]
pub struct Snapshot {
    pub bpm: u16,
    pub connected: bool,
    pub name: FixedName,
    addr_text: [u8; ADDR_TEXT_LEN],
    addr_len: usize,
    pub scanning: bool,
    pub devices: [Device; MAX_DEVICES],
    pub found: usize,
}

pub fn snapshot() -> Snapshot {
    with(|s| {
        let mut addr_text = [0u8; ADDR_TEXT_LEN];
        let addr_len = s.device_addr.text(&mut addr_text);
        Snapshot {
            bpm: s.reading.bpm,
            connected: s.reading.connected,
            name: s.device_name,
            addr_text,
            addr_len,
            scanning: s.scanning,
            devices: s.scan.devices,
            found: s.scan.found,
        }
    })
}

impl Snapshot {
    pub fn addr_str(&self) -> &str {
        core::str::from_utf8(&self.addr_text[..self.addr_len]).unwrap_or("")
    }
}
