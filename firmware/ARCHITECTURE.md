# Treddy Firmware Architecture (Ex-Post-Facto Design Document)

> **Scope:** This document describes how the current Rust firmware in `firmware/` is architected and why it is built the way it is. For build commands and operator runbooks, see [`README.md`](README.md). For normative safety deadlines, hardware-contact gates, and bench requirements, see [`PLAN.md`](PLAN.md).

---

## 1. System Overview & Physical Context

The Treddy board (ESP32-S3-WROOM-1-N8, Rev E) sits electrically inline between the stock console and motor controller of a Precor 9.31 treadmill. Both directions on the treadmill's serial bus carry the same plain-text `[key:value]` protocol at 9600 baud 8N1 with **inverted RS-485 polarity** (idle LOW).

```mermaid
flowchart LR
    subgraph Treadmill["Precor 9.31 Hardware"]
        Console["Stock Console<br/>(Pin 6 TX)"]
        Motor["Motor Controller<br/>(Pin 6 RX / Pin 3 TX)"]
        SafetyKey["Physical Safety Key<br/>(Always Authoritative)"]
    end

    subgraph Board["Treddy Board (Rev E / ESP32-S3)"]
        K1["K1 Relay<br/>NC: Console -> Motor<br/>NO: ESP_TX -> Motor"]
        SafetyHW["3-Factor Coil Gate<br/>TREAD_OK ∧ RELAY_CMD ∧ RELAY_PULSE"]
        UART1["UART1 (Inverted)<br/>CONS_RX (IO18) / ESP_TX (IO17)"]
        UART2["UART2 (Inverted)<br/>PIN3_RX (IO16)"]
        Radio["BLE Radio (NimBLE)<br/>Core 1"]
    end

    subgraph Clients["Bluetooth Peers"]
        App["Android Tablet App<br/>(Direct BLE or Pi Wi-Fi Bridge)"]
        FTMS["Zwift / Watches<br/>(FTMS Peripheral)"]
        Strap["HR Chest Strap<br/>(HRM Central)"]
    end

    Console -->|"NC Copper Bridge (Proxy)"| K1
    K1 -->|"Motor Pin 6"| Motor
    Console -.->|"Passive Tap"| UART1
    UART1 -->|"NO Path (Emulate)<br/>gated by TX_ENABLE"| K1
    Motor -.->|"Passive Tap (Pin 3)"| UART2
    SafetyHW --> K1
    SafetyKey -.->|"Drops TREAD_OK"| SafetyHW

    Radio <-->|"Treddy GATT + OTA"| App
    Radio <-->|"FTMS (0x1826)"| FTMS
    Radio <-->|"HRS (0x180D)"| Strap
```

### Foundational Design Principles

1. **Proxy is copper.** In `Proxy` mode, K1 is de-energized and its normally-closed (NC) contacts wire the stock console straight to the motor controller with zero firmware latency or dependency. Reset, brownout, panic, task-WDT trip, or power loss all return the board to Proxy in hardware.
2. **BLE-only.** Every client reaches the board over Bluetooth—either directly (Android tablet, Zwift/watches, HR chest strap) or through `firmware/tools/ble_wifi_bridge.py` on a nearby Raspberry Pi. Wi-Fi coexistence, TLS, and HTTP are compiled out and enforced absent by build gates (`check_sdkconfig.py --ble-only` and `no-wifi`).
3. **RAM-only runtime.** Workouts, live session metrics, and the last completed run live strictly in RAM. At runtime the firmware writes flash only for OTA updates and when the user selects/forgets a Bluetooth heart-rate strap (`hrm_strap` in NVS).
4. **One path to the belt.** Every motion request—whether from the companion app (Treddy GATT), an FTMS peer (Zwift/watch), or the on-device interval executor—passes through a single arbitration module (`treddy/src/control.rs`) into `SafetyController`.
5. **Pure logic separated from hardware.** Safety decisions, workout execution, and BLE wire framing live in three `no_std`, zero-allocation, `#![forbid(unsafe_code)]` crates that run on the host in seconds.

---

## 2. Crate Topology, Layering & Unsafe Containment

The firmware is structured as **four independent Cargo crates** (deliberately not a virtual workspace, so host crates do not inherit `build-std` Xtensa targets) plus one local C component:

