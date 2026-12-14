//! Shared NVS boundary (`esp32tap` namespace).
//!
//! Extracted from `net::tls` so BLE-only builds (`feature = "ble"` without
//! `feature = "net"`) can initialise NVS at boot and persist the chosen
//! heart-rate strap (`ble::strap`), auth flags, and NimBLE store without
//! depending on the networking stack.
//!
//! One `unsafe` per C call, each with the invariant it depends on.
//!
//! # Key registry (NVS keys are capped at 15 characters)
//!
//! EVERY USER OF [`open_rw`] SHARES THIS ONE NAMESPACE (`esp32tap`), so a key
//! name is a global and a collision silently overwrites another tier's data.
//! Add a row BEFORE using a new key:
//!
//! | Key          | Owner                  | Holds                          |
//! |--------------|------------------------|--------------------------------|
//! | `tls_cert`   | `net::tls`             | device certificate (PEM)       |
//! | `tls_key`    | `net::tls`             | device private key (PEM)       |
//! | `profile`    | `net::profile`         | the local user profile         |
//! | `coach_key`  | retired (`net::coach`) | purged on boot (offboarded)    |
//! | `coach_url`  | retired (`net::coach`) | purged on boot (offboarded)    |
//! | `hrm_strap`  | `ble::strap` (WP-G)    | the chosen HR strap (9 B)      |
//! | `ota_token`  | `net::ota` (WP-I1)     | NOT HERE: separate `otatok`    |
//! | `time_*`     | `net::time` (WP-E)     | reserved: wall-clock state     |

use esp_idf_sys as sys;

const NVS_NAMESPACE: &core::ffi::CStr = c"esp32tap";

/// Initialise the default NVS partition, erasing and retrying if the partition
/// has no free pages or carries a newer NVS format version.
pub(crate) fn init() -> sys::esp_err_t {
    // SAFETY: no arguments; idempotent IDF init returning esp_err_t.
    let rc = unsafe { sys::nvs_flash_init() };
    if rc == sys::ESP_ERR_NVS_NO_FREE_PAGES || rc == sys::ESP_ERR_NVS_NEW_VERSION_FOUND {
        // A partition written by another firmware generation, or one that ran
        // out of pages. Erasing costs us stored preferences and is strictly
        // better than running with no NVS at all.
        // SAFETY: no arguments; erases the default `nvs` partition.
        unsafe { sys::nvs_flash_erase() };
        // SAFETY: as above.
        return unsafe { sys::nvs_flash_init() };
    }
    rc
}

pub(crate) fn open_rw(out: &mut sys::nvs_handle_t) -> sys::esp_err_t {
    // SAFETY: the namespace is a `'static` NUL-terminated literal read for the
    // call; `out` is a live exclusive borrow written once on success.
    unsafe {
        sys::nvs_open(
            NVS_NAMESPACE.as_ptr(),
            sys::nvs_open_mode_t_NVS_READWRITE,
            out,
        )
    }
}

/// Read one blob into `buf`, returning the byte count actually read.
pub(crate) fn read(h: sys::nvs_handle_t, key: &core::ffi::CStr, buf: &mut [u8]) -> Option<usize> {
    let mut len = buf.len();
    // SAFETY: `h` is a live handle; `key` is a `'static` literal; `buf` is a
    // live exclusive borrow and `len` tells the callee its exact capacity, so
    // the write is bounded by the slice. `len` is updated to the real size.
    let rc = unsafe {
        sys::nvs_get_blob(
            h,
            key.as_ptr(),
            buf.as_mut_ptr() as *mut core::ffi::c_void,
            &mut len,
        )
    };
    if rc == sys::ESP_OK {
        Some(len)
    } else {
        None
    }
}

pub(crate) fn write(h: sys::nvs_handle_t, key: &core::ffi::CStr, data: &[u8]) -> sys::esp_err_t {
    // SAFETY: `h` is live; `key` is a `'static` literal; `data` is a live
    // shared borrow read for exactly `data.len()` bytes.
    unsafe {
        sys::nvs_set_blob(
            h,
            key.as_ptr(),
            data.as_ptr() as *const core::ffi::c_void,
            data.len(),
        )
    }
}

#[cfg_attr(not(feature = "net"), allow(dead_code))]
pub(crate) fn erase(h: sys::nvs_handle_t, key: &core::ffi::CStr) -> sys::esp_err_t {
    // SAFETY: `h` is a live handle and `key` is a NUL-terminated CStr read for the call.
    unsafe { sys::nvs_erase_key(h, key.as_ptr()) }
}

pub(crate) fn commit(h: sys::nvs_handle_t) -> sys::esp_err_t {
    // SAFETY: `h` is a live handle.
    unsafe { sys::nvs_commit(h) }
}

pub(crate) fn close(h: sys::nvs_handle_t) {
    // SAFETY: `h` is a live handle and is never used again after this.
    unsafe { sys::nvs_close(h) }
}
