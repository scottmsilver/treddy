# Esp32Tap Rev E Board 1 — Closeout Acceptance Specification

**Baseline:** commit `68a24ca` (`main`, Board 1 build `a059bb03`) · **Target Hardware:** Rev E Board 1 (`ESP32-S3-WROOM-1-N8`, 8 MB flash, no PSRAM) · **Test Host:** Pi 4 (`192.168.1.155`, USB `/dev/ttyACM0`, BLE in range) · **Primary Client:** Android tablet (`kotlin/`, wireless ADB paired to `sukkot` on `192.168.1.171:<port>`, or static `192.168.1.137:5555`).

---

## 1. Closeout Definition

Esp32Tap Rev E Board 1 is ready to replace the Raspberry Pi (`rpi-zero`) as the daily treadmill controller **if and only if**:

1. **All 7 Acceptance Gates below are `[PASS]`** on the same release-candidate commit SHA (no partial-pass carry-forward after firmware edits).
2. **All Category A blockers (§4)** are closed with RED/GREEN + hardware evidence (or carry an explicit owner waiver recorded in the bead, e.g., LAN auth `precor-9_3x-ds4` for private home Wi-Fi parity with the Pi).
3. `hardware/Esp32Tap/tools/ship_check.py` (currently on branch `parity-wpi3` commit `3208c486` / staged on Pi 4 at `~/bringup/tools/ship_check.py`) is merged to `main`, and `test_ws_slow_ack.py` + `test_coach_review.py` are wired into the default sweep.

---

## 2. Readiness Scoreboard (at `68a24ca` / `a059bb03`)

| Gate | Name | Environment | Status | Key Evidence / Gap |
| :--- | :--- | :--- | :---: | :--- |
| **G1** | Build, Memory, Flash-Pacing & Unsafe Hygiene | Host / Board 1 | **`NOT RUN`** | `check_unsafe_budget`, `check_wdt_chain`, `check_pins`, `check_log_contract`, `verify_harness_copy` PASS on `68a24ca`; `a059bb03` passed RAM/flash-pace. Missing: clean-checkout proof (`344`), hw LittleFS checkpoint relay-hold (`dh2`), hw OTA rollback + `ota_deploy` refusal fix (`indx`). |
| **G2** | Automated Host + Full QEMU Gate Sweep | Host / QEMU (Fleet) | **`NOT RUN`** | Host crates 688/688 PASS on `68a24ca` (`safety_core` 208, `program_core` 174, `ble_core` 116, `coach_core` 80, `reqbudget` 74, `difftest` 19, `bringup_core` 17); focused QEMU PASS (`freshprobe` 50/50, `sockbudget` A3 12/12, 15 gates cloud `b90aadd5`). Full `all` + `test_ws_slow_ack.py` sweep not yet run on `68a24ca`; `test_ws_slow_ack.py` and `wyr` (`coachrev`) not yet in default `sweep`. |
| **G3** | Hardware Safety & Physical Takeover | Board 1 + Pi 4 + Treadmill | **`NOT RUN`** | `ship_check --belt` 2/2 READY on `a059bb03` (clean deadman 4.0/4.1 s, silent 10.9/10.7 s); bench UV/OV/NC passed. Missing on live treadmill: physical console takeover across interval boundaries (`d03`), real rail dropout (`cyq`), WDT stall `<=2.25 s` scope proof (`8bw`), brownout-dip latch (`xvu`). |
| **G4** | Multi-Hour Hardware Soak (mDNS Storms & Heap) | Board 1 + Pi 4 (PS ON) | **`FAIL`** | Short PS-on `lease_soak` 0/0 lapses on `a059bb03`, but `wxcs` (`storm_replay` 3/3 storm-overlapping fresh TLS handshakes fail `over budget` / `SSLZeroReturnError`, `/ws` unacked 13–19 s) is open and `>=2 h` rotating soak across `>=6` router storms has not passed. |
| **G5** | Multi-Client Concurrency & Stop-Under-Load | Board 1 + Pi 4 / QEMU | **`NOT RUN`** | QEMU `sockbudget` A3 12/12 + `freshprobe` 50/50 PASS on `68a24ca`; pre-`68a24ca` 2→32 client stress test failed (8 mute `/ws` halved Stop, 193 `-0x7F00` alloc failures). Repeatable 5-min Board 1 multi-client + rogue-mute + 60× Stop run + `cuc5` fix pending. |
| **G6** | BLE Radio Verification (FTMS + HRM + Coex) | Board 1 + Pi 4 + Strap | **`FAIL`** | Only passive scan seeing `"Precor 9.31"` and NimBLE init cost (`49–54 KB`) verified. Zero GATT connections, CCCD/Control Point writes, real HRM strap tests, stack high-water reads, or 50-cycle churn runs (`l0h`); advertising retry (`qwzb`) unimplemented. |
| **G7** | End-to-End App & AI Coach on Real Hardware | Real Treadmill + Tablet | **`NOT RUN`** | Only Android emulator via manual IP on motorless bench tested (`p0q`). Real Galaxy Tab mDNS discovery, full treadmill workout, live Gemini coach turn (`zt8`/`rjlb`), and `inc:FF` display fix (`sc0c`) unverified on hardware. |

