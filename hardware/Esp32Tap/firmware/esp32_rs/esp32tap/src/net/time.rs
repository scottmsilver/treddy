//! Wall-clock time for records (Pi-parity plan v2, WP-E, gap #37).
//!
//! The device has no RTC. Before this, every `created_at`/`started_at` was
//! emitted empty rather than as a date computed from uptime. SNTP now supplies
//! one, and the rule that keeps it honest is: **no epoch is reported until the
//! system clock has actually been set.**
//!
//! The mechanism is the plain one. [`register`] (called once the server is up,
//! so the link has an address) starts lwIP's SNTP client in poll mode; lwIP sets
//! the system clock on its own when a reply arrives. [`now_epoch`] reads that
//! clock and answers `None` while it still reads as the 1970 boot value, i.e.
//! below [`MIN_PLAUSIBLE_EPOCH`]. Nothing here ever sets the clock itself, so
//! there is no path by which an unsynced guess can masquerade as a time, and a
//! device that never reaches a time server keeps writing undated records, which
//! every client already renders.
//!
//! The only FFI is starting the client; reading time is `std::time`.

use esp_idf_sys as sys;
#[cfg(not(feature = "qemu-test"))]
use std::time::{SystemTime, UNIX_EPOCH};

/// The time server. One named constant for the one service (no URL is
/// scattered through the code). `pool.ntp.org` is the NTP project's public
/// round-robin; a deployment that wants its router or an internal server
/// changes this line and nothing else.
const SNTP_SERVER: &core::ffi::CStr = c"pool.ntp.org";

/// 2025-01-01T00:00:00Z. Anything the clock reads below this was never set by
/// a server (the boot value is 1970), so it is reported as "no time".
#[cfg_attr(feature = "qemu-test", allow(dead_code))]
pub const MIN_PLAUSIBLE_EPOCH: u64 = 1_735_689_600;

/// The test image's injected epoch. QEMU's user-mode network reaches no time
/// server, so the scenarios stand in for a sync with `QT time_set`. 0 = none.
#[cfg(feature = "qemu-test")]
static TEST_EPOCH: core::sync::atomic::AtomicU32 = core::sync::atomic::AtomicU32::new(0);

/// Test image only: act as if SNTP had synced to `epoch` (0 un-syncs).
#[cfg(feature = "qemu-test")]
pub fn set_for_test(epoch: u32) {
    TEST_EPOCH.store(epoch, core::sync::atomic::Ordering::Relaxed);
}

/// Seconds since the Unix epoch, or `None` until the clock has been set by a
/// time server. Saturates at `u32::MAX` (year 2106), the width records store.
pub fn now_epoch() -> Option<u32> {
    #[cfg(feature = "qemu-test")]
    {
        let t = TEST_EPOCH.load(core::sync::atomic::Ordering::Relaxed);
        // THE TEST IMAGE'S CLOCK IS `QT time_set` ALONE, never the system
        // clock: a CI host with a network (or an emulated RTC) must not make
        // "no date yet" depend on timing.
        return (t != 0).then_some(t);
    }
    #[cfg(not(feature = "qemu-test"))]
    let secs = SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_secs();
    #[cfg(not(feature = "qemu-test"))]
    {
        if secs < MIN_PLAUSIBLE_EPOCH {
            return None;
        }
        Some(u32::try_from(secs).unwrap_or(u32::MAX))
    }
}

/// Start the SNTP client. Idempotent from the caller's side: `register` runs
/// once at boot, after the link has an address.
#[cfg_attr(feature = "qemu-test", allow(dead_code))]
fn start_sntp() {
    // SAFETY: three IDF calls with no Rust memory crossing the boundary beyond
    // `SNTP_SERVER`, a `'static` C string — lwIP keeps the POINTER rather than
    // a copy, which is exactly why it must be `'static`. All three take the
    // lwIP core lock themselves (IDF 5.x), so any task may call them.
    unsafe {
        sys::esp_sntp_setoperatingmode(sys::esp_sntp_operatingmode_t_ESP_SNTP_OPMODE_POLL);
        sys::esp_sntp_setservername(0, SNTP_SERVER.as_ptr());
        sys::esp_sntp_init();
    }
}

pub fn register(_handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    // The TEST IMAGE does not start the client: a networked CI host would
    // otherwise really sync it partway through a scenario and make every "no
    // date yet" assertion depend on timing. Its clock is `QT time_set` only.
    #[cfg(not(feature = "qemu-test"))]
    start_sntp();
    Ok(())
}