```mermaid
flowchart TD
    subgraph Pure["Pure Host-Testable Crates (no_std, no alloc, forbid(unsafe_code))"]
        SC["safety_core<br/>Zero deps • SafetyController, KV codec,<br/>EmulationCycle, PulseBudget, ObsCell, ParseBuf"]
        PC["program_core<br/>ProgramState, Plan, Metrics, 1 Hz cadence"]
        BC["ble_core<br/>Treddy GATT, FTMS, HRS wire codecs,<br/>OTA crypto (SHA-256 / HMAC / CRC-32)"]
        PC --> SC
        BC --> SC
    end

    subgraph Device["ESP32-S3 Binary Crate (treddy/)"]
        Control["control.rs + context.rs + tasks/<br/>bus.rs + hr.rs + session_runtime.rs + logring.rs<br/>(forbid(unsafe_code))"]
        BLE["ble/{mod,treddy,ftms,central,strap,ota_ble}.rs<br/>(NimBLE FFI, feature = 'ble')"]
        HAL["hal/{gpio,uart,pulse,clock,delay,wdt,nvs}.rs + log.rs<br/>(Reviewed ESP-IDF FFI)"]
        QT["qemu_test/<br/>(Scripted IO & UART0 mux, feature = 'qemu-test')"]
    end

    FP["components/flash_pace (C)<br/>--wrap=esp_partition_erase_range"]

    Control --> SC
    Control --> PC
    Control --> BC
    BLE --> Control
    BLE --> BC
    Control --> HAL
    Control -.-> QT
    HAL --> FP
```

### Dependency Discipline

- **`esp-idf-hal` 0.46.2 + `esp-idf-sys` 0.37.2** on pinned **ESP-IDF v5.5.4** (Rust 1.90 Xtensa toolchain).
- **`esp-idf-svc` is excluded** because it lags a generation behind `0.46`/`0.37` and pulls in `serde` and `embedded-svc`. NVS, NimBLE, OTA, timers, and WDT are called directly through `esp-idf-sys` with zero-init-then-assign C struct discipline.
- **No remote/managed IDF components.** Only the local `components/flash_pace` C component is linked.

### Unsafe Containment Model

Containment is split between **compiler enforcement** and a **mandatory build gate**:

- **Compiler-enforced (`#![forbid(unsafe_code)]`):** `safety_core`, `program_core`, `ble_core`, and within `treddy/src/`: `tasks/`, `context.rs`, `control.rs`, `pins.rs`, `bus.rs`, `hr.rs`, `session_runtime.rs`, and `logring.rs`. `forbid` cannot be overridden by an inner `#[allow]`.
- **Gate-enforced (`#![deny(unsafe_code)]` + `tools/check_unsafe_budget.py`):** `main.rs` grants `#[allow(unsafe_code)]` only to `hal`, `log`, `ble`, and `qemu_test`. Because `deny` alone can be lifted locally, `check_unsafe_budget.py` runs before every build to assert:
  1. `#![forbid(unsafe_code)]` is still present on all pure crates.
  2. Only allowlisted files contain `unsafe` blocks or `allow(unsafe_code)`.
  3. Every `unsafe` block carries a `// SAFETY:` justification comment.
  4. Total production `unsafe` lines stay within the exact checked budget.

### Build Products

| Output Dir | Cargo Features | Purpose |
|---|---|---|
| `build/` | *(none)* | Default safety-controller image (no BLE radio, no `libbt`). |
| `build_hw/` | `ble` | Hardware image: full BLE stack (Treddy GATT, FTMS, HRM, BLE OTA), verified `no-wifi`. |
| `build_hw_proxy/` | `ble,proxy-only` | First-contact hardware image: `hal/gpio.rs` holds `RELAY_CMD`/`TX_ENABLE` low and `hal/pulse.rs` never starts the pulse timer (verified absent in ELF). |
| `build_qemu_test/` | `qemu-test,ble` | Emulator verification image with scripted safety IO and UART0 `QT` command mux. Refused by OTA on non-test builds; prints `never flash to hardware`. |

---

## 3. Concurrency, Core Pinning & Locking Discipline

ESP-IDF's default puts Bluetooth on Core 0. Treddy overrides this via `sdkconfig.defaults` (`CONFIG_BT_NIMBLE_PINNED_TO_CORE=1`, BT controller on Core 1) so radio traffic does not contend with the safety loop on Core 0. FreeRTOS tick rate is statically asserted to `1000 Hz` (`tasks/mod.rs`) so `delay_ms(5)` never truncates to `vTaskDelay(0)`.

### Task Matrix

All application tasks are spawned sequentially from `main()` via `spawn_pinned()` (pinned to Core 0). `tools/check_wdt_chain.py` parses `main.rs` and every `wdt::subscribe_current_task()` call to verify that the code matches the normative table in `treddy/src/tasks/mod.rs`:

