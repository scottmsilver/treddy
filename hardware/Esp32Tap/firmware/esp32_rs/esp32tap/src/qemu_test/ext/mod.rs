//! `QT` verbs added by the Pi-parity packages, outside `shim_task.rs`.
//!
//! WP0 CONTRACT HOOK (Pi-parity plan v2, H13). `shim_task::dispatch` hands
//! every verb it does not know to [`dispatch`] before answering
//! `QTERR unknown_verb`, so a package adds its verbs to its own file here
//! (motor injection: `bus.rs`, WP-C; BLE strap/peer: `ble.rs`, WP-G; the debug
//! surface: `debug.rs`, WP-D) and never edits the shared dispatcher.
//!
//! Test image only, like the rest of `qemu_test`. No verbs exist yet, so every
//! call returns `false` and the shim answers exactly as it did before.

pub(crate) mod ble;
mod bus;
mod debug;
mod records;
mod ota;
// WP-I2: the supervisor wedge and the mDNS re-announce.
mod i2;
// bd 5mue: our own handshake work, as the board's ECC costs it.
#[cfg(feature = "net")]
mod hs;

/// Run `verb` if a package owns it. Returns whether it was handled (and so
/// answered); `false` leaves the answer to the caller.
pub fn dispatch(verb: &str, args: &str) -> bool {
    bus::dispatch(verb, args)
        || ble::dispatch(verb, args)
        || debug::dispatch(verb, args)
        || records::dispatch(verb, args)
        || ota::dispatch(verb, args)
        || i2::dispatch(verb, args)
        || hs_dispatch(verb, args)
}

#[cfg(feature = "net")]
fn hs_dispatch(verb: &str, args: &str) -> bool {
    hs::dispatch(verb, args)
}

#[cfg(not(feature = "net"))]
fn hs_dispatch(_verb: &str, _args: &str) -> bool {
    false
}
