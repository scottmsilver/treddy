//! Wall-clock time for records (Pi-parity plan v2, WP-E).
//!
//! WP0 CONTRACT STUB: registers nothing yet. No FFI, compiler-enforced like
//! `bus.rs`: if WP-E needs SNTP it reaches it through a module already on the
//! unsafe allowlist, or takes this file off `FORBID_MODULES` deliberately.

#![forbid(unsafe_code)]

use esp_idf_sys as sys;

pub fn register(_handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    Ok(())
}
