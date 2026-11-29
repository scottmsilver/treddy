//! `GET /api/backup` and `POST /api/restore`: the device's records out and back
//! in (Pi-parity plan v2, WP-I1; the export walk is `net::store::export_all`).
//!
//! WP0 CONTRACT STUB: registers nothing yet. `main` already calls
//! [`register`], and `net::http::MAX_URI_HANDLERS` already has room.

use esp_idf_sys as sys;

pub fn register(_handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    Ok(())
}
