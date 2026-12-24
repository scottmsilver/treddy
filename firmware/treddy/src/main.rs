//! Treddy firmware entry point — Rust safety core (phase 1).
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
//!
//! ## Module map
//!
//! - `context`: static `FirmwareContext`, `Guarded` state, `MotorWriter`, and
//!   lock-order / two-clock helpers (`program` -> `guarded`).
//! - `control`: the single path to the belt (lease reuse, `AppDeadman`,
//!   Treddy/FTMS arbitration, `treddy_takeover`, and unified Stop).
//! - `tasks`: core-0 FreeRTOS tasks (`serial_engine`, `emulate_cycle`,
//!   `interval_executor`, `supervisor`, `burst_buffer`) and normative WDT matrix.
//! - `session_runtime`: RAM-only 1 Hz session metrics and `LastCompletedRun` latch.
//! - `bus` & `hr`: passive lock-free motor telemetry (`ObsCell`) and HR state.
//! - `ble` *(feature `ble`)*: NimBLE host lifecycle, Treddy GATT, FTMS
//!   peripheral, HRM central + NVS strap persistence, and `ota_worker`.
//! - `hal` & `pins`: reviewed ESP-IDF FFI (level-before-direction GPIO,
//!   inverted UART1/UART2, 1 kHz `RELAY_PULSE` timer, WDT, clock, NVS) and
//!   checked Rev E pin map.
//! - `log` & `logring`: `ESP_LOG` wrapper plus 3.5 KB text ring & 2 KB binary
//!   flight recorder.
//! - `qemu_test` *(feature `qemu-test`, never flashed)*: scripted safety IO
//!   and UART0 `QT` behavioral-harness shim.

#![deny(unsafe_code)]

#[cfg(feature = "ble")]
#[allow(unsafe_code)] // NimBLE FFI only — see ble/mod.rs.
mod ble;
// Bus observation.
mod bus;
mod context;
mod control;
#[allow(unsafe_code)] // THE ONLY unsafe in the firmware — see hal/mod.rs.
mod hal;
mod hr;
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

    // (5) There is no network tier.

    // (6) Behavioral-harness shim. The banner makes a test image
    // unmistakable: scripted safety IO, motor tap on UART0.
    #[cfg(feature = "qemu-test")]
    {
        logw!("esp32tap QEMU-TEST build (never flash to hardware)");
        spawn_pinned(c"qemu_test", 14336, 4, qemu_test::run);
    }

    logi!("treddy phase-1 safety core started (Proxy)");

    // NVS backs the BLE tier (remembered HR strap, NimBLE store). Initialised
    // AFTER the safety banner and the supervised tasks, so a flash problem can
    // never delay the belt reaching its safe state.
    #[cfg(feature = "ble")]
    let _ = hal::nvs::init();

    // The field supervisor: restarts the device when the radio (`ble::run` or
    // `ble_hs`) has wedged, and only with the belt idle and the controller in
    // Proxy. NOT WDT-supervised; see tasks/supervisor.rs.
    #[cfg(feature = "ble")]
    spawn_pinned(
        c"supervisor",
        tasks::supervisor::STACK_BYTES,
        tasks::supervisor::PRIORITY,
        tasks::supervisor::run,
    );

    // Lightweight RAM-only session metrics & LastCompletedRun latch.
    #[cfg(feature = "ble")]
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

    // (7) The radio. DEAD LAST, and that ordering is the whole safe-degradation
    // argument in one line: the belt is already controllable before NimBLE is
    // asked to exist. Nothing above this point waits on anything below it, so a
    // controller that is absent (QEMU), broken, or simply slow to come up
    // costs a log line and nothing else.
    //
    // Spawned rather than called: `nimble_port_init` runs on the spawned task,
    // so even a HANG inside it leaves `main` free to return and every other
    // task running.
    #[cfg(feature = "ble")]
    spawn_pinned(c"ble", ble::STACK_BYTES, ble::PRIORITY, ble::run);

    // app_main returns into the IDF main task, which then idles. The
    // supervised tasks own the machine from here.
}
