//! Esp32Tap firmware entry point — Rust safety core (phase 1).
//!
//! Boot order (PLAN normative-safe):
//!   1. Safety IO init — RELAY_CMD/TX_ENABLE driven LOW first (LEVEL before
//!      DIRECTION), feedback/TREAD_OK inputs configured with no internal
//!      pulls. The controller is constructed in PROXY with `Feedback::Unknown`
//!      — boot feedback is UNKNOWN until the first real GPIO sample, never
//!      assumed bypass.
//!   2. UARTs configured inverted 9600 8N1.
//!   3. Task WDT is system-initialised (`CONFIG_ESP_TASK_WDT_INIT=y`, 2 s,
//!      panic) before `app_main` runs.
//!   4. Three supervised core-0 tasks created; each subscribes itself to the
//!      task WDT and aborts if the subscribe fails.
//!
//! A stall in any supervised task panics -> silent reboot -> GPIO21 Hi-Z ->
//! R23 pull-down -> relay released. The hardware completes the guarantee;
//! there is deliberately no software "WDT handler".

#![deny(unsafe_code)]

#[cfg(feature = "ble")]
#[allow(unsafe_code)] // NimBLE FFI only — see ble/mod.rs.
mod ble;
// WP0 contract stub (Pi-parity plan v2, H4): bus observation, WP-C.
mod bus;
mod context;
mod control;
#[allow(unsafe_code)] // THE ONLY unsafe in the firmware — see hal/mod.rs.
mod hal;
mod hr;
#[cfg(feature = "net")]
#[allow(unsafe_code)] // esp_netif/esp_eth FFI only — see net/mod.rs.
mod net;
#[allow(unsafe_code)] // esp_log_write FFI only.
mod log;
mod pins;
#[cfg(feature = "qemu-test")]
#[allow(unsafe_code)] // UART0 RX drain + esp_rom_printf FFI only.
mod qemu_test;
mod session_runtime;
mod tasks;

use context::{lock, FirmwareContext};
use esp_idf_hal::cpu::Core;
use esp_idf_hal::task::thread::ThreadSpawnConfiguration;
use crate::hal::ConsoleMotorUart;
use safety_core::hal::SafetyIo;
use safety_core::safety::controller::SafeMode;

/// Static, not on the main-task stack: `FirmwareContext` embeds multi-KB parse
/// buffers and a 256-slot audit ring (PLAN's QEMU-validated stack constraint).
static CTX: FirmwareContext = FirmwareContext::new();

