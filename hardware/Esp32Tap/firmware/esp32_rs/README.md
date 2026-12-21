# Esp32Tap — Rust firmware

Rust port of the Esp32Tap ESP32-S3 safety core plus an in-progress standalone
application tier.

One deliberate, owner-approved exception (bead `precor-9_3x-3yk`): the relay
release settle window and `clear_fault` were added to the C++ core, the Rust
port and `safety_model.py` in lockstep, because they change the compared
contract. `clear_fault` is the safety controller's fault-recovery step. The
firmware reaches it from one place: a Treddy Stop/Pause `ResetFault` write
(`ble/treddy.rs`, which calls `control::clear_fault`; a refusal comes back as
`ATT_ERR_FAULT_LATCHED`). The HTTP reset endpoint went with the network tier.
`clear_fault` needs Proxy, a bypass sample taken after the 50 ms settle
deadline, an unbroken bypass run begun after the release and seen by a later
sample to hold for the 1 ms stable interval, and emulate entry's own health
(TREAD_OK, a fresh console, an idle-low TX line). It never enters emulate. The
4 s manual lease is unchanged; a BLE peer renews its own lease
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

Neither hardware image is signed off for unattended treadmill use; see
[`2026-07-30-independent-firmware-audit.md`](2026-07-30-independent-firmware-audit.md)
for the independent build, source, API-contract, and QEMU evidence (it
predates the hardware images).

---

## Layout

```
esp32_rs/
├── Dockerfile                    pinned toolchain (IDF v5.5.4, espup v0.15.1,
│                                 esp Rust 1.90.0.0, ldproxy 0.3.4)
├── sdkconfig.defaults            PLAN normative key set + Rust-specific keys
├── sdkconfig.defaults.qemu    -> ../esp32/sdkconfig.defaults.qemu   (symlink)
├── partitions_esp32tap.csv       tracked partition-table source
├── build/  build_qemu_test/      untracked links to immutable generations
│
├── safety_core/    CRATE 1 — portable, no_std, ZERO dependencies, host-tested
├── esp32tap/       CRATE 2 — the ESP32-S3 binary (esp-idf-hal + esp-idf-sys)
├── difftest/       CRATE 3 — host-only differential harness vs the C++ core
├── program_core/   CRATE 5 — the interval executor (port of ProgramState) and
│                             the stored-record codec, no_std, forbid(unsafe),
│                             depends only on safety_core
├── ble_core/       CRATE 6 — FTMS encoding + HR parsing, no_std,
│                             forbid(unsafe), depends only on safety_core.
│                             Port of rust/ftms + rust/hrm PROTOCOL logic;
│                             their bluer transport is Linux-only and stayed
│                             behind. NO RADIO CODE — see "BLE" below
│
├── experiments/wdt_qemu_control/  plain-C control proving the task-WDT panic
│                                  path is unreachable under esp-QEMU
└── tools/
    ├── build.sh                  containerized build -> build/, build_qemu_test/
    ├── qemu_smoke.sh             regular provenance-checking wrapper around
    │                             ../../esp32/tools/qemu_smoke.sh
    ├── check_pins.py          -> ../../esp32/tools/check_pins.py    (symlink)
    ├── run_harness.sh            runs the COMMITTED harness against this image
    ├── check_case_parity.py      GATE: 159 cases, 1:1 names, 3-way chain
    ├── check_log_contract.sh     GATE: exact harness log strings
    ├── check_sdkconfig.py        GATE: build_safety_manifest.py's own rules
    └── dump_capture_fixtures.py  real capture data -> difftest/fixtures/
```

`build/` and `build_qemu_test/` are generated, untracked symlinks into
`.artifacts/`. Each target is a sealed generation named by its canonical
manifest identity. A directory that merely has the expected filenames is not a
current image: every consumer verifies the complete member set, source digest,
toolchain identity, and symlink generation while holding the physical-worktree
artifact lock.

