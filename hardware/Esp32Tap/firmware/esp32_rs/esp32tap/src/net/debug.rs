//! The debug surface: `/api/emulate`, `/api/proxy`, `/api/log`,
//! `/api/device-log` (Pi-parity plan v2, WP-D).
//!
//! WP0 CONTRACT STUB: registers nothing yet. `main` already calls
//! [`register`], and `net::http::MAX_URI_HANDLERS` already has room for these
//! routes, so WP-D edits only this file (and `net/api.rs`, `log.rs`).

use esp_idf_sys as sys;

pub fn register(_handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    Ok(())
}
