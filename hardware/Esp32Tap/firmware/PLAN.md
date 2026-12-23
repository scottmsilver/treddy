# Esp32Tap firmware plan (historical architecture plus normative safety rules)

**Status: superseded in part. Not cleared for unattended treadmill use.** The
platform and ON-MCU/OFF-DEVICE split below describe the earlier C++ design. The
active implementation is Rust under `esp32_rs/`. The production/default build
is the safety controller without `ble`; the application tier runs in the
QEMU-test build and in the hardware images (`build_hw`, and `build_hw_proxy`
with relay energisation compiled out for first treadmill contact). The firmware
is now **Bluetooth-only**: every Wi-Fi, HTTP, WSS, TLS, mDNS and `server.py`
item below is history, and the code is at the tag `legacy-2026-12-22`, as are
the `cpp/`, `rust/` and `python/` paths. The safety envelope, relay ordering, watchdog requirements, and
bench-evidence requirements in this document remain normative.

No repository test substitutes for contact-measured bench evidence. Do not
represent this board as safe to operate until the open safety attacks and the
hardware gates are closed. See
`esp32_rs/2026-07-30-independent-firmware-audit.md` for the build status as of
that audit (it predates the hardware images).

Platform: **ESP-IDF 5.x, C++20, `-fno-exceptions -fno-rtti`** — matching the
existing `cpp/` style so `kv_protocol`, `mode_state` and `emulation_engine`
port nearly verbatim. The pigpio bb_serial / DMA-wave layer is replaced by
`driver/uart` with `uart_set_line_inverse(UART_SIGNAL_RXD_INV | UART_SIGNAL_TXD_INV)`
— hardware inversion replaces the hand-built inverted waveforms.

## System split (recap of the accepted architecture)

**ON-MCU (must survive total network loss):** KV streaming parser with all
Postel tolerances (skip 0xFF/0x00, empty `[]`, partial frames,
printable-ASCII guard, 64-byte caps); Proxy as boot/default mode; emulate
14-key/5-burst cycle (100 ms gaps, `part=6`/`diag=0`/`loop=5550`); hmph/inc
hex codecs with noise guards (>5000 hundredths, >500 half-pct rejected);
the FULL safety envelope; an interval executor (port of `ProgramState`'s 1 s
tick loop: intervals/pause/skip/extend) so a loaded workout survives RF
stalls; FTMS BLE peripheral wired directly to the local mode engine; HRM BLE
central with NVS device persistence; HTTPS/WSS control API carrying the
existing newline-JSON vocabulary **plus the HRM verbs**
(connect/disconnect/forget/scan); mDNS `_treadmill._tcp` with
`scheme=https`. Clamps on-MCU now include the application limits — speed
0–120 tenths AND incline 0–30 half-pct (15%) — since the remote box is no
longer a trust boundary (0–198 stays as the absolute hardware guard).

**OFF-DEVICE (server.py, graceful-degradation optional):** Gemini
coach/chat/voice, program *generation*, workout_db, histories/saved
workouts, GPX, profiles, web UI static + TLS, `/api/background/advise`.
server.py swaps its Unix-socket client for a WSS client (same JSON schema);
programs push down to the MCU (push-down-then-mirror; MCU authoritative for
the executing program). The MCU buffers 30 s run-record checkpoints in a
RAM/NVS ring during server outages and replays on reconnect.

## One deliberate hardware-enabled change: Proxy = relay bridge

On Rev E, Proxy mode is a **normally-closed relay bridge** — console
bytes reach the motor through copper, not software forwarding. The engine
still parses the console stream (for telemetry and auto-emulate/auto-proxy
detection) but the forwarding path has zero latency and zero firmware
dependence. Emulate entry = zero speed/incline, energize relay, start
cycle. Emulate exit / watchdog / crash / treadmill-derived power loss
deasserts the relay command and the independent hardware permission. Actual
NC-contact closure latency is a production-board measurement, not an
"instant" software guarantee.