For clarity, the earlier migration note that “`build_qemu_test/` remains a
tracked legacy bundle until the clean-build proof succeeds” is historical; the
clean-build proof and untracking are complete, so that sentence no longer
describes the checkout.

**Independent crates, no virtual workspace.** A workspace containing both
a `build-std` xtensa member and host members forces a default target on every
member, so `cargo test -p safety_core` would try to build tests for xtensa.
Split, each crate gets its own `.cargo/config.toml` and its own `Cargo.lock`.

---

## GPIO map (Rev E, from `tools/design.py`)

| GPIO | Net | Direction | Note |
|---|---|---|---|
| IO4 | `K1_NC_FB` | input | K1 feedback pole, normally closed |
| IO5 | `K1_NO_FB` | input | K1 feedback pole, normally open |
| IO6 | `TREAD_OK_MCU` | input only | via R32; never drive |
| IO7 | `VBUS_PRESENT_N` | input | LOW = VBUS present |
| IO8 | `RELAY_PULSE` | output | liveness toggle, 1 kHz square wave: a 500 us `esp_timer` callback, enabled only while the supervised serial engine renews its permission (`K_RELAY_PULSE = 8` in `pins.rs`, `esp32tap/src/hal/pulse.rs`, policy in `safety_core/src/liveness.rs`); implemented, unproven on hardware (see `../PLAN.md`). `tests/test_firmware_pins.py` checks `pins.rs` against `design.py`; `tools/check_pins.py` only reads the legacy C++ `pins.hpp` |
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
# Host — no Docker, no espup, plain stable rustc. The ported safety cases.
cargo test --manifest-path safety_core/Cargo.toml

# Host — the interval executor. Sub-second; this is the fast inner
# loop when working on program logic.
cargo test --manifest-path program_core/Cargo.toml

# Host — the BLE protocol tier (~1 s). Every vector is the Pi
# daemon's, ported byte for byte. This is where nearly all the real BLE
# behaviour is verifiable; the radio is not (see "BLE" below).
cargo test --manifest-path ble_core/Cargo.toml

# Host — differential against the COMMITTED, UNMODIFIED C++ core.
cargo test --manifest-path difftest/Cargo.toml

# Language-agnostic gates. All four are REQUIRED and run automatically at the
# top of tools/build.sh, before the container starts.
python3 tools/check_pins.py            # GPIO map vs design.py
python3 tools/check_case_parity.py     # 159/159 + the 3-way model chain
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
ONLY=hw tools/build.sh         # one image: prod, qemu, hw, hwproxy, devkit, both or all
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

# The UNMODIFIED equivalence gates, against the RUST image.
IDF_IMAGE=esp32tap-rust:build tools/qemu_smoke.sh
tools/run_harness.sh            # tools/qemu_scenarios (BLE tier) + the committed harness (-m "not net")

# One gate on its own, e.g. the mandatory adversarial gate (sweep gate
# `bleattacks`, attacks A-G over Treddy and FTMS). `env -C` keeps the
# directory change to that one command. The scenarios live OUTSIDE the
# committed harness (which stays byte-identical to HEAD) and import it as a
# library; tools/sweep.sh runs them file by file as separate gates.
uv run -q --no-project --with pytest --with pytest-xdist --with pytest-timeout \
  env -C tools/qemu_scenarios python3 -m pytest test_ble_attacks.py -q -n 3

# The C++ gates must still pass, untouched.
make -C ../esp32/host test
bash ../esp32/tools/qemu_harness/run.sh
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

### Fast-loop benchmark contract

Timing acceptance is evaluated only from a canonical JSON record set:

```bash
python3 tools/benchmark_fast.py evaluate .bench/acceptance.json
```

