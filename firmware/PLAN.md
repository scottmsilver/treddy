# Treddy firmware safety contract

**Not cleared for unattended treadmill use.** The rules here are normative for
the Rust firmware in this directory: relay ordering, leases, watchdog, deadlines
and the bench evidence they need. How the firmware is laid out, built and tested
is in [`README.md`](README.md). The original milestone plan
(C++, Wi-Fi, the Raspberry Pi server) is in git at the tag `legacy-2026-12-22`.

No repository test substitutes for contact-measured bench evidence.

## Proxy is a relay bridge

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

Calculated values (not measured; the `../hardware/rev-e/sim/` models give the same order of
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
`../hardware/rev-e/README.md`; bd issue `precor-9_3x-4uv` stays open for the scope check).

* Code: policy in `safety_core/src/liveness.rs` (no unsafe; 12 host
  tests in `safety_core/tests/liveness.rs`); pin and timer in
  `treddy/src/hal/pulse.rs`; `K_RELAY_PULSE = 8` in `pins.rs`; wiring in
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
  observation. The 1 s transfer deadline is unchanged.
* Verification so far: the first implementation passed the full firmware sweep
  (26 of 26 gates including the QEMU entry/exit scenarios). An independent
  review then found three defects (precharge surviving a pulse outage, pulses
  not cancelled when another task forces Proxy, and a callback-count budget
  that did not bound elapsed time), all fixed with a host test each. Firmware
  sweep on the fixed code: see commit message. The production unsafe budget
  went 69 to 76 lines. `check_pins.py` (a build gate) and
  `../hardware/rev-e/tests/test_firmware_pins.py` check `pins.rs` against `design.py`.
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
  gaps), safety timers on
  `esp_timer` (monotonic).
* **Core 1: the radio** — the NimBLE host (Treddy GATT, FTMS, heart-rate
  central, OTA).
* Required sdkconfig (the default puts Bluetooth on core 0; it must be overridden):
  `CONFIG_IDF_TARGET="esp32s3"`,
  `CONFIG_IDF_TARGET_ESP32S3=y`,
  `CONFIG_BT_NIMBLE_PINNED_TO_CORE=1`, BT controller on core 1,
  `CONFIG_BT_NIMBLE_MAX_CONNECTIONS=3`,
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

## Safety contract

Implemented by `safety_core`; its host tests cover every rule below.

### Atomic control lease

There is exactly one owner:

```text
(transport, concrete_connection_handle, monotonically_increasing_generation)
```

`transport` is a manual transport or the local EXECUTOR. (The code still calls
one manual transport `Wss`. It is the name of the shared app/FTMS lease; there is
no WebSocket.) Generation prevents a recycled handle from inheriting an old lease. Only the exact owner may mutate speed/incline or renew liveness.
Non-owner commands, heartbeats, and disconnects are ignored by the motion
engine. Accepting a higher generation for the same concrete handle first
invalidates every lower-generation active identity. If a lower generation
owns the lease, supersession is an owner loss (below) before the new connection
is registered; the new generation remains unowned until an explicit acquire.

Manual ownership uses one **4 s total-silence deadline**. There is
no second timer and no 10 s reconnect grace. Owner disconnect immediately
commands zero and releases ownership. While Emulating the belt is then HELD at
zero with K1 closed (the hand-back hold, below); anywhere else relay and TX
enables are deasserted.
Reconnect begins unowned at zero and must explicitly acquire a new generation.
The on-device executor owns a non-network lease; RF loss does not end or
silently transfer it, but local safety events, reset, and WDT do.
The controller's 4 s deadline is unconditional. Its only renewer besides an
accepted command is `heartbeat`, and nothing renews a lease that sits in Proxy
(a refused entry), so that one lapses.

The app (Treddy GATT) and an FTMS Control Point share ONE manual owner identity.
The app may take the belt from an FTMS peer mid-run (`control::treddy_takeover`):
the FTMS lease is handed over, which holds the belt at zero, and the app's own
command follows. Liveness follows the peer whose command the controller accepted
last (`control::Via`):