---

## 3. Numbered Acceptance Gates

### Gate 1 — Build, Memory, Flash-Pacing & Unsafe Hygiene
* **Environment:** Host (`sukkot` or dedicated Linux Docker worker) + Board 1 (for OTA/flash-pace check)
* **Status:** **`NOT RUN`** (partial hygiene PASS on `68a24ca`)
* **Procedure:**
  1. Clean-checkout build (closes `precor-9_3x-344`; `partitions_esp32tap.csv` is now tracked and excepted in `.gitignore:20`). `tools/build.sh` automatically enforces `check_flash_pace.py` (for `prod`/`qemu`/`hw`/`hwproxy`), `check_ram_budget.py` (for `hw`/`hwproxy` against the linked Xtensa ELF inside the container before emitting `esp32tap.bin`), `check_sdkconfig.py`, and proxy-only symbol stripping:
     ```bash
     git worktree add --detach /tmp/esp32tap-clean HEAD
     (cd /tmp/esp32tap-clean && ONLY=all bash hardware/Esp32Tap/firmware/esp32_rs/tools/build.sh)
     git worktree remove --force /tmp/esp32tap-clean
     ```
  2. Host-side static hygiene & contract gates (after `ONLY=all bash tools/build.sh` in the working tree so `build/` and `build_hw/` exist):
     ```bash
     ESP=hardware/Esp32Tap/firmware/esp32_rs
     python3 $ESP/tools/check_unsafe_budget.py
     python3 $ESP/tools/check_wdt_chain.py
     python3 $ESP/tools/check_pins.py
     bash $ESP/tools/check_log_contract.sh
     python3 $ESP/tools/check_sdkconfig.py $ESP/build_hw/sdkconfig --label hardware
     grep -q '^CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y$' $ESP/build_hw/sdkconfig
     python3 $ESP/tools/verify_harness_copy.py
     ```
  3. OTA deploy + rollback (`precor-9_3x-indx` must report refusal cleanly instead of hanging):
     ```bash
     uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" status
     uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" deploy \
       hardware/Esp32Tap/firmware/esp32_rs/build_hw/esp32tap.bin
     ```
     Also confirm one unconfirmed-boot rollback on hardware (or signed-off QEMU `test_ota_backup.py::test_an_image_that_never_confirms_is_rolled_back` + hardware `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` verified in `build_hw/sdkconfig`), and confirm K1 stays closed with 0 contact edges across a real LittleFS 30 s session checkpoint on `build_hw` (`precor-9_3x-dh2`).
* **Pass/Fail Thresholds:**
  * Clean-checkout `ONLY=all` builds `prod`, `qemu`, `hw`, `hwproxy` with exit `0` and zero untracked input dependencies.
  * Static internal DRAM `<= 148,480 B` (`STATIC_DRAM_BUDGET` in `check_ram_budget.py`).
  * `check_flash_pace.py`: `0` unpaced callers of `esp_partition_erase_range`, `esp_flash_erase_region`, or `esp_flash_erase_chip`; `0` relay contact chatter during LittleFS checkpoint on Board 1.
  * `check_unsafe_budget.py`, `check_wdt_chain.py`, `check_pins.py`, `check_log_contract.sh`, `check_sdkconfig.py`, `verify_harness_copy.py`: all exit `0` (`check_sdkconfig.py` enforces `CONFIG_ESP_DEBUG_OCDAWARE` unset, `CONFIG_ESP_TASK_WDT_PANIC=y`, `CONFIG_FREERTOS_HZ=1000`); explicit `grep` confirms `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` in `build_hw/sdkconfig`.
  * `ota_deploy.py`: completes backup → chunked upload → reboot → `confirmed=true` matching ELF SHA-256; exits nonzero with explicit refusal message if belt moving or relay engaged (`indx`).

---

### Gate 2 — Automated Host + Full QEMU Gate Sweep
* **Environment:** Host + QEMU (recommended: Coder fleet dedicated 8-vCPU / 32 GiB `ccx33` workers via `fleet_gates_dispatch.py` to avoid host-load QEMU timing noise)
* **Status:** **`NOT RUN`** (focused `68a24ca` subset PASS on cloud `b90aadd5`; full sweep not run)
* **Procedure:**
  ```bash
  # Fleet-dispatched full sweep (recommended):
  python3 hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates_dispatch.py \
    --gates all,test_ws_slow_ack.py --ref HEAD --shards 4

  # Or single-host equivalent (quiet machine, load avg < 2):
  python3 hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates.py \
    --gates all,test_ws_slow_ack.py
  ```
  *Note on gate wiring:* `precor-9_3x-iz1z` (`reviewer` and WP safety suites) is now registered in `sweep.sh` and `fleet_gates.py`, **except** `test_ws_slow_ack.py` is currently unregistered in both, and `test_coach_review.py` (`coachrev`, `precor-9_3x-wyr`) is still gated behind `DEEP=1` instead of default `sweep`. Both must be added to default `sweep` and `test_sweep_contract.py` re-hashed before closeout.
