# Esp32Tap Rev E Board 1 — Closeout Acceptance Specification

> **Historical record, 2026-12-22.** This was written for the Wi-Fi/HTTP firmware, which has
> since been removed. Its measurements of Board 1 still stand, but the HTTPS, `/ws`, mDNS and
> iOS procedures no longer apply, some gates and scripts it names are gone, and the
> Bluetooth-only firmware has no equivalent signed-off scoreboard yet. For current gates see the
> [firmware README](../firmware/esp32_rs/README.md); the old code is at the tag
> `legacy-2026-12-22`.

**Baseline:** commit `7fdfaeb` (`main`, Board 1 build `6eb7e186` on `ota_0`) + `chore/post-soak-scoreboard-and-memreview` (`5565dce`, `test_mem_review.py` fix) · **Target Hardware:** Rev E Board 1 (`ESP32-S3-WROOM-1-N8`, QFN56 rev v0.2, 8 MB flash, confirmed **no PSRAM** via `esptool flash-id`) · **Test Host:** Pi 4 (`192.168.1.155`, USB `/dev/ttyACM0`, BLE in range) · **Primary Client:** Android Galaxy Tab SM-X115 (`kotlin/`, wireless ADB paired to `sukkot` on `192.168.1.171:<port>`, fresh `main` APK SHA256 `6064947f...`).

---

## 1. Closeout Definition

Esp32Tap Rev E Board 1 is ready to replace the Raspberry Pi (`rpi-zero`) as the daily treadmill controller **if and only if**:

1. **All 7 Acceptance Gates below are `[PASS]`** on the same release-candidate commit SHA (no partial-pass carry-forward after firmware edits).
2. **All Category A blockers (§4)** are closed with RED/GREEN + hardware evidence (or carry an explicit owner waiver recorded in the bead, e.g., LAN auth `precor-9_3x-ds4` for private home Wi-Fi parity with the Pi).
3. `hardware/Esp32Tap/tools/ship_check.py`, `wsslowack` (`test_ws_slow_ack.py`), and `coachrev` (`test_coach_review.py`) remain in the default release sweep (`7fdfaeb`).

---

## 2. Readiness Scoreboard (at `main` `7fdfaeb` / Board 1 `6eb7e186`)

