# Treddy — Rust firmware

The firmware the board runs: an ESP32-S3 safety core plus the Bluetooth
application tier. It is the only implementation. (Its C++ and Python
predecessors are in git at the tags listed in [`ARCHIVE.md`](../ARCHIVE.md).)
For a system-level walkthrough of how the crates, tasks, safety state machine,
lease arbitration, BLE stack, and OTA pipeline fit together, see
[`ARCHITECTURE.md`](ARCHITECTURE.md).

A latched fault is cleared only by `clear_fault`, reached from one place: a
Treddy Stop/Pause `ResetFault` write (`ble/treddy.rs`, which calls
`control::clear_fault`; a refusal comes back as `ATT_ERR_FAULT_LATCHED`). It
needs Proxy, contacts seen at rest in bypass after the 50 ms release settle
window, and the same health emulate entry needs (TREAD_OK, a fresh console, an
idle-low TX line). It never enters emulate. The exact conditions are in
[`PLAN.md`](PLAN.md). The manual lease is 4 s; a BLE peer renews its own
(`control::keep_treddy_leases`, `control::keep_ftms_lease`).

The firmware is **BLE-only**. The Wi-Fi/HTTP/TLS/mDNS network tier (`net/`,
the coach and its `coach_core`, the record store, the HTTP OTA routes) was
deleted; the board is reached over Bluetooth by the Treddy GATT service, FTMS
and BLE OTA. Wi-Fi coexistence and TLS are off in every generated sdkconfig
(`tools/check_sdkconfig.py --ble-only`). The Wi-Fi driver symbols cannot be
turned off by Kconfig on the S3, so `tools/build.sh` instead asserts that the
linked image carries none (its `no-wifi` check).

There are several build products, and they must not be confused:

* `build/` is the production/default **safety-controller image**. It is built
  without the Cargo feature `ble`, so it contains no FTMS peripheral, Treddy
  GATT service or HRM central.
* `build_qemu_test/` enables `qemu-test,ble`. It exercises the application
  tier under esp-QEMU, but it also contains the test shim and prints
  `never flash to hardware`.
* `build_hw/` (`ONLY=hw`) is the hardware image: `ble` without the shim, with
  no Wi-Fi driver, TLS or httpd. `build_hw_proxy/` (`ONLY=hwproxy`) is the same
  with the feature `proxy-only`, which compiles relay energisation out for
  first treadmill contact; the build fails if its ELF still contains the
  RELAY_PULSE tick.

Neither hardware image is signed off for unattended treadmill use.

---

## Layout

```
firmware/
├── Dockerfile                    pinned toolchain (IDF v5.5.4, espup v0.15.1,
│                                 esp Rust 1.90.0.0, ldproxy 0.3.4)
├── sdkconfig.defaults            PLAN normative key set + Rust-specific keys
├── sdkconfig.defaults.qemu       QEMU-only overrides
├── partitions.csv                tracked partition-table source
├── build/  build_qemu_test/      untracked links to immutable generations
│
├── safety_core/    portable, no_std, zero dependencies, host-tested
├── treddy/         the ESP32-S3 binary (esp-idf-hal + esp-idf-sys)
├── program_core/   the interval executor and session metrics, no_std,
│                   forbid(unsafe), depends only on safety_core
├── ble_core/       Treddy, FTMS and heart-rate protocol bytes, no_std,
│                   forbid(unsafe), depends only on safety_core. No radio
│                   code; see "BLE" below
│
├── experiments/board_bringup/     bench instrument firmware for a new board
└── tools/
    ├── build.sh                  containerized build -> build/, build_qemu_test/
    ├── qemu_smoke.sh             boot smoke test of the production image
    │                             (checks provenance, runs qemu_smoke_boot.sh)
    ├── run_harness.sh            QEMU scenarios and harness
    ├── check_pins.py             GATE: pins.rs vs the board design
    ├── check_log_contract.sh     GATE: exact harness log strings
    ├── check_sdkconfig.py        GATE: watchdog, panic, debug and BLE-only settings
    └── dump_capture_fixtures.py  real capture data -> safety_core/tests/fixtures/
```

`build/` and `build_qemu_test/` are generated, untracked symlinks into
`.artifacts/`. Each target is a sealed generation named by its canonical
manifest identity. A directory that merely has the expected filenames is not a
current image: every consumer verifies the complete member set, source digest,
toolchain identity, and symlink generation while holding the physical-worktree
artifact lock.

**Independent crates, no virtual workspace.** A workspace containing both
a `build-std` xtensa member and host members forces a default target on every
member, so `cargo test -p safety_core` would try to build tests for xtensa.
Split, each crate gets its own `.cargo/config.toml` and its own `Cargo.lock`.

---

## GPIO map (Rev E, from `../hardware/rev-e/tools/design.py`)

| GPIO | Net | Direction | Note |
|---|---|---|---|
| IO4 | `K1_NC_FB` | input | K1 feedback pole, normally closed |
| IO5 | `K1_NO_FB` | input | K1 feedback pole, normally open |
| IO6 | `TREAD_OK_MCU` | input only | via R32; never drive |
| IO7 | `VBUS_PRESENT_N` | input | LOW = VBUS present |
| IO8 | `RELAY_PULSE` | output | liveness toggle, 1 kHz square wave: a 500 us `esp_timer` callback, enabled only while the supervised serial engine renews its permission (`K_RELAY_PULSE = 8` in `pins.rs`, `treddy/src/hal/pulse.rs`, policy in `safety_core/src/liveness.rs`); works on Board 1 (see `PLAN.md`). |
| IO15 | `TX_ENABLE` | output | |
| IO16 | `PIN3_RX` | input | |
| IO17 | `ESP_TX` | output | |
| IO18 | `CONS_RX` | input | |
| IO19 / IO20 | `USB_DN_R` / `USB_DP_R` | native USB | |
| IO21 | `RELAY_CMD` | output | R23 10 k pull-down |
| IO38 | `STATUS_LED` | output | |

