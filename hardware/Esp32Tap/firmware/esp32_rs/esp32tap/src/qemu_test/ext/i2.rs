//! Field-resilience verbs (WP-I2): the supervisor and the mDNS re-announce.
//!
//! * `QT sup_wedge <coach|ble|httpd>`: the tier stops counting as alive, as
//!   if it had stopped stamping `tasks::supervisor::STALE` ago
//!   (`supervisor::wedge`). The supervisor's decision is then the real one.
//! * `QT got_ip`: post the `IP_EVENT_ETH_GOT_IP` the DHCP client posts on a new
//!   lease, carrying the netif's current address. QEMU's slirp DHCP never
//!   changes the lease, so this is the only way to reach the re-announce.
//! * `QT heap_hold <bytes>`: hold that much heap as ballast (`0` releases it),
//!   so QEMU's ~130 KB can stand in for the ~30 KB board 1 has after BLE.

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
        "heap_hold" => {
            let want: usize = args.trim().parse().unwrap_or(0);
            let mut held = crate::context::lock(&BALLAST);
            *held = Vec::new();
            let mut v: Vec<u8> = Vec::new();
            if want > 0 && v.try_reserve_exact(want).is_err() {
                qt!("QTERR heap_hold no_memory");
                return true;
            }
            // Touched, so it is really taken rather than lazily reserved.
            v.resize(want, 0xA5);
            *held = v;
            qt!("QTOK heap_hold held={}", held.len());
            true
        }
        _ => false,
    }
}

/// `QT heap_hold`'s ballast. Test image only.
static BALLAST: std::sync::Mutex<Vec<u8>> = std::sync::Mutex::new(Vec::new());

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