* the app: its own `HEARTBEAT` writes renew the lease
  (`control::keep_treddy_leases`). Every program it starts runs under the same
  4 s deadman (`LeaseKind::AppDeadman`), so a workout stops if the app goes away;
* FTMS: the BLE task renews it once a second while that peer is connected
  (`control::keep_ftms_lease`). A stalled BLE task stops renewing and the 4 s
  deadline fires. Open limit: a NimBLE host task that stalls without a reset
  leaves the cached connection renewing.

A GAP disconnect or a host reset ends only the leases that peer held
(`control::treddy_link_lost`, `control::ftms_link_lost`).

Every Stop (Treddy Stop, FTMS Stop) is one function: the program's stop plan,
then `control::stop_belt`: for whichever surface owns the lease, zero commanded
speed in every mode but Proxy and release. An entry in flight is aborted (owner
disconnect; K1 has not closed), an exit in flight is left to finish, and a Stop
from Proxy never takes the lease or starts a transfer. A Stop that leaves motion
commanded never reports success.

An FTMS SetTargetInclination or Start/Resume written in Proxy is refused
("operation failed") without asking the controller: the speed it would carry into
the entry is unknown, not zero. A SetTargetSpeed in Proxy enters with incline
zero. During a gap-safe exit every Control Point motion is refused. Start/Resume
re-commands the current motion; there is no remembered resume speed.

Every public operation carrying a monotonic timestamp advances all due lease,
console-freshness, and transition deadlines before it may consume or mutate
state. A command or reentrant request at an exact deadline loses to that
deadline. In particular, a complete console frame arriving at age 1.5 s is
rejected before it can replace the stale timestamp.

| Command source ↓ / failure → | 4 s owner silence | owner disconnects | another peer disconnects | reset/brownout | task-WDT |
|---|---|---|---|---|---|
| Manual (app or FTMS) | zero + hold (Proxy if not Emulating) | zero + hold | no effect | hardware Proxy, no resume (residual risk below) | hardware Proxy (residual risk below) |
| Console bridge | no effect | no effect | no effect | NC bridge remains/defaults | NC bridge |
| EXECUTOR under `NoDeadline` | continues if console/safety inputs remain valid | continues | continues | Proxy, program discarded | Proxy, program discarded |
| EXECUTOR under `AppDeadman` (every app program) | zero + hold, program pauses | zero + hold, program pauses | no effect | Proxy, program discarded | Proxy, program discarded |

"zero + hold" is the hand-back hold below; "zero + Proxy" still applies when
the owner is lost outside Emulating (in Proxy, or with a transfer in flight).

An executor interval override remains executor-owned; a transient
client never becomes a second liveness authority. The three-hour no-change
policy remains separately testable, but it cannot extend a four-second manual
lease.

An ordinary executor command never mints a new executor generation:
once the executor has lost its lease to any cause, only an explicit Start/Resume
may acquire again.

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

Owner decision: **losing the lease owner while Emulating holds the
belt at zero in Emulate** until a console button press hands control back.
"Losing the owner" is any of: the 4 s manual lease expiring, the owner's
disconnect, or supersession by a newer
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
precondition). The application reaches it only through the Treddy `ResetFault` command.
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

Known limit: `connect` takes no clock, so the
owner-supersession stop records its release at t=0. That release opens no
settle window at any real time — a lingering contact after a supersession
latches (fail-closed) — and conditions 3 and 4 measure from t=0. The run is
still broken at that release edge, so a clear after a supersession still
needs two bypass samples taken after it, at least 1 ms apart.

The production acceptance test must perform at least 1,000 normal entry/exit
cycles and observe MOT6 plus actual K1 contacts. It rejects a byte/frame splice
or order violation. GPIO-only timing is insufficient. Required measured
latencies are: TREAD_OK fault to stable NC at most 10 ms; owner disconnect or
lease deadline while Emulating to zero frames on MOT6 at most 250 ms, with K1
still closed (the hand-back hold); injected supervised-task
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

## Exact production artifact identity