---

## Commands

```bash
# Host — no Docker, no espup, plain stable rustc. The safety core, including real
# treadmill recordings (safety_core/tests/captures.rs).
cargo test --manifest-path safety_core/Cargo.toml

# Host — the interval executor. Sub-second; this is the fast inner
# loop when working on program logic.
cargo test --manifest-path program_core/Cargo.toml

# Host — the BLE protocol tier (~1 s). This is where nearly all the real BLE
# behaviour is verifiable; the radio is not (see "BLE" below).
cargo test --manifest-path ble_core/Cargo.toml

# Source gates. All three are required and run automatically at the top of
# tools/build.sh, before the container starts.
python3 tools/check_pins.py            # GPIO map vs design.py
python3 tools/check_unsafe_budget.py   # the REAL unsafe containment (see below)
python3 tools/check_wdt_chain.py       # every checkable link of the WDT chain

# Generated-sdkconfig gate (also run inside tools/build.sh, which FAILS on it).
python3 tools/check_sdkconfig.py build/sdkconfig --label prod
python3 tools/check_sdkconfig.py build_qemu_test/sdkconfig --allow-qemu --ble-only
# --ble-only additionally forbids Wi-Fi coexistence, TLS and httpd; build.sh
# applies it to every image that carries the radio (hw, hwproxy, qemu-test).
python3 tools/check_sdkconfig.py build_hw/sdkconfig --label hw --ble-only

# Device images (pinned, recipe- and toolchain-attested container).
tools/build_image.sh              # build and label the pinned image
tools/build_image.sh --check --kind production
tools/build_image.sh --check --kind qemu-test
tools/build.sh                 # -> build/, build_qemu_test/, build_hw/, build_hw_proxy/
ONLY=hw tools/build.sh         # one image: prod, qemu, hw, hwproxy, both or all
# Reproducible: three from-scratch builds (cargo target dirs wiped between
# each) are byte-identical. This is a PLAN requirement, not hygiene —
# `bundle_sha256` is how a bench log names the artifact it measured, so
# identical source must give identical bytes. Requires
# CONFIG_APP_REPRODUCIBLE_BUILD=y; without it IDF stamps __DATE__/__TIME__
# into esp_app_desc and every build differs.
tools/check_log_contract.sh

# Provenance-safe inner loop. With no revision option, Git's complete dirty
# tracked/untracked state is authoritative; positional paths are only
# conservative hints and cannot hide other changes.
tools/fast.sh
tools/fast.sh --base main
tools/fast.sh --range main..HEAD

# Release gate: the full sweep (about 21 minutes). `DEEP=1` adds no gates any
# more (the HTTP soak went with the network tier). The sweep runs `python3 -m
# pytest` itself, so the interpreter on PATH needs pytest, pytest-xdist and
# pytest-timeout; `uv run` supplies them without touching the system Python:
uv run -q --no-project --with pytest --with pytest-xdist --with pytest-timeout bash tools/sweep.sh

# Boot smoke test, then every QEMU scenario.
IDF_IMAGE=treddy-rust:build tools/qemu_smoke.sh
tools/run_harness.sh            # tools/qemu_scenarios (BLE tier) + tools/qemu_harness (-m "not net")

# One gate on its own, e.g. the mandatory adversarial gate (sweep gate
# `bleattacks`, attacks A-G over Treddy and FTMS). `env -C` keeps the
# directory change to that one command. tools/sweep.sh runs the scenarios file by
# file as separate gates.
uv run -q --no-project --with pytest --with pytest-xdist --with pytest-timeout \
  env -C tools/qemu_scenarios python3 -m pytest test_ble_attacks.py -q -n 3