| Task | Core | Priority | Stack | Cadence | Task WDT (2 s, PANIC) | Role |
|---|---|---|---|---|---|---|
| `esp_timer` *(IDF)* | 0 | 22 | IDF | 500 µs | Not subscribed | Runs `hal::pulse::on_tick` for 1 kHz `RELAY_PULSE` (fails safe: stops pulsing if stalled). |
| `ble_hs` *(IDF/NimBLE)* | 1 | 21 | IDF | Event | Exempt | NimBLE host task; stamps `BLE_HOST_ALIVE_S` every 1 s for `supervisor`. |
| `serial_engine` | 0 | 10 | 8192 B | 5 ms (200 µs in transfer) | **Subscribed** (abort on fail) | Reads safety GPIOs & UARTs, runs `SafetyController::tick`, renews `RELAY_PULSE`, runs sub-ms feedback window. |
| `emulate_cycle` | 0 | 9 | 6144 B | 100 ms | **Subscribed** (abort on fail) | Synthesizes 14-key 5-burst console frames and exit zero frame; owns `MotorWriter` TX. |
| `interval_exec` | 0 | 5 | 16384 B | 1 s (500 ms WDT slices) | **Subscribed** (abort on fail) | Advances `ProgramState` on a 1.000 Hz monotonic grid; enforces `AppDeadman` and sticky inhibit. |
| `session_runtime` *(ble)* | 0 | 4 | 4096 B | 1 s (+50 ms phase) | **Subscribed** (abort on fail) | Integrates RAM-only distance/vert/calories and latches `LastCompletedRun`. |
| `supervisor` *(ble)* | 0 | 4 | 4096 B | 1 s | **Exempt** | Reboots a wedged radio (`ble` or `ble_hs` silent >180 s) only after 10 s idle in Proxy. |
| `qemu_test` *(qemu-test)* | 0 | 4 | 14336 B | 100 ms | **Subscribed** (abort on fail) | Drives scripted safety IO and `QT` verbs over UART0 (never flashed). |
| `ble` *(ble)* | 0 | 3 | 4096 B | 1 s | **Exempt** | Brings up NimBLE (guarded by eFuse MAC), pushes 1 Hz FTMS/Treddy notifications, drains bulk JSON, renews FTMS lease. |
| `ota_worker` *(ble)* | 0 | 2 | 6144 B | Event (Condvar) | **Exempt** | Offloads HMAC/SHA-256/CRC-32, paced flash writes, and post-advertising `confirm_boot_now()` off `ble_hs`. |

**Why `ble`, `supervisor`, and `ota_worker` are WDT-exempt:** The task WDT is configured with `CONFIG_ESP_TASK_WDT_PANIC=y` and `CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT=y`, so any WDT trip reboots the SoC and drops K1 mid-run. Trading a running treadmill for a stalled Bluetooth stack or OTA worker is the wrong trade; `supervisor` recovers wedged radios safely when the belt is idle in Proxy instead.

### Memory & Stack Placement

The entire shared state lives in `static CTX: FirmwareContext` (`treddy/src/main.rs`), never on the main or task stacks. In particular, `Guarded` embeds the two 4 KB `ParseBuf`s, the 512 B `scratch_raw` staging buffer, and the 32-element `scratch_pairs` array (~4.1 KB). Moving those off `serial_engine`'s stack shrank its stack frame from 4,880 B to 144 B, preserving headroom for level-1 ISRs.

### Lock Hierarchy & Non-Blocking Seams

To prevent deadlock and keep the 5 ms serial loop unblocked:

1. **Mandatory lock order:**
   `OTA_STATE` → `WINDOW_BUF` → `CTX.program` → `CTX.guarded`
   - `serial_engine` and `emulate_cycle` **never** take `CTX.program`.
   - Callers that need both (`interval_exec`, Treddy/FTMS handlers, `supervisor`, `ota_worker`) always take `program` first, then `guarded`.
2. **Separate `CTX.writer` mutex:** `uart_wait_tx_done` blocks ~25–50 ms at 9600 baud. `emulate_cycle` builds a burst into a stack `BurstBuffer` while holding `guarded`, releases `guarded`, and only then takes `writer` to transmit.
3. **Lock-free motor observation (`bus.rs` / `safety_core::observe::ObsCell`):** `serial_engine` (single writer) publishes decoded motor `hmph`/`inc` into an atomic seqlock; any task reads it without locking.
4. **Two-clock sampling (`context::lock_program_guarded_at`):** Taking a timestamp *before* acquiring `guarded` could produce a decision time older than a console frame stamped by `serial_engine` while waiting for the lock (causing a false negative-age `console_stale` refusal). Therefore `program_now` is sampled after acquiring `program`, and `now` (safety decision time) is sampled *after* acquiring `guarded`.

---

## 4. The Safety Core & Serial Engine

### Boot Sequence (`main.rs`)

1. **Safety IO first:** `Esp32SafetyIo::init()` configures `RELAY_CMD` (IO21), `TX_ENABLE` (IO15), and `STATUS_LED` (IO38) using raw `esp-idf-sys` calls—**LEVEL LOW before DIRECTION OUTPUT**—then re-asserts LOW (`esp_idf_hal::PinDriver::output()` is deliberately avoided because it sets direction first). All inputs (`K1_NC_FB`, `K1_NO_FB`, `TREAD_OK_MCU`, `VBUS_PRESENT_N`) disable internal pulls so they do not fight board resistors. `TREAD_OK_MCU` (IO6) is never passed to an output helper.
2. **Liveness pulse timer:** `hal::pulse::init()` drives `RELAY_PULSE` (IO8) low and starts the 500 µs periodic `esp_timer` with an empty budget (no edges emitted until `serial_engine` renews).
3. **Inverted UARTs:** UART1 (`CONS_RX` IO18, `ESP_TX` IO17, both inverted; input path enabled on IO17 so `tx_idle_low()` can read the physical line) and UART2 (`PIN3_RX` IO16, inverted) are configured at 9600 8N1 with 1024 B RX ring buffers. `MotorWriter` adopts the already-initialized UART1.
4. **Initial real sample:** The controller starts in `Proxy` with `Feedback::Unknown` (never assumed bypass), takes its first real `TREAD_OK` and `K1_NC/NO_FB` samples, applies outputs, and logs `boot state: mode=...`.
5. **Tasks spawned in safety-first order:** `serial_engine` → `emulate_cycle` → `interval_exec` → (optional `qemu_test`) → NVS init → `supervisor` → `session_runtime` → `ota_worker` → **`ble` dead last**.

