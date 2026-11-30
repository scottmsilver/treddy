//! EVERY core-0 task this firmware spawns (PLAN's normative WDT matrix).
//!
//! | Task           | Core | Prio | Stack | WDT                       | Cadence | Source              |
//! |----------------|------|------|-------|---------------------------|---------|---------------------|
//! | serial_engine  | 0    | 10   | 8192  | subscribe, ABORT on fail  | 5 ms    | tasks/serial_engine |
//! | emulate_cycle  | 0    | 9    | 6144  | subscribe, ABORT on fail  | 100 ms  | tasks/emulate_cycle |
//! | interval_exec  | 0    | 5    | 16384 | subscribe, ABORT on fail  | 1 s     | tasks/interval_executor |
//! | session        | 0    | 4    | 12288 | subscribe, ABORT on fail  | 1 s     | net/session (feature `net`) |
//! | shim_task      | 0    | 4    | 14336 | subscribe, ABORT on fail  | 100 ms  | qemu_test/shim_task (feature `qemu-test`, NEVER flashed) |
//! | coach          | 0    | 3    | 12288 | EXEMPT, argued below      | idle    | net/coach (feature `net`) |
//! | ble            | 0    | 3    | 4096  | EXEMPT, argued below      | 1 s     | ble (feature `ble`) |
//! | supervisor     | 0    | 4    | 4096  | EXEMPT, argued below      | 1 s     | tasks/supervisor (feature `net`) |
//!
//! THE TABLE IS THE ONLY SOURCE OF THESE NUMBERS, and it is CHECKED.
//! `tools/check_wdt_chain.py` reads every `spawn_pinned` call site in `main.rs`
//! — resolving `STACK_BYTES`/`PRIORITY` constants where they are used — and
//! fails the build if a priority or stack disagrees with its row, if a spawned
//! task has no row, or if a row claims `subscribe` while the task does not (or
//! claims EXEMPT while it does). The last two rows used to live only in prose,
//! where nothing could contradict them. The `Core` column is true by
//! construction rather than by lookup: `spawn_pinned` is the sole spawn path in
//! the firmware and hard-codes `pin_to_core: Core0`, and the gate asserts both
//! of those facts — FreeRTOS enforces the ladder it is GIVEN, and cannot know
//! the ladder was written down differently.
//!
//! THE COACH TIER IS EXEMPT FROM THE WATCHDOG, for a reason that is one step
//! stronger than the radio's. `net::coach::run` (core 0, prio 3, stack 12288,
//! feature `net`) BLOCKS ON A NETWORK CALL — a Gemini round trip takes seconds
//! and its duration is a remote server's choice — and a 2 s task watchdog whose
//! remedy is a panic cannot coexist with that: the first slow answer would
//! reboot the device and DROP THE RELAY MID-RUN. It is bounded by its own
//! budgets instead (`HTTP_TIMEOUT_MS` per socket operation, `TURN_BUDGET` over
//! the whole turn), and a turn that overruns is abandoned and reported.
//!
//! What that costs, stated plainly: the watchdog does not catch a wedged coach
//! task, whose symptom is `POST /api/chat` answering 429 ("still working on
//! the last one"). The SUPERVISOR does (`tasks/supervisor.rs`): a coach that
//! has not polled its mailbox for 180 s restarts the device, but only once the
//! belt is idle and the controller is in Proxy. The belt, the console, the HTTPS
//! server and `/ws` are all unaffected — the coach task holds NO LOCK ANY
//! OTHER TASK CAN ACQUIRE across its network call, and touches the belt only
//! through `control::command`.
//!
//! That wording is deliberate and was wrong before. This file used to say
//! "holds no lock", which `net::coach.rs:86` explicitly denies: `turn_impl`
//! takes the coach's own `WORK` mutex and holds it across the round trip. The
//! effect is harmless — `WORK` is the coach's request buffer, scanner and
//! history ring, private to that module, so nothing else can name it or wait
//! on it — but this matrix is the normative document somebody consults when
//! deciding whether a task is safe unsupervised, and it must not assert
//! something the implementation file denies in the same repository.
//!
//! THE BLE TIER IS EXEMPT TOO, AND THAT IS A DECISION RATHER THAN A
//! HOLE. `ble::run` (prio 3 — the lowest in the system) deliberately does NOT
//! subscribe to the task watchdog. The watchdog's action here is
//! `panic -> silent reboot`, and a reboot DROPS THE RELAY MID-RUN. Trading a
//! working treadmill for a stalled radio is the wrong trade every time:
//! Bluetooth is a convenience, the belt is the point.
//! `tools/check_wdt_chain.py` discovers supervised tasks by their
//! `wdt::subscribe_current_task()` call and holds that set against the `WDT`
//! column above, so an exempt task still carries a row and its exemption is
//! asserted rather than assumed. The argument lives here so the reasoning is
//! findable, and so the next person does not "fix" it.
//!
//! What that costs, stated plainly: the watchdog does not catch a wedged
//! NimBLE host, whose symptom is Bluetooth going quiet; the belt, the console,
//! the HTTPS server and `/ws` are all unaffected, because nothing above them
//! waits on the radio (see the spawn ordering in `main`). The supervisor
//! restarts the device once the radio's 1 s tick has been missing for 180 s,
//! under the same idle-belt rule as the coach.
//!
//! THE SUPERVISOR IS EXEMPT TOO, because its only action is a reboot and its
//! one rule is "never with the belt moving". Subscribing it would add a reboot
//! path (a starved supervisor panicking) that skips that rule. The argument is
//! in `tasks/supervisor.rs`.
//!
//! THE SESSION RECORDER IS IN THE MATRIX EVEN THOUGH IT LIVES IN `net`. It was
//! absent from this table for a whole slice while being a fourth
//! WDT-supervised task — and the only one that touches flash, which is the
//! slowest thing this firmware does on purpose. A matrix that does not name
//! every supervised task is not a matrix; `tools/check_wdt_chain.py` now
//! DISCOVERS the subscribers instead of hard-coding three of them, and fails if
//! the set drifts from this table.
//!
//! A stall in any of them panics -> silent reboot -> GPIO21 Hi-Z -> R23
//! pull-down -> relay released. The hardware completes the guarantee; there is
//! deliberately no software "WDT handler".
//!
//! ONE THING OUTSIDE THIS MATRIX CARRIES SAFETY WEIGHT: the RELAY_PULSE
//! toggler (`hal/pulse.rs`) runs as a callback in the IDF esp_timer task
//! (priority 22, created by IDF, not by `spawn_pinned`, not WDT-subscribed).
//! It needs no supervision of its own because it can only emit an edge under a
//! permission the serial engine renewed in the last 20 ms: if the serial
//! engine stalls the pulses stop, and if the esp_timer task stalls the pulses
//! stop. Either way Q3 opens and K1 releases, in hardware, without waiting for
//! the 2 s WDT.