* **Pass/Fail Thresholds:**
  * `0` failures and `0` whole-suite skips across all **9 `host` gates** (`harnesslock`, `safety`, `reqbudget`, `progcore`, `coachcore`, `blecore`, `difftest`, `cpphost`, `boardtests`), all **39 `qemu` gates** (including `reviewer`, `deadman`, `stoplease`, `handback`, `sockbudget`, `freshprobe`, `wslive`, `otabackup`, `storetorn`, `bledegrade`, `blecp`, `coach`, `smoke`, `harness`), all **3 `deep` gates** (`adversar`, `memheap`, `coachrev`), plus `test_ws_slow_ack.py`.
  * `0` retries used to obtain green.

---

### Gate 3 — Hardware Safety & Physical Takeover
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`) + Real Treadmill (belt physically clear; walking speed `<= 2.0 mph`)
* **Status:** **`NOT RUN`** (partial PASS: `ship_check --belt` 2/2 READY on `a059bb03`; bench UV/OV passed)
* **Procedure:**
  1. Automated belt & deadman check *(merge `ship_check.py` from branch `parity-wpi3` to `main`; currently at `~/bringup/tools/ship_check.py` on Pi 4)*:
     ```bash
     ssh -o BatchMode=yes rpi "uv run --no-project --with websocket-client --with bleak \
       python ~/bringup/tools/ship_check.py $BOARD_IP --belt --i-confirm-belt-clear"
     ```
  2. Silent-`/ws` deadman check: open `/ws`, quick-start `1.0 mph`, freeze client reads/PONGs without closing TCP -> measure time from last PONG to belt zeroed + `safety cut: true`.
  3. Physical console Stop & sticky takeover (`precor-9_3x-d03`): start a 2-interval program (`1.0 mph` for `15 s` -> `1.5 mph` for `30 s`), press physical console **STOP** or **Speed Down** at `t = 5 s`; observe `>= 30 s` (crossing `>= 2` interval boundaries).
  4. Hold-at-0 exit (`precor-9_3x-xk62`): after app Stop or deadman hold-at-0, press a console key and verify clean transition to Proxy with `fault=false`.
  5. Real treadmill power-loss & brownout (`precor-9_3x-cyq`, `precor-9_3x-xvu`): with USB connected to Pi 4 and belt at `1.0 mph`, switch off / unplug treadmill power; verify immediate K1 drop to NC bypass (`J1.6–J2.6` continuity, console drives motor directly on power restore) and confirm short rail dip (`10 ms`) latches Proxy rather than auto-re-energizing K1.
  6. Watchdog stall-to-NC bench check (`precor-9_3x-8bw`, `check_wdt_chain.py` bench gap): inject supervised-task stall on bench supply with scope/logic capture on `RELAY_CMD` / K1 NC contacts.
  7. Fault recovery (`precor-9_3x-3yk`): verify `POST /api/reset` clears a latched fault only after bypass feedback is stable + healthy console, without power-cycling.
* **Pass/Fail Thresholds:**
  * `ship_check.py --belt`: `VERDICT: READY`, `0 FAIL`, belt confirmed `0.0 mph` on exit.
  * Clean-close `/ws` deadman: `<= 5.0 s` (`MANUAL_LEASE_US` 4 s + 1 s tick; `a059bb03` measured `4.0/4.1 s`).
  * Silent-`/ws` deadman: `8.0–12.0 s` (`APP_SILENCE_US` = 10 s; `a059bb03` measured `10.9/10.7 s`).
  * Physical console takeover: immediate drop to Proxy, `0` relay re-energizations or motor commands across `>= 2` interval boundaries until explicit user Resume/Start.
  * Power loss / UV / OV: K1 unconditionally returns to NC with USB attached (bench measured UV fall `5.97 V`, rise `6.5 V`, OV drop `10.6 V`); short brownout dip latches Proxy within 1 loop pass (`<= 5 ms`).
  * Watchdog stall to stable NC: `<= 2.25 s` (2 s task WDT + `88.5 ms` measured Q3 release).

---

### Gate 4 — Multi-Hour Hardware Soak (mDNS Storms & Heap Stability)
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`, Wi-Fi `power_save` **ON**) + Real Treadmill (belt clear, `<= 2.0 mph`)
* **Status:** **`FAIL`** (`precor-9_3x-wxcs` storm handshakes RED; `>= 2 h` soak not yet passed)
* **Procedure:**
  1. Synthetic mDNS storm replay (`precor-9_3x-wxcs`, non-moving):
     ```bash
     ssh -o BatchMode=yes rpi "uv run --no-project --with websocket-client \
       python ~/bringup/tools/storm_replay.py $BOARD_IP --storms 3 --rate 100 --secs 5 --calm 20"
     ```
  2. Rotating soak with continuous `/dev/ttyACM0` serial capture (Pi `iw dev wlan0 get power_save` verified `on` before and after):
     * Run `>= 2 hours` (`>= 24` router 5-min mDNS storm windows; minimum interim check: 3 rotations / 30–40 min covering `>= 6` storm windows) rotating:
       * `lease_soak.py "$BOARD_IP" --mph 1.0 --minutes 15 --restart 0`
       * Incline step at walking speed (`1.0 mph`, `0% -> 2% -> 0%`) + `ship_check.py --belt --i-confirm-belt-clear`
       * `lease_soak.py "$BOARD_IP" --no-belt --minutes 10`
       * `appsim.py "$BOARD_IP" boot` bursts between rotations.
