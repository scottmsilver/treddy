//! The HRM scan list (Pi-parity gap #45).
//!
//! A strap's Heart Rate UUID and its NAME frequently live in different
//! packets: the advertisement carries the 0x180D service list and the scan
//! RESPONSE carries the local name (or the reverse). The firmware used to look
//! at the UUID in every packet and keep only those, so a name that arrived in
//! the other packet was thrown away and the picker showed an empty row.
//!
//! [`ScanList::observe`] is told, per packet, the address, whatever name the
//! packet carried (possibly empty), and whether the packet offers Heart Rate.
//! A name seen for an address that is not (yet) a Heart Rate device is parked
//! in a small bounded ring and attached if the UUID turns up later.
//!
//! BOUNDED, because anyone with a laptop can advertise a thousand names: the
//! list is [`MAX_DEVICES`] entries and the ring [`MAX_ORPHANS`]; a newcomer
//! past either bound displaces the oldest orphan or is dropped, never grows
//! anything. All names pass through `FixedName`, so they are JSON-safe at
//! ingest.

use crate::peer::{Addr, FixedName};

/// Scan results retained. The seventh is dropped rather than grown.
pub const MAX_DEVICES: usize = 6;
/// Names remembered for addresses that have not offered Heart Rate.
pub const MAX_ORPHANS: usize = 4;

/// One entry of the scan list.
#[derive(Clone, Copy)]
pub struct Device {
    pub addr: Addr,
    pub name: FixedName,
    pub rssi: i8,
}

impl Device {
    pub const EMPTY: Device = Device {
        addr: Addr::NONE,
        name: FixedName::EMPTY,
        rssi: 0,
    };
}

#[derive(Clone, Copy)]
pub struct ScanList {
    pub devices: [Device; MAX_DEVICES],
    pub found: usize,
    orphans: [(Addr, FixedName); MAX_ORPHANS],
    next_orphan: usize,
}

impl ScanList {
    pub const fn new() -> ScanList {
        ScanList {
            devices: [Device::EMPTY; MAX_DEVICES],
            found: 0,
            orphans: [(Addr::NONE, FixedName::EMPTY); MAX_ORPHANS],
            next_orphan: 0,
        }
    }

    /// A new scan: forget everything, parked names included.
    pub fn clear(&mut self) {
        *self = ScanList::new();
    }

    /// One received packet. `name` is whatever the packet carried (empty when
    /// it carried none); `offers_hr` is whether it lists service 0x180D.
    pub fn observe(&mut self, addr: Addr, name: &[u8], rssi: i8, offers_hr: bool) {
        for i in 0..self.found {
            if self.devices[i].addr == addr {
                self.devices[i].rssi = rssi;
                if !name.is_empty() {
                    self.devices[i].name.set(name);
                }
                return;
            }
        }
        if !offers_hr {
            if !name.is_empty() {
                self.park(addr, name);
            }
            return;
        }
        if self.found == MAX_DEVICES {
            return; // full: drop the newcomer rather than grow
        }
        let mut d = Device::EMPTY;
        d.addr = addr;
        d.rssi = rssi;
        if name.is_empty() {
            if let Some(n) = self.take_parked(addr) {
                d.name = n;
            }
        } else {
            d.name.set(name);
            let _ = self.take_parked(addr);
        }
        self.devices[self.found] = d;
        self.found += 1;
    }

    fn park(&mut self, addr: Addr, name: &[u8]) {
        let slot = match self.orphans.iter().position(|(a, _)| *a == addr) {
            Some(s) => s,
            None => {
                let s = self.next_orphan % MAX_ORPHANS;
                self.next_orphan = (s + 1) % MAX_ORPHANS;
                s
            }
        };
        let mut n = FixedName::EMPTY;
        n.set(name);
        self.orphans[slot] = (addr, n);
    }

    fn take_parked(&mut self, addr: Addr) -> Option<FixedName> {
        for o in self.orphans.iter_mut() {
            if o.0 == addr {
                let n = o.1;
                *o = (Addr::NONE, FixedName::EMPTY);
                return Some(n);
            }
        }
        None
    }
}

impl Default for ScanList {
    fn default() -> Self {
        Self::new()
    }
}