```

`tools/build_image.sh --recipe` fingerprints the exact build recipe: the
Dockerfile's path, executable permission bits, and bytes plus the
deny-by-default `.dockerignore` policy. Read-only snapshot sealing therefore
does not change the recipe identity, while an executable-bit change does.
Generated bundles, Cargo targets, and caches are outside that context.
The wrapper probes the pinned IDF commit, verbose Espressif Rust compiler,
`ldproxy` linker shim, esptool, target, and managed-component lock once when it
creates the image. It removes that probe container, creates a separate
no-override container from the stage image, and commits only the OCI label
changes so the stage entrypoint, command, and environment remain intact.
`ldproxy` is the relevant linker identity here because it is the linker Cargo is
configured to invoke; the Xtensa linker it delegates to is not a replacement
for that fact. `ldproxy` has no version-reporting CLI mode: version/help flags
enter link mode and fail without linker arguments. The wrapper instead
validates the exact `ldproxy 0.3.4` package and bin record in
`$CARGO_HOME/.crates2.json`, requires PATH to resolve to that Cargo-installed
binary, and records the SHA-256 of `$CARGO_HOME/bin/ldproxy` without executing
it.

`--check` performs one `docker image inspect` and never starts a container. It
requires the current recipe label, the creation-time toolchain attestation,
and an immutable `sha256:…` image ID, then emits the complete canonical
toolchain record for either the production feature set (empty) or QEMU-test
(`qemu-test,ble`). Both are release-profile builds. Keep the two identities
straight: the recipe SHA-256 is not the Docker image ID. A changed recipe or
component lock intentionally rejects the old image with a command to rebuild
it; changing ordinary firmware source invalidates the artifact input digest,
not the toolchain image.

The supported setup is `tools/build_image.sh` followed by `tools/build.sh`; do
not use an ad-hoc image with the same mutable tag. `tools/fast.sh` verifies the
selected production or QEMU generation before starting a firmware gate. Exit
20 means the expected public bundle symlink or its manifest is missing; exit 21
means the public bundle exists but its declared input digest is stale. Either
permits exactly one rebuild in that invocation, followed by verification. Exit
22 (invalid) or 23 (internal failure) stops without trying to disguise the
problem as staleness. To repair an ordinary source or recipe change explicitly,
rebuild the image when the image check asks for it, then run `tools/build.sh`.
Do not delete shared Cargo caches or hand-edit `.artifacts/`.

### Gates on the compute fleet (and Hetzner overflow)

`tools/fleet_gates.py` runs any selection of the gates above on any Linux
Docker host: a fleet worker, a temporary Hetzner Cloud worker, or this machine.
It checks prerequisites (Docker, CPUs, memory, disk), gets the toolchain image,
builds only the firmware images the selection needs, and runs the gates. Output
goes to `artifacts/fleet-gates/`: `summary.json` (pass/fail counts, durations,
image SHA-256s, toolchain provenance, commit), `junit.xml`, per-gate logs and the
built images. It exits nonzero on any failure, and a pytest gate where every test
was skipped counts as a failure.

```bash
tools/fleet_gates.py --list                          # gates (sweep.sh's names) and groups
tools/fleet_gates.py --gates host,blecp,test_ble_ota.py # run here, now
# On the fleet, for a COMMITTED ref (prints a merged summary and artifact paths):
tools/fleet_gates_dispatch.py --ref HEAD --gates host,blecp,test_ble_ota.py --kind cloud
tools/fleet_gates_dispatch.py --ref HEAD --gates sweep --lanes fleet,here   # 2 shards: cloud + this machine
```

Selections accept gate names (`blecp`), scenario files (`test_ble_ota.py`) and
groups: `host` (cargo crates, the firmware part of
`hardware/rev-e/tests`, the update tool tests), `qemu`, `sweep` (exactly `tools/sweep.sh`), `deep`,
`all`. `--shard K/N` gives the same duration-balanced split on every worker.

Toolchain: the runner reuses a local `treddy-rust:build` image. If none is
present, it builds one from the Dockerfile on the base image
pinned by digest in `fleet_gates.py` (`BASE_IMAGE`, the base sukkot's image was
built from), because `espressif/idf:release-v5.5` floats. On a dedicated 8-vCPU
Hetzner worker, the pinned pull takes 66 s and the build 184 s. A saved image
is 6.5 GB even zstd-compressed, and fleet jobs receive only a git bundle, so
building per worker is cheaper than moving the image. The launcher's default
`--cpus 8 --memory-gib 32` makes the fleet pick a dedicated-vCPU type (ccx33,
about USD 0.27/h), because the QEMU gates are wall-clock sensitive. It runs at
most one fleet job at a time unless `--max-fleet-parallel` is raised. A `here`
lane reuses a persistent checkout under `~/.cache/treddy-fleet-gates/`, so
its cargo and firmware builds are incremental.

`IDF_REF=v5.5.4` is a **hard requirement**, not hygiene: the
`espressif/idf:release-v5.5` tag tracks a branch, and IDF commit `b70607c08b7`
added a `sdmmc_host_t` field that esp-idf-hal 0.46.2 builds with an exhaustive
Rust struct literal — the crate stops compiling.

---

## What the type system carries here

* **`#![forbid(unsafe_code)]` on the pure crates** — `safety_core`,
  `program_core` and `ble_core` — compiler-enforced, and `forbid` cannot be
  lifted by an inner `allow` (that is a hard error). `check_unsafe_budget.py`
  now asserts the line is still THERE on all three: `program_core` and
  `ble_core` carried it with nothing verifying it, and deleting it is a
  one-character act no other gate would have noticed.
  On the **binary**, the containment is partly compiler-enforced and partly
  gate-enforced, and the difference matters:
  * `src/tasks/`, `src/context.rs` and `src/pins.rs` carry their own
    module-level `#![forbid(unsafe_code)]` → compiler-enforced.
  * `main.rs` carries `#![deny(unsafe_code)]` and grants `#[allow]` to exactly
    `hal`, `log` and `qemu_test`. **`deny` alone does NOT contain anything**:
    it is a lint level any module can lift for itself with an inner
    `#[allow(unsafe_code)]`. An earlier version of this README (and of
    `hal/mod.rs`) claimed otherwise; a reviewer disproved it by counterexample
    (`qemu_test/mod.rs` does contain an unsafe block). Corrected 2026-07-28.
  * The hole `deny` leaves is closed by **`tools/check_unsafe_budget.py`**, a
    required gate in `tools/build.sh`: it asserts the allowlist of
    unsafe-bearing files, the allowlist of `allow(unsafe_code)` sites, a
    `// SAFETY:` comment on every unsafe block, and the exact line budget
    (78 production lines; 693 more in code
    the default image does not contain). Its counting rule is stated in the
    script, so the number is reproducible rather than asserted.
* **`no_std` + never naming `alloc`** in `safety_core`, so a heap allocation in
  the serial read path or the emulate cycle is a compile error.
* **Newtyped units.** `SpeedHundredths` is reachable only through
  `SpeedTenths::to_hundredths()`, so the ×10 to the wire unit cannot be skipped
  or doubled. `Feedback::from_gpio(NcHigh, NoHigh)` cannot take its arguments
  swapped.