`tools/build.sh` builds from a sealed snapshot of the inputs and writes
`artifact-manifest.json` next to the image. Its `manifest_sha256` covers the
application, bootloader, partition table, flash arguments and sdkconfig.
`tools/check_sdkconfig.py` fails the build unless the 2 s task WDT panics and
resets, the panic action is an immediate silent reboot, nothing (core dump,
apptrace, debugger) can delay or replace that reset, and brownout detection is
on.

Still open: the brownout selector must be the highest ESP32-S3 threshold below
this board's measured minimum +3V3, and that minimum has not been measured. The
selector numbers are inverse to voltage: with a measured 3.05 V minimum, level 3
(about 2.98 V) is the right one, not level 7.

The exact sdkconfig gate remains mandatory on every flashed build:

```bash
grep CONFIG_ESP_TASK_WDT_PANIC=y sdkconfig
```

The partition table is `partitions.csv`: `nvs` 24 KB
at 0x9000, `phy_init` 4 KB at 0xf000, `factory` 2 MB at 0x10000, and `storage`
(unused) 1 MB at 0x210000, then `otadata`, `otatok` and two 2 MB OTA slots.
It is in use on Board 1;
`manifest_sha256` covers whichever table the build emits.

Every bench log, scope/logic-analyzer capture, and contact-timing record names
the resulting `manifest_sha256`. Rebuilding or changing any covered byte creates
a different identity and invalidates evidence recorded for the prior bundle.

## Treadmill-contact gate: first contact of a newly built board

Board 1 is past this point and in use on the treadmill (results in
`../hardware/rev-e/README.md`). A new board must pass every item first. README bring-up step 7
and ../hardware/rev-e/ORDERING.md point here.

1. Host tests, the QEMU sweep and the bench bring-up pass, with the evidence
   (test logs, logic-analyzer captures) archived.
2. Safety-matrix bench evidence explicitly includes the WDT column: proof
   that stalling each supervised task releases the relay via panic reset.
   **HARD CONFIG GATE (independent verification, not just a behavior test):**
   `grep CONFIG_ESP_TASK_WDT_PANIC=y sdkconfig` MUST pass on the *exact*
   sdkconfig of the binary being flashed to the treadmill — the IDF default
   only logs the stall and never releases the relay, so a build missing this
   flag is silently unsafe even though the board looks alive. The WDT-release
   behavior test in this item must have been run on THAT build's sdkconfig,
   not a debug build. `check_sdkconfig.py` must pass on it, and the evidence must name its exact
   `manifest_sha256`. (This is the specific gap an independent 2026-07-23
   review flagged: behavior can pass on one build and regress on the flashed
   one; verify the flag on the artifact, every flash.)
3. The 1,000-cycle no-splice analyzer gate and 10 ms / 250 ms / 2.25 s
   contact-timing gates pass on that bundle, and the `RELAY_PULSE` contract
   above is implemented and bench-measured on that bundle (stalled safety task
   releases K1 within the measured Q3 release time).
4. Signal-integrity-while-dead test passed (README bring-up step 6).
5. +8 V rail sourcing capacity measured before first connect.
6. USB enumeration, active-low VBUS indication, no-pull-up-while-absent,
   reset/ROM behavior, and hot-unplug pass with current-limited +8 V plus USB.
7. Belt clear; console e-stop/safety key within reach; the
   physical hookup checked by a second look before power.

First contact then proceeds in two still-gated steps:

* **TC1 — treadmill Proxy observation.** Board in-line, relay never
  energized (`ONLY=hwproxy`, which compiles Emulate out). Verify stock
  treadmill behavior and parsed telemetry.
* **TC2 — first treadmill Emulate.** Only after TC1 is clean AND the
  watchdog-matrix suite has been re-run on the exact build being flashed.
  Confirms motor tolerance of UART-FIFO pacing on the real motor.

## Known unknowns

RJ45 pin 4 function (pass it through untouched, never probe); whether the motor
tolerates pin-6 silence (the Proxy bridge is the idle state, so the firmware
never relies on it); +8 V rail sourcing capacity under worst-case motor load.
