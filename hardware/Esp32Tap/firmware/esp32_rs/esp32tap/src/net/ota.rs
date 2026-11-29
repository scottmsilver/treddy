//! Over-the-air update: `POST /api/ota` and the boot confirmation that keeps
//! a good image (Pi-parity plan v2, WP-I1).
//!
//! WP0 CONTRACT STUB: registers nothing and confirms nothing. `main` already
//! calls both, and `net::http::MAX_URI_HANDLERS` already has room.

use esp_idf_sys as sys;

pub fn register(_handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    Ok(())
}

/// Mark the running image valid once the device has come up far enough to be
/// trusted (WP-I1 decides how far). A no-op today: the partition table has no
/// OTA slots yet, so there is no rollback to cancel.
pub fn confirm_boot() {}