* **`Phase`/`TransferPhase` own the transfer deadline and feedback candidate**,
  so `self.phase = Phase::Proxy` destroys both and no emergency path has to
  remember to clear them.
* **`Option<Lease>` + `LeaseExpiry`** replaces a four-field invariant.
* **`PrevValue` is owned and `Copy`**, so a cached key can never point into a
  frame that has been overwritten.
* **`ExitZeroFrameOwed`** is an unforgeable token: PLAN normal-exit step 1
  cannot be discharged without first claiming and transmitting the exit zero
  frame.
* **`SafetyIo::apply(OutputIntent)`** is the only output write site, so
  tx-before-relay is single-sourced instead of a bypassable convention.

## What it does NOT carry — honest limits

Three kinds of bug that have happened here compile cleanly. Only a test or an
assertion catches them:

| Defect | What catches it |
|---|---|
| FreeRTOS tick misconfiguration | `const _: () = assert!(configTICK_RATE_HZ == 1000)` and `check_sdkconfig.py` |
| Relay-feedback sampling too slow for the 10 ms deadline | boot-envelope cases 9/10 and S3/S7a timing |
| A nonzero first frame after entry | `EmulationCycle` (`EmulateSessionId`), the boot-envelope cases, and S3's `first14[0] == b"[inc:0]"` |

One case of the last kind was found and fixed: a normal exit, re-acquire and
second entry can all fit inside one 100 ms emulate-task period, so an
edge-detector on a bool sees `true, true`, never resets the cycle, and the
second session's first burst carries the old motion. `EmulationCycle` tracks
`Option<EmulateSessionId>` instead, which cannot confuse two sessions.

Uncheckable by any compiler and carried entirely by the tests and
the harness: relay entry/exit ordering, fail-closed on unknown feedback,
`BOTH_CLOSED` as a latched fault in every mode, `BOTH_OPEN` as transit-only, the
50 ms relay release settle window and the `clear_fault` preconditions, the
exact-deadline-loses rule, the 1.5 s console freshness, the 4 s lease, the
0–120 / 0–30 / 0–198 clamps, and the 3-hour timeout.

Verification gaps that must not be papered over:

* **The task-WDT panic path has never been validated.** A
  small plain-C program on the same emulator stalled
  identically with no panic, so `qemu_smoke.sh`'s
  `forbid "Task watchdog got triggered"` currently forbids an unreachable
  condition — so 11 of `qemu_smoke.sh`'s 12 assertions are load bearing and one
  is not, and "all 12 green" must not be read as covering the WDT chain.
  It needs bench hardware,
  and belongs on the treadmill-contact checklist as a bench gate.
  **What IS automated now (2026-07-28):** `tools/check_wdt_chain.py`, a required
  build gate, verifies every link of that chain that is checkable from the
  repository — all three supervised tasks subscribe to the task WDT, ABORT if
  the subscribe fails, and feed it; the bounded feedback window does NOT feed it
  (feeding a last-resort guard from inside a spin is how a stall goes
  unnoticed); the generated sdkconfig carries the 2 s panic/reset/no-delay key
  set (via `check_sdkconfig.py`); and `RELAY_CMD` has a pull-down to GND in
  `design.py`, so a Hi-Z pin releases K1 rather than floating. It narrows the
  gap to exactly one unverifiable link and it does **not** close it: that the
  panic actually resets the SoC and releases K1 within 2.25 s remains a bench
  measurement with a scope on the contacts.
* **The feedback window busy-waits holding the safety mutex** for up to ~10 ms
  (non-yielding `esp_rom_delay_us` at priority 10 on core 0), bounded by the
  controller's own 10 ms deadline and far under the 2 s task WDT. Since
  2026-07-28 it is bounded a SECOND time, without trusting the clock:
  `MAX_WINDOW_POLLS` (4x the normative poll budget) makes it fail closed on its
  own — worst case ~40 ms of relay-closed time on a defective clock instead of
  2 s and a reboot — and that path is now host-tested against a frozen clock
  (`fork_extensions.rs`) instead of being an unvalidated claim. It now
  re-samples TREAD_OK every 200 µs, but the real TREAD_OK-to-NC latency is still a bench measurement, not
  a software guarantee.
* **QEMU timing is not faithful** (`Ets::delay_us(500)` measured 2041 µs). The
  200 µs `FEEDBACK_POLL_US` window and the 2 ms `K1_TRANSIT_US` model are
  emulator-tuned; the sub-millisecond feedback window needs a real relay on a
  real board regardless of language.

### The interval executor — what is proven, and what is not

`program_core/` runs a loaded workout: the 1 s tick loop, interval advance,
pause/resume, skip, prev, extend, adjust-duration and completion. It is
host-tested (`cargo test --manifest-path program_core/Cargo.toml`). Storage is
bounded (24 intervals, 20-byte names, durations capped at 24 h), the
encouragement text rotates through a fixed list, and a pause itself commands
zero speed, because there is no layer above this one to do it.

Programs reach the device over the Treddy GATT service, and
`tools/qemu_scenarios/test_ble_program.py` (sweep gate `bleprogram`) and
`test_ble_program_motion.py` (`blemotion`) prove them in QEMU on guest time:
start at zero, rollback, pause/resume/skip/prev, stop, completion and the
last-run latch, and that a program owns app motion (a Treddy speed starts or
splits a manual program, a speed of zero ends it as a user stop).
`control.rs` is the one path to the belt: the executor and the BLE surface call
the same lease, clamp and auto-emulate logic, and the executor hands its lease
back on stop so a manual command works again afterwards.