// COMPILER-ENFORCED unsafe containment for this module and every module
// below it. `forbid` (unlike the crate root's `deny`) CANNOT be lifted by an
// inner `#[allow(unsafe_code)]` — that is a hard error, not a warning — so
// this is a guarantee rather than a convention. Added 2026-07-28 after a
// reviewer disproved the "deny contains it" claim by counterexample.
#![forbid(unsafe_code)]


pub mod burst_buffer;
pub mod emulate_cycle;
pub mod interval_executor;
pub mod serial_engine;
// WP0 contract stub (Pi-parity plan v2, H10): liveness stamps, WP-I2.
pub mod supervisor;

/// FreeRTOS tick guard.
///
/// `vTaskDelay(0)` is a busy spin, so if `CONFIG_FREERTOS_HZ` were low enough
/// that `pdMS_TO_TICKS(5)` truncated to 0, the prio-10 core-0 serial task
/// would starve `app_main` (the other supervised tasks never get created) and
/// the core-0 idle task — a 2 s task-WDT panic, silent reboot, forever.
///
/// PARITY, NOT IMPROVEMENT: this is exactly the guarantee the C++
/// `static_assert` already gives. Rust adds nothing here, and the FreeRTOS
/// tick misconfiguration remains one of the three C++ defects Rust does NOT
/// catch on its own.
pub const _: () = assert!(esp_idf_sys::configTICK_RATE_HZ == 1000);

/// Milliseconds -> ticks. Valid only because of the assertion above.
pub const fn ms_to_ticks(ms: u32) -> u32 {
    ms * (esp_idf_sys::configTICK_RATE_HZ / 1000)
}

pub const SERIAL_LOOP_MS: u32 = 5;
pub const EMULATE_BURST_GAP_MS: u32 = 100;
pub const EXECUTOR_TICK_MS: u32 = 1000;

const _: () = assert!(ms_to_ticks(SERIAL_LOOP_MS) > 0);
const _: () = assert!(ms_to_ticks(EMULATE_BURST_GAP_MS) > 0);

pub fn delay_ms(ms: u32) {
    std::thread::sleep(std::time::Duration::from_millis(ms as u64));
}