### SafetyController State Machine

`SafetyController` (`safety_core/src/safety/controller.rs`) encodes transfer state inside `enum Phase`, so returning to `Phase::Proxy` structurally destroys any in-flight transfer deadline or feedback candidate. Every timed operation advances due deadlines first, and **at an exact deadline boundary, the deadline wins**.

```mermaid
stateDiagram-v2
    [*] --> Proxy : Boot (Feedback::Unknown)

    Proxy --> EntryWaitGap : request_emulate()<br/>[TREAD_OK, Bypass, ConsoleFresh,<br/>NoFault, Owner, TxIdleLow]<br/>zero motion, assert TX_ENABLE
    EntryWaitGap --> Proxy : 1 s gap deadline / emergency / owner lost
    EntryWaitGap --> EntryWaitFeedback : Precharged (30 ms) ∧ 20 ms gap<br/>assert RELAY_CMD
    EntryWaitFeedback --> Emulating : Emulate feedback ≥ 1 ms<br/>before 10 ms deadline
    EntryWaitFeedback --> Proxy : 10 ms timeout or invalid feedback<br/>(LATCH FAULT, release K1)

    Emulating --> Emulating : Owner lost -> Hand-Back Hold<br/>(zero motion, keep K1 closed)
    Emulating --> ExitWaitGap : request_proxy()<br/>(owes complete zero frame)
    ExitWaitGap --> ExitWaitFeedback : Zero frame finished ∧ 20 ms gap<br/>(or 1 s deadline)<br/>deassert RELAY_CMD
    ExitWaitFeedback --> Proxy : Bypass feedback ≥ 1 ms<br/>before 10 ms deadline<br/>deassert TX_ENABLE, release lease
    ExitWaitFeedback --> Proxy : 10 ms timeout or invalid feedback<br/>(LATCH FAULT, release K1)

    Emulating --> Proxy : TREAD_OK drop / Console stale (1.5 s)<br/>/ Console takeover / E-Stop / BOTH_CLOSED
```

### Key Safety Mechanisms

- **3-Factor Hardware Coil Gate & `RELAY_PULSE` (`safety_core::liveness`, `hal/pulse.rs`):**
  K1 energizes only when `TREAD_OK` is high, `RELAY_CMD` is high, and `RELAY_PULSE` (IO8) is toggling at 1 kHz to pump Q3's gate capacitor. `PulseBudget` is a clock-and-edge-bounded atomic permit:
  - `serial_engine` renews the permit (`PERMIT_US = 20 ms`, `PERMIT_EDGES = 44`) on every 5 ms pass while `pulse_wanted(mode)` is true (`EntryWaitGap`, `EntryWaitFeedback`, `Emulating`, `ExitWaitGap`).
  - `Guarded::apply_outputs()` cancels pulses immediately whenever the mode stops wanting them (`Proxy`, `ExitWaitFeedback`).
  - Before `EntryWaitGap` can qualify a gap and energize K1, `PulseBudget::precharged()` requires **60 uninterrupted edges (30 ms)** with no tick gap >10 ms, ensuring Q3's gate is charged before the 10 ms K1 pickup window starts.
  - Because `esp_timer` is software-driven rather than hardware PWM, stalling either `serial_engine` or `esp_timer` stops pulses within 20 ms, releasing Q3/K1 in hardware (~88.5 ms measured on Board 1) without waiting for the 2 s task WDT.

- **Sub-Millisecond Feedback Window (`safety_core::safety::feedback_window`):**
  The 10 ms relay feedback deadline with a 1 ms continuous-stable requirement cannot be satisfied at `serial_engine`'s 5 ms coarse cadence. When `in_feedback_wait()` is true, `serial_engine` enters `run_feedback_window()`, polling `TREAD_OK` and `K1_NC/NO_FB` every `200 µs` (`RomDelay`) while keeping `RELAY_PULSE` renewed. It is bounded **twice**: by the controller's 10 ms deadline, and by a clock-independent cap (`MAX_WINDOW_POLLS = 200`, ~40 ms) that calls `emergency_stop("feedback_window_stalled")` if the monotonic clock freezes. It deliberately does *not* feed the task WDT while spinning.

- **Single Output Write Site (`SafetyIo::apply`):**
  `SafetyController::output_intent()` returns `OutputIntent { tx_enable, relay }`. `Esp32SafetyIo::apply()` is the sole GPIO write site and always writes `TX_ENABLE` before `RELAY_CMD`.