Not proven, and not claimed:

* **A loaded program does not survive a reboot.** It lives in RAM. That is a
  decision, not an omission: a reboot drops the relay and ends the run, so
  silently resuming a workout on the next boot would be wrong without an
  explicit human gesture. The executor writes no flash.
* **Encouragement is not in the 44-byte state frame.** A requested program
  (ProgJson) rendering includes it only while it is pending (one tick).
* **Real hardware.** Everything above is QEMU. On Board 1 the executor has run
  a program on the treadmill at 1.0 mph; a console takeover in the middle of a
  program is not yet proven there (bd `precor-9_3x-d03`).

---

### Persistence — there is none

The record store (program history, saved workouts, run records, the profile)
went with the network tier, and nothing on the device replaces it. Live session
metrics and the last completed run are RAM only (`session_runtime.rs`); a
reboot loses them. The 1 MB `storage` partition is unused; it stays in the table because changing
the layout needs a USB flash. At runtime the firmware writes flash only for OTA
(the slots and `otadata`) and for the chosen heart-rate strap, which
`ble/strap.rs` keeps in NVS under `hrm_strap` and writes only when the user
selects or forgets one. The OTA token (`otatok`) is provisioned from the host.
The flash-erase pacer
(`components/flash_pace`, checked by `tools/check_flash_pace.py`) still paces
every erase, because a burst of them drops the relay.

### Over-the-air update (BLE) — how to use it, and what is proven

The device handlers are `treddy/src/ble/ota_ble.rs`; the pure protocol and
crypto (`derive_ota_key`, `ota_begin_hmac`, `Sha256`) are in
`ble_core/src/treddy.rs`. The operator tools are
`firmware/tools/ble_ota_deploy.py` and `migrate_partitions.py`. There
is no HTTP update path and no backup/restore: the record store they served is
gone.

**The flash layout.** `partitions.csv` keeps nvs, phy_init, factory
and storage and adds `otadata` (0x310000), `otatok` (0x312000, a 3-page NVS
partition holding only the update token), `ota_0` (0x320000) and `ota_1`
(0x520000), each slot the size of factory. `factory` stays as the USB image and
the bootloader's last resort. `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`: a new
image boots once as PENDING_VERIFY and is marked valid by `confirm_boot_now`,
which `ota_worker` runs after the BLE advertising edge (it never runs on the
NimBLE host task); one that resets first is rolled back by the bootloader.

**One-time migration of a board flashed before OTA** (bootloader, table and
token all have to arrive over USB; the bootloader is never updated over the
air). Run these from the repository root; the operator scripts live in
`firmware/tools/` and the bundle in this directory's `build_hw/`:

```bash
FIRMWARE_DIR=firmware
ONLY=hw $FIRMWARE_DIR/tools/build.sh
uv run firmware/tools/migrate_partitions.py plan    --port /dev/ttyACM0 --bundle $FIRMWARE_DIR/build_hw
uv run firmware/tools/migrate_partitions.py migrate --port /dev/ttyACM0 --bundle $FIRMWARE_DIR/build_hw
```

`migrate` refuses unless the board carries exactly the pre-OTA table, copies
nvs and storage to `~/esp32tap-backups` first, writes the app into factory,
erases otadata, writes the token into otatok, then the table, then the
bootloader (the board is bootable after each step), and requires nvs and
storage to read back byte-identical. The token (32 random bytes) is kept in
`~/.config/esp32tap/ota_token`, mode 0600, and is never printed or documented
here. `token --port ...` (re)provisions only the token partition. **There is no
record here of this tool being run on a board**, though Board 1 does use this
layout.

**Updates.** Over BLE directly, or through the Pi bridge, again from the
repository root:

```bash
FIRMWARE_DIR=firmware
uv run firmware/tools/ble_ota_deploy.py --address <BLE address> status
uv run firmware/tools/ble_ota_deploy.py --address <BLE address> deploy $FIRMWARE_DIR/build_hw/treddy.bin
uv run firmware/tools/ble_ota_deploy.py --bridge <ws url> deploy $FIRMWARE_DIR/build_hw/treddy.bin
```

**Which build is running.** `status` prints `build`: the commit that last changed
the firmware, with `-dirty` if there were uncommitted changes, and the image's
ELF SHA-256. The app shows the same commit in Settings, under Versions. `deploy`
fails if the board comes back on its old slot or running a different image.

**Release the relay first.** `deploy` reads the device state before BEGIN and
refuses to go on if the belt moves, a program runs, or the relay is engaged
(`check_safe_to_deploy` in `ble_ota_deploy.py`). A Stop of a manual run leaves
the belt held at zero in emulate with the relay engaged, so stop everything,
then release the relay with a Treddy Stop/Pause **ProxyHandback** (op `0x05`,
`STOP_OP_PROXY_HANDBACK` in `treddy_ble_proto.py`; the app sends it). Run
`ble_ota_deploy.py ... status` and confirm the relay is no longer engaged
(`relay=false`) before running `deploy`. (A console button press is not a
reliable substitute: console takeover only happens when a previously nonempty
`hmph` or `inc` value changes.)

`deploy` authenticates with an HMAC derived from the token
(`K_ota = SHA256("treddy-ble-ota-v1" || token)`), streams 4 KB windows
(240-byte `OTA_DATA` packets, then a `SYNC_WINDOW` with a CRC-32 that the
device acknowledges), commits, and waits for the device to reconnect with the
new image confirmed. `--name` selects the scan name (default `Treddy`) and
`--token-file` the token.

