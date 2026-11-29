//! Liveness stamps for the tasks the task watchdog deliberately does NOT
//! supervise (the coach, the BLE tier) and for the `/ws` push.
//!
//! WP0 CONTRACT STUB (Pi-parity plan v2, H10). The call sites already exist,
//! so WP-I2 implements the supervisor (its thread, its WDT-matrix row in
//! `tasks/mod.rs`, what a stale stamp does) without editing `net/coach.rs`,
//! `ble/mod.rs` or `net/ws.rs`. Today [`stamp`] records nothing.

// The tiers that stamp are behind `net` / `ble`; the safety-only image has
// none of them.
#![cfg_attr(not(feature = "net"), allow(dead_code))]

/// Who is reporting in.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Tier {
    /// `net::coach::run`, once per mailbox poll.
    Coach,
    /// `ble::run`, once per 1 s tick.
    Ble,
    /// `net::ws::push_work`, once per queued `/ws` push.
    WsPush,
}

/// "This tier is still running." A no-op until WP-I2.
#[inline]
pub fn stamp(_tier: Tier) {}