- **Release Settle Window & Latched Fault Recovery:**
  `BOTH_CLOSED` feedback latches a fault in every mode. Any non-bypass sample in `Proxy` also latches a fault, *except* during the **50 ms release settle window** after a `RELAY_CMD` high-to-low edge (contacts take ~0.7–1.0 ms to open; at ≥50 ms a stuck contact latches as welded). A latched fault is cleared only by an explicit `clear_fault` (Treddy `ResetFault` command) when all six preconditions hold: in `Proxy` with outputs low, latest feedback is `Bypass`, past the 50 ms settle window, an unbroken post-release `Bypass` run ≥1 ms proven by actual samples, healthy machine (`TREAD_OK`, fresh console <1.5 s, `ESP_TX` idle-low), and fault currently latched.

- **Hand-Back Hold vs. Console Takeover:**
  While K1 isolates the console from the motor, the console continues transmitting its own last setpoint. Dropping K1 back to copper on a Stop or 4 s lease expiry would hand that stale (often nonzero) speed to the motor. Therefore, **losing the owner while `Emulating` enters the hand-back hold**: speed and incline are zeroed, the lease is released, and K1 stays closed transmitting zero frames until either a new owner acquires the lease or the user presses a physical console button.
  A physical console button press is detected in `serial_engine::drain_console()` when `hmph` or `inc` changes from a known previous value (`KeyCache` + `kv::console_value_changed`), invoking `controller.console_takeover(now)`—which immediately releases K1 back to copper (no latched fault) and sets `executor_inhibited` + `executor_inhibited_at`.

### Serial Parsing, Emulate Cycle & Passive Telemetry

- **Streaming KV Parser & Wedge Recovery (`safety_core::kv`, `parse_buf`):**
  Console and motor taps feed 4 KB `ParseBuf<4096>` ring-like shift buffers. If a corrupted/unterminated `[` pins `consumed == 0`, `resync_if_wedged()` drops unparseable garbage and logs an audit note so the console-takeover interlock can never silently wedge.
- **14-Key Emulate Cycle (`safety_core::cycle`, `emulate_cycle.rs`):**
  Transmits 5 bursts (`[inc, hmph]`, `[amps, err, belt]`, `[vbus, lift, lfts, lftg]`, `[part:6, ver, type]`, `[diag:0, loop:5550]`) spaced by 100 ms. Each KV message is ≤50 bytes, fitting inside the ESP32-S3's 128-byte UART TX FIFO for gap-free wire transmission.
  - **Guaranteed Zero First Burst:** `EmulationCycle` reads directly from `SafetyController` and tracks `Option<EmulateSessionId>` (not a `bool`, which could miss a fast exit+re-entry within 100 ms), encoding `0/0` on burst 0 of every new session until `on_burst_sent()` confirms transmission.
  - **Ordered Normal Exit:** `ExitWaitGap` mints a one-shot proof token (`take_exit_zero_frame`). `serial_engine` refuses to qualify the exit gap until `emulate_cycle` transmits a complete zero frame, waits for `uart_wait_tx_done`, and discharges the proof—while the controller's 1 s exit-gap deadline still guarantees fail-safe release if the writer stalls.
  - **3-Hour No-Change Timeout:** After 3 hours with no speed/incline change, `EmulationCycle::tick` zeroes `SafetyController` directly in the same lock hold (`pub(crate) safety_timeout_zero_motion`) before encoding the burst.
