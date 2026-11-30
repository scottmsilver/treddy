//! Field-resilience verbs (WP-I2): the supervisor and the mDNS re-announce.
//!
//! * `QT sup_wedge <coach|ble|httpd>`: the tier stops counting as alive, as
//!   if it had stopped stamping `tasks::supervisor::STALE` ago
//!   (`supervisor::wedge`). The supervisor's decision is then the real one.
//! * `QT got_ip`: post the `IP_EVENT_ETH_GOT_IP` the DHCP client posts on a new
//!   lease, carrying the netif's current address. QEMU's slirp DHCP never
//!   changes the lease, so this is the only way to reach the re-announce.
//! * `QT heap_leave <bytes>` / `QT heap_release`: hold heap as ballast until
//!   only <bytes> are free, so QEMU's ~130 KB can stand in for the ~30 KB
//!   board 1 has after BLE.

use crate::qt;
use esp_idf_sys as sys;

pub fn dispatch(verb: &str, args: &str) -> bool {
    match verb {
        "sup_wedge" => {
            match crate::tasks::supervisor::tier_named(args.trim()) {
                Some(t) => {
                    crate::tasks::supervisor::wedge(t);
                    qt!("QTOK sup_wedge tier={}", args.trim());
                }
                None => qt!("QTERR sup_wedge unknown_tier"),
            }
            true
        }
        #[cfg(feature = "net")]
        "got_ip" => {
            let rc = post_got_ip();
            if rc == sys::ESP_OK {
                qt!("QTOK got_ip rc=0");
            } else {
                qt!("QTERR got_ip rc={}", rc);
            }
            true
        }
        // `QT heap_leave <bytes>`: take heap as ballast, 1 KB at a time (the
        // heap is fragmented; one large block would not fit), until no more
        // than <bytes> are free (it answers with what it reached, which the
        // caller checks). `QT heap_release` gives it all back.
        "heap_leave" => {
            let want: u32 = args.trim().parse().unwrap_or(u32::MAX);
            let mut held = crate::context::lock(&BALLAST);
            loop {
                // SAFETY: an argument-free IDF accessor returning an integer.
                let free = unsafe { sys::esp_get_free_heap_size() };
                if free <= want.saturating_add(1024) {
                    break;
                }
                let mut v: Vec<u8> = Vec::new();
                if v.try_reserve_exact(1024).is_err() || held.try_reserve(1).is_err() {
                    break;
                }
                v.resize(1024, 0xA5);
                held.push(v);
            }
            // SAFETY: as above.
            let free = unsafe { sys::esp_get_free_heap_size() };
            qt!("QTOK heap_leave held={} free={}", held.len() * 1024, free);
            true
        }
        "heap_release" => {
            let mut held = crate::context::lock(&BALLAST);
            let n = held.len() * 1024;
            *held = Vec::new();
            qt!("QTOK heap_release freed={}", n);
            true
        }
        _ => false,
    }
}

/// `QT heap_leave`'s ballast. Test image only.
static BALLAST: std::sync::Mutex<Vec<Vec<u8>>> = std::sync::Mutex::new(Vec::new());

#[cfg(feature = "net")]
fn post_got_ip() -> sys::esp_err_t {
    let netif = crate::net::netif();
    if netif.is_null() {
        return sys::ESP_ERR_INVALID_STATE;
    }
    // SAFETY: `ev` is a bindgen POD (a pointer, three u32 addresses, a bool)
    // for which all-zero is valid; every field a handler reads is set. `netif`
    // is the live IDF-owned handle, `ip_info` is written by the callee on
    // ESP_OK, and `esp_event_post` COPIES `size_of` bytes of `ev` into its
    // queue before returning, so the stack value need not outlive the call.
    // `IP_EVENT` is an immutable base-name pointer read by value.
    unsafe {
        let mut ev: sys::ip_event_got_ip_t = core::mem::zeroed();
        ev.esp_netif = netif;
        let rc = sys::esp_netif_get_ip_info(netif, &mut ev.ip_info);
        if rc != sys::ESP_OK {
            return rc;
        }
        sys::esp_event_post(
            sys::IP_EVENT,
            sys::ip_event_t_IP_EVENT_ETH_GOT_IP as i32,
            &ev as *const sys::ip_event_got_ip_t as *const core::ffi::c_void,
            core::mem::size_of::<sys::ip_event_got_ip_t>(),
            crate::tasks::ms_to_ticks(1000),
        )
    }
}