/// Spawn one pinned core-0 task.
///
/// `ThreadSpawnConfiguration` is GLOBAL-then-spawn, so every spawn must happen
/// single-threaded, in order, from `main`. They cannot be reordered or
/// parallelised without the configuration racing.
///
/// WHETHER A TASK IS WDT-SUPERVISED IS THE TASK'S OWN DECISION, taken in its
/// body by calling `wdt::subscribe_current_task()`. Every task spawned here
/// except the BLE tier does; `tools/check_wdt_chain.py` DISCOVERS the set from
/// those calls and holds it against the normative matrix in `tasks/mod.rs`.
/// The radio's exemption is argued at `ble::run`: the watchdog's remedy is a
/// reboot, and a reboot drops the relay mid-run — which is the wrong trade for
/// a stalled convenience feature.
fn spawn_pinned(
    name: &'static core::ffi::CStr,
    stack: usize,
    prio: u8,
    body: fn(&'static FirmwareContext) -> !,
) {
    ThreadSpawnConfiguration {
        name: Some(name),
        stack_size: stack,
        priority: prio,
        pin_to_core: Some(Core::Core0),
        ..Default::default()
    }
    .set()
    .expect("thread spawn configuration");

    std::thread::Builder::new()
        .stack_size(stack)
        .spawn(move || body(&CTX))
        .expect("spawn supervised task");
}

fn halt(msg: &str) -> ! {
    loge!("{msg}");
    loop {
        tasks::delay_ms(1000);
    }
}

fn main() {
    esp_idf_sys::link_patches();

    // (1) Safety outputs low before anything else.
    {
        let mut g = lock(&CTX.guarded);
        if !g.io.init() {
            drop(g);
            // Outputs are pulled down in hardware; refuse to start the engine
            // on a half-configured board.
            halt("safety IO init failed — halting in Proxy");
        }
    }
    // (1b) Relay liveness pulses: pin low, tick running, budget empty. No
    // edge is emitted until the supervised serial engine starts refilling it.
    if !hal::pulse::init() {
        halt("relay pulse timer init failed — halting in Proxy");
    }


    // (2) Inverted UARTs.
    {
        let mut g = lock(&CTX.guarded);
        let mut uarts_ok = g.console_uart.init();
        uarts_ok = g.motor_tap.init() && uarts_ok;
        if !uarts_ok {
            drop(g);
            halt("UART init failed — halting in Proxy");
        }
    }
    // The writer ADOPTS the already-initialised UART1 rather than
    // re-installing its driver (see `adopt_initialised`).
    {
        let mut w = lock(&CTX.writer);
        w.uart = ConsoleMotorUart::adopt_initialised();
    }

    // (3) Seed the controller with a first REAL feedback/permission sample,
    // then emit the boot-state audit line qemu_smoke.sh asserts.
    {
        let mut g = lock(&CTX.guarded);
        let now = CTX.clock.now();
        let tread = g.io.tread_ok();
        g.controller.set_tread_ok(tread, now);
        let (nc, no) = (g.io.k1_nc_high(), g.io.k1_no_high());
        g.controller.observe_relay_feedback(nc, no, now);
        g.apply_outputs();

        // EXACT STRING — qemu_smoke.sh greps this as a substring. Under QEMU's
        // stub GPIOs (all inputs read 0) the default build boots BOTH_CLOSED
        // and therefore fault=1, while still being
        // "mode=PROXY relay=released tx_enable=0" — which is what the
        // assertion checks. Do NOT "fix" the production boot to fault=0 under
        // QEMU; the correct behaviour on a real board is a real BYPASS sample.
        logi!(
            "boot state: mode={} relay={} tx_enable={} fault={}",
            if g.controller.mode() == SafeMode::Proxy {
                "PROXY"
            } else {
                "NOT_PROXY"
            },
            if g.controller.relay_cmd().get() {
                "energized"
            } else {
                "released"
            },
            g.controller.tx_enable().get() as u32,
            g.controller.fault_latched() as u32
        );
    }

    // (4) Supervised tasks — all pinned to core 0.
    spawn_pinned(c"serial_engine", 8192, 10, tasks::serial_engine::run);
    spawn_pinned(c"emulate_cycle", 6144, 9, tasks::emulate_cycle::run);
    spawn_pinned(c"interval_exec", 16384, 5, tasks::interval_executor::run);

    // (5) Network/application tier — out of scope for this port; absent.

    // (6) Behavioral-harness shim. The banner makes a test image
    // unmistakable: scripted safety IO, motor tap on UART0.
    #[cfg(feature = "qemu-test")]
    {
        logw!("esp32tap QEMU-TEST build (never flash to hardware)");
        spawn_pinned(c"qemu_test", 14336, 4, qemu_test::run);
    }

    logi!("esp32tap phase-1 safety core started (Proxy)");

    // Slice 1: network foundation. AFTER the safety banner and after the
    // supervised tasks exist, so a link failure can never delay the belt
    // reaching its safe state — the treadmill must be controllable from the
    // physical console whether or not any network ever comes up.
    // Whether the radio was already started while the network was still
    // waiting for an address (see the lease loop below).
    #[cfg(feature = "ble")]
    #[allow(unused_mut)]
    let mut ble_started = false;

    // NVS is required by both the network tier (TLS identity, profile) and
    // the BLE tier (remembered HR strap, NimBLE store). Initialised before
    // either tier spawns so BLE-only builds work without `feature = "net"`.
    #[cfg(feature = "net")]
    net::heap::mark("safety tasks");
    #[cfg(any(feature = "net", feature = "ble"))]
    let _ = hal::nvs::init();

    // The field supervisor: restarts the device when the radio (`ble::run` or
    // `ble_hs`) or httpd has wedged, and only with the belt idle and the
    // controller in Proxy. NOT WDT-supervised; see tasks/supervisor.rs.
    #[cfg(any(feature = "net", feature = "ble"))]
    spawn_pinned(
        c"supervisor",
        tasks::supervisor::STACK_BYTES,
        tasks::supervisor::PRIORITY,
        tasks::supervisor::run,
    );

    // BLE-only lightweight RAM-only session metrics & LastCompletedRun latch.
    #[cfg(all(feature = "ble", not(feature = "net")))]
    spawn_pinned(
        c"session_runtime",
        session_runtime::STACK_BYTES,
        session_runtime::PRIORITY,
        session_runtime::run,
    );

    // Dedicated BLE OTA worker (prio 2, strictly below `ble::run` prio 3,
    // WDT-exempt). Handles K_ota HMAC, 4 KB-window paced flash writes, and
    // async-safe `confirm_boot()` off `ble_hs`.
    #[cfg(feature = "ble")]
    spawn_pinned(
        c"ota_worker",
        ble::ota_ble::STACK_BYTES,
        ble::ota_ble::PRIORITY,
        ble::ota_ble::run,
    );

    #[cfg(feature = "net")]
    {
        #[allow(unused_mut, unused_variables)]
        let mut waited = false;
        // The persistence tier comes up BEFORE the link, and independently of
        // it: a run must be recorded whether or not a network ever appears.
        net::profile::load();
        net::coach::purge_legacy_nvs();
        if net::store::mount_once() {
            logi!(
                "store: mounted, {} bytes to mount",
                net::store::Stores::mount_cost_bytes()
            );
        } else {
            logw!("store: no usable storage partition — nothing will persist");
        }
        net::heap::mark("nvs and storage");
        // Lower priority than the interval executor: it must never delay a
        // tick, and a 4 KB sector erase is the slowest thing this firmware
        // does on purpose.
        //
        // 12288 BYTES, MEASURED RATHER THAN CHOSEN. At 6144 this task
        // overflowed and rebooted the device ("A stack overflow in task
        // session has been detected"), which drops the relay mid-run. The
        // frame is dominated by ONE read-modify-write of a stored entry:
        // decoding it materialises a `Program` (a `[Interval; 24]` array,
        // ~900 B) and the `Entry` around it, and the value passes through
        // several temporaries on its way out of the store. Level-1 interrupts
        // also run on the interrupted task's stack, so the headroom above that
        // is reserved, not spare.
        spawn_pinned(c"session", net::session::STACK_BYTES, 4, net::session::run);
        net::heap::mark("network tasks");

        match net::bring_up() {
            Ok(()) => {
                net::heap::mark("link driver");
                // WAIT AS LONG AS IT TAKES. This used to give up after 15 s
                // and stay headless until the next power cycle, so a slow
                // DHCP server (Rev E board 1 met one that kept offering an
                // address another host held) made the device unreachable for
                // the whole run. The radio does not depend on the network:
                // past the first 15 s it starts below, as it would have, and
                // this task goes on waiting for the lease.
                let addr = loop {
                    match net::wait_for_ip(15_000) {
                        Ok(addr) => break addr,
                        Err(e) => {
                            #[cfg(feature = "ble")]
                            if !ble_started {
                                ble_started = true;
                                spawn_pinned(c"ble", ble::STACK_BYTES, ble::PRIORITY, ble::run);
                            }
                            if !waited {
                                logi!("net: no DHCP lease yet (err {}), still waiting", e);
                                waited = true;
                            }
                        }
                    }
                };
                {
                    let o = addr.to_le_bytes();
                    logi!("net: link up, ip {}.{}.{}.{}", o[0], o[1], o[2], o[3]);
                    net::heap::mark("dhcp");
                    // The identity comes FIRST and the server does not start
                    // without it: there is no plaintext fallback, because the
                    // advertised record says `scheme=https` and a client that
                    // trusted it would be wrong.
                    match net::tls::identity() {
                        Ok((id, origin)) => {
                            logi!(
                                "tls: identity {} ({} byte cert)",
                                match origin {
                                    net::tls::Origin::Nvs => "loaded from NVS",
                                    net::tls::Origin::Generated => "generated this boot",
                                },
                                id.cert().len()
                            );
                            net::heap::mark("tls identity");
                            match net::http::start(id) {
                                Ok(h) => {
                                    // Published BEFORE the routes: `/ws` is
                                    // registered inside `http::start`, so a
                                    // client can connect the moment it
                                    // returns, and a socket the pusher does
                                    // not know about is a screen that never
                                    // updates.
                                    net::ws::set_server(h);
                                    match net::api::register(h) {
                                        Ok(()) => logi!("api routes registered"),
                                        Err(e) => logi!("net: api register failed ({})", e),
                                    }
                                    // The program endpoints are what let a
                                    // workout be put on the device. They are
                                    // registered separately so a failure here
                                    // is distinguishable in the log from a
                                    // control-path failure.
                                    match net::program::register(h) {
                                        Ok(()) => logi!("program routes registered"),
                                        Err(e) => logi!("net: program register failed ({})", e),
                                    }
                                    // The persistence tier. Registered even if
                                    // the store failed to mount: the list
                                    // endpoints answer with an empty array in
                                    // that case, which the app handles, and a
                                    // missing route would look like a much
                                    // older firmware.
                                    match net::records::register(h) {
                                        Ok(()) => logi!("record routes registered"),
                                        Err(e) => logi!("net: record register failed ({})", e),
                                    }
                                    match net::profile::register(h) {
                                        Ok(()) => logi!("profile routes registered"),
                                        Err(e) => logi!("net: profile register failed ({})", e),
                                    }
                                    // The heart-rate routes. Registered
                                    // WHETHER OR NOT this build has a radio:
                                    // the app calls all four, and a device
                                    // without Bluetooth must answer
                                    // "not connected" rather than 404, which
                                    // to a client looks like much older
                                    // firmware. Same contract as the Pi with
                                    // hrm-daemon stopped.
                                    match net::hrm::register(h) {
                                        Ok(()) => logi!("hrm routes registered"),
                                        Err(e) => logi!("net: hrm register failed ({})", e),
                                    }
                                    // The coach routes. Registered whether or
                                    // not a key is configured, for the same
                                    // reason the HRM routes are registered
                                    // without a radio: the app calls them, and
                                    // a 404 reads as much older firmware where
                                    // an honest "not set up yet" reads as the
                                    // truth.
                                    match net::coach::register(h) {
                                        Ok(()) => logi!("coach routes registered"),
                                        Err(e) => logi!("net: coach register failed ({})", e),
                                    }
                                    // The Pi-parity tiers (plan v2, WP0 hook
                                    // H3). Each module registers nothing until
                                    // its package fills it in; the calls and
                                    // the table room exist now so no package
                                    // has to edit this block.
                                    match net::session::register(h) {
                                        Ok(()) => logi!("session routes registered"),
                                        Err(e) => logi!("net: session register failed ({})", e),
                                    }
                                    match net::debug::register(h) {
                                        Ok(()) => logi!("debug routes registered"),
                                        Err(e) => logi!("net: debug register failed ({})", e),
                                    }
                                    match net::gpx::register(h) {
                                        Ok(()) => logi!("gpx routes registered"),
                                        Err(e) => logi!("net: gpx register failed ({})", e),
                                    }
                                    match net::time::register(h) {
                                        Ok(()) => logi!("time routes registered"),
                                        Err(e) => logi!("net: time register failed ({})", e),
                                    }
                                    match net::backup::register(h) {
                                        Ok(()) => logi!("backup routes registered"),
                                        Err(e) => logi!("net: backup register failed ({})", e),
                                    }
                                    match net::ota::register(h) {
                                        Ok(()) => logi!("ota routes registered"),
                                        Err(e) => logi!("net: ota register failed ({})", e),
                                    }
                                    // After the LAST registration: how full the
                                    // route table is (test_route_table.py).
                                    net::http::log_route_table();
                                    net::heap::mark("https server");
                                    // EXACT STRING: the net scenarios wait on
                                    // this before issuing their first request.
                                    logi!("https server up on :{}", net::http::port());
                                    // OTA boot confirmation (WP-I1 decides the
                                    // exact point). A no-op today.
                                    net::ota::confirm_boot();
                                    // Advertised LAST, and only once HTTPS is
                                    // actually listening: subscribe to IP
                                    // events FIRST so no lease change/loss
                                    // during TLS/HTTP startup can be missed,
                                    // then snapshot the live IPv4 into the
                                    // BLE Scan Response beacon.
                                    let watch_res = net::watch_ip_events();
                                    let current = net::ipv4();
                                    let co = current.to_le_bytes();
                                    #[cfg(feature = "ble")]
                                    ble::ftms::set_endpoint(
                                        co,
                                        net::http::port(),
                                        true,
                                    );
                                    match watch_res {
                                        Ok(()) => logi!(
                                            "discovery: BLE beacon active for {}.{}.{}.{}:{}",
                                            co[0],
                                            co[1],
                                            co[2],
                                            co[3],
                                            net::http::port()
                                        ),
                                        Err(e) => logi!("discovery: IP event watch failed (err {})", e),
                                    }
                                    net::heap::mark("discovery");
                                }
                                Err(e) => logi!("net: https start failed (err {})", e),
                            }
                        }
                        Err(e) => logi!("net: tls identity failed (err {}) — no server", e),
                    }
                }
            }
            Err(e) => logi!("net: bring-up failed (err {}) — continuing headless", e),
        }
    }

    // (7) The radio. DEAD LAST, and that ordering is the whole safe-degradation
    // argument in one line: the belt is already controllable, the server is
    // already answering, and `/ws` is already pushing before NimBLE is asked
    // to exist. Nothing above this point waits on anything below it, so a
    // controller that is absent (QEMU), broken, or simply slow to come up
    // costs a log line and nothing else.
    //
    // Spawned rather than called: `nimble_port_init` runs on the spawned task,
    // so even a HANG inside it leaves `main` free to return and every other
    // task running.
    #[cfg(feature = "ble")]
    if !ble_started {
        spawn_pinned(c"ble", ble::STACK_BYTES, ble::PRIORITY, ble::run);
    }

    // app_main returns into the IDF main task, which then idles. The
    // supervised tasks own the machine from here.
}
