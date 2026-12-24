# Treddy Firmware

ESP32-S3 Rust firmware for the Treddy Rev E treadmill controller: a hardware-backed
safety core, on-device interval workout executor, and BLE-only application tier
(Treddy GATT, FTMS peripheral, HRM central, and authenticated BLE OTA).

- **Design & architecture:** [`ARCHITECTURE.md`](ARCHITECTURE.md)
- **Normative safety contract & bench gates:** [`PLAN.md`](PLAN.md)

> **Status:** built and running on Rev E Board 1. Not a certified safety device
> and not signed off for unattended treadmill use; the treadmill's physical
> safety key remains authoritative.

---

## Build products

| Output | Cargo features | Purpose |
|---|---|---|
| `build/` | *(none)* | Default safety-controller image (no BLE stack, no `libbt`). |
| `build_hw/` (`ONLY=hw`) | `ble` | Hardware BLE image: Treddy GATT, FTMS, HRM central, BLE OTA. |
| `build_hw_proxy/` (`ONLY=hwproxy`) | `ble,proxy-only` | First-contact image: relay energization and `RELAY_PULSE` compiled out (verified absent in ELF). |
| `build_qemu_test/` | `qemu-test,ble` | Emulator verification image with scripted safety IO and UART0 `QT` shim (`never flash to hardware`). |

---

## Layout

```text
firmware/
├── ARCHITECTURE.md               system design, concurrency, safety & BLE walkthrough
├── PLAN.md                       normative safety contract and bench gates
├── Dockerfile                    pinned toolchain (IDF v5.5.4, espup v0.15.1,
│                                 esp Rust 1.90.0.0, ldproxy 0.3.4)
├── sdkconfig.defaults            normative WDT, panic, core-pinning & BLE settings
├── sdkconfig.defaults.qemu       QEMU-only overrides
├── partitions.csv                tracked partition-table source
├── build/  build_qemu_test/      untracked links to immutable generations
│
├── safety_core/                  portable, no_std, zero-dep safety controller & bus codec
├── program_core/                 interval executor, metrics & cadence (no_std, forbid(unsafe))
├── ble_core/                     Treddy GATT, FTMS, HRS & OTA crypto codecs (no_std, forbid(unsafe))
├── treddy/                       ESP32-S3 binary (esp-idf-hal 0.46.2 + esp-idf-sys 0.37.2)
├── components/flash_pace/        linker-wrapped 4 KB flash-erase pacer
├── captures/                     recorded bus traffic replayed by host tests
├── experiments/board_bringup/    bench bring-up firmware for a new board
└── tools/                        containerized build, static gates, QEMU suites, BLE bridge & OTA
```

`build/` and `build_qemu_test/` are generated, untracked symlinks into
`.artifacts/`. Each target is a sealed generation named by its canonical
manifest identity (`artifact-manifest.json`), verified against source digest
and toolchain identity on every consumer run.

The four Rust crates are **independent** (not a virtual Cargo workspace) so the
host-testable crates (`safety_core`, `program_core`, `ble_core`) build with plain
stable `rustc` without inheriting `treddy/`'s Xtensa `build-std` target.

---

## GPIO map (Rev E, checked against `../hardware/rev-e/tools/design.py`)

| GPIO | Net | Direction | Note |
|---|---|---|---|
| IO4 | `K1_NC_FB` | input | K1 feedback pole, normally closed |
| IO5 | `K1_NO_FB` | input | K1 feedback pole, normally open |
| IO6 | `TREAD_OK_MCU` | input only | via R32; never drive |
| IO7 | `VBUS_PRESENT_N` | input | active-LOW (LOW = VBUS present) |
| IO8 | `RELAY_PULSE` | output | 1 kHz liveness toggle (500 µs `esp_timer`, 20 ms permit renewed by `serial_engine`) |
| IO15 | `TX_ENABLE` | output | motor TX buffer enable |
| IO16 | `PIN3_RX` | input | UART2 motor tap RX (inverted 9600 8N1) |
| IO17 | `ESP_TX` | output | UART1 motor TX (inverted 9600 8N1; input path enabled for `tx_idle_low()`) |
| IO18 | `CONS_RX` | input | UART1 console tap RX (inverted 9600 8N1) |
| IO19 / IO20 | `USB_DN_R` / `USB_DP_R` | native USB | data only (board is self-powered from +8 V) |
| IO21 | `RELAY_CMD` | output | R23 10 k pull-down to GND |
| IO38 | `STATUS_LED` | output | status indicator |

