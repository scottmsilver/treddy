//! The chosen heart-rate strap, kept across power cycles (Pi-parity gap #30).
//!
//! The Pi persists the user's pick to `hrm_config.json` and reconnects to it
//! on boot. This is the same, in the shared `esp32tap` NVS namespace, under
//! the key `hrm_strap` (registered in the `net::tls` key table, plan H15).
//!
//! WRITTEN ONLY WHEN THE USER CHOOSES. [`persist`] is called from
//! `central::note_command` for `select` and `forget` and from nowhere else: a
//! strap the central auto-picked (the "exactly one in the room" rule) is
//! RAM-only, so a neighbour's strap is never written to flash on the user's
//! behalf, and an ordinary connect, disconnect or scan costs no flash erase.
//! Re-selecting what flash already holds writes nothing.
//!
//! The record is `ble_core::peer::Addr::{to_record, from_record}`: versioned,
//! 9 bytes, total over garbage. "Forget" is a record too (present = 0), so no
//! erase API is needed, and an unreadable or unknown-version record is treated
//! as "no strap" rather than guessed at.
//!
//! NVS failures are LOGGED and cost persistence only: heart rate is advisory
//! and nothing here is on the belt path. No FFI (the NVS wrappers are
//! `net::tls`'s), so `forbid(unsafe_code)` holds.

#![forbid(unsafe_code)]

use crate::hr;
use ble_core::peer::Addr;

/// Load the persisted strap into `hr` at boot. Idempotent; a missing,
/// unreadable or unknown-version record leaves "no strap".
pub fn load() {
    #[cfg(feature = "net")]
    {
        use crate::net::tls::{nvs_close, nvs_open_rw, nvs_read};
        use esp_idf_sys as sys;
        let mut h: sys::nvs_handle_t = 0;
        if nvs_open_rw(&mut h) != sys::ESP_OK {
            return;
        }
        let mut buf = [0u8; ble_core::peer::STRAP_RECORD_LEN + 1];
        let n = nvs_read(h, KEY, &mut buf);
        nvs_close(h);
        if let Some(addr) = n.and_then(|n| Addr::from_record(&buf[..n])) {
            hr::with(|s| {
                s.saved = addr;
                s.persisted = Some(addr);
            });
            if addr.present {
                crate::logi!("ble: remembered heart-rate strap loaded from NVS");
            }
        }
    }
}

/// Persist the user's choice (`Addr::NONE` = forget). A no-op when flash
/// already holds it.
pub fn persist(addr: Addr) {
    if hr::with(|s| s.persisted == Some(addr)) {
        return;
    }
    #[cfg(feature = "net")]
    {
        use crate::net::tls::{nvs_close, nvs_commit, nvs_open_rw, nvs_write};
        use esp_idf_sys as sys;
        let mut h: sys::nvs_handle_t = 0;
        let rc = nvs_open_rw(&mut h);
        if rc != sys::ESP_OK {
            crate::logw!("ble: strap not persisted (nvs open {})", rc);
            return;
        }
        let mut rc = nvs_write(h, KEY, &addr.to_record());
        if rc == sys::ESP_OK {
            rc = nvs_commit(h);
        }
        nvs_close(h);
        if rc != sys::ESP_OK {
            // A failed write may have left either value in flash, so what it
            // holds is UNKNOWN: the next choice must write, whatever it is.
            hr::with(|s| s.persisted = None);
            crate::logw!("ble: strap not persisted (nvs write {})", rc);
            return;
        }
        hr::with(|s| s.persisted = Some(addr));
        crate::logi!("ble: heart-rate strap choice persisted");
    }
}

#[cfg(feature = "net")]
const KEY: &core::ffi::CStr = c"hrm_strap";