**Device rules.** `OTA_DATA` writes land in a static 4096-byte window buffer
without blocking the NimBLE host task; HMAC, SHA-256, CRC-32 and flash writes
all run on the separate `ota_worker` task (priority 2, exempt from the task
watchdog). BEGIN is the authenticated step: it needs a valid MAC derived from
the `otatok` token and is refused with `AUTH_REQUIRED` when no token is
provisioned. Three bad MACs start a 5 s lockout (`AUTH_MAX_FAILS`,
`AUTH_LOCKOUT_US` in `ota_ble.rs`). With no token the status read still works
and an idle ABORT is acknowledged OK; it leaves the update and boot state
unchanged, but it refreshes the nonce and clears the refusal code. Every other
request (sync
window, commit, data) finds no session and answers `NOT_OWNER`. The belt
refusals: BEGIN, an upload in progress, and a COMMIT that would restart are
refused while the belt moves or a program runs, and the restart also needs the
relay released. A QEMU test image is refused by any non-test image.

**USB flashing after an update.** Once a board has booted an OTA slot,
otadata points at it, and a plain USB flash of factory is NOT what boots.
Erase otadata as part of any USB flash: `esptool.py erase_region 0x310000
0x2000`.

**What QEMU proves** (`tools/qemu_scenarios/test_ble_ota.py`, sweep gate
`bleota`, through the real `ota_ble` handlers and the real IDF update path):
BEGIN refused with `AUTH_REQUIRED` when no token is provisioned and when the
MAC is wrong, the bad-MAC lockout, the belt refusals (BEGIN, the dropped
upload, a COMMIT that would restart, with the relay engaged too),
window CRC and whole-image digest refusals, an image that applies, boots from
`ota_0`, is confirmed and reports the new build id (driven through
`ble_ota_deploy.py` itself), an image that never confirms and is rolled back
by the real bootloader (and reported in the log), and a head-only upload that
does not verify against the stale bytes after it. **What it does not**: the
radio (QEMU has none: the data arrives through `QT ota_feed`, and the
advertising edge that confirms a boot is `QT ota_confirm_request`), BLE
throughput and heap pressure, flash timing on the real part, and the migration
itself.

### BLE (`ble_core`) — what is proven, and what is not

`ble_core` is the FTMS and Heart Rate **protocol** tier: characteristic
encoding, Control Point parsing, and the km/h <-> mph conversion. Its test
vectors pin the exact bytes phones and watches already receive, including two
lossy ones (the truncating mph->km/h divide that makes 12.0 mph encode as 1930
while Speed Range advertises 1931; the uint24 distance field). Changing one
changes what an already-paired device sees.

Proven, on the host, in about a second (92 cases):

* Every characteristic's bytes: Treadmill Data (13 bytes, fixed flags 0x040C),
  Feature, Speed Range, Incline Range, Training Status, Machine Status, and the
  three-byte Control Point response.
* Control Point parsing is TOTAL over untrusted input — every 1- and 2-byte
  input, and 3-byte inputs across the whole opcode/parameter space, return
  rather than panic; short payloads and unknown opcodes are refused.
* The unit conversion in both directions, including truncation at
  the extremes, a round-trip within 0.1 mph across **every** speed the belt can
  be commanded, and the integer half-percent
  rounding proven equal to the floating-point rule over all 65 536
  values an `i16` Control Point write can carry.
* The belt edge: a Control Point write becomes a `CpEffect` in `safety_core`
  newtypes — never a raw integer — and a speed write cannot disturb the incline
  or vice versa. `treddy/src/control.rs` is THE ONE PATH TO THE BELT and owns
  the lease, the clamps and the auto-emulate policy.
* **Clamping here is asymmetric, and the asymmetry is the point.** ABOVE the
  range nothing is clamped: a peer asking for 40 mph converts faithfully, is
  refused by the controller, and is told `INVALID_PARAM`, rather than moving the
  belt at a speed nobody asked for. A
  clamp in front of the controller would be a second opinion about what is
  safe. BELOW the range it is clamped: `SetTargetInclination(-10%)`
  becomes 0.0% and succeeds, because "go under your minimum" has exactly one
  safe reading, Supported Inclination Range already publishes the floor to the
  client, and refusing it left a route-simulating app's belt stuck on the last
  uphill grade for the whole descent. Both directions are pinned by tests so
  neither can be "tidied" into the other.

### The BLE tier on the device (`treddy/src/ble/`, feature `ble`)

`ble_core` is bytes; this is the radio. `ble/ftms.rs` registers the FTMS GATT
service and advertises; `ble/central.rs` scans for a heart-rate strap and
subscribes to its notifications; `ble/mod.rs` owns the NimBLE port lifecycle.
`src/hr.rs` holds the reading (fixed-size, `#![forbid(unsafe_code)]`);
`ble/treddy.rs` posts the app's HRM scan/connect/forget commands to it and
`ble/strap.rs` persists the chosen strap.

**A Control Point write reaches the belt through `control` and nowhere else**,
by one of three routes chosen in `ble/ftms.rs::apply_for`: Stop goes to
`interval_executor::stop_program_and_belt`; while a program runs,
`program_motion_ble_only` judges the write (a speed of zero stops the program
and belt, a nonzero-speed or incline write overrides through
`control::command_program_motion`); every other write goes through
`control::command_ftms`. Acks and rejected writes return without commanding
motion. Manual FTMS and Treddy commands share the `Surface::Http` lease slot
(the name predates the deleted HTTP tier), deliberately: a second slot would be
a second lease holder, and one phone on two links would emergency-stop itself
every time the user touched the other. Program motion uses the separate
`Surface::Executor` slot.

