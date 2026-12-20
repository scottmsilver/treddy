//! `QT` verbs added by the Pi-parity packages, outside `shim_task.rs`.
//!
//! WP0 CONTRACT HOOK (Pi-parity plan v2, H13). `shim_task::dispatch` hands
//! every verb it does not know to [`dispatch`] before answering
//! `QTERR unknown_verb`, so a package adds its verbs to its own file here
//! (motor injection: `bus.rs`, WP-C; BLE strap/peer: `ble.rs`, WP-G; the debug
//! surface: `debug.rs`, WP-D) and never edits the shared dispatcher.
//!
//! Test image only, like the rest of `qemu_test`. The test image is BLE-only:
//! the network-tier verbs (records, the OTA token, the handshake and socket
//! hooks, the DHCP lease events) went with the HTTP scenarios that used them.

pub(crate) mod ble;
mod bus;
mod debug;
// WP-I2: the supervisor wedge and the heap probes.
mod i2;
// Task 7b: BLE OTA (token, boot confirmation, bulk data, IDF slot state).
#[cfg(feature = "ble")]
pub(crate) mod ota;

/// Run `verb` if a package owns it. Returns whether it was handled (and so
/// answered); `false` leaves the answer to the caller.
pub fn dispatch(verb: &str, args: &str) -> bool {
    bus::dispatch(verb, args)
        || ble::dispatch(verb, args)
        || debug::dispatch(verb, args)
        || i2::dispatch(verb, args)
        || ota_dispatch(verb, args)
}

#[cfg(feature = "ble")]
fn ota_dispatch(verb: &str, args: &str) -> bool {
    ota::dispatch(verb, args)
}

#[cfg(not(feature = "ble"))]
fn ota_dispatch(_verb: &str, _args: &str) -> bool {
    false
}
