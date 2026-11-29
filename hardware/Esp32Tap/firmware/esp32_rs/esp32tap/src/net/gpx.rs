//! `POST /api/gpx/upload`: a GPX route becomes an incline program
//! (Pi-parity plan v2, WP-H; the parser is `program_core::gpx`).
//!
//! WP0 CONTRACT STUB: registers nothing yet. `main` already calls
//! [`register`], and `net::http::MAX_URI_HANDLERS` already has room.

use esp_idf_sys as sys;

pub fn register(_handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    Ok(())
}
