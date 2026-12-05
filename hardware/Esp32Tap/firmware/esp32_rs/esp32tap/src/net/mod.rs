//! Slice 1 — network foundation.
//!
//! Brings up the link and waits for DHCP. The QEMU image (`qemu-test`) uses
//! the emulated `openeth` NIC (`-nic user,model=open_eth,...`); the hardware
//! image joins Wi-Fi as a station through `components/wifi_sta`, which is why
//! link bring-up is behind [`bring_up`] rather than inlined into `main`.
//!
//! WHY RAW `esp-idf-sys` AND NOT `esp-idf-svc`: esp-idf-svc would take the
//! target graph from 41 to 61 crates (serde, chrono, embedded-svc and their
//! tails) to provide wrappers over exactly the calls below. The firmware
//! already owns a documented `unsafe` boundary in `hal/`, so this module
//! follows that pattern.
//!
//! UNSAFE DISCIPLINE: every FFI call gets its own one-expression `unsafe`
//! block with the invariant it relies on. Struct setup stays in safe code, so
//! the audited surface is the FFI boundary itself and nothing more.
//!
//! IDF DEFAULTS ARE REPLICATED, NOT GUESSED. `ETH_*_DEFAULT_CONFIG` and
//! `ESP_NETIF_DEFAULT_ETH` are C macros and do not survive bindgen, so their
//! expansions are transcribed with the IDF v5.5 source line they came from. If
//! IDF changes a default, that citation is what to re-check.

pub mod api;
pub mod coach;
pub mod heap;
pub mod hrm;
pub mod profile;
pub mod records;
pub mod session;
pub mod store;
pub mod tls;
pub mod http;
pub mod program;
pub mod ws;
// WP0 contract stubs (Pi-parity plan v2, H2): each owned by one Wave-1
// package, each registering nothing until that package fills it in.
pub mod backup;
pub mod debug;
pub mod gpx;
pub mod ota;
pub mod time;

use esp_idf_sys as sys;

pub type NetResult = Result<(), sys::esp_err_t>;

pub(crate) fn check(err: sys::esp_err_t) -> NetResult {
    if err == sys::ESP_OK {
        Ok(())
    } else {
        Err(err)
    }
}

/// Each wrapper below is one IDF C call. Arguments are plain values or
/// pointers to caller-owned stack structs the callee only reads for the
/// duration of the call; none retain Rust memory. They run once, on one task,
/// before any socket use — guaranteed by `bring_up` being called once from
/// `main` before the network task starts.
#[cfg(feature = "qemu-test")]
fn netif_init() -> sys::esp_err_t {
    // SAFETY: no arguments; idempotent IDF init, returns esp_err_t.
    unsafe { sys::esp_netif_init() }
}
#[cfg(feature = "qemu-test")]
fn event_loop_create() -> sys::esp_err_t {
    // SAFETY: no arguments; returns ESP_ERR_INVALID_STATE if already created,
    // which the caller treats as success.
    unsafe { sys::esp_event_loop_create_default() }
}
#[cfg(feature = "qemu-test")]
fn netif_new(cfg: &sys::esp_netif_config_t) -> *mut sys::esp_netif_t {
    // SAFETY: `cfg` is a live borrow for the call; IDF copies what it needs.
    // The returned netif is owned by IDF and only ever passed back to it.
    unsafe { sys::esp_netif_new(cfg) }
}
#[cfg(feature = "qemu-test")]
fn mac_new_openeth(cfg: &sys::eth_mac_config_t) -> *mut sys::esp_eth_mac_t {
    // SAFETY: `cfg` is a live borrow, read-only for the call; the returned MAC
    // is owned by IDF and handed straight to esp_eth_driver_install.
    unsafe { sys::esp_eth_mac_new_openeth(cfg) }
}
#[cfg(feature = "qemu-test")]
fn phy_new_dp83848(cfg: &sys::eth_phy_config_t) -> *mut sys::esp_eth_phy_t {
    // SAFETY: as above — live read-only borrow, IDF-owned return value.
    unsafe { sys::esp_eth_phy_new_dp83848(cfg) }
}
#[cfg(feature = "qemu-test")]
fn driver_install(
    cfg: &sys::esp_eth_config_t,
    out: &mut sys::esp_eth_handle_t,
) -> sys::esp_err_t {
    // SAFETY: `cfg` is read for the call; `out` is a live exclusive borrow the
    // callee writes exactly once on success.
    unsafe { sys::esp_eth_driver_install(cfg, out) }
}
#[cfg(feature = "qemu-test")]
fn attach_glue(netif: *mut sys::esp_netif_t, h: sys::esp_eth_handle_t) -> sys::esp_err_t {
    // SAFETY: both handles are IDF-owned and still live (the driver was
    // installed above and is never stopped here). The glue allocated by
    // esp_eth_new_netif_glue is adopted by the netif.
    // The glue is an opaque driver handle to esp_netif_attach, which takes
    // it as `*mut c_void`; the cast is the C API's own convention.
    unsafe {
        sys::esp_netif_attach(netif, sys::esp_eth_new_netif_glue(h).cast())
    }
}
#[cfg(feature = "qemu-test")]
fn eth_start(h: sys::esp_eth_handle_t) -> sys::esp_err_t {
    // SAFETY: `h` is the live handle from driver_install.
    unsafe { sys::esp_eth_start(h) }
}
#[cfg(feature = "qemu-test")]
fn zeroed<T>() -> T {
    // SAFETY: every config struct used here is a bindgen POD of integers and
    // pointers, for which all-zero is a valid (and IDF-conventional) initial
    // value; each field the driver requires is then set explicitly.
    unsafe { core::mem::zeroed() }
}