The file contains `version`, the exact Task 0 `baseline_command`, an explicit
`candidate_command`, and `samples`. The baseline is the exact Task 0 reviewer
argv; the candidate is exactly `tools/fast.sh --base HEAD~1` from `esp32_rs/`;
the host samples use the full repository-relative `program_core` Cargo argv.
Every sample records its dataset, role, explicit argv array, commit SHA, start
load averages, wall time, exit status, retry count, pair index, physical
worktree, and artifact identity when one exists. Missing-provenance and host
identity fields are explicitly null. A stale-provenance record names the
retained bundle's canonical `manifest_sha256`: exactly 64 lowercase hexadecimal
characters with no `sha256:` alias. It must remain stable within each
production or QEMU-test cohort. Firmware artifact identities use the same
single representation. JSON keys and types are exact, duplicate keys,
non-finite numbers, numeric overflow, invalid Unicode, and non-canonical
serialization are rejected, and the input is bounded to 4 MiB. The executable
never interprets a shell command and never clears `/tmp/rustcargo`.

Collect five direct missing-manifest rejections (exit 20) and five direct stale
input-digest rejections (exit 21), ten host-only samples, then ten alternating
warm baseline/candidate pairs. Collect three more cold pairs in six distinct
detached worktrees. Each cold QEMU cache record must be exactly
`/tmp/esp32tap-target-${sha256(real-worktree)[:12]}/qemu`, matching
`tools/build.sh`, so all six caches are new and distinct; remove those
worktrees only after recording their paths and results. The missing samples
invoke the direct verifier against an absent expected public bundle link; the
stale samples invoke it against the matching `production`/`build` or
`qemu-test`/`build_qemu_test` public link. Each pair's starting one-minute loads
must be within 20%. The evaluator uses the exact nearest-rank p95 and ordinary
median and fails on an unexpected exit, any retry, a missing sample, or a
reused cold path. Acceptance requires
provenance-rejection p95 below 1 second, host p95 below 5 seconds, warm
candidate firmware p95 below 30 seconds, and candidate median no more than half
the broad baseline median, with all ten candidate runs passing without retry.
The schema and a synthetic valid record set are executable documentation in
`tools/test_benchmark_fast.py`. No timing claim is made here until the
controlled Task 11 measurements pass this evaluator.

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
tools/fleet_gates.py --gates host,test_ws.py,records # run here, now
# On the fleet, for a COMMITTED ref (prints a merged summary and artifact paths):
tools/fleet_gates_dispatch.py --ref HEAD --gates host,test_ws.py,test_records.py --kind cloud
tools/fleet_gates_dispatch.py --ref HEAD --gates sweep --lanes fleet,here   # 2 shards: cloud + this machine
```

Selections accept gate names (`wspush`), scenario files (`test_ws.py`) and
groups: `host` (cargo crates, C++ host tests, the firmware part of
`hardware/Esp32Tap/tests`), `qemu`, `sweep` (exactly `tools/sweep.sh`), `deep`,
`all`. `--shard K/N` gives the same duration-balanced split on every worker.

Toolchain: the runner reuses a local `esp32tap-rust:build` image. If none is
present, it builds one from the Dockerfile on the base image
pinned by digest in `fleet_gates.py` (`BASE_IMAGE`, the base sukkot's image was
built from), because `espressif/idf:release-v5.5` floats. On a dedicated 8-vCPU
Hetzner worker, the pinned pull takes 66 s and the build 184 s. A saved image
is 6.5 GB even zstd-compressed, and fleet jobs receive only a git bundle, so
building per worker is cheaper than moving the image. The launcher's default
`--cpus 8 --memory-gib 32` makes the fleet pick a dedicated-vCPU type (ccx33,
about USD 0.27/h), because the QEMU gates are wall-clock sensitive. It runs at
most one fleet job at a time unless `--max-fleet-parallel` is raised. A `here`
lane reuses a persistent checkout under `~/.cache/esp32tap-fleet-gates/`, so
its cargo and firmware builds are incremental.

`IDF_REF=v5.5.4` is a **hard requirement**, not hygiene: the
`espressif/idf:release-v5.5` tag tracks a branch, and IDF commit `b70607c08b7`
added a `sdmmc_host_t` field that esp-idf-hal 0.46.2 builds with an exhaustive
Rust struct literal — the crate stops compiling. Rust's exhaustive struct
literals give up the version tolerance the C++ deliberately keeps with
zero-init-then-assign.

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
    (76 production lines across `hal/` + `log.rs`; 346 more in code the
    flashed image does not contain — `qemu_test/` behind `feature = "qemu-test"`). Its counting rule is stated in the
    script, so the number is reproducible rather than asserted.
* **`no_std` + never naming `alloc`** in `safety_core`, so a heap allocation in
  the serial read path or the emulate cycle is a compile error. The C++ relies
  on review for this and in fact allocates (`kv_build` and
  `EmulationCycle::value_for` both return `std::string` on the cycle path).
* **Newtyped units.** `SpeedHundredths` is reachable only through
  `SpeedTenths::to_hundredths()`, so the ×10 to the wire unit cannot be skipped
  or doubled. `Feedback::from_gpio(NcHigh, NoHigh)` cannot take its arguments
  swapped.
* **`Phase`/`TransferPhase` own the transfer deadline and feedback candidate**,
  so `self.phase = Phase::Proxy` destroys both. In C++ they are three
  independent fields every emergency path must remember to clear.
* **`Option<Lease>` + `LeaseExpiry`** replaces a four-field invariant.
* **`PrevValue` is owned and `Copy`**, so the dangling-`string_view` finding the
  C++ `key_cache.h` documents is impossible rather than test-guarded.
* **`SafetyTimeoutFired`** is an unforgeable token: the mode→controller
  back-mirror cannot be invoked without having observed the timeout.
* **`SafetyIo::apply(OutputIntent)`** is the only output write site, so
  tx-before-relay is single-sourced instead of a bypassable convention.

## What it does NOT carry — honest limits

Of the four defects found in the C++ core, Rust addresses **one**:

| Defect | Status |
|---|---|
| Dangling `string_view` into a destroyed frame | **Eliminated as a class** (`PrevValue` is owned) |
| FreeRTOS tick misconfiguration | Still possible. `const _: () = assert!(configTICK_RATE_HZ == 1000)` — **parity** with the C++ `static_assert`, not an improvement |
| 10 ms feedback-qualification cadence bug | Still possible. Carried ONLY by boot-envelope cases 9/10 and S3/S7a timing |
| First-frame-nonzero ordering bug | Still possible. Narrowed by the mirror signature, the timeout token and (since the re-entry fix) the `EmulateSessionId` argument; the property lives in `EmulateTaskPolicy` + boot-envelope cases 8 and the re-entry case + S3's `first14[0] == b"[inc:0]"`. **One concrete instance of this class was found and fixed here and NOT in the C++** — see the re-entry note below |

**The re-entry instance (found by verification, fixed in Rust only).** The C++
`EmulateTaskPolicy` edge-detects emulate entry on a BOOL. A gap-safe normal
exit + re-acquire + second entry fits inside one 100 ms emulate-task period, so
the bool reads `true, true`, the arm edge is missed, `cycle.reset()` never
runs, and the second session's first transmitted burst carries the owner's
motion. Reproduced, then fixed here by passing `Option<EmulateSessionId>`,
which cannot alias two sessions. The C++ core still has it (that tree is
reference/fallback and is not modified by this port); filed as a defect against
it. Note what this says about the honest-limits table: Rust did not PREVENT
this class — a test and a newtype did.

Uncheckable by any compiler and carried entirely by the model, the 159 cases and
the harness: relay entry/exit ordering, fail-closed on unknown feedback,
`BOTH_CLOSED` as a latched fault in every mode, `BOTH_OPEN` as transit-only, the
50 ms relay release settle window and the `clear_fault` preconditions, the
exact-deadline-loses rule, the 1.5 s console freshness, the 4 s lease, the
0–120 / 0–30 / 0–198 clamps, and the 3-hour timeout.

Two verification gaps that are **not Rust's fault** and must not be papered over:

* **The task-WDT panic path has never been validated in either language.** A
  plain-C control on the same emulator (`experiments/wdt_qemu_control/`) stalls
  identically with no panic, so `qemu_smoke.sh`'s
  `forbid "Task watchdog got triggered"` currently forbids an unreachable
  condition — so 11 of `qemu_smoke.sh`'s 12 assertions are load bearing and one
  is not, and "all 12 green" must not be read as covering the WDT chain.
  Pre-existing gap in the C++ firmware's own verification; needs bench hardware,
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
  re-samples TREAD_OK every 200 µs (the C++ window does not, and tests the
  cached value — up to ~15 ms of software blindness against a 10 ms bench
  gate), but the real TREAD_OK-to-NC latency is still a bench measurement, not
  a software guarantee.
* **QEMU timing is not faithful** (`Ets::delay_us(500)` measured 2041 µs). The
  200 µs `FEEDBACK_POLL_US` window and the 2 ms `K1_TRANSIT_US` model are
  emulator-tuned; the sub-millisecond feedback window needs a real relay on a
  real board regardless of language.

### The interval executor — what is proven, and what is not

`program_core/` is a port of `python/program_engine.py`'s `ProgramState`,
written against `python/tests/test_program_engine.py` as its specification: the
1 s tick loop, interval advance, pause/resume, skip, prev, extend,
adjust-duration and completion. It is host-tested (`cargo test --manifest-path
program_core/Cargo.toml`). Every deliberate divergence is enumerated in that
crate's `lib.rs` header; the load-bearing ones are **bounded storage** (24
intervals, 20-byte names, durations capped at 24 h), **the
encouragement text is a rotating cheer** (the Pi picks one at random; the
on-device tick has no random source), and **pause
zeroing the belt**, which merges `server.py::_apply_pause_toggle` into
`toggle_pause`, because there is no layer above this one to forget to do it.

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
* **`_check_encouragement` is ported** (`ProgramState::check_encouragement`,
  called from the tick) as program logic, with the cheer rotating instead of
  random. What is gone is the AI coach that once consumed it on the device. It is
  not part of the 44-byte state frame; a requested program (ProgJson) rendering
  includes it only while it is pending (one tick).
* **Real hardware.** Everything above is QEMU. The executor has never driven a
  physical treadmill.

---

### Persistence — there is none

The record store (program history, saved workouts, run records, the profile)
went with the network tier, and nothing on the device replaces it. Live session
metrics and the last completed run are RAM only (`session_runtime.rs`); a
reboot loses them. The `storage` partition and the `joltwallet/littlefs`
component declaration in `esp32tap/Cargo.toml` are still present, but no
firmware code mounts it. At runtime the firmware writes flash only for OTA
(the slots and `otadata`) and for the chosen heart-rate strap, which
`ble/strap.rs` keeps in NVS under `hrm_strap` and writes only when the user
selects or forgets one. The OTA token (`otatok`) is provisioned from the host.
The flash-erase pacer
(`components/flash_pace`, checked by `tools/check_flash_pace.py`) still paces
every erase, because a burst of them drops the relay.

### Over-the-air update (BLE) — how to use it, and what is proven

The device handlers are `esp32tap/src/ble/ota_ble.rs`; the pure protocol and
crypto (`derive_ota_key`, `ota_begin_hmac`, `Sha256`) are in
`ble_core/src/treddy.rs`. The operator tools are
`hardware/Esp32Tap/tools/ble_ota_deploy.py` and `migrate_partitions.py`. There
is no HTTP update path and no backup/restore: the record store they served is
gone.

**The flash layout.** `partitions_esp32tap.csv` keeps nvs, phy_init, factory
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
`hardware/Esp32Tap/tools/` and the bundle in this directory's `build_hw/`:

```bash
ESP32_RS=hardware/Esp32Tap/firmware/esp32_rs
ONLY=hw $ESP32_RS/tools/build.sh
uv run hardware/Esp32Tap/tools/migrate_partitions.py plan    --port /dev/ttyACM0 --bundle $ESP32_RS/build_hw
uv run hardware/Esp32Tap/tools/migrate_partitions.py migrate --port /dev/ttyACM0 --bundle $ESP32_RS/build_hw
```

`migrate` refuses unless the board carries exactly the pre-OTA table, copies
nvs and storage to `~/esp32tap-backups` first, writes the app into factory,
erases otadata, writes the token into otatok, then the table, then the
bootloader (the board is bootable after each step), and requires nvs and
storage to read back byte-identical. The token (32 random bytes) is kept in
`~/.config/esp32tap/ota_token`, mode 0600, and is never printed or documented
here. `token --port ...` (re)provisions only the token partition. **This tool
has not been run against a real board.**

**Updates.** Over BLE directly, or through the Pi bridge, again from the
repository root:

```bash
ESP32_RS=hardware/Esp32Tap/firmware/esp32_rs
uv run hardware/Esp32Tap/tools/ble_ota_deploy.py --address <BLE address> status
uv run hardware/Esp32Tap/tools/ble_ota_deploy.py --address <BLE address> deploy $ESP32_RS/build_hw/esp32tap.bin
uv run hardware/Esp32Tap/tools/ble_ota_deploy.py --bridge <ws url> deploy $ESP32_RS/build_hw/esp32tap.bin
```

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
encoding, Control Point parsing, and the km/h <-> mph conversion. It is a port
of `rust/ftms/src/protocol.rs` and `rust/hrm/src/scanner.rs` — the working Pi
daemons — and it keeps their test vectors byte for byte, including the two
places they are lossy (the truncating mph->km/h divide that makes 12.0 mph
encode as 1930 while Speed Range advertises 1931; the uint24 distance field).
If this crate and a daemon disagree, this crate is wrong: a phone that has been
talking to the Pi must see the same bytes from the ESP32.

Proven, on the host, in about a second (92 cases):

* Every characteristic's bytes: Treadmill Data (13 bytes, fixed flags 0x040C),
  Feature, Speed Range, Incline Range, Training Status, Machine Status, and the
  three-byte Control Point response.
* Control Point parsing is TOTAL over untrusted input — every 1- and 2-byte
  input, and 3-byte inputs across the whole opcode/parameter space, return
  rather than panic; short payloads and unknown opcodes are refused.
* The unit conversion in both directions, including the daemon's truncation at
  the extremes, a round-trip within 0.1 mph across **every** speed the belt can
  be commanded (not the daemon's 8 samples), and the integer half-percent
  rounding proven equal to the daemon's floating-point rule over all 65 536
  values an `i16` Control Point write can carry.
* The belt edge: a Control Point write becomes a `CpEffect` in `safety_core`
  newtypes — never a raw integer — and a speed write cannot disturb the incline
  or vice versa. `esp32tap/src/control.rs` is THE ONE PATH TO THE BELT and owns
  the lease, the clamps and the auto-emulate policy.
* **Clamping here is asymmetric, and the asymmetry is the point.** ABOVE the
  range nothing is clamped: a peer asking for 40 mph converts faithfully, is
  refused by the controller, and is told `INVALID_PARAM` — where the Pi
  silently substituted 12 mph and moved the belt at a speed nobody asked for. A
  clamp in front of the controller would be a second opinion about what is
  safe. BELOW the range the daemon's clamp is kept: `SetTargetInclination(-10%)`
  becomes 0.0% and succeeds, because "go under your minimum" has exactly one
  safe reading, Supported Inclination Range already publishes the floor to the
  client, and refusing it left a route-simulating app's belt stuck on the last
  uphill grade for the whole descent. Both directions are pinned by tests so
  neither can be "tidied" into the other.

### The BLE tier on the device (`esp32tap/src/ble/`, feature `ble`)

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

**The runtime heap cost of a NimBLE host that actually initialises is
UNMEASURED, and no number is quoted for it here.** It cannot be measured
without a radio: the controller aborts before `nimble_port_init` returns. The
firmware carries the instrument for it — `bring_up` samples the free heap
either side of that call and logs `ble: heap cost N bytes (free X -> Y)` — so
the figure comes off the first real board rather than out of a blog post.
Whether the stack fits is therefore **an open question**, and it is the first
thing to check on hardware. (TLS is gone, which only helps.)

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

Not proven by QEMU, and not claimed — **QEMU has no BLE radio**. The list
below dates from the original 2026-07 write-up, when no board had run this
tier; later bench work on Rev E board 1 (see the notes in `ble/mod.rs` and
`program_core/src/cadence.rs`) has since exercised some of it on hardware, and
this README does not record which items are now closed:

* No advertising, connection, pairing, bonding, MTU negotiation, notification
  or indication has ever run. Every line in `ble/ftms.rs` and `ble/central.rs`
  past the identity guard — and the mbuf copy in `access_cb` above the tested
  belt edge — is UNEXECUTED code.
* The NimBLE host task's stack was **unsized** until 2026-07-29 (the Kconfig key
  was absent, so the build took the IDF default of 4096 B) on the one task with
  the deepest untrusted call chain. It is now 8192 with the arithmetic written
  into `sdkconfig.defaults`, and `uxTaskGetStackHighWaterMark` is sampled after
  every Control Point write — but the high-water mark has never been READ,
  because nothing has ever written a Control Point over a radio.
* NimBLE's runtime heap cost is unmeasured (see above), and unmeasured is the
  state in which a device reboots on a real board.
* No real client (Zwift, QZ, Kinomap, Apple Watch, Garmin, a chest strap) has
  connected to this device.
* The persisted strap (`ble/strap.rs`, NVS key `hrm_strap`) has only been
  exercised under QEMU, where there is no radio to connect to it.

That work is tracked in **precor-9_3x-l0h**, which names each unproven item
and is the place to look for what a physical board has since closed.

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

**One managed (remote) ESP-IDF component:** `joltwallet/littlefs` ^1.14,
declared as an `[[package.metadata.esp-idf-sys.extra_components]]
remote_component` in `esp32tap/Cargo.toml` (the generated
`components_esp32s3.lock` pins it). Nothing in the firmware mounts it any
more (see "Persistence"). `espressif/mdns` is gone.

### How the bindings decide what exists (read this before "the symbol is missing")

A feature was once blocked for a while on the belief that `esp-idf-sys` was
missing headers. It was not, and the cause is worth stating because the same
mistake is cheap to repeat: a Kconfig symbol that gates an `#include` in
esp-idf-sys's stock `src/include/esp-idf/bindings.h` was unset, so bindgen saw
no declarations (`httpd_ssl_*` was the case; that server is gone).

Components that the stock header does not name need a `bindings_header` on their
`[[…extra_components]]` entry (see the LittleFS entry and `bindings/littlefs.h`).
`[package.metadata.esp-idf-sys] esp_idf_components` is the WRONG lever to add a
component: it is an exclusive whitelist that *trims* the build, so naming a few
components drops all the others and CMake fails. All of this is documented in
`BUILD-OPTIONS.md` inside the `esp-idf-sys` crate source.

`safety_core` and `difftest` have **zero dependencies**, dev or otherwise.

The ~50-crate transitive tail is pulled in **by Espressif's crates, not chosen
by us**, and is inherent to the std/ESP-IDF path.

**Written ourselves rather than taking a crate** — `FixedStr<N>` (instead of
`heapless::String`, which is already in the graph), the QT command queue
(instead of `heapless::spsc`), the structure-aware fuzz generator (instead of
`arbitrary`/`proptest`), and the `g++` invocation in `difftest/build.rs`
(instead of `cc`).