---

## Build & test commands

Run from `firmware/` unless noted:

```bash
# Host unit & capture-replay tests (plain stable rustc, ~1–2 s total)
cargo test --manifest-path safety_core/Cargo.toml
cargo test --manifest-path program_core/Cargo.toml
cargo test --manifest-path ble_core/Cargo.toml

# Static source gates (also run automatically at the start of tools/build.sh)
python3 tools/check_pins.py            # pins.rs vs hardware/rev-e/tools/design.py
python3 tools/check_unsafe_budget.py   # forbid(unsafe_code), allowlist, SAFETY comments & line budget
python3 tools/check_wdt_chain.py       # task spawns & WDT subscriptions vs tasks/mod.rs matrix

# Generated sdkconfig gates (run inside tools/build.sh)
python3 tools/check_sdkconfig.py build/sdkconfig --label prod
python3 tools/check_sdkconfig.py build_qemu_test/sdkconfig --allow-qemu --ble-only
python3 tools/check_sdkconfig.py build_hw/sdkconfig --label hw --ble-only

# Pinned Docker toolchain image & reproducible device builds
tools/build_image.sh              # build and label the pinned image
tools/build_image.sh --check --kind production
tools/build_image.sh --check --kind qemu-test
tools/build.sh                    # build prod, qemu, hw, hwproxy
ONLY=hw tools/build.sh            # one target: prod, qemu, hw, hwproxy, both, or all
tools/check_log_contract.sh       # verify required log strings & absence of test-only strings

# Provenance-safe inner loop (runs only gates reachable by current git diff)
tools/fast.sh
tools/fast.sh --base main

# QEMU verification
IDF_IMAGE=treddy-rust:build tools/qemu_smoke.sh
tools/run_harness.sh

# Full release sweep (~21–26 min; all host, build, smoke, harness & adversarial BLE gates)
uv run -q --no-project --with pytest --with pytest-xdist --with pytest-timeout bash tools/sweep.sh

# Single QEMU scenario file (e.g. adversarial attacks A–G)
uv run -q --no-project --with pytest --with pytest-xdist --with pytest-timeout \
  env -C tools/qemu_scenarios python3 -m pytest test_ble_attacks.py -q -n 3
```

### Toolchain attestation & reproducible builds

Builds are byte-reproducible (`CONFIG_APP_REPRODUCIBLE_BUILD=y`) so bench logs
can reference an immutable `manifest_sha256`. `IDF_REF=v5.5.4` is pinned because
later IDF commits break `esp-idf-hal` 0.46.2 struct literals.

- `--check` performs one `docker image inspect` and never starts a container;
  the recipe SHA-256 is not the Docker image ID.
- Because `ldproxy` has no version-reporting CLI mode, `build_image.sh` validates
  `ldproxy 0.3.4` in `$CARGO_HOME/.crates2.json` and records the SHA-256 of
  `$CARGO_HOME/bin/ldproxy` without executing it.
- Do not hand-edit `.artifacts/` or reuse the `treddy-rust:build` tag for an
  unattested image.

### Compute fleet runner

`tools/fleet_gates.py` runs any subset of gates (`host`, `qemu`, `sweep`, or
individual gate/file names) on a local or remote Linux Docker host, writing
`summary.json`, `junit.xml`, and logs under `artifacts/fleet-gates/`:

```bash
tools/fleet_gates.py --list
tools/fleet_gates.py --gates host,blecp,test_ble_ota.py
tools/fleet_gates_dispatch.py --ref HEAD --gates sweep --lanes fleet,here
```

---

## Over-the-air update (BLE OTA)

Firmware updates run over BLE directly or through the Pi bridge
(`firmware/tools/ble_wifi_bridge.py`). Run from the repository root:

```bash
ONLY=hw firmware/tools/build.sh
uv run --no-project --with websockets firmware/tools/ble_ota_deploy.py --bridge ws://192.168.1.155:8765/treddy-ble-bridge status
uv run --no-project --with websockets firmware/tools/ble_ota_deploy.py --bridge ws://192.168.1.155:8765/treddy-ble-bridge deploy firmware/build_hw/treddy.bin
```

- **Token:** 32 random bytes (64 hex chars) provisioned into the `otatok` NVS
  partition (`migrate_partitions.py token --port /dev/ttyACM0`) and stored on
  the deploying host at `~/.config/esp32tap/ota_token` (mode `0600`) or in
  `$ESP32TAP_OTA_TOKEN`. Never printed or committed.
- **Release the relay first:** `deploy` refuses if the belt is moving, a program
  is running, or `relay=true`. If the board is in hand-back hold (`mode=1`,
  `relay=true`, `0.0 mph`), send `ProxyHandback` (`STOP_OP_PROXY_HANDBACK`,
  `0x05`) and confirm `relay: false` before deploying.
- **Rollback protection:** `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` boots new
  slots as `PENDING_VERIFY`; `ota_worker` marks the slot valid only after NimBLE
  starts advertising.
- **USB flashing after OTA:** once an OTA slot has been booted, `otadata` points
  to it, so a USB flash to `factory` must also erase `otadata`:
  `esptool.py erase_region 0x310000 0x2000`.

---

## Live hardware torture test

`firmware/tools/ble_safety_torture.py` runs Suite A (non-belt: latency,
flood preemption, fuzz vectors, reconnect churn) and Suite B (live belt up to
`--max-mph`, default 1.5 mph: 4-stage program, pause/resume, E-stop under flood,
4 s `AppDeadman`, disconnect deadman, `ProxyHandback`):

```bash
uv run --no-project --with websockets firmware/tools/ble_safety_torture.py \
  --bridge ws://192.168.1.155:8765/treddy-ble-bridge --nobelt --belt --i-confirm-belt-clear
```

Use `--address <BLE MAC>` directly from a BLE host to also exercise FTMS
coexistence (`A4`/`B4`).

---

## Measured footprint & verification status

### Rev E Board 1 (`build_hw/`, `0b06b5516e`)

- **App image:** `817,184 B` (`38%` of the 2 MB factory/OTA partition)
- **Static internal RAM:** `114,384 B` (budget `148,480 B`, checked by `check_ram_budget.py`)
- **NimBLE init heap cost:** `57,528 B` (`free 251,028 -> 193,500 B`)
- **Heap after advertising:** `194,092 B` free, `135,168 B` largest block, `177,564 B` lowest (floor `24,576 B`)
- **NimBLE host stack low-water mark:** `7,000 B` under active motion
- **Proven on Board 1:** BLE OTA + rollback confirmation, `ble_safety_torture.py`
  Suite A (`A2` Stop p50 `60 ms`, `A3` E-stop under flood `99 ms`, 7/7 fuzz
  vectors, 10/10 reconnects with 0 heap warnings) & Suite B (up to 1.5 mph),
  direct FTMS advertising & Control Point belt motion, and `RELAY_PULSE` pickup
  (`5.9 ms`) / release (`88.5 ms`).

### Open verification gaps

- **Task-WDT panic-to-NC release:** `check_wdt_chain.py` and `check_sdkconfig.py`
  verify every static link, but esp-QEMU does not execute the WDT panic reset;
  measuring stall-to-NC release (`<= 2.25 s`) with a scope on K1 contacts remains
  a bench gate.
- **Sub-millisecond relay timing & `TREAD_OK` latency:** QEMU's `ets_delay_us` is
  ~4× slower than silicon; real `TREAD_OK`-to-NC (`<= 10 ms`) and `RELAY_PULSE`
  behavior under combined flash + BLE load require scope measurements.
- **Physical console takeover mid-program & live HR chest strap:** proven in
  QEMU, not yet recorded on Board 1.
- **FTMS write authentication:** standard FTMS Control Point writes are
  unauthenticated by spec and await explicit owner sign-off.
