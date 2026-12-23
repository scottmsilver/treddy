//! `QT` verbs added outside `shim_task.rs`.
//!
//! `shim_task::dispatch` hands
//! every verb it does not know to [`dispatch`] before answering
//! `QTERR unknown_verb`, so verbs live in their own files here
//! (motor injection: `bus.rs`; BLE strap/peer: `ble.rs`; the debug
//! surface: `debug.rs`) without editing the shared dispatcher.
//!
//! Test image only, like the rest of `qemu_test`. The test image is BLE-only.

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
