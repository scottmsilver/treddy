//! Bus observation: what the motor and console are actually saying.
//!
//! WP0 CONTRACT STUB (Pi-parity plan v2, hook H4). WP-C implements it from the
//! serial engine's decoded KV traffic; the API, `/ws` and BLE tiers (WP-B, D,
//! G) consume it. Until then every answer is "nothing observed", which is
//! exactly what the firmware reports today: `/api/status` `speed` is the
//! COMMANDED speed (see `net::api::format_status`), and no `kv` frame is sent.
//!
//! No FFI, and compiler-enforced: like `context.rs` and `control.rs`, the
//! decoding of untrusted bus bytes must not be able to grow an `unsafe` block.

#![forbid(unsafe_code)]
// The consumers are the network tier; the safety-only image has none of them.
#![cfg_attr(not(feature = "net"), allow(dead_code))]

use safety_core::units::{InclineHalfPct, SpeedTenths};

/// Bytes one render of the `kv` `/ws` frames may take. ZERO until WP-C adds
/// the frame, so the hook in `net::session::push_frames` costs no httpd stack.
pub const KV_FRAME_BUF: usize = 0;

/// The motor's own last report of belt speed and incline (`hmph`/`inc` on the
/// motor tap), if one has been decoded recently. Always `None` today.
#[allow(dead_code)] // WP0 contract hook: WP-B, D and G are the consumers.
pub fn observed() -> Option<(SpeedTenths, InclineHalfPct)> {
    None
}

/// Append the decoded motor KV map (the Pi's status `motor` fields) to a
/// status body. Writes nothing today.
#[allow(dead_code)] // WP0 contract hook: net::api (WP-D) is the consumer.
pub fn write_motor_map<W: core::fmt::Write>(_out: &mut W) -> core::fmt::Result {
    Ok(())
}

/// Render the pending `{"type":"kv",...}` frames for `/ws`. Writes nothing
/// today.
pub fn write_kv_frames<W: core::fmt::Write>(_out: &mut W) -> core::fmt::Result {
    Ok(())
}