**A running program is not freely overridable from FTMS.** While a program
runs, `program_motion_ble_only` checks in this order: a write is refused only
when `executor_inhibited` is set and `executor_inhibited_at` is `Some` (the
console-takeover stamp; an inhibit set without the stamp, as after a lease
loss, does not refuse here); a speed of zero then stops the program and belt (before any ownership
or pause check, and answers FAILED if motion remains commanded); for a nonzero
speed or an incline write, a Treddy-owned program refuses (`RESULT_FAILED`,
belt unchanged) unless the app has turned the override on with its own op
(`OP_SET_USER_METRICS`, `session_runtime::ftms_override_allowed`, default off);
a paused program refuses; and a target outside the program range is refused.
Before that range check, a positive speed below 0.5 mph is raised to 0.5 mph
and an incline above 15% is clamped to 15% (and succeeds: `test_ble_control_point.py`
proves a 40% request lands at 15%); a speed above the maximum is refused. With
the override on and every check passed, the write goes into the program under
the program's lease and the program keeps running
(`test_an_ftms_speed_write_during_a_treddy_program_is_routed_into_it`).

**Stop skips those ownership checks, but is not guaranteed to succeed.**
Routing it like every other effect meant that while the interval executor held
the lease it came back `Reject::NotOwner`, so a user running a program at 6 mph
who pressed stop in Zwift was answered `RESULT_FAILED` with the belt still
running. `CpEffect::Stop` now calls `ProgramState::stop` and then
`stop_program_and_belt`, which commands the zero under the lease the executor
already holds. `stop_the_belt` answers SUCCESS only if the device commands no
motion afterwards (which includes "nothing was running") and FAILED otherwise.
Driving the plan and then commanding zero again as a separate step is wrong:
that follow-up came back `NotOwner` in QEMU. A Stop of a BLE-commanded manual
run holds the belt at zero in emulate with the relay still engaged and frees the
lease (`test_ble_stop_and_lease.py`); it does not hand the belt back to the
console, and `ProxyHandback` is a separate Treddy op for that.

**Enabling NimBLE is two Kconfig keys and nothing else** — `CONFIG_BT_ENABLED=y`
plus `CONFIG_BT_NIMBLE_ENABLED=y`. They came from reading esp-idf-sys 0.37.2's
own `src/include/esp-idf/bindings.h:603-688`, which gates the NimBLE headers on
exactly those two symbols (BUILD-OPTIONS.md does not document them; it points
at a `menuconfig` flow that applies to the `pio` builder, not the `native` one
this port uses). `bt` is a BASE ESP-IDF component, so no
`extra_components` and no `bindings_header` are involved.

#### THE FIRST BLE-ENABLED IMAGE REBOOT-LOOPED, and that is the design constraint

`nimble_port_init` does **not** return an error when the controller cannot come
up. Measured, under esp-QEMU 9.2.2 (esp32s3):

```
I (15990) BLE_INIT: BT controller compile version [b7de11e]
I (15991) BLE_INIT: Using main XTAL as clock source
assert failed: 0x4206ea5c <cached disabled>:1753
Backtrace: ...
Rebooting...
```

An `assert()` inside the closed-source BT blob is a panic; under this
firmware's PLAN-normative `CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT` a panic is an
immediate reset; **and a reset drops the relay mid-run**. The device booted,
came up for a moment, and died, every ~1.8 s, forever.

So "a failing radio is survivable" could not be written as a `match` on a
return code — by the time that call returns there is nothing left to handle. It
is a guard in FRONT of the call: `ble::identity_address` refuses to hand the
controller a part whose eFuse identity address is not a factory unicast MAC
(OUI not `00:00:00`, multicast bit clear). That is a question *about the radio*
and it is meaningful on hardware — a part with a blank eFuse block cannot
advertise a valid address — rather than an "am I an emulator?" sniff, which is
a check that lies on any hardware it has not met. QEMU reports
`00:00:00:00:00:02`, which is why a bare all-zero test was not enough.

The BLE task is also spawned **last**, at priority 3 (below every
WDT-supervised task; only the OTA worker, 2, is lower), after the belt is
already controllable, and it is deliberately **exempt from the task
watchdog**: the watchdog's remedy is a reboot, and trading a working treadmill
for a stalled radio is the wrong trade. That exemption is written into the
normative matrix in `tasks/mod.rs`. It is not unsupervised, though: the field
supervisor (`tasks/supervisor.rs`) watches the radio's 1 s tick and the NimBLE
host. A tier counts as wedged once it has been silent for more than 180 s.
The device then restarts only after the belt has been idle at every
one-second check for 10 consecutive seconds (controller in Proxy, nothing
commanded or observed moving, no running program, a paused one included),
followed by a fresh staleness check (`tasks/supervisor.rs`;
`test_ble_supervisor.py`).
Until then a wedged host just means Bluetooth goes quiet while the belt and
console are unaffected. A radio that never came up is never stamped, so it is
never restarted.

#### Memory — measured, and one number honestly missing

Same image, same sdkconfig, `--features qemu-test` with and without `ble`. These two images were measured
while the network tier still existed, so they are historical: the no-BLE column
carries code that has since been deleted.

| | no BLE | with BLE | delta |
|---|---|---|---|
| app image | 890 560 B | 1 141 104 B | **+250 544 B** (54% of the 2 MB factory partition) |
| internal RAM free at `heap_init` | 281 024 B (274 KiB) | 252 352 B (246 KiB) | **-28 672 B (28 KiB)** |