/// Bring up the link and start DHCP.
///
/// Call exactly once, before any socket work. Returns as soon as the driver is
/// started; use [`wait_for_ip`] to block until an address is bound.
///
/// The hardware image joins the Wi-Fi network provisioned in NVS (namespace
/// `net`, keys `ssid`/`pass`); `ESP_ERR_NVS_NOT_FOUND` means none has been.
#[cfg(not(feature = "qemu-test"))]
pub fn bring_up() -> NetResult {
    // SAFETY: no arguments. The callee reads NVS (initialised in main before
    // this runs) and starts the IDF Wi-Fi driver, which owns everything it
    // allocates; no Rust memory crosses the boundary.
    check(unsafe { sys::wifi_sta::esp32tap_wifi_start() })
}

/// The QEMU image: the emulated `openeth` NIC.
#[cfg(feature = "qemu-test")]
pub fn bring_up() -> NetResult {
    check(netif_init())?;
    // Already-created is benign: another component may own the default loop.
    let ev = event_loop_create();
    if ev != sys::ESP_OK && ev != sys::ESP_ERR_INVALID_STATE {
        return Err(ev);
    }

    // ESP_NETIF_DEFAULT_ETH() — esp_netif_defaults.h:142.
    let netif_cfg = sys::esp_netif_config_t {
        base: core::ptr::addr_of!(sys::_g_esp_netif_inherent_eth_config),
        driver: core::ptr::null_mut(),
        // SAFETY: reading an immutable static exported by IDF.
        stack: unsafe { sys::_g_esp_netif_netstack_default_eth },
    };
    let netif = netif_new(&netif_cfg);
    if netif.is_null() {
        return Err(sys::ESP_FAIL);
    }

    // ETH_MAC_DEFAULT_CONFIG() — esp_eth_mac.h:407.
    let mut mac_cfg: sys::eth_mac_config_t = zeroed();
    mac_cfg.sw_reset_timeout_ms = 100;
    mac_cfg.rx_task_stack_size = 4096;
    mac_cfg.rx_task_prio = 15;
    mac_cfg.flags = 0;

    // ETH_PHY_DEFAULT_CONFIG() — esp_eth_phy.h:289, with the openeth override
    // the IDF reference itself applies (eth_connect.c:149): autonegotiation
    // must not wait 4 s on an emulated link.
    let mut phy_cfg: sys::eth_phy_config_t = zeroed();
    phy_cfg.phy_addr = sys::ESP_ETH_PHY_ADDR_AUTO;
    phy_cfg.reset_timeout_ms = 100;
    phy_cfg.autonego_timeout_ms = 100;
    phy_cfg.reset_gpio_num = -1; // no reset line on the emulated NIC
    phy_cfg.hw_reset_assert_time_us = 0;
    phy_cfg.post_hw_reset_delay_ms = 0;

    let mac = mac_new_openeth(&mac_cfg);
    if mac.is_null() {
        return Err(sys::ESP_FAIL);
    }
    // openeth is paired with the dp83848 PHY driver — eth_connect.c:151.
    let phy = phy_new_dp83848(&phy_cfg);
    if phy.is_null() {
        return Err(sys::ESP_FAIL);
    }

    // ETH_DEFAULT_CONFIG(mac, phy) — esp_eth_driver.h:190.
    let mut eth_cfg: sys::esp_eth_config_t = zeroed();
    eth_cfg.mac = mac;
    eth_cfg.phy = phy;
    eth_cfg.check_link_period_ms = 2000;

    let mut handle: sys::esp_eth_handle_t = core::ptr::null_mut();
    check(driver_install(&eth_cfg, &mut handle))?;
    check(attach_glue(netif, handle))?;
    check(eth_start(handle))
}

/// The ifkey of the image's one netif: `ETH_DEF` is what
/// `ESP_NETIF_DEFAULT_ETH` assigns, `WIFI_STA_DEF` what
/// `esp_netif_create_default_wifi_sta` does.
#[cfg(feature = "qemu-test")]
const IFKEY: &core::ffi::CStr = c"ETH_DEF";
#[cfg(not(feature = "qemu-test"))]
const IFKEY: &core::ffi::CStr = c"WIFI_STA_DEF";