* **Pass/Fail Thresholds:**
  * `storm_replay.py`: `VERDICT: GREEN` — `0` failed fresh TLS connections in calm OR storm windows, max `/ws` unacked gap `< 7.0 s` (`WS_HEARD_US`).
  * Rotating soak: `0` deadman lapses (`lapses: 0`), `0` unexpected reboots / panics / WDT resets, `0` `alloc(...) failed` / `-0x7F00` / `handshake refused: over budget` / `SSLZeroReturnError`.
  * Heap stability across full soak: idle free heap flat (no downward trend; `>= 45 KB` free, largest block `>= 20 KB`), minimum heap floor (`lowest`) `>= 14 KB` (`HANDSHAKE_FLOOR_BYTES`).

---

### Gate 5 — Multi-Client Concurrency & Stop-Under-Load Gate
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`, belt clear `1.0 mph` after no-belt control) + QEMU backing suites
* **Status:** **`NOT RUN`** (QEMU `sockbudget`/`freshprobe` PASS on `68a24ca`; Board 1 5-min multi-client harness pending; `precor-9_3x-cuc5` open)
* **Context (prior 2→32 client stress verdict on `0b234ea`):** On pre-`68a24ca` firmware, 8 mute `/ws` clients halved fresh-Stop success and caused `193` `-0x7F00` handshake alloc failures (`200×2389 B` OUT, `191×2722 B` IN; min free `4.3 KB`, idle `7.8–17.9 KB` / largest block `1.1–8.7 KB`). `68a24ca` caps `MAX_SESSIONS = 8`, adds heap-aware admission (`24 KB` reserve / `14 KB` floor), reaps unheard `/ws` at `15 s`, switches to software AES (`dn53`), uses fallible `/ws` push alloc (`xv60`), and reduces Android `REST_LANES` to `1` (`AppModule.kt:169`).
* **Procedure:**
  1. QEMU backing check:
     ```bash
     env -C hardware/Esp32Tap/firmware/esp32_rs/tools/qemu_scenarios \
       python3 -m pytest test_socket_budget.py test_socket_reaping.py test_fresh_probes.py -q
     ```
  2. Board 1 realistic load profile (`5 minutes`, `<= 4` active clients fitting `MAX_SESSIONS = 8`, NOT artificial 32-client DoS):
     * **2 simulated apps** (each holding 1 live PONGing `/ws` + 1 pooled REST lane polling `/api/status` & `/api/program` at 1 Hz, plus periodic `appsim.py boot` bursts).
     * **1–2 rogue/frozen mute `/ws` clients** (connects, reads frames, never answers PINGs; respawned after reap).
     * **Fresh Stop probe:** every `5 s` (`60` probes total), open a brand-new TLS connection and issue `POST /api/program/stop` (first in no-belt control, then with belt running at `1.0 mph` re-started after each Stop).
* **Pass/Fail Thresholds:**
  * Fresh `POST /api/program/stop`: **`100%` (`60/60`) HTTP 200**, `p95 <= 2.5 s`, `max <= 5.0 s`.
  * Live apps' `/ws`: `0` unintended disconnects; frames continue pushing throughout.
  * Rogue mute `/ws`: reaped by device within `<= 25 s` (`WS_UNHEARD_REAP_US = 15 s` + tick), and `cuc5` PING-counting edge cases closed.
  * `0` alloc failures (`-0x7F00`), `0` reboots; idle heap after teardown within `<= 1 KB` of baseline.
  * *Out of scope for this gate:* active hostile LAN DoS pinning all 8 slots (`precor-9_3x-cvhn`, paired with `ds4` auth).

---

### Gate 6 — BLE Radio Verification on Hardware (FTMS + HRM + Wi-Fi/TLS Coex)
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`, in BLE range) + Real BLE HR Chest Strap + BLE Fitness Client (phone/Pi `bleak`/`gatttool`)
* **Status:** **`FAIL`** (`precor-9_3x-l0h` radio checklist unexecuted; `precor-9_3x-qwzb` advertising retry unimplemented)
* **Procedure:**
  1. Boot & identity check on `/dev/ttyACM0`: verify eFuse BT MAC passes `ble::identity_address`, record `ble: heap cost N bytes`, confirm FTMS advertising starts as `"Precor 9.31"` (service `0x1826`) with `0` rc `519` errors.
  2. FTMS GATT & Control Point over radio (using Pi BLE adapter against Board 1's BLE MAC, adapting `rust/ftms/tests/ble_integration.sh` with `FTMS_HCI=hci0 FTMS_ADDR=<BOARD_BLE_MAC> FTMS_ADDR_TYPE=public` + `ship_check.py`):
     * Read Feature (`0x2ACC`), Speed Range (`0x2AD4`), Incline Range (`0x2AD5`).
     * Confirm unsubscribed client receives `0` Treadmill Data (`0x2ACD`) frames; subscribe CCCD -> confirm initial Machine/Training Status + `1 Hz` Treadmill Data.
     * Belt clear (`<= 2.0 mph`): write Control Point (`0x2AD9`) Set Target Speed `1.0 mph`, Set Target Incline `1.0%`, out-of-range write (expect `INVALID_PARAM`, belt unchanged), Stop (belt zeroes).
     * Record `ble: host task stack low-water N bytes` from serial log after Control Point writes.
  3. Simultaneous Peripheral + Central (`CONFIG_BT_NIMBLE_MAX_CONNECTIONS=2`) with Wi-Fi HTTPS + `/ws` active:
     * `POST /api/hrm/scan` -> real chest strap listed in `GET /api/hrm` & `/ws` `scan_result`.
     * `POST /api/hrm/select` -> live BPM arrives in `GET /api/hrm` & `/ws` `hr` frames.
     * Take strap out of range / off for 30 s, return -> confirm reconnect behavior (record decision on `l0h` item 8 RAM-only vs NVS strap persistence).
  4. Churn & advertising retry (`precor-9_3x-qwzb`):
     * `50` consecutive BLE client connect/disconnect cycles while Wi-Fi `/ws` + REST polling runs; verify `"Precor 9.31"` re-advertises after every disconnect (including after simulated heap pressure).
* **Pass/Fail Thresholds:**
  * All 12 items of `precor-9_3x-l0h` verified PASS on Board 1.
  * `ble: host task stack low-water >= 1,500 B` (of `8,192 B` stack).
  * `50/50` connect/disconnect cycles re-advertise cleanly (`qwzb`), `0` reboots, free heap converges (`<= 1 KB` delta at 0/1/2 links), `0` Wi-Fi `/ws` deadman lapses.
  * Owner sign-off recorded in `l0h` on unauthenticated FTMS Control Point `WRITE` threat model.

---

### Gate 7 — End-to-End App & AI Coach on Real Hardware
* **Environment:** Real Treadmill + Rev E Board 1 + Android Tablet (`192.168.1.171:<port>` via paired wireless ADB from `sukkot`, built from `main` `kotlin/`)
* **Status:** **`NOT RUN`** (never run on physical tablet via mDNS on live treadmill; Gemini key never tested on Board 1)
* **Safety Rule (MANDATORY):** Never tap Lobby program cards, **Resume**, or **Quick Start** via `adb` on any real device pointed at a live treadmill (`belt-safety-lobby-cards-start.md`). Use `adb` for APK install, log inspection, and read-only checks; drive physical treadmill workout actions manually on-screen with the belt clear (`<= 2.0 mph`) or while walking.
* **Procedure:**
  1. Ensure **Developer options → Wireless debugging** is ON at `192.168.1.171` (Android toggles it off after sleep/reboot), read the port from the device screen (or query `_adb-tls-connect._tcp.local` via UDP multicast to `224.0.0.251:5353` — note `sukkot`'s `/usr/bin/adb` `34.0.4-debian` has no mDNS support and `avahi-browse` is not installed on `sukkot`), verify installed APK is `>= f19acb3` (which caps `REST_LANES = 1` + dedicated `MOTION_LANE`/`STOP_LANE`; older APKs open 4+ TLS sockets and starve Board 1), and install if older:
     ```bash
     TAB="192.168.1.171:<port>"   # port from Wireless debugging screen or multicast mDNS query
     adb connect "$TAB"
     (cd kotlin && ./gradlew assembleDebug)
     adb -s "$TAB" install -r kotlin/app/build/outputs/apk/debug/app-debug.apk
     ```
  2. **Discovery & Lobby:** Open app with no manual IP override; verify mDNS `_treadmill._tcp` discovers `"Treadmill on esp32tap"`, connects over HTTPS + `/ws`, loads Profile Picker → Lobby (profiles, saved workouts, history, runs).
  3. **Live Workout (owner walking or belt clear `<= 2.0 mph`):** Quick-start, adjust speed (`±0.1`/`±0.5 mph`), adjust incline (`0% -> 2% -> 0%`, confirming no `127.5%` `inc:FF` display bug per `precor-9_3x-sc0c`), Pause, Resume, Skip, Stop. Power-cycle Board 1 and confirm the saved run persists in History.
  4. **AI Coach on Hardware (`precor-9_3x-zt8`, `precor-9_3x-lsx`, `precor-9_3x-rjlb`):**
     * Provision Gemini API key via `POST /api/coach/key` (never commit/print key; verify serial log contains zero key material).
     * During an active slow walk, send two prompts in ChatSheet: one speed adjustment and one `"stop the treadmill"`.
     * Confirm `202` accepted → `"Thinking..."` state (no `"No response"` toast) → `/ws` `"coach"` frame renders reply + executes belt action; verify manual Stop stays responsive (`<= 2.5 s`) during an in-flight coach call and Board 1 heap does not hit `-0x7F00`.
  5. **Disconnect & Recovery:** Force-close tablet app during slow walk → belt zeroes `<= 5 s`; enable tablet airplane mode during slow walk → belt zeroes `10–12 s`.
  6. *(Secondary / non-blocking if Android is sole daily UI):* iOS Treddy (`ios/`) mDNS discovery, self-signed HTTPS, `/ws`, and coach `202`/`coach` frame check (`TreadmillWebSocket.swift` already parses `"coach"`).
* **Pass/Fail Thresholds:**
  * mDNS discovery connects with `0` manual IP edits and `0` startup request failures.
  * 100% of workout controls + run persistence across reboot pass; `0` HUD freeze or bogus `127.5%` incline display.
  * Live Gemini coach turn completes end-to-end on Board 1, executes tool call accurately, leaks `0` key bytes to serial, and causes `0` `-0x7F00` alloc failures.
  * Clean close deadman `<= 5 s`, silent drop `10–12 s`, `0` Board 1 reboots or faults.

---

## 4. Closeout Blockers vs Post-Ship Backlog

Scope: all open and in-progress P0/P1/P2 Esp32Tap beads in `bd` (plus open P3 `cuc5` and `ye5l`; recently closed `68a24ca` beads—including P3 `2a9l`—are noted below for traceability). Non-Esp32Tap app/Pi beads (`z1h`, `7ck`, `edf`, `dg1`, `t3e`, `2jy`, `zlx`, `2vs`, `z06`, `4ul`, `41a`) are excluded.

### (A) Must Close Before Replacing Pi on Board 1

| Bead | Pri | Gate | Summary & Current State |
| :--- | :-: | :-: | :--- |
| `precor-9_3x-p0q` | P0 | G7 | Standalone hardware acceptance (build_hw Wi-Fi STA works; needs tablet mDNS + workout + `l0h`). |
| `precor-9_3x-344` | P0 | G1 | Clean-checkout Rust build (`partitions_esp32tap.csv` now tracked & `.gitignore`d; run clean-checkout proof & close). |
| `precor-9_3x-3yk` | P0 | G3 | Manual-lease deadman & fault recovery (`clear_fault` + `/ws` renewal landed; final hw confirmation & close). |
| `precor-9_3x-cyq` | P0 | G3 | Relay fallback independent of USB power (bench UV/OV/NC passed; needs real treadmill-rail dropout + single-fault). |
| `precor-9_3x-d03` | P0 | G3 | Sticky pause on physical console takeover (landed + QEMU `reviewer` Attack D green; live treadmill verify & close). |
| `precor-9_3x-8bw` | P1 | G3 | Firmware safety ownership & WDT gates (needs bench scope proof of WDT stall → NC `<= 2.25 s`). |
| `precor-9_3x-dh2` | P1 | G1 | Flash erase stalling `RELAY_PULSE` (`flash_pace` + ELF gate landed; needs product-fw LittleFS checkpoint check on Board 1). |
| `precor-9_3x-l0h` | P1 | G6 | BLE radio on-hardware verification (all 12 radio items + Control Point threat-model sign-off). |
| `precor-9_3x-qwzb` | P1 | G6 | Failed FTMS advertising start never retried (retry from 1 Hz BLE tick). |
| `precor-9_3x-rjlb` | P1 | G5/G7 | Two-app + coach TLS heap pressure / lane shedding (verify multi-client + live coach turn on `a059bb03`). |
| `precor-9_3x-8hri` | P1 | G3 | App deadman hold window (fixed in `f464394`/`77c592f`, measured `4.0–4.1 s` clean / `10.7–10.9 s` silent on `a059bb03`; close after G3). |
| `precor-9_3x-ds4` | P1 | G7 | Bearer token + TOFU cert pinning for motion endpoints (**owner gate:** land OR record explicit private-LAN waiver). |
| `precor-9_3x-wxcs` | P2 | G4 | Fresh TLS handshakes refused `over budget` / `SSLZeroReturnError` during router mDNS storms (fix in progress). |
| `precor-9_3x-xvu` | P2 | G3 | Relay auto-re-energizes after short brownout dip unless firmware latches Proxy on feedback loss. |
| `precor-9_3x-sc0c` | P2 | G7 | Motor `inc:FF` decoded as `127.5%` in `safety_core::kv::decode_incline_hex` (still accepts `<= 500`). |
| `precor-9_3x-zt8` | P2 | G7 | Once-off manual confirmation against live Gemini endpoint + embedded CA bundle on hardware. |
| `precor-9_3x-indx` | P2 | G1 | `ota_deploy.py` hangs silently when device refuses restart (`relay engaged`). |
| `precor-9_3x-xk62` | P2 | G3/G1 | Hold-at-0 keeps K1 energized until console press (blocks unattended OTA; needs owner policy/fix). |
| `precor-9_3x-8yo` | P2 | G6 | BLE tick runs outside NimBLE host task, racing controller reset. |
| `precor-9_3x-cuc5` | P3 | G2/G5 | `/ws` unanswered-PING count edge cases (2 PINGs in 1 RTT; starved mute `/ws` outlasting 7/15 s rules; fix in progress). |

*Recently closed in `integ-heap-ws` (`68a24ca`, Board 1 `a059bb03` + cloud `b90aadd5`):* `precor-9_3x-2ge4`, `precor-9_3x-dn53`, `precor-9_3x-q0ho`, `precor-9_3x-t18x`, `precor-9_3x-xv60`, `precor-9_3x-dwbn`, `precor-9_3x-pwcl`, `precor-9_3x-2a9l`.

*Already implemented on `main` (`68a24ca`), still stale-open in `bd` (verify & close — no new firmware code expected):*
* `precor-9_3x-iz1z` (P1 — close once `test_ws_slow_ack.py` is registered), `precor-9_3x-3zs` (P1 — HTTPS + NVS TLS persistence shipped), `precor-9_3x-b4m` (P1 — `verify_harness_copy.py` passes on `68a24ca`), `precor-9_3x-4uv` (P2 — `RELAY_PULSE` in `hal/pulse.rs`), `precor-9_3x-800` (P2 — LittleFS + torn-write tests shipped), `precor-9_3x-lyf` (P2 — `POST /api/gpx/upload` landed in `38d85c9`), `precor-9_3x-o6w4` (P2 — all-profile backup & per-profile restore landed in `3997fc0`/`6df32bd`).

### (B) Hardware Rev F / BOM / Manufacturing / DevKit Track (Separate from Board 1 Software Closeout)

| Bead | Pri | Summary |
| :--- | :-: | :--- |
| `precor-9_3x-qo0` | P0 | BOM align module to `N8R8` (PSRAM) for next spin (Board 1 is physically N8; PSRAM is future headroom if N8 passes G4–G7). |
| `precor-9_3x-nro` | P0 | Rev C/next-spin instrument-bound treadmill current & USB-ground envelope (`evidence/physical.json`). |
| `precor-9_3x-1y2`, `1y2.2` | P0 | DevKit bare-board bring-up & breadboard prototype guide (superseded by Rev E Board 1). |
| `precor-9_3x-1dj`, `4py`, `bkf` | P1 | Rev C turnkey SMT assembly, buck/relay full thermal/EMI characterization, JLC carrier/DFM approval. |
| `precor-9_3x-192`, `jdm` | P1 | Rev E RJ45 pin-1 verification (verified 2026-11-12) & JLCPCB order package (Rev E already fabricated; stale-open). |
| `precor-9_3x-v3o`, `knz` | P1/P2 | PCB generator empty USB shell reproducibility test bug (duplicates). |
| `precor-9_3x-0fj` | P2 | Measure N8 RAM vs N8R2 escape hatch (measured on Board 1; folded into G4/G5 heap verdict). |
| `precor-9_3x-1b3`, `1r5`, `3pb`, `drh` | P2 | `bringup.py` TP8 vs TP6 check, Q3 tolerance margins, bench serial/+8V rail capture (spot-check on hookup), stray USB `'ready'` line. |
| `precor-9_3x-idr`, `ilf` | P2 | Rev F layout: MLCC/TVS/PTC edge clearance (`>= 3 mm`) and vias-in-pad POFV/reroute. |

### (C) Post-Ship Nice-to-Have & Tooling / QEMU-Harness Debt

| Bead | Pri | Summary |
| :--- | :-: | :--- |
| `precor-9_3x-wyr` | P1 | Promote `test_coach_review.py` from `DEEP` to default `sweep` (trivial; do alongside `test_ws_slow_ack.py`). |
| `precor-9_3x-459`, `459.1` | P1 | Fast inner-loop benchmark threshold decision (`fast.sh`). |
| `precor-9_3x-9aj`, `r7xk`, `kn1p`, `2h4u`, `5iee`, `5xnv`, `a9y`, `bwp`, `e5a`, `l012`, `nrh` | P1/P2 | QEMU harness host-load intermittents & UART1 capture diagnostics (confirm zero firmware cause in `kn1p`/`2h4u`; does not block Board 1 once G2 passes on dedicated quiet worker). |
| `precor-9_3x-9cz` | P2 | SoftAP / BLE Wi-Fi provisioning (Board 1 uses `hardware/Esp32Tap/firmware/esp32_rs/tools/provision_wifi.py` over USB). |
| `precor-9_3x-6gm` | P2 | Crash-loop Wi-Fi rejoin backoff persisted in RTC memory across reboots. |
| `precor-9_3x-86x1` | P2 | Coach `load_workout` race against concurrent profile switch / HTTP load. |
| `precor-9_3x-lsx` | P2 | Android coach `202` + `/ws` `"coach"` + `429` landed (`57b82cd`); `GET /api/chat` poll fallback for missed `/ws` frames still missing (non-blocking for G7 happy path). |
| `precor-9_3x-kzme` | P2 | `ws::any_client()` (`session.rs:284`) reads HTTPD fd list off-task (lease path `any_live_client()` is already locked). |
| `precor-9_3x-3p8l` | P2 | `POST` with declared `Content-Length` and empty body returns empty reply instead of 400/408. |
| `precor-9_3x-cvhn` | P2 | Hostile LAN peer pinning all 8 HTTPS slots (paired with `ds4`). |
| `precor-9_3x-178`, `csh` | P2 | Legacy C++ fallback tree M3 normal-exit TX quiescence / `EmulateTaskPolicy` fast-toggle. |
| `precor-9_3x-ye5l` | P3 | `/ws` `connection` or `scan_result` update can be lost when a push is held back for memory or skipped. |

---

## 5. Ordered Execution Playbook

Run in this exact order on the release-candidate commit so each cheaper gate fails fast before touching the treadmill:

```bash
# 0. Pre-flight: confirm release-candidate SHA and Board 1 DHCP IP
RC_SHA=$(git rev-parse --short HEAD)
BOARD_IP="<board1-dhcp-ip>"   # from /dev/ttyACM0 "wifi: joined, ip ..."

# 1. Gate 1 (Host): clean-checkout build (runs check_flash_pace + check_ram_budget + check_sdkconfig inside container) + host static gates
git worktree add --detach /tmp/esp32tap-clean HEAD
(cd /tmp/esp32tap-clean && ONLY=all bash hardware/Esp32Tap/firmware/esp32_rs/tools/build.sh)
git worktree remove --force /tmp/esp32tap-clean
ESP=hardware/Esp32Tap/firmware/esp32_rs
ONLY=all bash $ESP/tools/build.sh
python3 $ESP/tools/check_unsafe_budget.py
python3 $ESP/tools/check_wdt_chain.py
python3 $ESP/tools/check_pins.py
bash $ESP/tools/check_log_contract.sh
python3 $ESP/tools/check_sdkconfig.py $ESP/build_hw/sdkconfig --label hardware
grep -q '^CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y$' $ESP/build_hw/sdkconfig
python3 $ESP/tools/verify_harness_copy.py

# 2. Gate 2 (Fleet / QEMU): full host + QEMU + DEEP + slow-ack sweep
python3 $ESP/tools/fleet_gates_dispatch.py --gates all,test_ws_slow_ack.py --ref HEAD --shards 4

# 3. Deploy release candidate to Board 1 (Gate 1 OTA check)
uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" deploy $ESP/build_hw/esp32tap.bin
uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" status

# 4. Sync test tools to Pi 4 and start serial capture (Pi Wi-Fi power_save ON)
scp -o BatchMode=yes hardware/Esp32Tap/tools/{appsim.py,lease_soak.py,storm_replay.py} rpi:~/bringup/tools/
# (Also copy ship_check.py once merged to main)
ssh -o BatchMode=yes rpi 'iw dev wlan0 get power_save'

# 5. Gate 4 (Non-moving storm check first)
ssh -o BatchMode=yes rpi "uv run --no-project --with websocket-client \
  python ~/bringup/tools/storm_replay.py $BOARD_IP --storms 3 --rate 100 --secs 5 --calm 20"

# 6. Gate 3 (Belt CLEAR, <= 2.0 mph): ship_check + physical takeover + power-loss + WDT bench proof
ssh -o BatchMode=yes rpi "uv run --no-project --with websocket-client --with bleak \
  python ~/bringup/tools/ship_check.py $BOARD_IP --belt --i-confirm-belt-clear"
# Then run manual physical console takeover (d03), treadmill rail dropout (cyq/xvu), and bench WDT scope check (8bw).

# 7. Gate 4 (Multi-hour rotating soak across >= 24 router mDNS storms, belt CLEAR, <= 2.0 mph)
ssh -o BatchMode=yes rpi "uv run --no-project --with websocket-client \
  python ~/bringup/tools/lease_soak.py $BOARD_IP --mph 1.0 --minutes 30 --restart 0"
# Repeat rotating with incline step, --no-belt control, and appsim boot bursts to >= 2 h total; verify 0 lapses/alloc fails/over-budget.

# 8. Gate 5 (Multi-client + rogue mute /ws + 60x fresh Stop on Board 1, belt CLEAR)
# Run 2 apps (live /ws + 1 REST lane) + 1-2 mute /ws + fresh POST /api/program/stop every 5 s for 5 min -> 60/60 HTTP 200.

# 9. Gate 6 (BLE radio on Board 1 from Pi 4: FTMS GATT/CP + real HRM strap + 50-cycle churn)
# Run FTMS integration against Board 1 MAC, pair real HR strap via /api/hrm/scan + select, run 50 connect/disconnect cycles;
# verify ble stack low-water >= 1,500 B and 50/50 re-advertisements.

# 10. Gate 7 (Android tablet E2E + live Gemini coach on real treadmill)
# Enable Wireless debugging on 192.168.1.171, read port on-screen or query 224.0.0.251:5353 for _adb-tls-connect._tcp.local (adb mdns empty, avahi-browse not installed on sukkot),
# ensure APK >= f19acb3 via ADB (NEVER tap Lobby cards/Resume/Quick via adb), verify mDNS discovery, full manual workout,
# live coach turn (key via /api/coach/key), run persistence across reboot, clean & silent disconnect deadman.
```
