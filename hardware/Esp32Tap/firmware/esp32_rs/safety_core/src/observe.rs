//! Motor-tap observation: decoding the motor's own `hmph`/`inc` reports into
//! the speed and incline the belt is actually at (Pi-parity plan v2, WP-C).
//!
//! WP0 CONTRACT STUB: empty. It is NOT part of the safety decision and is not
//! differentially compared with the C++ core; it lives in this crate only so
//! the decoding of untrusted bus bytes is `no_std`, allocation-free and
//! forbid-unsafe like the rest of it. `esp32tap/src/bus.rs` is its consumer.