/// The link's netif, or null if it does not exist yet.
///
/// Looking the handle up by key rather than threading the pointer out of
/// [`bring_up`] keeps the netif owned by IDF end to end.
pub(crate) fn netif() -> *mut sys::esp_netif_t {
    // SAFETY: the key is a `'static` NUL-terminated literal read for the call;
    // the returned handle is owned by IDF and only ever passed back to it.
    unsafe { sys::esp_netif_get_handle_from_ifkey(IFKEY.as_ptr()) }
}

/// Current IPv4 address of the link's netif, or 0 if none is bound.
pub fn ipv4() -> u32 {
    let netif = netif();
    if netif.is_null() {
        return 0;
    }
    // SAFETY: `netif` is a live IDF-owned handle; `ip_info` is fully written by
    // the callee on ESP_OK and is not read otherwise.
    unsafe {
        let mut ip: sys::esp_netif_ip_info_t = core::mem::zeroed();
        if sys::esp_netif_get_ip_info(netif, &mut ip) == sys::ESP_OK {
            ip.ip.addr
        } else {
            0
        }
    }
}

/// Block until the link's netif has an IPv4 address, or the deadline passes.
///
/// Polls rather than subscribing to the event loop: this runs once at startup,
/// the poll is cheap, and it keeps the module free of static event handlers
/// whose lifetimes would outlive any Rust borrow.
pub fn wait_for_ip(timeout_ms: u32) -> Result<u32, sys::esp_err_t> {
    let mut waited = 0u32;
    loop {
        let addr = ipv4();
        if addr != 0 {
            return Ok(addr);
        }
        if waited >= timeout_ms {
            return Err(sys::ESP_ERR_TIMEOUT);
        }
        // tasks::delay_ms is a real-time sleep. The FreeRTOS tick delay this
        // replaced divided by 10, assuming a 100 Hz tick at 1000 Hz, so the
        // 15 s startup wait was 1.5 s: enough for QEMU's DHCP, not for Wi-Fi.
        crate::tasks::delay_ms(100);
        waited += 100;
    }
}

/// Subscribe to IDF `IP_EVENT` changes so the passive BLE Scan Response beacon
/// tracks DHCP lease acquisitions, IP changes, and IP loss without mDNS.
pub fn watch_ip_events() -> NetResult {
    // SAFETY: `IP_EVENT` is an immutable IDF base-name pointer read by value;
    // `on_ip_event` is a `'static` callback taking a null context pointer, so no
    // Rust borrow outlives this call.
    #[rustfmt::skip]
    let rc = unsafe { sys::esp_event_handler_register(sys::IP_EVENT, sys::ESP_EVENT_ANY_ID, Some(on_ip_event), core::ptr::null_mut()) };
    check(rc)
}

/// SAFETY: invoked by the IDF default event loop with the null arg registered
/// above; `data` points to `ip_event_got_ip_t` when `id` is a `*_GOT_IP` event
/// and is read synchronously without being retained.
#[rustfmt::skip]
unsafe extern "C" fn on_ip_event(_arg: *mut core::ffi::c_void, _base: sys::esp_event_base_t, id: i32, data: *mut core::ffi::c_void) {
    let is_got = id == sys::ip_event_t_IP_EVENT_STA_GOT_IP as i32 || id == sys::ip_event_t_IP_EVENT_ETH_GOT_IP as i32;
    let addr = if is_got && !data.is_null() { Some((*(data as *const sys::ip_event_got_ip_t)).ip_info.ip.addr) } else { None };
    handle_ip_event(id, addr);
}

fn handle_ip_event(id: i32, event_addr: Option<u32>) {
    if id == sys::ip_event_t_IP_EVENT_STA_GOT_IP as i32
        || id == sys::ip_event_t_IP_EVENT_ETH_GOT_IP as i32
    {
        let addr = event_addr.unwrap_or_else(ipv4);
        #[cfg(feature = "ble")]
        crate::ble::ftms::set_endpoint(addr.to_le_bytes(), http::port(), true);
        let _ = addr;
        crate::log::write_line(
            crate::log::LEVEL_INFO,
            "discovery: BLE beacon endpoint updated on new lease",
        );
    } else if id == sys::ip_event_t_IP_EVENT_STA_LOST_IP as i32
        || id == sys::ip_event_t_IP_EVENT_ETH_LOST_IP as i32
    {
        #[cfg(feature = "ble")]
        crate::ble::ftms::clear_endpoint();
        crate::log::write_line(
            crate::log::LEVEL_INFO,
            "discovery: BLE beacon endpoint cleared on lost IP",
        );
    }
}