- **Passive Motor Observation (`safety_core::observe`, `bus.rs`):**
  `drain_motor()` decodes motor `hmph` and `inc` (clearing incline on the motor's `inc:FF` bottom-of-deck sentinel) into `ObsCell` with a 5 s staleness window. The motor tap never receives `SafetyController` and cannot influence safety decisions.

---

## 5. Single Path to the Belt & Lease Arbitration (`control.rs`)

`treddy/src/control.rs` is the sole module allowed to mint connection identities or call `SafetyController::command_motion`.

### Atomic Lease & Surfaces

A lease owner in `SafetyController` is `(Transport, Handle, Generation)`. Because connecting a newer generation for an already-owning handle triggers an immediate `owner_superseded` stop, `control.rs` **reuses** an active identity for the lifetime of a session and only mints a new generation after ownership is genuinely lost.

There are two surfaces tracked inside `Guarded`:
- **`Surface::Manual`** (`Transport::Wss`, handle `"HTTP"`): Shared by manual **Treddy GATT** commands (`Via::Treddy(conn_handle)`) and **FTMS Control Point** writes (`Via::Ftms(conn_handle)`). Sharing one slot prevents a phone connected on both profiles from emergency-stopping itself; `Via` tracks which peer last had a command accepted so liveness and disconnect handling follow that peer:
  - Treddy peer: renewed by its `HEARTBEAT` writes (`keep_treddy_leases`).
  - FTMS peer: renewed every 1 s by `ble::run` while connected (`keep_ftms_lease`).
- **`Surface::Executor`** (`Transport::Executor` or `Transport::Wss`, handle `2`): Owns running workouts. Only an explicit Start/Resume (`command_program_entry_treddy`) may mint a new executor generation; ordinary ticks and overrides never mint.

### Lease Kinds & App Deadman

- **`LeaseKind::NoDeadline`:** Runs on `Transport::Executor` with no controller expiry (used by internal tests).
- **`LeaseKind::AppDeadman`:** Used by **every app-started workout** (structured and manual Quick Start). Minted on `Transport::Wss` (4 s controller deadline) *and* tracked by `Owner::deadman_until` in `control.rs`. Because the executor's own interval-boundary commands renew the controller's lease, `deadman_until` moves *only* on evidence of the app (Start/Resume, app motion override, or Treddy `HEARTBEAT`). If the app disappears for 4 s, `expire_app_deadman()` drops the lease into hand-back hold and the executor safety-pauses the workout.

### Cross-Surface Arbitration & Clamps

- **Treddy Takeover of FTMS (`treddy_takeover`):** When the companion app starts a workout or sets speed while an FTMS peer holds the belt, `control.rs` hands over the FTMS lease (`hold_zero:treddy_takeover`) and immediately enters the app's command on the held belt without cycling K1.
- **FTMS During a Treddy Program:** Read-only by default (`session_runtime::ftms_override_allowed == false`), except **FTMS Stop** (and speed `0`) which always bypasses ownership checks and invokes the unified `interval_executor::stop_program_and_belt()`.
- **Asymmetric Clamping:**
  - Speed is never silently clamped above `12.0 mph` (`SpeedTenths::MAX = 120`): out-of-range requests are refused (`INVALID_PARAM` / `ATT_ERR_REFUSED`) so the belt never moves at an unrequested speed.
  - FTMS incline clamps *below* `0%` to `0%` in `ble_core` and *above* `15%` (`InclineHalfPct::APP_MAX = 30`) to `15%` in `control::ftms_incline()` so route-simulating apps (Zwift/Kinomap) on steep hills or descents do not stall the deck.

---

## 6. Workout Execution & Session Metrics

### Interval Executor (`program_core` + `tasks/interval_executor.rs`)

- **Pure, bounded state (`program_core`):** Up to `MAX_INTERVALS = 24` intervals, fixed-size names, durations capped at 24 h. Every mutating method (`tick`, `pause`, `skip`, `prev`, `stop`, `split_for_manual`) returns a side-effect-free `Plan` of `(SpeedTenths, InclineHalfPct)` commands. Elapsed time is computed from wall-clock `Micros` (`now - loop_start - pause_accumulated`), so scheduler jitter never causes cumulative workout drift.
- **1 Hz Monotonic Grid with WDT Slicing:** `interval_exec` tracks a fixed 1.000 Hz grid (`program_core::cadence`, phase 0) and sleeps in `≤500 ms` slices, feeding the 2 s task WDT before each slice and again upon waking so the full 2 s budget belongs to tick work.
- **Sticky Safety Inhibit:** On console takeover (`serial_engine` sets `executor_inhibited = true` and `executor_inhibited_at = Some(now)`) or any lease loss detected on the next tick, `interval_exec` advances program time to the exact pause instant, calls `pause_due_to_safety()`, and refuses all background ticks until an explicit Start/Resume transaction succeeds.
- **Deferred Entry Retry (`control::reassert`):** If a motion was accepted while `request_emulate` declined transiently (e.g., console frame momentarily stale), the executor re-asks for the mode transition on subsequent ticks without minting a new lease.

### RAM-Only Session Runtime (`session_runtime.rs`)

- Runs on a 1 Hz monotonic grid offset by `+50 ms` from `interval_exec` (WDT-subscribed, priority 4).
- Integrates `elapsed_s`, `distance_milli` / `distance_mm`, `vert_tenths_ft`, and ACSM `calories` (using `UserMetrics` body + vest weight) in `program_core::metrics::Metrics`.
- Publishes `SessionSnapshot` (read by Treddy `STATE_NOTIFY` and `ftms_metrics()`).
- When a live session ends (`moving == false && !running`), latches a `LastCompletedRun` in RAM with a monotonic `run_seq`, canonical `program_crc16`, `EndReason` (`Completed`, `UserStop`, `SafetyStop`, `Disconnect`), and interval resume cursor. The Android app persists the run to disk and sends `AckRun(run_seq)` to clear the latch.

---

## 7. Bluetooth Stack, Protocols & Degraded Operation

### Radio-Optional Design & Crash Guard (`treddy/src/ble/mod.rs`)

On ESP32-S3, `nimble_port_init()` does not return an error when the BT controller cannot start (e.g., under QEMU): the closed-source BT blob hits an internal `assert()` which triggers `CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT` and reboot-loops every ~1.8 s.

To make a missing or broken radio survivable:
1. **eFuse MAC guard:** Before calling `nimble_port_init()`, `ble::identity_address()` checks that the chip's burned Bluetooth MAC is a valid factory unicast address (non-zero OUI, multicast bit clear). If not, `ble::run` logs the status and parks cleanly without touching NimBLE.
2. **Spawned last, low priority (3), WDT-exempt:** Nothing in the safety path waits on BLE.
3. **Field Supervisor (`tasks/supervisor.rs`):** Both `ble::run` (mutex-guarded timestamp) and `ble_hs` (lock-free atomic `BLE_HOST_ALIVE_S` updated from a 1 s `ble_npl_callout`) stamp liveness. If an already-started tier goes silent for **>180 s**, `supervisor` waits until the belt has been continuously idle for **10 s** (`SafeMode::Proxy`, commanded speed 0, no running/paused program, console `hmph == 0`, motor observed speed 0), re-verifies staleness while holding both `program` and `guarded` locks, and calls `esp_idf_hal::reset::restart()`.

### Three BLE Roles

1. **Treddy GATT Service (`ble/treddy.rs`, UUID `74726564-6479-4001-8000-00805f9b34fb`):**
   - `CMD_STOP_PAUSE` (`4002`, Write): Fast-lane Stop, Pause, Resume, ResetFault, ProxyHandback.
   - `CMD_CONTROL` (`4003`, Write): Binary commands (SetSpeed, SetIncline, QuickStart, Heartbeat, ProgBegin/Chunk/Commit into static `STAGED`, Interval ops, UserMetrics, HRM scan/select/forget, AckRun, optional `app_token` auth).
   - `STATE_NOTIFY` (`4004`, Read + Notify): Fixed 44-byte binary `StateFrame` pushed at 1 Hz and immediately on state edges (`request_push()`).
   - `BULK_STREAM` (`4005`, Write + Notify): Chunked (236 B payload) JSON readback for `LogJson`, `ProgJson`, `HrmJson`, and `LastRunJson`—queued on `ble_hs` and rendered off `ble_hs` by `ble::run`.
   - `OTA_CTRL` (`4006`) & `OTA_DATA` (`4007`): Authenticated BLE OTA (Section 8).
2. **FTMS Peripheral (`ble/ftms.rs` + `ble_core::ftms`, UUID `0x1826`):**
   - Exposes standard Fitness Machine Feature, Treadmill Data (13 B, flags `0x040C`, 1 Hz notify), Supported Speed/Incline Ranges, Training Status, Machine Status, and Control Point.
   - Control Point writes decode into `ble_core::ftms::CpEffect` (using `safety_core` unit newtypes) and route through `control.rs` or `interval_executor::stop_program_and_belt`.
3. **HRM Central (`ble/central.rs` + `ble/strap.rs` + `hr.rs`):**
   - Scans for standard Heart Rate Service (`0x180D`) straps, subscribes to HR Measurement (`0x2A37`), and publishes readings into `hr.rs` (fixed-size, `forbid(unsafe_code)`). The chosen strap address is persisted in NVS under `hrm_strap`.

---

## 8. Flash Layout, Erase Pacing & Authenticated BLE OTA

### Partition Table (`partitions.csv`, 8 MB Flash)

| Partition | Offset | Size | Purpose |
|---|---|---|---|
| `nvs` | `0x009000` | 24 KB | NimBLE bonding/store, `hrm_strap`, optional `app_token`. |
| `phy_init` | `0x00F000` | 4 KB | RF calibration data. |
| `factory` | `0x010000` | 2 MB | USB-flashed baseline image & bootloader fallback. |
| `storage` | `0x210000` | 1 MB | Reserved unused partition (kept in place to avoid requiring USB re-partitioning). |
| `otadata` | `0x310000` | 8 KB | Active OTA slot & `PENDING_VERIFY` rollback state. |
| `otatok` | `0x312000` | 12 KB | Dedicated 3-page NVS partition holding only the 32-byte `ota_token` (USB-provisioned). |
| `ota_0` | `0x320000` | 2 MB | OTA slot A. |
| `ota_1` | `0x520000` | 2 MB | OTA slot B. |

### Flash-Erase Pacer (`components/flash_pace/flash_pace.c`)

On ESP32-S3, flash erases disable the flash cache and freeze all flash-resident tasks—including `serial_engine` and `esp_timer` (`RELAY_PULSE`). Measured on Rev E Board 1: a single 4 KB erase stalls for 20–26 ms (safe against Q3's 88.5 ms release time), whereas 5–8 back-to-back erases or a 64 KB block erase (94–98 ms) drop K1.

`flash_pace` uses linker wrapping (`-Wl,--wrap=esp_partition_erase_range`) so every flash erase in the binary (NVS, OTA, PHY) is automatically intercepted, split into single 4 KB sectors, and followed by a `FLASH_PACE_TICKS` (2 ms) `vTaskDelay` under a single shared mutex. `tools/check_flash_pace.py` fails the build if the wrap did not reach the final ELF.

### Authenticated BLE OTA (`ble/ota_ble.rs` + `ble_core::treddy`)

- **Offloaded from `ble_hs`:** `OTA_DATA` (Write Without Response) copies 240-byte chunks into a static 4096-byte `WINDOW_BUF` via `try_lock` without blocking `ble_hs`. `OTA_CTRL` enqueues a single `PendingOp` and signals `ota_worker` (priority 2, WDT-exempt).
- **Authentication:** At boot, `ota_worker` derives `K_ota = SHA256("treddy-ble-ota-v1" || ota_token)` from `otatok` and volatile-zeroizes the raw token. `BEGIN` requires a valid HMAC over a fresh hardware-RNG nonce, total size, and expected whole-image SHA-256. Three bad MACs trigger a 5 s lockout.
- **Safety & Integrity Gates:**
  - Refuses `BEGIN`, uploads, and `COMMIT` while the belt is moving or a program is running; `COMMIT` restart additionally requires `SafeMode::Proxy` (relay released).
  - Verifies CRC-32 per 4 KB window (`SYNC_WINDOW`) before writing to the inactive OTA partition, and verifies the whole-image SHA-256 on `COMMIT`.
  - Non-test images scan the stream for the obfuscated `TEST_MARK` (`esp32tap QEMU-TEST build`) and refuse to flash a test image onto hardware.
- **Rollback Protection:** `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` boots newly flashed slots as `PENDING_VERIFY`. Only after NimBLE `on_sync()` succeeds and advertising starts does `ota_worker` call `confirm_boot_now()` (`esp_ota_mark_app_valid_cancel_rollback`); any earlier crash rolls back automatically.

---

## 9. Observability, Verification & Honest Limits

### In-RAM Diagnostics (`logring.rs` + `log.rs`)

Two zero-allocation rings back the `LogJson` bulk stream over BLE:
- **`LogRing` (3.5 KB):** Sanitized printable ASCII lines (control bytes replaced with `?` to prevent JSON/line injection; heartbeat/scan chatter filtered out).
- **`FlightRing` (256 × 8 B = 2 KB):** Binary flight recorder capturing exact timestamped machine transitions (`Mode`, `Deadman`, `Takeover`, `SafetyPause`), immune to text-log eviction.

### Verification Pyramid

1. **Host unit & capture replay tests (~1–2 s):** `cargo test` on `safety_core` (including real recorded treadmill bus captures in `tests/captures.rs`), `program_core`, and `ble_core`.
2. **Build-time static gates (enforced by `tools/build.sh`):**
   - `check_pins.py`: `pins.rs` matches `hardware/rev-e/tools/design.py`.
   - `check_unsafe_budget.py`: `forbid(unsafe_code)` + allowlist + `// SAFETY:` + line budget.
   - `check_wdt_chain.py`: `main.rs` spawns & WDT subscriptions match `tasks/mod.rs` matrix.
   - `check_sdkconfig.py`: 2 s WDT panic, silent reboot, no coredump/apptrace/debugger, brownout enabled, `--ble-only` (no Wi-Fi coex/TLS/httpd).
   - `check_flash_pace.py`: `--wrap=esp_partition_erase_range` present in final link.
   - `no-wifi` ELF symbol check & `check_log_contract.sh` (harness log strings).
3. **Reproducible artifact provenance:** `CONFIG_APP_REPRODUCIBLE_BUILD=y` + pinned Dockerfile/IDF/Rust/ldproxy toolchain; `build.sh` seals immutable generations under `.artifacts/` with `artifact-manifest.json` (`manifest_sha256`).
4. **QEMU behavioral & adversarial suites (`tools/qemu_scenarios/`, `tools/qemu_harness/`):** Runs the real compiled ESP32-S3 binary (`qemu-test,ble`) under esp-QEMU, injecting scripted GPIOs, console/motor bytes, and BLE GATT/FTMS/OTA frames via UART0 `QT` verbs—proving degraded no-radio survival, attacks A–G, deadman expiry, hand-back hold, program motion, supervisor recovery, and OTA rollback.

### Honest Limits & Open Hardware Gates

- **Task-WDT panic-to-NC release** cannot be validated under esp-QEMU (where the WDT stall does not fire the panic); static checks verify every link up to the silicon, while actual stall-to-NC contact release (≤2.25 s) remains a scope-measured bench gate.
- **QEMU timing is not faithful** (~4× slower on `ets_delay_us`); sub-millisecond relay feedback timing, `RELAY_PULSE` waveforms under flash/BLE load, and `TREAD_OK`-to-NC latency (≤10 ms) require physical bench measurement.
- **BLE radio & chest strap:** QEMU has no radio. On Rev E Board 1 (`0b06b5516e`), BLE bring-up heap cost is measured at `57,528 B` (`194,092 B` free after advertising, `135,168 B` largest block, floor `24,576 B`), and `ble_safety_torture.py` Suite A + Suite B (up to 1.5 mph) passes over the Pi bridge. Live chest-strap pairing/reconnect remains an open hardware-verification item.
- **Reset-class hand-back risk:** Firmware cannot hold K1 closed across a reset, brownout, panic, or WDT trip; the NC bridge returns the motor to whatever setpoint the stock console still holds, with the physical safety key remaining authoritative.