The 28 KiB is the static cost of *linking* the stack — `.data`/`.bss` plus the
IRAM carve-out, which on the S3 comes out of the same SRAM (from the link map:
~1.5 KB DRAM and ~18 KB IRAM attributable to `libbt.a`/`libbtdm_app.a`). It is
paid before `app_main` whether or not the radio ever starts.

The runtime heap cost of a running NimBLE host was **49,252 B on Board 1**, and
the stack fits. QEMU cannot measure it, because the controller aborts before
`nimble_port_init` returns; `bring_up` samples the free heap either side of that
call and logs `ble: heap cost N bytes (free X -> Y)`. That figure predates
removing the network tier.

#### What QEMU DOES prove: the device survives a dead radio

`tools/qemu_scenarios/test_ble_degraded_safety.py` (sweep gate `bledegrade`)
asserts, on a device whose radio was refused:

* one boot, no `Rebooting...`, no `assert failed:`, no Guru Meditation — and it
  fails loudly if NimBLE ever *does* come up under QEMU, because then the suite
  would be vacuous;
* the belt is still commandable and stoppable through the same belt edge the
  Control Point uses, with no radio;
* the heap does not drift while the parked BLE task ticks.

The whole qemu-test image is built `--features qemu-test,ble`, so **every**
scenario in the tree already runs against a device whose radio failed to come
up. That file states the property; the others would go red with it.

#### What QEMU ALSO proves: the whole belt edge, with no radio

The test line used to be drawn one layer too low. Only `access_cb`'s mbuf copy
needs Bluetooth; everything below it — `plan` -> `effect_of` -> `apply` ->
`control::command`, the lease, the clamps, the auto-emulate policy and the FTMS
result mapping — is ordinary Rust operating on the real safety controller and
the real relay. So the qemu-test-only shim verb **`QT ble_cp <hex>`** feeds
bytes to exactly those calls, in the same order `on_control_point` makes them,
and `tools/qemu_scenarios/test_ble_control_point.py` (sweep gate `blecp`) drives the belt edge end to end on a machine with no Bluetooth
adapter in it.

It is not a simulated radio and it is not a second path to the belt; it is the
same two function calls in a build that is never flashed. It exists because two
REAL defects were, until it, establishable only by reading:

* **FTMS Stop was denied by the lease exactly when it mattered.** Every effect
  went through the one command function, so while the interval executor owned
  the belt a Stop came back `Reject::NotOwner` and the peer was answered
  `RESULT_FAILED` with the belt still running at the program's speed, with no
  other stop available to an FTMS-only peer. Stop now takes the route the app's
  stop button takes. **Both Stop cases were run RED against the pre-fix image.**
* **A negative Set-Target-Inclination was refused** where the Pi daemon clamped
  to 0.0% and answered SUCCESS, so a route-simulating app on a descent left the
  belt on the previous uphill grade for the whole downhill.

#### On hardware

QEMU has no BLE radio, so the radio path is proven only on Board 1. Measured
there with the earlier Wi-Fi-era firmware (bd `precor-9_3x-l0h`):

* Advertising, connecting, all 7 FTMS characteristics and 1 Hz notifications,
  and 50 of 50 connect/disconnect cycles.
* Control Point writes that moved the real belt: 1.0 mph, 2.0% incline, Stop.
  `Start` was refused while the console was driving.
* NimBLE host stack low-water mark 4,164 B of 8,192 B.

Not proven, or not recorded:

* A real chest strap: pairing, live heart rate and reconnecting. The saved strap
  (`ble/strap.rs`, NVS key `hrm_strap`) has only run under QEMU.
* Repeating the measurements above on the Bluetooth-only image.
* Owner sign-off on FTMS writes being unauthenticated.

---

## Dependencies

**Device runtime:** Espressif's `esp-idf-hal` 0.46.2 and `esp-idf-sys` 0.37.2,
plus the three local crates `safety_core`, `program_core` and `ble_core`.
Build-dep `embuild` 0.33.

**`esp-idf-svc` is deliberately excluded** — it drags in `serde`,
`embedded-svc` and their tails, and its latest release pins `esp-idf-hal` ^0.45
-> `esp-idf-sys` ^0.36, a generation behind the 0.46/0.37 pair this port uses
(only one crate may link `esp_idf_hal`). Verified absent from the target graph.
NVS is called directly through `esp-idf-sys`.

No managed (remote) ESP-IDF components.

### How the bindings decide what exists (read this before "the symbol is missing")

A feature was once blocked for a while on the belief that `esp-idf-sys` was
missing headers. It was not, and the cause is worth stating because the same
mistake is cheap to repeat: a Kconfig symbol that gates an `#include` in
esp-idf-sys's stock `src/include/esp-idf/bindings.h` was unset, so bindgen saw
no declarations (`httpd_ssl_*` was the case; that server is gone).

Components that the stock header does not name need a `bindings_header` on their
`[[…extra_components]]` entry (see the `flash_pace` entry in `treddy/Cargo.toml`).
`[package.metadata.esp-idf-sys] esp_idf_components` is the WRONG lever to add a
component: it is an exclusive whitelist that *trims* the build, so naming a few
components drops all the others and CMake fails. All of this is documented in
`BUILD-OPTIONS.md` inside the `esp-idf-sys` crate source.

`safety_core` has **zero dependencies**, dev or otherwise.

The ~50-crate transitive tail is pulled in **by Espressif's crates, not chosen
by us**, and is inherent to the std/ESP-IDF path.

**Written ourselves rather than taking a crate** — `FixedStr<N>` (instead of
`heapless::String`, which is already in the graph) and the QT command queue
(instead of `heapless::spsc`).