| Gate | Name | Environment | Status | Key Evidence / Gap |
| :--- | :--- | :--- | :---: | :--- |
| **G1** | Build, Memory, Flash-Pacing, mDNS Filter, Unsafe & OTA | Host / Board 1 | **`PASS`** | Clean-checkout `ONLY=all` (`344` CLOSED), `hw` static DRAM `142,120/148,480 B` (`+6,360 B`), flash `1,584,240 B` (75%), `hwproxy` `142,088/148,480 B` (`+6,392 B`), `check_flash_pace`, `check_mdns_filter --require-filter`, `check_unsafe_budget` (`77` prod / `1,387` test, `-58` lines), `check_wdt_chain`, `check_pins`, `check_log_contract`, `check_sdkconfig`, `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`, `verify_harness_copy`, `ota_deploy` refusal fix (`indx` CLOSED, 29/29), live OTA `6eb7e186` (`ota_0` confirmed + `purge_legacy_nvs`), and 42 s LittleFS checkpoint relay-hold (`dh2` CLOSED) all **PASS** (#72, #97, #100, #102). |
| **G2** | Automated Host + Full 52-Gate QEMU Sweep | Host / QEMU (Fleet) | **`FAIL`** | Full 52-gate cloud sweep (`fleet-4f019e46635344f4ab2e00e7` on `7fdfaeb`, #108): **46/52 gates PASS** (`1,391p / 6f / 0e / 2s`, **0 firmware regressions**) — 9/9 host (`1,099/1,099`), `sockbudget` 11/11, `freshprobe` 5/5, `records` 18/18, `mdns` 4/4, `coach` 3/3, `coachrev` 3/3, `bledegrade` 12/12, `blecp` 15/15, `wsslowack` 2/2, `reviewer` 12/12, `deadman` 11/11, `otabackup` 6/6, `storetorn` 7/7 PASS. Stale `test_mem_review.py:428` assertion fixed & verified **7/7 PASS** (`5565dce`); remaining 5 were pre-existing QEMU harness/sampling intermittents (`program` `l012`, `sesslife` `5xnv`, `recparity` `nrh`, `adversar`/`memheap` transient mid-storm dip with `+16 B` zero-leak final round). |
| **G3** | Hardware Safety & Physical Takeover | Board 1 + Pi 4 + Treadmill | **`NOT RUN`** | `ship_check --belt` on `6eb7e186` (#113): 7/7 clean deadman (`3.7–4.6 s`), 7/7 board-side silent deadman (`10.1–11.1 s`); bench UV/OV/NC passed. Missing on live treadmill: intentional physical console takeover across interval boundaries (`d03`), real rail dropout (`cyq`), WDT stall `<= 2.25 s` scope proof (`8bw`), brownout-dip latch (`xvu`). |
| **G4** | Multi-Hour Hardware Soak (mDNS Storms & Heap) | Board 1 + Pi 4 (PS ON) | **`FAIL`** | **2h 20m (`8,430 s`) continuous uptime on `6eb7e186`** across 27 real router storms (#103, #113): **`0` reboots/panics/WDT/alloc fails**, **`0` board-side `/ws` drops** (60,380 frames), idle heap `95,940 → 95,156 B` (`Δ = -784 B`, zero leak), largest block `38,912 B` unchanged, lowest free heap `21,320 B` (`>= 14 KB`), `msys_1 >= 10/12`, `878/880` (`99.77%`) fresh HTTPS probes. Misses strict spec bar only on `5` on-grid `>3 s` airtime `over budget` refusals (at `69.6–81.0 KB` free, ~0.4% of ~1,300 handshakes) / `2` `SSLZeroReturnError` and belt motion paused at 27 min on `sc16` safe `emulate→proxy` takeover (`precor-9_3x-iomo`; remaining 100 min completed non-moving). |
| **G5** | Multi-Client Concurrency & Stop-Under-Load | Board 1 + Pi 4 / QEMU | **`PASS`** | Standalone Gate 5 on `6eb7e186` crossing real `23:28:28` router storm (#102, #113): **24/24 Stop HTTP 200** (`min 0.508 s`, `p50 0.682 s`, `max 4.154 s`), 105/105 app polls OK, `0` `/ws` drops, mute `/ws` reaped at `15,116 ms` (`heap free 72,860 B`), `0` alloc fails/reboots (`cuc5` CLOSED #58). |
| **G6** | BLE Radio Verification (FTMS + HRM + Coex) | Board 1 + Pi 4 + Strap | **`FAIL`** | FTMS GATT, CCCD 1 Hz notify, moving Control Point (`1.0 mph`, `2.0%`, `Stop`, `ConsoleDriving` refusal), `4,164 B` moving stack low-water, 50/50 + 32/32 BLE churn with `0` board adv fails, 25% HRM scan duty (`w2da`), and `qwzb` adv-retry (`22de670` CLOSED #100) ALL PASS/landed (#61, #72, #113). Missing: physical BLE HR chest strap live pairing/BPM/reconnect (`l0h`/`w2da`) and owner FTMS `WRITE` threat-model sign-off. |
| **G7** | End-to-End App & AI Coach on Real Hardware | Real Treadmill + Tablet | **`FAIL`** | Non-moving SM-X115 tablet mDNS/HTTPS/`/ws`/HUD E2E PASS (#39); Gemini offboarded to Android (`7bb9c6e`) + ESP32 (`4464324`), `6eb7e186` purged legacy NVS `coach_key` & confirmed `coach_offboarded: true` (#102); fresh `main` APK (`6064947f...`) built (#100). Remaining once tablet wakes: install `7fdfaeb` APK + provision local key + moving tablet workout + offboarded Voice/AI coach tool call + reboot run persistence + `sc0c` (`inc:FF`) fix. |

---

## 3. Numbered Acceptance Gates

### Gate 1 — Build, Memory, Flash-Pacing, mDNS Filter, Unsafe & OTA
* **Environment:** Host (`sukkot` or dedicated Linux Docker worker) + Board 1
* **Status:** **`PASS`** (all build, clean-checkout `344`, static/ELF checks, `dh2` LittleFS checkpoint, `indx` refusal fix, and live `6eb7e186` OTA deploy PASS on `main` `7fdfaeb`)
* **Procedure:**
  1. Clean-checkout build (`precor-9_3x-344`, CLOSED; `partitions_esp32tap.csv` is tracked and excepted in `.gitignore:20`). `tools/build.sh` enforces `check_flash_pace.py`, `check_mdns_filter.py --require-filter` (`qemu`/`hw`/`hwproxy`), `check_ram_budget.py` (`hw`/`hwproxy`), `check_sdkconfig.py`, and proxy-only symbol stripping inside the container before emitting `esp32tap.bin`. Because `.artifacts/` is sealed read-only (`0555`/`0444`), run `chmod -R u+w` before removing the temp worktree:
     ```bash
     git worktree add --detach /tmp/esp32tap-clean HEAD
     (cd /tmp/esp32tap-clean && ONLY=all bash hardware/Esp32Tap/firmware/esp32_rs/tools/build.sh)
     chmod -R u+w /tmp/esp32tap-clean && git worktree remove --force /tmp/esp32tap-clean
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
  3. OTA deploy + rollback (`precor-9_3x-indx` CLOSED on `7fdfaeb`):
     ```bash
     uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" status
     uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" deploy \
       hardware/Esp32Tap/firmware/esp32_rs/build_hw/esp32tap.bin
     ```
     Confirm rollback protection (`test_ota_backup.py::test_an_image_that_never_confirms_is_rolled_back` + `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` in `build_hw/sdkconfig`), and confirm K1 stays closed with 0 contact edges across a 30 s LittleFS session checkpoint on `build_hw` (`precor-9_3x-dh2`, CLOSED #100: verified PASS in #72 — 42 s walk, `0` relay drops, persisted run `r780`).
* **Pass/Fail Thresholds:**
  * Clean-checkout `ONLY=all` builds `prod`, `qemu`, `hw`, `hwproxy` with exit `0` and zero untracked input dependencies.
  * Static internal DRAM `<= 148,480 B` (`STATIC_DRAM_BUDGET` in `check_ram_budget.py`; `7fdfaeb` measured `142,120 B`, `+6,360 B` headroom).
  * `check_flash_pace.py`: `0` unpaced callers of `esp_partition_erase_range`, `esp_flash_erase_region`, or `esp_flash_erase_chip`; `0` relay contact chatter during LittleFS checkpoint on Board 1.
  * `check_mdns_filter.py --require-filter`: `0` unfiltered callers of `_mdns_send_rx_action`.
  * `check_unsafe_budget.py`, `check_wdt_chain.py`, `check_pins.py`, `check_log_contract.sh`, `check_sdkconfig.py`, `verify_harness_copy.py`: all exit `0` (`check_sdkconfig.py` enforces `CONFIG_ESP_DEBUG_OCDAWARE` unset, `CONFIG_ESP_TASK_WDT_PANIC=y`, `CONFIG_FREERTOS_HZ=1000`); explicit `grep` confirms `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` in `build_hw/sdkconfig`.
  * `ota_deploy.py`: completes backup → chunked upload → reboot → `confirmed=true` matching ELF SHA-256; exits nonzero with explicit refusal message + hold-at-0 guidance if belt moving or relay engaged (`indx`).

---

### Gate 2 — Automated Host + Full 52-Gate QEMU Sweep
* **Environment:** Host + QEMU (recommended: Coder fleet dedicated 8-vCPU / 32 GiB `ccx33` worker via `fleet_gates_dispatch.py`; note default `--max-fleet-parallel 1` respects the single-cloud-worker cap)
* **Status:** **`FAIL`** (`fleet-4f019e46635344f4ab2e00e7` on `7fdfaeb`: 46/52 PASS, `1,391p / 6f / 0e / 2s` — 0 firmware regressions; stale `test_mem_review.py:428` fixed & verified 7/7 PASS at `5565dce`; 5 remaining were known QEMU harness/sampling intermittents)
* **Procedure:**
  ```bash
  # Fleet-dispatched full sweep (recommended, 1 dedicated ccx33 worker):
  python3 hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates_dispatch.py \
    --gates all --ref HEAD --lanes fleet --kind cloud --timeout 5400

  # Or single-host equivalent (quiet machine, load avg < 2):
  python3 hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates.py --gates all
  ```
  *Gate wiring (`7fdfaeb`, `iz1z` & `wyr` CLOSED):* `wsslowack` (`test_ws_slow_ack.py`) and `coachrev` (`test_coach_review.py`) are registered in default `sweep.sh` and `fleet_gates.py` (48/48 `sweep` parity, 52 `all`, 0 unregistered QEMU scenario files outside opt-in `test_coach_live.py`).
* **Pass/Fail Thresholds:**
  * `0` failures and `0` whole-suite skips across all **52 gates** in `all`: **9 `host`** (`harnesslock`, `safety`, `reqbudget`, `progcore`, `coachcore`, `blecore`, `difftest`, `cpphost`, `boardtests`), **41 `qemu`** (including `reviewer`, `deadman`, `stoplease`, `handback`, `sockbudget`, `freshprobe`, `wslive`, `wsslowack`, `otabackup`, `storetorn`, `bledegrade`, `blecp`, `coach`, `coachrev`, `mdns`, `smoke`, `harness`), and **2 `deep`** (`adversar`, `memheap`).
  * `0` retries used to obtain green.

---

### Gate 3 — Hardware Safety & Physical Takeover
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`) + Real Treadmill (belt physically clear; walking speed `<= 2.0 mph`)
* **Status:** **`NOT RUN`** (partial PASS: `ship_check --belt` on `6eb7e186` 7/7 clean `3.7–4.6 s`, 7/7 board-side silent `10.1–11.1 s`; bench UV/OV passed)
* **Procedure:**
  1. Automated belt & deadman check (`hardware/Esp32Tap/tools/ship_check.py`, synced to Pi 4 `~/bringup/tools/ship_check.py`):
     ```bash
     ssh -o BatchMode=yes 192.168.1.155 "uv run --no-project --with websocket-client --with bleak \
       python ~/bringup/tools/ship_check.py $BOARD_IP --belt --i-confirm-belt-clear"
     ```
  2. Physical console Stop & sticky takeover (`precor-9_3x-d03`): start a 2-interval program (`1.0 mph` for `15 s` -> `1.5 mph` for `30 s`), press physical console **STOP** or **Speed Down** at `t = 5 s`; observe `>= 30 s` (crossing `>= 2` interval boundaries).
  3. Hold-at-0 exit (`precor-9_3x-xk62`): after app Stop or deadman hold-at-0, press a console key and verify clean transition to Proxy with `fault=false`.
  4. Real treadmill power-loss & brownout (`precor-9_3x-cyq`, `precor-9_3x-xvu`): with USB connected to Pi 4 and belt at `1.0 mph`, switch off / unplug treadmill power; verify immediate K1 drop to NC bypass (`J1.6–J2.6` continuity, console drives motor directly on power restore) and confirm short rail dip (`10 ms`) latches Proxy rather than auto-re-energizing K1.
  5. Watchdog stall-to-NC bench check (`precor-9_3x-8bw`, `check_wdt_chain.py` bench gap): inject supervised-task stall on bench supply with scope/logic capture on `RELAY_CMD` / K1 NC contacts.
  6. Fault recovery (`precor-9_3x-3yk`): verify `POST /api/reset` clears a latched fault only after bypass feedback is stable + healthy console, without power-cycling.
* **Pass/Fail Thresholds:**
  * `ship_check.py --belt`: `VERDICT: READY`, `0 FAIL`, belt confirmed `0.0 mph` on exit.
  * Clean-close `/ws` deadman: `<= 5.0 s` (`MANUAL_LEASE_US` 4 s + 1 s tick; `6eb7e186` measured `3.7–4.6 s`).
  * Silent-`/ws` deadman: `8.0–12.0 s` (`APP_SILENCE_US` = 10 s; `6eb7e186` measured `10.1–11.1 s`).
  * Physical console takeover: immediate drop to Proxy, `0` relay re-energizations or motor commands across `>= 2` interval boundaries until explicit user Resume/Start.
  * Power loss / UV / OV: K1 unconditionally returns to NC with USB attached (bench measured UV fall `5.97 V`, rise `6.5 V`, OV drop `10.6 V`); short brownout dip latches Proxy within 1 loop pass (`<= 5 ms`).
  * Watchdog stall to stable NC: `<= 2.25 s` (2 s task WDT + `88.5 ms` measured Q3 release).

---

### Gate 4 — Multi-Hour Hardware Soak (mDNS Storms & Heap Stability)
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`, Wi-Fi `power_save` **ON**) + Real Treadmill (belt clear, `<= 2.0 mph`)
* **Status:** **`FAIL`** (2h 20m / `8,430 s` on `6eb7e186` across 27 real router storms #113: `0` reboots/WDT/alloc fails, `0` board-side `/ws` drops, idle heap `95,940 → 95,156 B`, lowest `21,320 B`, `878/880` [`99.77%`] fresh HTTPS; misses strict bar only on `5` on-grid `>3 s` airtime `over budget` refusals at `>69 KB` free / `2` `SSLZeroReturnError` and `sc16` moving-leg safety hold at 27 min `precor-9_3x-iomo`)
* **Procedure:**
  1. Real-router mDNS storm & rotating soak with continuous `/dev/ttyACM0` serial capture (Pi `iw dev wlan0 get power_save` verified `on` before and after; avoid blasting synthetic 100 pps multicast from Pi `wlan0` via `storm_replay.py` right before other tests because UniFi AP multicast rate-limiting causes 10–14.8 s downlink buffering and a 48–71 s AP holddown unrelated to Board 1 — see #52/#53; if running `storm_replay.py`, run from a wired host or attribute via dual ping to `192.168.1.1` + `$BOARD_IP`):
     * Run `>= 2 hours` (`>= 24` real router 5-min mDNS storm windows) rotating:
       * `lease_soak.py "$BOARD_IP" --mph 1.0 --minutes 15 --restart 0`
       * Incline step at walking speed (`1.0 mph`, `0% -> 2% -> 0%`) + `ship_check.py --belt --i-confirm-belt-clear`
       * `lease_soak.py "$BOARD_IP" --no-belt --minutes 10`
       * `appsim.py "$BOARD_IP" boot` bursts between rotations.
* **Pass/Fail Thresholds:**
  * Rotating soak across `>= 24` real router mDNS storms: `0` board-side deadman lapses (`lapses: 0`, excluding verified client-to-router outages), `0` unexpected reboots / panics / WDT resets, `0` `alloc(...) failed` / `-0x7F00` / `handshake refused: over budget` / `SSLZeroReturnError`. *(Owner decision: whether `99.5%+` fresh-handshake pass rate with `>69 KB` free during rare `>3 s` 2.4 GHz AP airtime stalls satisfies daily use or warrants adjusting `HANDSHAKE_BUDGET_US`.)*
  * Heap stability across full soak: idle free heap flat (no downward trend; `>= 45 KB` free, largest block `>= 20 KB`; `6eb7e186` measured `95,940 → 95,156 B`, `Δ = -784 B`, largest block `38,912 B`), minimum heap floor (`lowest`) `>= 14 KB` (`HANDSHAKE_FLOOR_BYTES`; `6eb7e186` measured `21,320 B`).

---

### Gate 5 — Multi-Client Concurrency & Stop-Under-Load Gate
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`) + QEMU backing suites
* **Status:** **`PASS`** (standalone Gate 5 on `6eb7e186` #102/#113: **24/24 Stop HTTP 200** across `23:28:28` router storm, `min 0.508 s`, `p50 0.682 s`, `max 4.154 s`, `105/105` app polls OK, `0` `/ws` drops, mute `/ws` reaped at `15,116 ms` with `72,860 B` free, `0` alloc fails/reboots; `cuc5` CLOSED #58)
* **Context (prior 2→32 client stress verdict on `0b234ea`):** On pre-`68a24ca` firmware, 8 mute `/ws` clients halved fresh-Stop success and caused `193` `-0x7F00` handshake alloc failures (`200×2389 B` OUT, `191×2722 B` IN; min free `4.3 KB`). `7fdfaeb` caps `MAX_SESSIONS = 8`, adds heap-aware admission (`24 KB` reserve / `14 KB` floor), reaps unheard `/ws` at `15 s` with guaranteed per-push PING (`PushPlan::PingOnly`), filters foreign mDNS RX before `action_queue`, uses software AES (`dn53`) + fallible `/ws` push alloc (`xv60`), offboards Gemini (`+21 KB` free heap), and caps Android `REST_LANES = 1` (`AppModule.kt:183`).
* **Procedure:**
  1. QEMU backing check:
     ```bash
     env -C hardware/Esp32Tap/firmware/esp32_rs/tools/qemu_scenarios \
       python3 -m pytest test_socket_budget.py test_socket_reaping.py test_fresh_probes.py test_ws_slow_ack.py -q
     ```
  2. Board 1 realistic load profile (`2–5 minutes`, `<= 4` active clients fitting `MAX_SESSIONS = 8`, NOT artificial 32-client DoS):
     * **2 simulated apps** (each holding 1 live PONGing `/ws` + 1 pooled REST lane polling `/api/status` & `/api/program` at 1 Hz).
     * **1–2 rogue/frozen mute `/ws` clients** (connects, reads frames, never answers PINGs).
     * **Fresh Stop probe:** every `5 s`, open a brand-new TLS connection and issue `POST /api/program/stop`.
* **Pass/Fail Thresholds:**
  * Fresh `POST /api/program/stop`: **`100%` HTTP 200**, `p95 <= 2.5 s`, `max <= 5.0 s`.
  * Live apps' `/ws`: `0` unintended disconnects; frames continue pushing throughout.
  * Rogue mute `/ws`: reaped by device within `<= 25 s` (`WS_UNHEARD_REAP_US = 15 s` + tick).
  * `0` alloc failures (`-0x7F00`), `0` reboots; idle heap after teardown within `<= 1 KB` of baseline.
  * *Out of scope for this gate:* active hostile LAN DoS pinning all 8 slots (`precor-9_3x-cvhn`, paired with `ds4` auth).

---

### Gate 6 — BLE Radio Verification on Hardware (FTMS + HRM + Wi-Fi/TLS Coex)
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`, in BLE range) + Real BLE HR Chest Strap + BLE Fitness Client (`bleak`/`gatttool`)
* **Status:** **`FAIL`** (FTMS GATT/CCCD/moving Control Point/`4,164 B` stack/50+32-cycle churn/25% HRM scan/`qwzb` adv-retry ALL PASS/landed #61/#72/#100/#113; missing physical HR chest strap live test and owner threat-model sign-off)
* **Procedure:**
  1. Boot & identity check on `/dev/ttyACM0`: verify eFuse BT MAC (`D8:BF:C0:69:17:32`) passes `ble::identity_address`, record `ble: heap cost` (`49,252 B`), confirm FTMS advertises `"Precor 9.31"` (service `0x1826`) with `0` rc `519` errors.
  2. FTMS GATT & Control Point over radio (from Pi 4 against Board 1 BLE MAC `D8:BF:C0:69:17:32`):
     * Read all 7 FTMS characteristics (`0x2ACC`, `0x2AD4`, `0x2AD5`, `0x2AD3`, `0x2ACD`, `0x2AD9`, `0x2ADA`).
     * Subscribe CCCD -> confirm initial Machine/Training Status + `1 Hz` Treadmill Data.
     * Belt clear (`<= 2.0 mph`): write Control Point (`0x2AD9`) `RequestControl`, `SetTargetSpeed 1.0 mph`, `SetTargetIncline 2.0%`, invalid/out-of-range opcode (refused without crash), `Stop` (belt zeroes).
     * Record `ble: host task stack low-water N bytes` (`59b509d3` measured `4,164 B` moving / `4,672 B` idle).
  3. Simultaneous Peripheral + Central (`CONFIG_BT_NIMBLE_MAX_CONNECTIONS=2`) with Wi-Fi HTTPS + `/ws` active:
     * `POST /api/hrm/scan` -> real chest strap listed in `GET /api/hrm` & `/ws` `scan_result` within one 8 s scan (`w2da` 25% duty `120/30 ms`).
     * `POST /api/hrm/select` -> live BPM arrives in `GET /api/hrm` & `/ws` `hr` frames.
     * Take strap out of range / off for 30 s, return -> confirm reconnect behavior (record decision on `l0h` item 8 RAM-only vs NVS strap persistence).
  4. Churn & advertising retry (`precor-9_3x-qwzb`, CLOSED #100):
     * `50` consecutive BLE client connect/disconnect cycles while Wi-Fi `/ws` + REST polling runs (verified 50/50 in #61 + 32/32 in #113 with `0` board adv fails, `msys_1 >= 9/12`, `msys_2 = 12/12`, heap `Δ = 996 B`).
* **Pass/Fail Thresholds:**
  * All 12 items of `precor-9_3x-l0h` verified PASS on Board 1 (including live chest strap).
  * `ble: host task stack low-water >= 1,500 B` (of `8,192 B` stack).
  * `50/50` connect/disconnect cycles re-advertise cleanly, `0` reboots, free heap converges (`<= 1 KB` delta at 0/1/2 links), `0` Wi-Fi `/ws` deadman lapses.
  * Owner sign-off recorded in `l0h` on unauthenticated FTMS Control Point `WRITE` threat model.

---

### Gate 7 — End-to-End App & AI Coach on Real Hardware
* **Environment:** Real Treadmill + Rev E Board 1 (`6eb7e186`) + Android Galaxy Tab SM-X115 (`192.168.1.171:<port>` via paired wireless ADB from `sukkot`, built from `main` `7fdfaeb`)
* **Status:** **`FAIL`** (non-moving SM-X115 mDNS/HTTPS/`/ws`/HUD E2E PASS #39; Gemini offboarded to Android + `purge_legacy_nvs()` confirmed on `6eb7e186` #102; fresh APK `6064947f...` built #100; remaining once tablet wakes: install `7fdfaeb` APK + provision local key + moving workout + offboarded Voice/AI coach tool call + reboot run persistence + `sc0c`)
* **Safety Rule (MANDATORY):** Never tap Lobby program cards, **Resume**, or **Quick Start** via `adb` on any real device pointed at a live treadmill (`belt-safety-lobby-cards-start.md`). Use `adb` for APK install, key provisioning, log inspection, and read-only checks; drive physical treadmill workout actions manually on-screen with the belt clear (`<= 2.0 mph`) or while walking.
* **Procedure:**
  1. Wake tablet and ensure **Developer options → Wireless debugging** is ON at `192.168.1.171` (One UI/Android 16 pauses `adbd` after sleep), read the port on-screen or query `_adb-tls-connect._tcp.local` via UDP multicast to `224.0.0.251:5353` (`sukkot`'s `/usr/bin/adb` `34.0.4-debian` has no mDNS support and `avahi-browse` is not installed on `sukkot`), install `main` `7fdfaeb` APK (`REST_LANES = 1` + offboarded direct Gemini client + `stopGeneration` safety fence):
     ```bash
     TAB="192.168.1.171:<port>"   # port from Wireless debugging screen or multicast mDNS query
     adb connect "$TAB"
     (cd kotlin && ./gradlew assembleDebug)
     adb -s "$TAB" install -r kotlin/app/build/outputs/apk/debug/app-debug.apk
     ```
  2. **Discovery & Lobby:** Open app with no manual IP override; verify mDNS `_treadmill._tcp` discovers `"Treadmill on esp32tap"`, connects over HTTPS + `/ws`, loads Profile Picker → Lobby using `<= 2` TLS sockets during boot dropping to `1` (`/ws` only) idle (verified PASS in #39).
  3. **Live Workout (owner walking or belt clear `<= 2.0 mph`):** Quick-start, adjust speed (`±0.1`/`±0.5 mph`), adjust incline (`0% -> 2% -> 0%`, confirming no `127.5%` `inc:FF` display bug per `precor-9_3x-sc0c`), Pause, Resume, Skip, Stop. Power-cycle Board 1 and confirm the saved run persists in History.
  4. **Offboarded AI Coach & Live Voice (Android direct -> Board 1 `6eb7e186`):**
     * Provision the local API key into the Android app (via Settings UI or debug-only `com.precor.treadmill.SET_GEMINI_KEY` — never log/print key); verify Board 1 `GET /api/config` reports `coach_offboarded: true` with empty key (`6eb7e186` already confirmed `coach: purged legacy NVS secrets (key=true url=false)` in #102).
     * During an active slow walk, exercise a Voice / direct AI coach command (e.g., speed adjustment + `"stop the treadmill"`): verify direct tool calls execute via Board 1 `POST /api/tool` / `/api/speed` / `/api/program/stop`, manual Stop remains `<= 2.5 s` with `0` WDT resets (`1syw` CLOSED #100), and `0` `-0x7F00` alloc failures. *(Note from #39: `ChatSheet` text-chat UI trigger is currently unwired in `AppNavigation.kt`; Voice is the active on-tablet coach trigger.)*
  5. **Disconnect & Recovery:** Force-close tablet app during slow walk → belt zeroes `<= 5 s`; enable tablet airplane mode during slow walk → belt zeroes `10–12 s`.
  6. *(Secondary / non-blocking if Android is sole daily UI):* iOS Treddy (`ios/`) mDNS discovery, self-signed HTTPS, `/ws` check.
* **Pass/Fail Thresholds:**
  * mDNS discovery connects with `0` manual IP edits and `0` startup request failures.
  * 100% of workout controls + run persistence across reboot pass; `0` HUD freeze or bogus `127.5%` incline display.
  * Offboarded Android AI coach/voice completes end-to-end against Board 1, leaks `0` key bytes to serial/logcat, triggers `0` WDT resets or `-0x7F00` alloc failures.
  * Clean close deadman `<= 5 s`, silent drop `10–12 s`, `0` Board 1 reboots or faults.

---

## 4. Closeout Blockers vs Post-Ship Backlog

Scope: all open and in-progress P0/P1/P2 Esp32Tap beads in `bd` (plus open P3 `w2da` and `ye5l`; recently closed `68a24ca`/`c37495a`/`7fdfaeb` beads are noted below for traceability). Non-Esp32Tap app/Pi beads (`z1h`, `7ck`, `edf`, `dg1`, `t3e`, `2jy`, `zlx`, `2vs`, `z06`, `4ul`, `41a`) are excluded.

### (A) Must Close Before Replacing Pi on Board 1

| Bead | Pri | Gate | Summary & Current State |
| :--- | :-: | :-: | :--- |
| `precor-9_3x-p0q` | P0 | G7 | Standalone hardware acceptance (non-moving tablet mDNS/HTTPS PASS #39; needs moving workout + `l0h`). |
| `precor-9_3x-3yk` | P0 | G3 | Manual-lease deadman & fault recovery (`clear_fault` + `/ws` renewal landed; final hw confirmation & close). |
| `precor-9_3x-cyq` | P0 | G3 | Relay fallback independent of USB power (bench UV/OV/NC passed; needs real treadmill-rail dropout + single-fault). |
| `precor-9_3x-d03` | P0 | G3 | Sticky pause on physical console takeover (landed + QEMU `reviewer` Attack D green; live treadmill verify & close). |
| `precor-9_3x-8bw` | P1 | G3 | Firmware safety ownership & WDT gates (needs bench scope proof of WDT stall → NC `<= 2.25 s`). |
| `precor-9_3x-l0h` | P1 | G6 | BLE radio on-hardware verification (FTMS GATT/CCCD/moving CP/50+32-cycle churn/4,164 B stack/`qwzb` PASS #61/#72/#113; needs real HR chest strap + owner `WRITE` threat-model sign-off). |
| `precor-9_3x-rjlb` | P1 | G5/G7 | Two-app + TLS heap pressure (`6eb7e186` has `95.2 KB` idle / `38.9 KB` block / `21.3 KB` lowest over 2h 20m + G5 24/24 PASS #113; ready to close after G7). |
| `precor-9_3x-8hri` | P1 | G3 | App deadman hold window (verified 7/7 `3.7–4.6 s` clean / 7/7 `10.1–11.1 s` silent on `6eb7e186` #113; close after G3). |
| `precor-9_3x-ds4` | P1 | G7 | Bearer token + TOFU cert pinning for motion endpoints (**owner gate:** land OR record explicit private-LAN waiver). |
| `precor-9_3x-xvu` | P2 | G3 | Relay auto-re-energizes after short brownout dip unless firmware latches Proxy on feedback loss. |
| `precor-9_3x-sc0c` | P2 | G7 | Motor `inc:FF` decoded as `127.5%` in `safety_core::kv::decode_incline_hex` (still accepts `<= 500`). |
| `precor-9_3x-zt8` | P2 | G7 | Live Gemini endpoint confirmation (proved on `59b509d3` #65, then offboarded to Android `7bb9c6e`/`4464324`; confirm direct Voice/coach on tablet in G7 & close). |
| `precor-9_3x-xk62` | P2 | G3/G1 | Hold-at-0 keeps K1 energized until console press (blocks unattended OTA; needs owner policy/fix). |
| `precor-9_3x-8yo` | P2 | G6 | BLE tick runs outside NimBLE host task, racing controller reset. |
| `precor-9_3x-w2da` | P3 | G6 | NimBLE HRM scan 25% duty (`120/30 ms`) landed in `c37495a`; kept open for real chest strap discovery check under `l0h`. |

*Recently closed on `main` (`68a24ca`, `c37495a`, `7fdfaeb` — #10, #58, #100):* `precor-9_3x-2ge4`, `precor-9_3x-dn53`, `precor-9_3x-q0ho`, `precor-9_3x-t18x`, `precor-9_3x-xv60`, `precor-9_3x-dwbn`, `precor-9_3x-pwcl`, `precor-9_3x-2a9l`, `precor-9_3x-wxcs`, `precor-9_3x-cuc5`, `precor-9_3x-indx`, `precor-9_3x-qwzb`, `precor-9_3x-1syw`, `precor-9_3x-344`, `precor-9_3x-wyr`, `precor-9_3x-iz1z`, `precor-9_3x-dh2`.

*Already implemented on `main` (`7fdfaeb`), still stale-open in `bd` (verify & close — no new firmware code expected):*
* `precor-9_3x-3zs` (P1 — HTTPS + NVS TLS persistence shipped), `precor-9_3x-b4m` (P1 — `verify_harness_copy.py` PASS), `precor-9_3x-4uv` (P2 — `RELAY_PULSE` in `hal/pulse.rs`), `precor-9_3x-800` (P2 — LittleFS + torn-write tests shipped), `precor-9_3x-lyf` (P2 — `POST /api/gpx/upload` landed in `38d85c9`), `precor-9_3x-o6w4` (P2 — all-profile backup & per-profile restore landed in `3997fc0`/`6df32bd`).

### (B) Hardware Rev F / BOM / Manufacturing / DevKit Track (Separate from Board 1 Software Closeout)

| Bead | Pri | Summary |
| :--- | :-: | :--- |
| `precor-9_3x-qo0` | P0 | BOM align module to `N8R8` (PSRAM) for next spin (Board 1 confirmed N8 no-PSRAM; PSRAM is future headroom). |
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
| `precor-9_3x-459`, `459.1` | P1 | Fast inner-loop benchmark threshold decision (`fast.sh`). |
| `precor-9_3x-9aj`, `r7xk`, `kn1p`, `2h4u`, `5iee`, `5xnv`, `a9y`, `bwp`, `e5a`, `l012`, `nrh` | P1/P2 | QEMU harness host-load intermittents & UART1 capture diagnostics (`4f019e46` hit 5 harness/sampling intermittents across 52 gates; 0 firmware regressions). |
| `precor-9_3x-iomo` | P2 | Log `SafetyController emergency:<reason>` to USB serial and capture `/api/debug` on `ship_check` belt abort (filed from `sc16` forensic gap #106/#111). |
| `precor-9_3x-9cz` | P2 | SoftAP / BLE Wi-Fi provisioning (Board 1 uses `hardware/Esp32Tap/firmware/esp32_rs/tools/provision_wifi.py` over USB). |
| `precor-9_3x-6gm` | P2 | Crash-loop Wi-Fi rejoin backoff persisted in RTC memory across reboots. |
| `precor-9_3x-86x1` | P2 | Coach `load_workout` race against concurrent profile switch / HTTP load (mostly obsoleted by offboarding `4464324`). |
| `precor-9_3x-lsx` | P2 | Android coach `202` + `/ws` `"coach"` + `429` landed (`57b82cd`); `GET /api/chat` poll fallback unused once offboarded to `DirectGeminiCoach` (`7bb9c6e`). |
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
BOARD_IP="<board1-dhcp-ip>"   # from /dev/ttyACM0 "wifi: joined, ip ..." (currently 192.168.1.194)

# 1. Gate 1 (Host): clean-checkout build (enforces check_flash_pace + check_mdns_filter --require-filter + check_ram_budget + check_sdkconfig) + host static gates
git worktree add --detach /tmp/esp32tap-clean HEAD
(cd /tmp/esp32tap-clean && ONLY=all bash hardware/Esp32Tap/firmware/esp32_rs/tools/build.sh)
chmod -R u+w /tmp/esp32tap-clean && git worktree remove --force /tmp/esp32tap-clean
ESP=hardware/Esp32Tap/firmware/esp32_rs
ONLY=all bash $ESP/tools/build.sh
python3 $ESP/tools/check_unsafe_budget.py
python3 $ESP/tools/check_wdt_chain.py
python3 $ESP/tools/check_pins.py
bash $ESP/tools/check_log_contract.sh
python3 $ESP/tools/check_sdkconfig.py $ESP/build_hw/sdkconfig --label hardware
grep -q '^CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y$' $ESP/build_hw/sdkconfig
python3 $ESP/tools/verify_harness_copy.py

# 2. Gate 2 (Fleet / QEMU): full 52-gate sweep (9 host + 41 qemu + 2 deep) on dedicated cloud worker
python3 $ESP/tools/fleet_gates_dispatch.py --gates all --ref HEAD --lanes fleet --kind cloud --timeout 5400

# 3. Deploy release candidate to Board 1 (Gate 1 OTA check)
uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" deploy $ESP/build_hw/esp32tap.bin
uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" status

# 4. Sync test tools to Pi 4 and start serial capture (Pi Wi-Fi power_save ON)
scp -o BatchMode=yes hardware/Esp32Tap/tools/{appsim.py,lease_soak.py,ota_deploy.py,ship_check.py,storm_replay.py} 192.168.1.155:~/bringup/tools/
ssh -o BatchMode=yes 192.168.1.155 'iw dev wlan0 get power_save'

# 5. Gate 3 (Belt CLEAR, <= 2.0 mph): ship_check + physical takeover + power-loss + WDT bench proof
ssh -o BatchMode=yes 192.168.1.155 "uv run --no-project --with websocket-client --with bleak \
  python ~/bringup/tools/ship_check.py $BOARD_IP --belt --i-confirm-belt-clear"
# Then run manual physical console takeover (d03), treadmill rail dropout (cyq/xvu), and bench WDT scope check (8bw).

# 6. Gate 4 (Multi-hour rotating soak across >= 24 real router mDNS storms, belt CLEAR, <= 2.0 mph)
ssh -o BatchMode=yes 192.168.1.155 "uv run --no-project --with websocket-client \
  python ~/bringup/tools/lease_soak.py $BOARD_IP --mph 1.0 --minutes 15 --restart 0"
# Repeat rotating with incline step, --no-belt control, and appsim boot bursts to >= 2 h total; verify 0 board-side lapses/alloc fails/reboots.

# 7. Gate 5 (Multi-client + rogue mute /ws + fresh Stop on Board 1)
# Run 2 apps (live /ws + 1 REST lane) + 1-2 mute /ws + fresh POST /api/program/stop every 5 s (standalone, not after a Pi multicast flood) -> 100% HTTP 200.

# 8. Gate 6 (BLE radio on Board 1 from Pi 4: FTMS GATT/CP + real HRM strap + 50-cycle churn)
# Run FTMS GATT/CP + 50-cycle churn + pair real BLE HR chest strap via /api/hrm/scan + select;
# verify ble stack low-water >= 1,500 B, 50/50 re-advertisements, and live HR BPM + reconnect.

# 9. Gate 7 (Android tablet E2E + offboarded AI coach/voice on real treadmill)
# Wake SM-X115 (192.168.1.171), enable Wireless debugging, read port on-screen or multicast mDNS query,
# install 7fdfaeb APK via ADB (NEVER tap Lobby cards/Resume/Quick via adb), provision local API key,
# verify mDNS discovery, moving manual workout, offboarded voice/coach tool call, run persistence across reboot, clean & silent disconnect deadman.
```
