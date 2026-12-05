//! Field-resilience verbs (WP-I2): the supervisor, DHCP lease events, and heap probes.
//!
//! * `QT sup_wedge <ble|httpd>`: the tier stops counting as alive, as
//!   if it had stopped stamping `tasks::supervisor::STALE` ago
//!   (`supervisor::wedge`). The supervisor's decision is then the real one.
//! * `QT got_ip [a.b.c.d]`: post the `IP_EVENT_ETH_GOT_IP` the DHCP client posts
//!   on a new lease, carrying either the netif's current address or the given
//!   IPv4 override. `QT lost_ip` posts `IP_EVENT_ETH_LOST_IP`.
//! * `QT heap_leave <bytes>` / `QT heap_release`: hold heap as ballast until
//!   only <bytes> are free, so QEMU's ~130 KB can stand in for the ~30 KB
//!   board 1 has after BLE. `QT heap_block <bytes>` holds one contiguous
//!   block with it; `QT heap_watch start|stop` reports the lowest free heap
//!   in between (bead rjlb).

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
            let override_ip = parse_ipv4(args.trim());
            if !args.trim().is_empty() && override_ip.is_none() {
                qt!("QTERR got_ip bad_ip");
                return true;
            }
            let rc = post_got_ip(override_ip);
            if rc == sys::ESP_OK {
                qt!("QTOK got_ip rc=0");
            } else {
                qt!("QTERR got_ip rc={}", rc);
            }
            true
        }
        #[cfg(feature = "net")]
        "lost_ip" => {
            let rc = post_lost_ip();
            if rc == sys::ESP_OK {
                qt!("QTOK lost_ip rc=0");
            } else {
                qt!("QTERR lost_ip rc={}", rc);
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
            let dma = sys::MALLOC_CAP_DMA | sys::MALLOC_CAP_INTERNAL;
            // SAFETY: argument-free / integer-argument IDF accessors returning
            // integers by value. DMA-capable is reported apart: RTC fast RAM is
            // INTERNAL|8BIT heap but not DMA-capable, and a TLS record's AES
            // needs one DMA-capable block (dn53).
            #[rustfmt::skip]
            let (free, dma_free, dma_largest) = unsafe { (sys::esp_get_free_heap_size(), sys::heap_caps_get_free_size(dma), sys::heap_caps_get_largest_free_block(dma)) };
            qt!(
                "QTOK heap_leave held={} free={} dma_free={} dma_largest={}",
                held.len() * 1024,
                free,
                dma_free,
                dma_largest
            );
            true
        }
        // `QT heap_block <bytes>`: ONE contiguous block, held with the ballast
        // (bead rjlb). It stands in for what the coach's HTTPS call to Google
        // holds while a reply streams in (a 16 KB record buffer), which the
        // plain-HTTP stub a scenario points the coach at cannot make it hold.
        "heap_block" => {
            let want: usize = args.trim().parse().unwrap_or(0);
            let mut held = crate::context::lock(&BALLAST);
            let mut v: Vec<u8> = Vec::new();
            if want == 0 || v.try_reserve_exact(want).is_err() || held.try_reserve(1).is_err() {
                qt!("QTERR heap_block no_block={}", want);
            } else {
                v.resize(want, 0xA5);
                held.push(v);
                // SAFETY: an argument-free IDF accessor returning an integer.
                let free = unsafe { sys::esp_get_free_heap_size() };
                qt!("QTOK heap_block held={} free={}", want, free);
            }
            true
        }
        // `QT heap_watch start` / `QT heap_watch stop`: the lowest free heap
        // between the two, from IDF's local-minimum monitor, so a scenario
        // can state the margin a burst left rather than the free heap after it.
        "heap_watch" => {
            match args.trim() {
                "start" => {
                    // SAFETY: argument-free IDF calls returning integers.
                    let rc = unsafe { sys::heap_caps_monitor_local_minimum_free_size_start() };
                    qt!("QTOK heap_watch started rc={}", rc);
                }
                "stop" => {
                    // SAFETY: as above; the minimum is read before the monitor stops.
                    let (low, rc) = unsafe {
                        (
                            sys::esp_get_minimum_free_heap_size(),
                            sys::heap_caps_monitor_local_minimum_free_size_stop(),
                        )
                    };
                    qt!("QTOK heap_watch lowest={} rc={}", low, rc);
                }
                _ => qt!("QTERR heap_watch usage=start|stop"),
            }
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
fn parse_ipv4(text: &str) -> Option<[u8; 4]> {
    let mut parts = text.split('.');
    let a: u8 = parts.next()?.parse().ok()?;
    let b: u8 = parts.next()?.parse().ok()?;
    let c: u8 = parts.next()?.parse().ok()?;
    let d: u8 = parts.next()?.parse().ok()?;
    if parts.next().is_some() {
        return None;
    }
    Some([a, b, c, d])
}

#[cfg(feature = "net")]
fn post_got_ip(override_ip: Option<[u8; 4]>) -> sys::esp_err_t {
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
        if let Some(octets) = override_ip {
            ev.ip_info.ip.addr = u32::from_le_bytes(octets);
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

#[cfg(feature = "net")]
fn post_lost_ip() -> sys::esp_err_t {
    let ticks = crate::tasks::ms_to_ticks(1000);
    // SAFETY: `IP_EVENT` is an immutable IDF base-name pointer read by value;
    // `IP_EVENT_ETH_LOST_IP` carries no event payload (null pointer, 0 bytes).
    #[rustfmt::skip]
    let rc = unsafe { sys::esp_event_post(sys::IP_EVENT, sys::ip_event_t_IP_EVENT_ETH_LOST_IP as i32, core::ptr::null(), 0, ticks) };
    rc
}