**Task-WDT supervision — scope and action (normative).**
`esp_task_wdt` subscribes **every task whose stall can leave the relay
energized**, not just the serial engine: (1) the serial engine task,
(2) the emulate cycle task (it can deadlock on its TX mutex while the
serial task stays healthy), and (3) the interval executor task (1 s tick).
Any of these stalling while the relay is energized is a state PLAN lists as
uncharacterized (motor pin-6 silence), so each must independently trip the
WDT. The production timeout is **2 s**. The WDT **action must actually release
the relay**: ESP-IDF's task-WDT
default merely prints a warning, so `CONFIG_ESP_TASK_WDT_PANIC=y` is
mandatory (see the sdkconfig list below) — a stall then panics → reset →
GPIO21 (`RELAY_CMD`) Hi-Z → R23 10 k pull-down holds it low → `RELAY_GATE`
low (U5 disabled, Q1 base held low by R10) → relay released. GPIO8
(`RELAY_PULSE`) also stops toggling, so Q3 opens on its own (below). Without
that option the "task-WDT stall → relay released" column of the watchdog
matrix is unimplemented. Boot always releases the relay (`RELAY_CMD` has the
R23 10 k pull-down; Q3's gate starts discharged).

## Relay liveness pulse — `RELAY_PULSE` (GPIO8) contract

Rev E puts Q3 (AO3400A) in series with Q1's emitter. Its gate is fed only
through C22 and the D8 charge pump from `RELAY_PULSE` (U1 IO8, via R35), with
R34 and C23 as the hold. K1 can energize only while all three hold:
`TREAD_OK`, `RELAY_CMD` static high, and `RELAY_PULSE` toggling. This removes
two single points: one stuck U6 output, and a hung MCU holding static pins.

Calculated values (not measured; the `sim/` models give the same order of
magnitude and are also not measurements): gate about 2.55 V at a 1 kHz square
wave; one stray edge moves the gate about 0.27 V, below the 0.65 V minimum
Q3 threshold; the relay releases roughly 50-150 ms after toggling stops
(R34 x C23 = 100 ms time constant; not a guaranteed deadline).

The liveness switch is not single-fault tolerant on its own: a C22 short, an
R34 open, a C23 open, or a Q3 drain-source short each defeats it, and each
needs a second fault to matter. Open bench item: scope the Q1 base, emitter and
collector when the pulses stop with `RELAY_GATE` high (BC817 reverse VBE limit
is 5 V).

Firmware status: **implemented and working on Board 1** (see the bench results in
`../README.md`; bd issue `precor-9_3x-4uv` stays open for the scope check).

* Code: policy in `esp32_rs/safety_core/src/liveness.rs` (no unsafe; 12 host
  tests in `safety_core/tests/liveness.rs`); pin and timer in
  `esp32tap/src/hal/pulse.rs`; `K_RELAY_PULSE = 8` in `pins.rs`; wiring in
  `tasks/serial_engine.rs` and `context.rs`.
* Mechanism: a 500 us `esp_timer` callback toggles IO8 (1 kHz square wave) only
  while a permission is live. The WDT-supervised serial engine renews that
  permission on every 5 ms pass and it expires 20 ms after the last renewal, by
  clock time. A hung safety loop therefore stops the pulses within 20 ms, and
  the hardware then releases K1 roughly 50-150 ms later (calculated). It is
  deliberately not LEDC, RMT or other hardware PWM, and not a free-running
  timer, because those keep running when the task hangs.
* Pulses are wanted in EntryWaitGap, EntryWaitFeedback, Emulating and
  ExitWaitGap. They are off in Proxy and ExitWaitFeedback, at boot, at reset and
  on every fail-closed path; `Guarded::apply_outputs` cancels them at once
  whenever the mode stops wanting them. So in Proxy a stuck `RELAY_GATE` still
  cannot energize K1.
* Entry precharge: the controller gives K1 10 ms to report closed and the pump
  needs several ms (modelled at roughly 5-10 ms), so entry gap qualification
  waits until 60 uninterrupted edges (30 ms) have actually been emitted; any
  pulse outage restarts the count. This gates only the voluntary gap
  observation. The 1 s transfer deadline is unchanged and the
  differential-tested safety controller was not modified.
* Verification so far: the first implementation passed the full firmware sweep
  (26 of 26 gates including the QEMU entry/exit scenarios). An independent
  review then found three defects (precharge surviving a pulse outage, pulses
  not cancelled when another task forces Proxy, and a callback-count budget
  that did not bound elapsed time), all fixed with a host test each. Firmware
  sweep on the fixed code: see commit message. The production unsafe budget
  went 69 to 76 lines. `tests/test_firmware_pins.py` checks `pins.rs` against
  `design.py`; the firmware build's own `check_pins.py` reads only the legacy
  C++ `pins.hpp`.
* **Not proven:** QEMU cannot observe the charge pump and its relay model
  follows `RELAY_CMD` alone; edge timing on the real pin under flash and BLE
  load needs a scope; the `esp_timer` task
  (priority 22, IDF-owned) is a new dependency outside the supervised-task
  matrix, with failure direction "pulses stop".
* Measured on Board 1: pickup 5.9 ms, release 88.5 ms. Still required on the
  bench: a deliberately stalled safety task, with a scope on the K1 contacts.

## Task layout / core pinning (explicit sdkconfig — NOT the IDF defaults)

* **Core 0 (pinned, high prio): serial engine** — UART event-queue RX on
  both channels (≤5 ms poll parity), streaming kv_parse (4 KB buffer), mode
  state + auto-transitions, emulate cycle task (whole-message
  `uart_write_bytes` + tx-done wait behind a mutex; the S3's 128-byte TX
  FIFO makes a ≤50-byte KV message hardware-contiguous — no inter-byte
  gaps, which retires most of the M2 timing risk), safety timers on
  `esp_timer` (monotonic).
* **Core 1: everything RF** — NimBLE host (FTMS GATT server: Feature /
  Treadmill Data 1 Hz / Ranges / Control Point / Machine Status, porting
  `rust/ftms/src/protocol.rs` encodings; HRM central: 0x180D scan, 0x2A37
  subscribe, NVS persistence, mock-HR debug hook), WiFi STA +
  `esp_https_server` (WSS/REST, 1 KB command cap, malformed JSON ignored),
  mDNS, checkpoint buffer/replay.
* Required sdkconfig (defaults put WiFi/BT on core 0 — must override):
  `CONFIG_IDF_TARGET="esp32s3"`,
  `CONFIG_IDF_TARGET_ESP32S3=y`,
  `CONFIG_BT_NIMBLE_PINNED_TO_CORE=1`, WiFi task pinned to core 1, BT
  controller on core 1, `CONFIG_ESP_COEX_SW_COEXIST_ENABLE=y`, WiFi PS
  `MIN_MODEM`, `CONFIG_BT_NIMBLE_MAX_CONNECTIONS=3`,
  `CONFIG_ESP_TASK_WDT_EN=y`, `CONFIG_ESP_TASK_WDT_INIT=y`,
  `CONFIG_ESP_TASK_WDT_TIMEOUT_S=2`,
  **`CONFIG_ESP_TASK_WDT_PANIC=y`**,
  `CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT=y`,
  `CONFIG_ESP_COREDUMP_ENABLE_TO_NONE=y`,
  `CONFIG_APPTRACE_DEST_NONE=y`, and
  `CONFIG_APPTRACE_DEST_UART_NONE=y`. If
  `CONFIG_ESP_SYSTEM_PANIC_REBOOT_DELAY_SECONDS` is emitted it must be `0`;
  a generated silent-reboot sdkconfig may omit that hidden/default key.
  Core dumps, apptrace destinations, and nonzero panic/core-dump/apptrace
  waits are forbidden (task-WDT stall must
  panic-reset promptly so the relay releases—the IDF default only logs a
  warning). Brownout detection is enabled, with the highest ESP32-S3 threshold
  strictly below the measured minimum +3V3 of the exact production artifact.
  Panic halt/print-reboot/GDB-stub, runtime GDB stub, OpenOCD debug stubs, and
  `CONFIG_ESP_DEBUG_OCDAWARE=y` are forbidden in an Emulate-capable build.
  Residual core-0 ISRs are accepted;
  the 128-byte UART
  FIFOs (~133 ms of RX buffering at 9600) absorb scheduler jitter.
* **Task stack sizing (QEMU-validated constraint)**: `KvPair` is 128 bytes,
  so a single on-stack `KvPair[16]` array is 2 KB — two of them overflow
  the IDF default 3.5 KB main-task stack and hard crash-loop (observed:
  ~340 consecutive stack-overflow reboots in the esp32s3 QEMU PoC before
  the buffers were made static). Any task that owns parser buffers must
  either keep them static/heap-allocated or get an explicitly sized stack
  (`CONFIG_ESP_MAIN_TASK_STACK_SIZE` / `xTaskCreate` depth ≥ buffers +
  8 KB headroom).

## Executable safety contract (M3 entry gate)

`safety_model.py` is the normative host reference for this section. Its tests
must later run unchanged against the production implementation's adapter. It
does not drive GPIOs and is not flashable firmware.

### Atomic control lease

There is exactly one owner:

```text
(transport, concrete_connection_handle, monotonically_increasing_generation)
```

`transport` is WSS, BLE, or the local EXECUTOR. A WSS owner uses the concrete
connection object/handle; a BLE owner uses the concrete `conn_handle`.
Generation prevents a recycled socket or BLE handle from inheriting an old
lease. Only the exact owner may mutate speed/incline or renew liveness.
Non-owner commands, heartbeats, and disconnects are ignored by the motion
engine. Accepting a higher generation for the same concrete handle first
invalidates every lower-generation active identity. If a lower generation
owns the lease, supersession commands zero and Proxy before registering the
new connection; the new generation remains unowned until an explicit acquire.

WSS and BLE manual ownership use one **4 s total-silence deadline**. There is
no second timer and no 10 s reconnect grace. Owner disconnect immediately
commands zero and releases ownership. While Emulating the belt is then HELD at
zero with K1 closed (the hand-back hold, below); anywhere else relay and TX
enables are deasserted.
Reconnect begins unowned at zero and must explicitly acquire a new generation.
The on-device executor owns a non-network lease; RF loss does not end or
silently transfer it, but local safety events, reset, and WDT do.
The controller's 4 s deadline is unconditional. Its only renewer besides an
accepted command is `heartbeat`, which the application tier calls for the HTTP
owner once a second while at least one `/ws` client is connected
(`control::keep_http_lease`, bd precor-9_3x-3yk): the belt keeps running while
the app is there, and a manual command with no app connected still expires.
That renewal applies only to a lease the app itself last commanded (an HTTP
request or the coach, not a BLE Control Point write, whose peer the app's
socket says nothing about) and only while the controller is out of Proxy; a
lease left in Proxy by a refused entry lapses on the 4 s deadline.

Every Stop (`POST /api/program/stop`, `POST /api/reset`, the coach's
`stop_treadmill`, FTMS Stop) is one function: the program's stop plan, then,
for whichever surface owns the lease, zero commanded speed in every mode but
Proxy and release. An entry in flight is aborted (owner disconnect; K1 has not
closed), an exit in flight is left to finish, and a Stop from Proxy never
takes the lease or starts a transfer. A Stop that leaves motion commanded
never reports success (HTTP 409, FTMS result FAILED).

In the firmware the app (HTTP, coach) and an FTMS Control Point share ONE
manual owner identity, so the two never supersede each other mid-stride
(`ble::ftms::apply`). Liveness follows the transport whose command the
controller accepted last (`control::command_ble`, safety sweep R3/M4):

* app last: `/ws` renews it, as above; a BLE drop has no effect;
* BLE last: the BLE task renews it once a second while the FTMS peer is
  connected (`control::keep_ble_lease`); `/ws` does not; a GAP disconnect or a
  host reset stops the belt exactly as an FTMS Stop does
  (`control::ble_link_lost` -> `control::stop_belt`). A stalled BLE task stops
  renewing and the 4 s deadline fires. BLE does not renew a lease that sits in
  Proxy (a refused entry), and a freshly minted lease answers to the transport
  that minted it even when its command is refused. Only the tracked FTMS
  peripheral connection may write the Control Point. Open limit: a NimBLE host
  task that stalls without a reset leaves the cached connection renewing.

An FTMS Stop is `ProgramState::stop` plus `control::stop_belt`, the same as
`POST /api/program/stop`; with nothing owning the belt it touches nothing (no
lease, no relay transfer). A SetTargetInclination or Start/Resume written in
Proxy is refused ("operation failed") without asking the controller: the device
decodes no bus speed, so the speed it would carry into the entry is unknown,
not zero. A SetTargetSpeed in Proxy enters with incline zero. During a gap-safe
exit every Control Point motion is refused. Start/Resume re-commands the current
motion; there is no remembered resume speed.

Every public operation carrying a monotonic timestamp advances all due lease,
console-freshness, and transition deadlines before it may consume or mutate
state. A command or reentrant request at an exact deadline loses to that
deadline. In particular, a complete console frame arriving at age 1.5 s is
rejected before it can replace the stale timestamp.

| Command source ↓ / failure → | 4 s owner silence | WSS drop | BLE drop | reset/brownout | task-WDT |
|---|---|---|---|---|---|
| WSS manual | zero + hold (Proxy if not Emulating) | zero + hold if exact owner | no effect | hardware Proxy, no resume (residual risk below) | hardware Proxy (residual risk below) |
| BLE manual | zero + hold (Proxy if not Emulating) | no effect | zero + hold if exact owner | hardware Proxy, no resume (residual risk below) | hardware Proxy (residual risk below) |
| Console bridge | no effect | no effect | no effect | NC bridge remains/defaults | NC bridge |
| EXECUTOR | continues if console/safety inputs remain valid | continues | continues | Proxy, program discarded | Proxy, program discarded |

"zero + hold" is the hand-back hold below; "zero + Proxy" still applies when
the owner is lost outside Emulating (in Proxy, or with a transfer in flight).

An executor interval override remains executor-owned; a transient WSS/BLE
client never becomes a second liveness authority. The three-hour no-change
policy remains separately testable, but it cannot extend a four-second manual
lease.

Deferred commands carry a **stop epoch** (application tier,
`control::stop_epoch`; not a `SafetyController` operation). It advances on
every operator Stop or reset (`control::stop_belt`, which also serves the
FTMS Stop and a BLE drop of a BLE-commanded belt), on every user pause of a
running program (`control::note_user_pause`: the app's Stop button on a
program is `POST /api/program/pause`, and the coach's `pause_program`), on
every hand-back of an owned belt (`control::release`: a program stopped,
completed or replaced), and on every critical
controller record (`emergency:<reason>` from any path, including
`console_takeover`, plus `entry_abort:no_gap`, `proxy_feedback_invalid` and
`fault_cleared`). A coach turn is stamped with the epoch when `POST /api/chat`
accepts it; when its reply is applied, any action that could move the belt,
take the relay or re-arm a program (`set_speed`, `set_incline`,
`start_workout`, `resume_program`, `skip_interval`) is dropped if the epoch has
moved, checked under the same guarded hold as the command, after due safety
deadlines have been advanced (Start/Resume through an entry fence checked
inside the entry). Stop, pause, extend and
generate always run. With a fault latched, the controller's own refusal is
reported instead. Separately, an ordinary executor command never mints a new
executor generation: once the executor has lost its lease to any cause, only
an explicit Start/Resume may acquire again.

### Console freshness and physical STOP limitation

Freshness is the monotonic timestamp of the newest **complete, valid, fully
parsed** console frame. Partial, corrupt, oversized, or merely received bytes
do not refresh it. Emulate entry requires a known baseline younger than
1.5 s. While Emulating, age reaching 1.5 s commands zero and bypass
immediately.

A console STOP whose encoded value was already zero is not universally
detectable from value-change parsing unless captures prove a distinct observed
wire event. Do not claim otherwise. The treadmill's independent physical
safety key remains authoritative.

### Hand-back hold and console takeover

While K1 cuts the console off from the motor, the console keeps transmitting
its OWN last setpoint (the takeover detector only works because it does).
Returning K1 to the copper bridge therefore hands the motor that stale,
typically nonzero, speed: before this rule a Stop, the end of a program or the
4 s deadman restarted the belt by itself (safety sweep H4).

Owner decision (Pi parity): **losing the lease owner while Emulating holds the
belt at zero in Emulate** until a console button press hands control back.
"Losing the owner" is any of: the 4 s manual lease expiring, the owner's
disconnect, the owner's transport dropping, or supersession by a newer
generation. The hold:

1. commands speed and incline zero and releases the lease silently;
2. keeps Emulating, RELAY_CMD, TX_ENABLE and the emulate session, so the cycle
   keeps transmitting complete zero frames;
3. records `hold_zero:<reason>` (a critical audit record);
4. has no deadline of its own. It ends only on a console takeover, a fault,
   a stale console, TREAD_OK loss, reset or watchdog, which all release K1;
5. may be commanded by a new owner, who acquires the free lease and commands
   the held belt directly: there is no relay transfer, and `request_emulate`
   refuses `not_proxy`.

Owner loss outside Emulating (Proxy, or an entry or normal exit in flight) is
the emergency stop it always was: zero + Proxy.

`console_takeover` is the controller's response to a console button press,
which is a CHANGED console `hmph`/`inc` value against a known previous one
(detected by the task layer, one predicate, `mode::console_value_changed`).
Outside Proxy, or with RELAY_CMD or TX_ENABLE still asserted, it records
`emergency:console_takeover` (no latched fault) and releases K1 at once. That
covers an emulate entry still in flight: a press during the entry window used
to be absorbed as the new baseline because the check was keyed to the cycle
engine's mode, which only becomes Emulating after the entry completes and the
emulate task arms (safety sweep M5). In Proxy it changes nothing and records
nothing. Like every timed operation it advances due deadlines first.

In the firmware every voluntary end of ownership (`control::release`: Stop,
program end, a rolled-back Start) is a disconnect, so it holds; the app tier no
longer takes the normal exit below. That exit stays in the contract and on
target (S8), for an explicit hand-back.

Residual risks, not closed by firmware:

* **Reset class.** A reset, brownout, panic or task-WDT, in the hold or mid
  run, releases K1 to the NC bridge by hardware design, and the motor then
  receives the console's last setpoint: the belt can start or keep moving at
  the speed the console last showed, with nobody commanding it. Firmware
  cannot hold anything across a reset. The console in front of the user still
  shows and controls that speed, and the physical safety key stays
  authoritative.
* **Console at zero.** A console whose setpoint is already zero cannot end a
  hold with STOP (0 -> 0 is undetectable, above); a speed or incline press
  does. The belt is at zero throughout.
* **Long holds.** K1 stays energised for as long as the console is fresh and
  nobody presses a button. The 3 h timer only zeroes motion, which is already
  zero.
* **Unproven assumption.** That the Precor console holds its setpoint while cut
  off is inferred from the takeover design, not measured. A bench capture of
  console pin 6 during Emulate is still owed.

### Gap-safe relay transition

Normal Emulate entry is exactly:

1. require TREAD_OK, bypass feedback, a fresh console frame, no latched fault,
   and current ownership;
2. command speed/incline zero;
3. configure inverted 9600 8N1, verify ESP_TX physical idle-low, then assert
   TX_ENABLE without sending a byte;
4. wait for a capture-qualified console inter-frame gap, for at most 1 s;
5. assert RELAY_CMD and require the dry-contact feedback pole to report
   Emulate continuously for at least 1 ms, with an actual GPIO sample at the
   end of that interval and before the 10 ms deadline;
6. only then transmit the first complete zero frame.

If no gap arrives within 1 s, entry aborts without moving K1. Wrong or missing
feedback releases K1 and latches a fault.

Normal exit is exactly:

1. transmit and finish a complete zero frame;
2. wait for a capture-qualified gap, for at most 1 s;
3. deassert RELAY_CMD and require bypass feedback continuously for at least
   1 ms, with an actual GPIO sample at the end of that interval and before
   the 10 ms deadline;
4. deassert TX_ENABLE;
5. release ownership.

At the normal-exit gap deadline, deassert RELAY_CMD immediately; remaining in
Emulate is less safe. TREAD_OK loss, stale console, a console takeover, lease
expiry outside Emulating, explicit emergency stop, brownout, reset, and
watchdog action never wait for a gap (a lease expiry while Emulating holds,
and never waits for one either).
`BOTH_CLOSED` feedback is an immediate latched fault in every mode and releases
the relay. `BOTH_OPEN` may be observed as a break-before-make intermediate
state only while waiting for post-command feedback; it never qualifies a
transfer. Boot/reset feedback is unknown, not assumed bypass, until an actual
GPIO sample reports the bypass contact state. A timer tick alone never proves
the 1 ms feedback interval, and a timer or feedback callback at the exact
10 ms boundary produces the same fail-closed timeout.

In Proxy, a non-bypass feedback sample latches a fault without moving K1 or
changing mode (`proxy_feedback_invalid`), with one exception: the release
settle window. For 50 ms after every RELAY_CMD high-to-low edge (a stop that
finds K1 energised, or the normal-exit de-assertion), a non-bypass sample in
Proxy is recorded as `proxy_feedback_settling` and does not latch, because the
contacts are still releasing (0.7-1.0 ms measured on Rev E board 1; feedback
is sampled every few ms). The deadline loses: a sample at exactly 50 ms or
later latches, so a welded contact is still caught within 50 ms of the stop. A
stop that finds RELAY_CMD already low opens no window, and `BOTH_CLOSED`
latches inside the window too.

A latched fault is cleared only by an explicit `clear_fault`, the ONE
fault-recovery path; no motion command, Start or Resume acknowledges a fault,
and clearing never enters Emulate (the next command does, through every entry
precondition). The application reaches it only through `POST /api/reset`.
Like every operation it first advances due deadlines; if that fires a stop,
the clear returns false and the stop is its only record. Otherwise it refuses,
in this order, with `fault_clear_refused:<reason>`:

1. `not_proxy` — not in Proxy, or RELAY_CMD or TX enable asserted;
2. `feedback_not_bypass` — the last OBSERVED feedback sample is not bypass
   (the unknown feedback after a reset refuses; a welded contact stays
   latched);
3. `settling` — inside the release settle window, or the bypass sample was
   taken before the settle deadline of the last release (a reading cached
   from before the release, or taken while the contacts were still moving,
   proves nothing);
4. `bypass_not_qualified` — the contacts have not been seen at rest for the
   1 ms stable interval: the current unbroken run of bypass samples must have
   begun strictly after the last release (a release edge, any non-bypass
   sample and a reset-class stop all break the run, and a sample timestamped
   at the release — including one supplied to the call whose own deadline
   pass released the relay — cannot start one) and a later sample in the same
   run must have been taken at least 1 ms after its first. Elapsed time alone
   never qualifies it;
5. `tread_not_ok`, `console_not_fresh`, `uart_not_idle_low` — emulate entry's
   own health, so a fault is never acknowledged while the machine it protects
   is unhealthy;
6. `not_latched`.

Otherwise it clears the latch and records `fault_cleared`.

Known limit, kept for parity with the model: `connect` takes no clock, so the
owner-supersession stop records its release at t=0. That release opens no
settle window at any real time — a lingering contact after a supersession
latches (fail-closed) — and conditions 3 and 4 measure from t=0. The run is
still broken at that release edge, so a clear after a supersession still
needs two bypass samples taken after it, at least 1 ms apart.

The production acceptance test must perform at least 1,000 normal entry/exit
cycles and observe MOT6 plus actual K1 contacts. It rejects a byte/frame splice
or order violation. GPIO-only timing is insufficient. Required measured
latencies are: TREAD_OK fault to stable NC at most 10 ms; software
disconnect/lease deadline to stable NC at most 250 ms; injected supervised-task
stall to stable NC at most 2.25 s with the 2 s WDT.

### USB attach

Rev E is self-powered only from treadmill +8 V; USB VBUS is data/presence only.
GPIO7 is `VBUS_PRESENT_N`: LOW means VBUS present and HIGH means absent.
Production code must explicitly invert that signal and must not advertise the
native-USB D+ pull-up while it is HIGH. Espressif's stock self-powered
`vbus_monitor_io` path is active-high, so GPIO7 cannot be passed to it without
an explicit, reviewed inversion/attach strategy. Reset/ROM behavior and
hot-unplug below 3 ms remain bench gates.

Programming requires **both** a USB data cable and current-limited +8 V bench
power on the treadmill-power pins. USB alone cannot power or program Rev E.

## Security (must land before the WSS port is ever enabled)

Per-device self-signed cert (matches the `scheme=https` `_treadmill._tcp`
contract) + per-device bearer token provisioned at first flash. Because
clients are trust-all TLS today, the token is MITM-stealable on the LAN:
**clients TOFU-pin the device cert fingerprint** (web/Kotlin/iOS) and the
token is bound to the cert fingerprint server-side. No plaintext TCP. No
hardcoded URLs anywhere — discovery via mDNS only (MCU advertises the belt
endpoint; the app server is discovered as a second service). MCU-side
clamps (12 mph / 15%) are the last line of defense against a compromised
app-plane host.

Until that lands, a hostile LAN peer is out of model for worker starvation
(sweep H6, bd precor-9_3x-ds4): the httpd worker reaps quiet keep-alive
sessions and bounds every phase of TLS I/O to 3 s (`reqbudget::conn`), so a
stale or dribbling socket cannot keep Stop out, but 3-4 sessions kept busy
on purpose still can. An unauthenticated peer can already POST /api/speed.

## RAM budget (N8, no PSRAM — measured gate at M5)

~380 KB usable SRAM must hold: TLS server sessions (~40–50 KB each),
NimBLE dual-role (~90 KB), WiFi buffers, 4 KB parse buffer, executor state.
Policy: **cap concurrent TLS clients at 2**, reduce
`MBEDTLS_SSL_MAX_CONTENT_LEN` (4 KB is ample for newline-JSON), and publish
a measured `heap_caps` budget at M5. Escape hatch: ESP32-S3-WROOM-1-**N8R2**
(C2913204) is a BOM-only swap (same footprint) if the measured budget
fails.

## Exact production artifact identity

`build_safety_manifest.py` is a fail-closed, non-flashing tool. It validates
the exact production `sdkconfig`, hashes the application, bootloader, partition
table, sdkconfig, host safety model, builder, JSON schema, and this plan, then
emits one deterministic `bundle_sha256`. The machine-readable contract is
hashed first; that hash is combined with the four flash/config artifacts so
there is no circular self-hash.

The build snapshots every input once and fails if any artifact is
missing/empty, if any two hashed inputs share one filesystem identity, if the
application/bootloader do not have ESP image headers, if the partition table
does not have the ESP partition-table form, if its output path or inode aliases
any hashed input, if the 2 s task WDT is
not enabled and initialized with panic/reset, if the panic action is not an
immediate silent reboot, if core dump/apptrace panic work can delay reset, if
the target is not exactly ESP32-S3, if brownout detection is absent, if any halt/debug
mode is enabled, or if the configured brownout selector is not the highest
documented ESP32-S3 threshold below the supplied physical minimum +3V3
measurement. Validation rechecks selector/voltage/measurement correspondence
even when a manifest's hashes were recomputed. The selector numbers are
inverse to voltage: for example, with a measured 3.05 V minimum, level 3
(approximately 2.98 V), not level 7, is the highest supported threshold below
the measurement. The exact schema bytes used for validation are the same
single snapshot recorded in the manifest hash.

The exact sdkconfig gate remains mandatory on every flashed build:

```bash
grep CONFIG_ESP_TASK_WDT_PANIC=y sdkconfig
```

The partition table is `firmware/esp32_rs/partitions_esp32tap.csv`: `nvs` 24 KB
at 0x9000, `phy_init` 4 KB at 0xf000, `factory` 2 MB at 0x10000, and `storage`
(LittleFS) 1 MB at 0x210000, then `otadata`, `otatok` and two 2 MB OTA slots.
It is in use on Board 1;
the manifest builder hashes whichever table the production build emits.

Every bench log, scope/logic-analyzer capture, and contact-timing record names
the resulting `bundle_sha256`. Rebuilding or changing any covered byte creates
a different identity and invalidates evidence recorded for the prior bundle.

## Milestones (each gates the next)

M1–M3 are **bench-only by definition** — no milestone before the
treadmill-contact gate involves the treadmill. Treadmill work happens only
in TC1/TC2 inside the gate section below.

* **M1 — host-parity build (bench).** `kv_protocol`/`mode_state`/
  `emulation` compiled for linux + ESP32; the existing `cpp/tests` doctest
  suite runs as the golden parity suite on both. UART loopback rig proves
  inverted 9600 8N1 both directions against a recorded Pi capture.
  *Status note (2026-07-27):* the repository-closeable host-side half of
  M1 is done — the portable core (`firmware/esp32/components/portable_core`,
  forked from `cpp/` with per-file provenance) compiles for linux and
  esp32s3, the forked `cpp/tests` doctest suite is green on the host, and
  the new safety-controller host suite (C++ port of `safety_model.py`)
  passes. The esp32s3 build is pinned to `espressif/idf:release-v5.5`
  (the prescribed ESP-IDF 5.x; `-fno-rtti` verified applied via IDF's
  `build/toolchain/cxxflags` response file). The UART loopback-rig half
  of M1 and all bench items remain open; Status stays **HOLD**.
* **M2 — serial engine on the bench rig (bench).** Loopback rig (two
  inverted bench UARTs, or a Pi running `python/tools/listen.py`, replaying
  recorded console bursts through J1/J2): hardware bridge continuity;
  RX-parsed stream matches the `cpp/tests` golden vectors and a
  logic-analyzer diff vs a Pi capture; emulate TX cycle timing measured on
  the analyzer against a Pi capture, characterizing UART-FIFO pacing on the
  emulate TX path (confirmation, not discovery, given the 128-byte FIFO).
* **M3 — emulate + full safety envelope on the bench rig (bench).**
  Exact lease identity/generation, 4 s owner silence, 1.5 s complete-frame
  freshness, gap-safe entry/exit, zero-on-entry, relay-feedback faults,
  physical STOP limitation, 3 h timer, clamps, active-low USB attach, and
  relay release on task-WDT stall of **each** supervised task (serial engine,
  emulate cycle, interval executor — stalled one at a time). The entire matrix
  above has one regression test per cell and actual-contact timing on the
  production artifact.

## Treadmill-contact gate — the single first-contact checklist

The board must never touch the treadmill until every box below is checked.
**This checklist is the only authoritative phrasing of the gate**; README
bring-up step 7 and ORDERING.md point here. (It supersedes the earlier,
self-contradictory wording that defined M2/M3 on the treadmill while also
requiring M3 before treadmill contact.)

1. M1, M2, M3 green **on the bench rig**, evidence (test logs,
   logic-analyzer captures) archived.
2. Safety-matrix bench evidence explicitly includes the WDT column: proof
   that stalling each supervised task releases the relay via panic reset.
   **HARD CONFIG GATE (independent verification, not just a behavior test):**
   `grep CONFIG_ESP_TASK_WDT_PANIC=y sdkconfig` MUST pass on the *exact*
   sdkconfig of the binary being flashed to the treadmill — the IDF default
   only logs the stall and never releases the relay, so a build missing this
   flag is silently unsafe even though the board looks alive. The WDT-release
   behavior test in this item must have been run on THAT build's sdkconfig,
   not a debug build. The manifest builder must pass all other WDT,
   brownout, and no-halt checks, and the evidence must name its exact
   `bundle_sha256`. (This is the specific gap an independent 2026-07-23
   review flagged: behavior can pass on one build and regress on the flashed
   one; verify the flag on the artifact, every flash.)
3. The 1,000-cycle no-splice analyzer gate and 10 ms / 250 ms / 2.25 s
   contact-timing gates pass on that bundle, and the `RELAY_PULSE` contract
   above is implemented and bench-measured on that bundle (stalled safety task
   releases K1 within the measured Q3 release time).
4. Signal-integrity-while-dead test passed (README bring-up step 6).
5. +8 V rail sourcing capacity measured per the PiZeroHat WIRING-CHECKLIST
   before first connect (carried-forward unknown).
6. USB enumeration, active-low VBUS indication, no-pull-up-while-absent,
   reset/ROM behavior, and hot-unplug pass with current-limited +8 V plus USB.
7. Belt clear; console e-stop/safety key within reach; PiZeroHat
   WIRING-CHECKLIST discipline followed for the physical hookup.

First contact then proceeds in two still-gated steps:

* **TC1 — treadmill Proxy observation.** Board in-line, relay never
  energized (build with Emulate disabled/compiled out). Verify stock
  treadmill behavior and parsed telemetry vs the Pi. This is the
  first-ever treadmill contact.
* **TC2 — first treadmill Emulate.** Only after TC1 is clean AND the M3
  watchdog-matrix suite has been re-run on the exact build being flashed.
  Confirms motor tolerance of UART-FIFO pacing on the real motor.

* **M4 — radios.** NimBLE FTMS peripheral + HRM central; **24 h+ WiFi/BLE
  coex soak is a hard bench gate** (BLE conn interval ≥50 ms, non-zero
  slave latency, supervision timeout ≥4 s; HRM central scans duty-cycled
  and stopped once the saved strap connects; expect and tolerate BLE
  notification drops during OTA pulls). Fallback if the soak fails:
  second radio / second MCU — decided here, not later.
* **M5 — control plane.** WSS + token + TOFU pinning, mDNS, server.py
  adapter (Unix-socket client → WSS client), HRM verbs, on-MCU interval
  executor with push-down-then-mirror + checkpoint buffering/replay,
  measured RAM budget published. Client work: today's clients expect ONE
  base URL — decision recorded here: **server-proxies-belt** (server.py
  remains the single base URL for app clients and proxies belt commands to
  the MCU; FTMS/Zwift and the safety envelope never depend on it).
* **M6 — OTA + provisioning + acceptance.** Dual app partitions, HTTPS
  pull accepted only when belt speed = 0 AND mode = Proxy, rollback on
  boot failure; NVS provisioning (WiFi creds, cert, token); a
  `ship-check`-style acceptance script (bench rig profile + treadmill
  profile).

## Testing discipline (project rules apply unchanged)

Two tiers everywhere: host unit tests (ported doctest suite + new
executor/watchdog tests, mocked time) AND live hardware integration on the
bench rig with real timing. Every safety behavior gets its regression test
written first. The coex soak is a bench requirement, not analysis. Nothing
is claimed to work until it ran end-to-end on the rig; nothing touches the
treadmill before the **treadmill-contact gate checklist** above is fully
checked (M1–M3 green on the bench rig — M2/M3 are bench-only, so this is
non-circular).

## Carried-forward unknowns (deliberate)

RJ45 pin 4 function (pass through untouched, never probe); whether the
motor tolerates pin-6 silence (no Idle mode on the ESP32 until
characterized — Proxy bridge is the idle state); BLE RSSI inside the metal
motor hood (antenna fully on-board, 3.25/3.30 mm from the edge, + plastic enclosure + air gap;
site-survey before final enclosure placement); +8 V rail sourcing capacity
under worst-case motor load (WIRING-checklist measurement before first
connect).

---

*Status note (2026-07-27, QEMU behavioral harness):* the firmware now has a
headless behavioral verification vehicle ahead of the bench rig:
`esp32/tools/qemu_harness/run.sh` builds the default image plus a second
`build_qemu_test/` image (`idf.py -B build_qemu_test -DESP32TAP_QEMU_TEST=1
build`) and drives scenario suites S1–S6 under the pinned esp-QEMU
(espressif/idf:release-v5.5): proxy passivity over real try5 capture replay
+ synthetic 14-key cycles + malformed-frame fuzz, console-silence semantics
(benign in Proxy, `emergency:console_stale` while emulating), the full
gap-safe emulate-entry audit ordering (`tx_enable_on` before `relay_cmd_on`,
zero-first wire cycle, 5-burst/14-key coverage), console takeover
(`emergency:console_takeover`, no latched fault), and on-MCU clamp
rejection/acceptance at the exact 120/30 limits. Observability is the
SafetyController audit ring drained to UART0 (`QTAUDIT`) — the same event
strings the host suite asserts. The `ESP32TAP_QEMU_TEST` surface lives
entirely in `esp32/main/qemu_test/` plus two `#if`-selected type aliases in
`firmware_context.h` and one guarded block in `app_main.cpp`; it exists
because the pinned QEMU provably hard-wires only uart0/uart1 chardevs
(UART2 unwireable → motor tap remapped to UART0 RX under the flag) and its
GPIO model has no drivable inputs (→ scripted K1/TREAD_OK/VBUS with a 2 ms
break-before-make relay model). The default build is byte-identical in
behavior: S6 re-runs the unmodified `tools/qemu_smoke.sh` and proves the
production binary contains none of `QTAUDIT`/`QTSTATE`/`qemu_test`. None of
this is bench evidence; Status stays **HOLD** and every M2/M3 bench gate
remains open.

*Status note (2026-07-27, harness evidentiary hardening):* review findings
on the QEMU harness were closed by strengthening its evidence, not the
firmware: `QTSTATE` now reports the shim-OBSERVED IO-boundary levels
(`io_relay`/`io_tx`, what `set_relay_cmd`/`set_tx_enable` last drove — so
relay/TX assertions are no longer controller self-reports) plus `t_us`
(guest clock at snapshot), which the scenarios use for hard guest-time
bounds: S2b brackets `emergency:console_stale` to 1.2–4.0 s guest after a
verified still-EMULATING/no-prior-emergency pre-stop sample (a
`CONSOLE_FRESH_US` regression to ≥4 s or a premature freshness kill now
fails, not just "fires eventually"), and S3 bounds 25 emulate bursts to
≤8 s guest (a burst-cadence regression past ~330 ms/burst fails; the
wall-clock mean-gap check stays advisory). A new `QT k1
<auto|stuck|bypass|emulate|open|closed>` scripting verb reaches the
fail-closed feedback paths the always-succeeding K1 model never could:
S7a proves a stuck relay fails the entry closed at the 10 ms feedback
deadline (`emergency:entry_feedback_timeout`, latched fault, zero wire
bytes, re-entry refused after healing + fresh lease), S7b proves
mid-EMULATING pole loss (`emergency:relay_feedback_invalid`) releases
relay+TX at the IO boundary and silences the wire. The batch-emitted
entry-intent audit labels (`command_zero`..`wait_entry_gap`) are now
documented as intent markers, with actuation evidence carried by the
feedback-qualification events, `io_relay`/`io_tx`, and the byte-level TX
capture. All shim changes stay inside `esp32/main/qemu_test/`; the
default build re-passed the unmodified smoke and the strings gate
(including the new `io_relay`/`io_tx`/`k1` surface: absent from the
production binary). Full harness (S1–S7), host suite, and repo pytest all
green. Still no bench evidence; Status stays **HOLD**.
