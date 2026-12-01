# Esp32Tap Rev E Board 1 — Closeout Acceptance Specification

**Baseline:** commit `c37495a` (`main`, Board 1 build `59b509d3`) + `chore/closeout-gates-1-2` (`c11f543`) · **Target Hardware:** Rev E Board 1 (`ESP32-S3-WROOM-1-N8`, QFN56 rev v0.2, 8 MB flash, confirmed **no PSRAM** via `esptool flash-id`) · **Test Host:** Pi 4 (`192.168.1.155`, USB `/dev/ttyACM0`, BLE in range) · **Primary Client:** Android Galaxy Tab SM-X115 (`kotlin/`, wireless ADB paired to `sukkot` on `192.168.1.171:<port>`).

*Ready-to-land verified branches queued for integration onto `main` (`c37495a`):* `fix/indx-ota-refusal` (`b1a6739`), `fix/qwzb-ble-adv-retry` (`22de670`), `fix/coach-wdt-starvation` (`dec89b4`), `feat/android-offboard-gemini` (`7bb9c6e`), `feat/esp32-offboard-gemini` (`4464324`, `-6,160 B` DRAM / `-128.4 KB` flash / `+21 KB` heap).

---

## 1. Closeout Definition

Esp32Tap Rev E Board 1 is ready to replace the Raspberry Pi (`rpi-zero`) as the daily treadmill controller **if and only if**:

1. **All 7 Acceptance Gates below are `[PASS]`** on the same release-candidate commit SHA (no partial-pass carry-forward after firmware edits).
2. **All Category A blockers (§4)** are closed with RED/GREEN + hardware evidence (or carry an explicit owner waiver recorded in the bead, e.g., LAN auth `precor-9_3x-ds4` for private home Wi-Fi parity with the Pi).
3. `hardware/Esp32Tap/tools/ship_check.py`, `wsslowack` (`test_ws_slow_ack.py`), and `coachrev` (`test_coach_review.py`) remain in the default release sweep (`c11f543`).

---

## 2. Readiness Scoreboard (at `c37495a` / `59b509d3` + `c11f543`)

| Gate | Name | Environment | Status | Key Evidence / Gap |
| :--- | :--- | :--- | :---: | :--- |
| **G1** | Build, Memory, Flash-Pacing, mDNS Filter & Unsafe Hygiene | Host / Board 1 | **`FAIL`** | Clean-checkout `ONLY=all` (`precor-9_3x-344`) **PASS** on `c11f543` (`hw` `148,272/148,480 B`, `hwproxy` `148,256/148,480 B`, `check_flash_pace`, `check_mdns_filter --require-filter`, `check_unsafe_budget`, `check_wdt_chain`, `check_pins`, `check_log_contract`, `check_sdkconfig`, `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`, `verify_harness_copy` all PASS); Board 1 `59b509d3` OTA deploy (`ota_1`) & 42 s LittleFS checkpoint relay-hold (`precor-9_3x-dh2`) **PASS** (#49, #72). Fails only `ota_deploy` relay-engaged refusal (`precor-9_3x-indx`), fixed & verified on `b1a6739` awaiting merge. |
| **G2** | Automated Host + Full QEMU Gate Sweep | Host / QEMU (Fleet) | **`FAIL`** | Full 52-gate cloud sweep (`fleet-edfa1f78a2ce41aab99dd412` on `c11f543`): **46/52 gates PASS** (`1,413` passed, `6` failed, `0` errors, `2` skipped) — 9/9 host, `wsslowack` 2/2, `coachrev` 8/8, `adversar` 11/11, `memheap` 2/2, `reviewer` 12/12, `deadman` 11/11, `otabackup` 6/6, `storetorn` 7/7, `bledegrade` 11/11, `blecp` 15/15 PASS. 6 single-test QEMU intermittents (`sockbudget` `5iee`, `freshprobe` `7vr7`, `records` `l012`, `memreview`, `coach` `7vr7`, `mdns`); requires 52/52 clean run on final integrated RC. |
| **G3** | Hardware Safety & Physical Takeover | Board 1 + Pi 4 + Treadmill | **`NOT RUN`** | `ship_check --belt` READY on `59b509d3` (`43/43` routes, clean deadman `3.8 s`, silent `10.7 s`, #49); bench UV/OV/NC passed. Missing on live treadmill: physical console takeover across interval boundaries (`d03`), real rail dropout (`cyq`), WDT stall `<= 2.25 s` scope proof (`8bw`), brownout-dip latch (`xvu`). |
| **G4** | Multi-Hour Hardware Soak (mDNS Storms & Heap) | Board 1 + Pi 4 (PS ON) | **`NOT RUN`** | `precor-9_3x-wxcs` FIXED & CLOSED on `c37495a`/`59b509d3` (#53, #58): across 3 real 5-min router storms + 315/315 non-Pi-outage probes, `0` `over budget`, `0` `SSLZeroReturnError`, `0` board-side `/ws` drops, flat `71.2 KB` idle heap / `31.7 KB` largest block. (Pi `storm_replay.py` 10–14.8 s gap & 48–71 s blackout proven UniFi AP/Pi `wlan0` flood artifact in #52/#53.) Full `>= 2 h` (`>= 24`-storm) rotating soak on final RC pending. |
| **G5** | Multi-Client Concurrency & Stop-Under-Load | Board 1 + Pi 4 / QEMU | **`PASS`** | Standalone Gate 5 on `59b509d3` crossing real `21:28:28` router storm (#53): **24/24 Stop HTTP 200** (`min 0.579 s`, `p50 0.709 s`, `max 2.763 s`), 106/106 app polls OK, `0` `/ws` drops, mute `/ws` reaped at `15.63 s` / `15.94 s`, `0` `over budget`/`-0x7F00`/reboots; `cuc5` CLOSED (#58). (Moving-belt 5-min 60× Stop pass recommended on final RC.) |
| **G6** | BLE Radio Verification (FTMS + HRM + Coex) | Board 1 + Pi 4 + Strap | **`FAIL`** | Non-moving & moving FTMS on `59b509d3` **PASS** (#61, #72): 7 FTMS chars, 1 Hz CCCD notify, moving `SetTargetSpeed 1.0 mph` / `SetTargetIncline 2.0%` / `Stop` / `ConsoleDriving` refusal, stack low-water **`4,164 B` moving / `4,672 B` idle** (`>= 1,500 B`), 50/50 churn + 2,489 `/ws` frames 0 drops + 118/118 HTTPS 100%, `msys_1` 9/12, `msys_2` 12/12, heap `Δ = 996 B <= 1 KB`, 25% HRM scan duty (`w2da`). Missing: real BLE HR chest strap live pairing/BPM/reconnect (`l0h`/`w2da`), merging `qwzb` (`22de670`), owner FTMS `WRITE` threat-model sign-off. |
| **G7** | End-to-End App & AI Coach on Real Hardware | Real Treadmill + Tablet | **`FAIL`** | Non-moving Galaxy Tab SM-X115 (`192.168.1.171`) E2E **PASS** on `a059bb03` (#39: zero-touch mDNS auto-discovery, HTTPS + `/ws`, 2→1 TLS sockets, clean `0.0 mph / 0.0%` HUD, 0 crashes). Live Gemini `zt8` on `59b509d3` (#65) proved live chat + ephemeral token but caught P0 `interval_exec` `task_wdt` reboot (`precor-9_3x-1syw`, fixed via `dec89b4` + Gemini offboarding to Android `7bb9c6e`/`4464324`). Missing on final RC: moving tablet workout + reboot run persistence + offboarded Android-direct AI coach/voice check + `sc0c` (`inc:FF`) fix. |

---

## 3. Numbered Acceptance Gates

### Gate 1 — Build, Memory, Flash-Pacing, mDNS Filter & Unsafe Hygiene
* **Environment:** Host (`sukkot` or dedicated Linux Docker worker) + Board 1 (for OTA/flash-pace check)
* **Status:** **`FAIL`** (clean-checkout `344`, all static checks, OTA deploy `59b509d3`, and `dh2` LittleFS checkpoint PASS; fails only unmerged `indx` relay-engaged refusal fix `b1a6739`)
* **Procedure:**
  1. Clean-checkout build (proves `precor-9_3x-344`; `partitions_esp32tap.csv` is tracked and excepted in `.gitignore:20`). `tools/build.sh` enforces `check_flash_pace.py`, `check_mdns_filter.py --require-filter` (`qemu`/`hw`/`hwproxy`), `check_ram_budget.py` (`hw`/`hwproxy`), `check_sdkconfig.py`, and proxy-only symbol stripping inside the container before emitting `esp32tap.bin`. Because `.artifacts/` is sealed read-only (`0555`/`0444`), run `chmod -R u+w` before removing the temp worktree:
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
  3. OTA deploy + rollback (`precor-9_3x-indx` fixed at `b1a6739` must report refusal cleanly instead of hanging):
     ```bash
     uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" status
     uv run hardware/Esp32Tap/tools/ota_deploy.py --host "$BOARD_IP" deploy \
       hardware/Esp32Tap/firmware/esp32_rs/build_hw/esp32tap.bin
     ```
     Confirm rollback protection (`test_ota_backup.py::test_an_image_that_never_confirms_is_rolled_back` + `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` in `build_hw/sdkconfig`), and confirm K1 stays closed with 0 contact edges across a 30 s LittleFS session checkpoint on `build_hw` (`precor-9_3x-dh2`, verified PASS on `59b509d3` in #72: 42 s walk, `0` relay drops, persisted run `r780`).
* **Pass/Fail Thresholds:**
  * Clean-checkout `ONLY=all` builds `prod`, `qemu`, `hw`, `hwproxy` with exit `0` and zero untracked input dependencies.
  * Static internal DRAM `<= 148,480 B` (`STATIC_DRAM_BUDGET` in `check_ram_budget.py`; `c11f543` measured `148,272 B`, `4464324` offboarded `142,112 B`).
  * `check_flash_pace.py`: `0` unpaced callers of `esp_partition_erase_range`, `esp_flash_erase_region`, or `esp_flash_erase_chip`; `0` relay contact chatter during LittleFS checkpoint on Board 1.
  * `check_mdns_filter.py --require-filter`: `0` unfiltered callers of `_mdns_send_rx_action`.
  * `check_unsafe_budget.py`, `check_wdt_chain.py`, `check_pins.py`, `check_log_contract.sh`, `check_sdkconfig.py`, `verify_harness_copy.py`: all exit `0` (`check_sdkconfig.py` enforces `CONFIG_ESP_DEBUG_OCDAWARE` unset, `CONFIG_ESP_TASK_WDT_PANIC=y`, `CONFIG_FREERTOS_HZ=1000`); explicit `grep` confirms `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` in `build_hw/sdkconfig`.
  * `ota_deploy.py`: completes backup → chunked upload → reboot → `confirmed=true` matching ELF SHA-256; exits nonzero with explicit refusal message + hold-at-0 guidance if belt moving or relay engaged (`indx`).

---

### Gate 2 — Automated Host + Full QEMU Gate Sweep
* **Environment:** Host + QEMU (recommended: Coder fleet dedicated 8-vCPU / 32 GiB `ccx33` worker via `fleet_gates_dispatch.py`; note default `--max-fleet-parallel 1` respects the single-cloud-worker cap)
* **Status:** **`FAIL`** (`fleet-edfa1f78a2ce41aab99dd412` on `c11f543`: 46/52 gates PASS, 1,413p / 6f / 0e / 2s — 6 single-test pre-existing QEMU intermittents)
* **Procedure:**
  ```bash
  # Fleet-dispatched full sweep (recommended, 1 dedicated ccx33 worker):
  python3 hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates_dispatch.py \
    --gates all --ref HEAD --lanes fleet --kind cloud --timeout 5400

  # Or single-host equivalent (quiet machine, load avg < 2):
  python3 hardware/Esp32Tap/firmware/esp32_rs/tools/fleet_gates.py --gates all
  ```
  *Gate wiring (`c11f543`):* `wsslowack` (`test_ws_slow_ack.py`) and `coachrev` (`test_coach_review.py`, `precor-9_3x-wyr`) are now registered in default `sweep.sh` and `fleet_gates.py` (exact 48/48 `sweep` parity, 0 unregistered QEMU scenario files outside opt-in `test_coach_live.py`, `sweep_contract_base.json` re-hashed, 99/99 tool contract tests PASS).
* **Pass/Fail Thresholds:**
  * `0` failures and `0` whole-suite skips across all **52 gates** in `all`: **9 `host`** (`harnesslock`, `safety`, `reqbudget`, `progcore`, `coachcore`, `blecore`, `difftest`, `cpphost`, `boardtests`), **41 `qemu`** (including `reviewer`, `deadman`, `stoplease`, `handback`, `sockbudget`, `freshprobe`, `wslive`, `wsslowack`, `otabackup`, `storetorn`, `bledegrade`, `blecp`, `coach`, `coachrev`, `mdns`, `smoke`, `harness`), and **2 `deep`** (`adversar`, `memheap`).
  * `0` retries used to obtain green.

---

### Gate 3 — Hardware Safety & Physical Takeover
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`) + Real Treadmill (belt physically clear; walking speed `<= 2.0 mph`)
* **Status:** **`NOT RUN`** (partial PASS: `ship_check --belt` READY on `59b509d3` with `3.8 s` clean / `10.7 s` silent deadman; bench UV/OV passed)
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
  * Clean-close `/ws` deadman: `<= 5.0 s` (`MANUAL_LEASE_US` 4 s + 1 s tick; `59b509d3` measured `3.8 s`).
  * Silent-`/ws` deadman: `8.0–12.0 s` (`APP_SILENCE_US` = 10 s; `59b509d3` measured `10.7 s`).
  * Physical console takeover: immediate drop to Proxy, `0` relay re-energizations or motor commands across `>= 2` interval boundaries until explicit user Resume/Start.
  * Power loss / UV / OV: K1 unconditionally returns to NC with USB attached (bench measured UV fall `5.97 V`, rise `6.5 V`, OV drop `10.6 V`); short brownout dip latches Proxy within 1 loop pass (`<= 5 ms`).
  * Watchdog stall to stable NC: `<= 2.25 s` (2 s task WDT + `88.5 ms` measured Q3 release).

---

### Gate 4 — Multi-Hour Hardware Soak (mDNS Storms & Heap Stability)
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`, Wi-Fi `power_save` **ON**) + Real Treadmill (belt clear, `<= 2.0 mph`)
* **Status:** **`NOT RUN`** (`wxcs` CLOSED on `c37495a`/`59b509d3` after 3 real router storms GREEN #53/#58; full `>= 2 h` rotating soak on final RC pending)
* **Procedure:**
  1. Real-router mDNS storm & rotating soak with continuous `/dev/ttyACM0` serial capture (Pi `iw dev wlan0 get power_save` verified `on` before and after; note: avoid blasting synthetic 100 pps multicast from Pi `wlan0` via `storm_replay.py` right before other tests because UniFi AP multicast rate-limiting/storm-control causes 10–14.8 s downlink buffering and a 48–71 s AP holddown unrelated to Board 1 — see #52/#53; if running `storm_replay.py`, run it from a wired host or separately and attribute via dual ping to `192.168.1.1` + `$BOARD_IP`):
     * Run `>= 2 hours` (`>= 24` real router 5-min mDNS storm windows; minimum interim check: 3 rotations / 30–40 min covering `>= 6` storm windows) rotating:
       * `lease_soak.py "$BOARD_IP" --mph 1.0 --minutes 15 --restart 0`
       * Incline step at walking speed (`1.0 mph`, `0% -> 2% -> 0%`) + `ship_check.py --belt --i-confirm-belt-clear`
       * `lease_soak.py "$BOARD_IP" --no-belt --minutes 10`
       * `appsim.py "$BOARD_IP" boot` bursts between rotations.
* **Pass/Fail Thresholds:**
  * Rotating soak across `>= 24` real router mDNS storms: `0` board-side deadman lapses (`lapses: 0`, excluding verified client-to-router outages), `0` unexpected reboots / panics / WDT resets, `0` `alloc(...) failed` / `-0x7F00` / `handshake refused: over budget` / `SSLZeroReturnError`.
  * Heap stability across full soak: idle free heap flat (no downward trend; `>= 45 KB` free, largest block `>= 20 KB`; `59b509d3` measured flat `71.2 KB` / `31.7 KB`), minimum heap floor (`lowest`) `>= 14 KB` (`HANDSHAKE_FLOOR_BYTES`).

---

### Gate 5 — Multi-Client Concurrency & Stop-Under-Load Gate
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`) + QEMU backing suites
* **Status:** **`PASS`** (standalone non-moving Gate 5 on `59b509d3` #53: 24/24 Stop HTTP 200 across real router mDNS storm, 0 `/ws` drops, mute `/ws` reaped at `15.63 s`, `cuc5` CLOSED #58)
* **Context (prior 2→32 client stress verdict on `0b234ea`):** On pre-`68a24ca` firmware, 8 mute `/ws` clients halved fresh-Stop success and caused `193` `-0x7F00` handshake alloc failures (`200×2389 B` OUT, `191×2722 B` IN; min free `4.3 KB`). `68a24ca` + `c37495a` cap `MAX_SESSIONS = 8`, add heap-aware admission (`24 KB` reserve / `14 KB` floor), reap unheard `/ws` at `15 s` with guaranteed per-push PING (`PushPlan::PingOnly`), filter foreign mDNS RX before `action_queue`, use software AES (`dn53`) + fallible `/ws` push alloc (`xv60`), and cap Android `REST_LANES = 1` (`AppModule.kt:169`).
* **Procedure:**
  1. QEMU backing check:
     ```bash
     env -C hardware/Esp32Tap/firmware/esp32_rs/tools/qemu_scenarios \
       python3 -m pytest test_socket_budget.py test_socket_reaping.py test_fresh_probes.py test_ws_slow_ack.py -q
     ```
  2. Board 1 realistic load profile (`2–5 minutes`, `<= 4` active clients fitting `MAX_SESSIONS = 8`, NOT artificial 32-client DoS):
     * **2 simulated apps** (each holding 1 live PONGing `/ws` + 1 pooled REST lane polling `/api/status` & `/api/program` at 1 Hz).
     * **1–2 rogue/frozen mute `/ws` clients** (connects, reads frames, never answers PINGs).
     * **Fresh Stop probe:** every `5 s`, open a brand-new TLS connection and issue `POST /api/program/stop` (non-moving verified 24/24 in #53; repeat moving at `1.0 mph` for 5 min / 60 Stops on final RC).
* **Pass/Fail Thresholds:**
  * Fresh `POST /api/program/stop`: **`100%` HTTP 200**, `p95 <= 2.5 s`, `max <= 5.0 s` (`59b509d3` measured `24/24`, `p50 0.709 s`, `max 2.763 s` inside real router storm).
  * Live apps' `/ws`: `0` unintended disconnects; frames continue pushing throughout.
  * Rogue mute `/ws`: reaped by device within `<= 25 s` (`WS_UNHEARD_REAP_US = 15 s` + tick; `59b509d3` measured `15.63 s` / `15.94 s`).
  * `0` alloc failures (`-0x7F00`), `0` reboots; idle heap after teardown within `<= 1 KB` of baseline.
  * *Out of scope for this gate:* active hostile LAN DoS pinning all 8 slots (`precor-9_3x-cvhn`, paired with `ds4` auth).

---

### Gate 6 — BLE Radio Verification on Hardware (FTMS + HRM + Wi-Fi/TLS Coex)
* **Environment:** Rev E Board 1 + Pi 4 (`192.168.1.155`, in BLE range) + Real BLE HR Chest Strap + BLE Fitness Client (`bleak`/`gatttool`)
* **Status:** **`FAIL`** (FTMS GATT/CCCD/moving Control Point/50-cycle coex churn/25% HRM scan PASS on `59b509d3` #61/#72; missing physical HR chest strap live test, merging `qwzb` `22de670`, and owner threat-model sign-off)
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
  4. Churn & advertising retry (`precor-9_3x-qwzb`, fixed & verified at `22de670`):
     * `50` consecutive BLE client connect/disconnect cycles while Wi-Fi `/ws` + REST polling runs (`59b509d3` measured 50/50 connects/disconnects/re-ads, 2,489 `/ws` frames 0 drops, 118/118 HTTPS 100%, `msys_1` 9/12, `msys_2` 12/12, heap `Δ = 996 B`).
* **Pass/Fail Thresholds:**
  * All 12 items of `precor-9_3x-l0h` verified PASS on Board 1 (including live chest strap).
  * `ble: host task stack low-water >= 1,500 B` (of `8,192 B` stack).
  * `50/50` connect/disconnect cycles re-advertise cleanly (`qwzb` merged), `0` reboots, free heap converges (`<= 1 KB` delta at 0/1/2 links), `0` Wi-Fi `/ws` deadman lapses.
  * Owner sign-off recorded in `l0h` on unauthenticated FTMS Control Point `WRITE` threat model.

---

### Gate 7 — End-to-End App & AI Coach on Real Hardware
* **Environment:** Real Treadmill + Rev E Board 1 + Android Galaxy Tab SM-X115 (`192.168.1.171:<port>` via paired wireless ADB from `sukkot`, built from `kotlin/` with `feat/android-offboard-gemini` `7bb9c6e`)
* **Status:** **`FAIL`** (non-moving tablet mDNS/HTTPS/`/ws`/HUD E2E PASS #39; on-chip Gemini `zt8` caught P0 WDT bug `1syw` #65, prompting offboarding to Android `7bb9c6e`/`4464324`; moving workout + offboarded AI coach/voice + `sc0c` remain on final RC)
* **Safety Rule (MANDATORY):** Never tap Lobby program cards, **Resume**, or **Quick Start** via `adb` on any real device pointed at a live treadmill (`belt-safety-lobby-cards-start.md`). Use `adb` for APK install, log inspection, and read-only checks; drive physical treadmill workout actions manually on-screen with the belt clear (`<= 2.0 mph`) or while walking.
* **Procedure:**
  1. Wake tablet and ensure **Developer options → Wireless debugging** is ON at `192.168.1.171` (One UI/Android 16 pauses `adbd` after sleep), read the port on-screen or query `_adb-tls-connect._tcp.local` via UDP multicast to `224.0.0.251:5353` (`sukkot`'s `/usr/bin/adb` `34.0.4-debian` has no mDNS support and `avahi-browse` is not installed on `sukkot`), ensure APK is `>= 7bb9c6e` (includes `REST_LANES = 1` + offboarded direct Gemini client + `stopGeneration` safety fence):
     ```bash
     TAB="192.168.1.171:<port>"   # port from Wireless debugging screen or multicast mDNS query
     adb connect "$TAB"
     (cd kotlin && ./gradlew assembleDebug)
     adb -s "$TAB" install -r kotlin/app/build/outputs/apk/debug/app-debug.apk
     ```
  2. **Discovery & Lobby:** Open app with no manual IP override; verify mDNS `_treadmill._tcp` discovers `"Treadmill on esp32tap"`, connects over HTTPS + `/ws`, loads Profile Picker → Lobby using `<= 2` TLS sockets during boot dropping to `1` (`/ws` only) idle (verified PASS in #39).
  3. **Live Workout (owner walking or belt clear `<= 2.0 mph`):** Quick-start, adjust speed (`±0.1`/`±0.5 mph`), adjust incline (`0% -> 2% -> 0%`, confirming no `127.5%` `inc:FF` display bug per `precor-9_3x-sc0c`), Pause, Resume, Skip, Stop. Power-cycle Board 1 and confirm the saved run persists in History.
  4. **Offboarded AI Coach & Live Voice (Android direct -> Board 1 `4464324` + `7bb9c6e`):**
     * Provision the local API key into the Android app (via Settings UI or debug-only `com.precor.treadmill.SET_GEMINI_KEY` — never log/print key); verify Board 1 `GET /api/config` reports `coach_offboarded: true` with empty key and `purge_legacy_nvs()` cleared legacy `coach_key` from flash.
     * During an active slow walk, exercise a Voice / direct AI coach command (e.g., speed adjustment + `"stop the treadmill"`): verify direct tool calls execute via Board 1 `POST /api/tool` / `/api/speed` / `/api/program/stop`, manual Stop remains `<= 2.5 s` with `0` WDT resets (`precor-9_3x-1syw`), and `0` `-0x7F00` alloc failures. *(Note from #39: `ChatSheet` text-chat UI trigger is currently unwired in `AppNavigation.kt`; Voice is the active on-tablet coach trigger.)*
  5. **Disconnect & Recovery:** Force-close tablet app during slow walk → belt zeroes `<= 5 s`; enable tablet airplane mode during slow walk → belt zeroes `10–12 s`.
  6. *(Secondary / non-blocking if Android is sole daily UI):* iOS Treddy (`ios/`) mDNS discovery, self-signed HTTPS, `/ws` check.
* **Pass/Fail Thresholds:**
  * mDNS discovery connects with `0` manual IP edits and `0` startup request failures.
  * 100% of workout controls + run persistence across reboot pass; `0` HUD freeze or bogus `127.5%` incline display.
  * Offboarded Android AI coach/voice completes end-to-end against Board 1, leaks `0` key bytes to serial/logcat, triggers `0` WDT resets or `-0x7F00` alloc failures.
  * Clean close deadman `<= 5 s`, silent drop `10–12 s`, `0` Board 1 reboots or faults.

---

## 4. Closeout Blockers vs Post-Ship Backlog

Scope: all open and in-progress P0/P1/P2 Esp32Tap beads in `bd` (plus open P3 `w2da` and `ye5l`; recently closed `68a24ca`/`c37495a` beads—including `wxcs`, `cuc5`, `2a9l`—are noted below for traceability). Non-Esp32Tap app/Pi beads (`z1h`, `7ck`, `edf`, `dg1`, `t3e`, `2jy`, `zlx`, `2vs`, `z06`, `4ul`, `41a`) are excluded.

### (A) Must Close Before Replacing Pi on Board 1

| Bead | Pri | Gate | Summary & Current State |
| :--- | :-: | :-: | :--- |
| `precor-9_3x-1syw` | P0 | G7 | `interval_exec (CPU 0)` `task_wdt` panic reboot during `coach` outbound TLS (#65). **Fixed & verified:** `interval_exec` 2×500 ms WDT slicing (`dec89b4` #78) + full Gemini offboarding (`7bb9c6e`/`4464324` #83/#91); merge & confirm on Board 1. |
| `precor-9_3x-p0q` | P0 | G7 | Standalone hardware acceptance (non-moving tablet mDNS/HTTPS PASS #39; needs moving workout + `l0h`). |
| `precor-9_3x-344` | P0 | G1 | Clean-checkout Rust build (**PROVEN PASS** on `c11f543` detached worktree; ready to close on landing). |
| `precor-9_3x-3yk` | P0 | G3 | Manual-lease deadman & fault recovery (`clear_fault` + `/ws` renewal landed; final hw confirmation & close). |
| `precor-9_3x-cyq` | P0 | G3 | Relay fallback independent of USB power (bench UV/OV/NC passed; needs real treadmill-rail dropout + single-fault). |
| `precor-9_3x-d03` | P0 | G3 | Sticky pause on physical console takeover (landed + QEMU `reviewer` Attack D green; live treadmill verify & close). |
| `precor-9_3x-8bw` | P1 | G3 | Firmware safety ownership & WDT gates (needs bench scope proof of WDT stall → NC `<= 2.25 s`). |
| `precor-9_3x-dh2` | P1 | G1 | Flash erase stalling `RELAY_PULSE` (**PROVEN PASS** on `59b509d3` #72: 42 s walk across 30 s LittleFS checkpoint, `0` relay drops; ready to close). |
| `precor-9_3x-l0h` | P1 | G6 | BLE radio on-hardware verification (FTMS GATT/CCCD/moving CP/50-cycle churn/4,164 B stack PASS #61/#72; needs real HR chest strap + owner `WRITE` threat-model sign-off). |
| `precor-9_3x-qwzb` | P1 | G6 | Failed FTMS advertising start never retried (**Fixed & verified** at `22de670` #70; merge & confirm on Board 1). |
| `precor-9_3x-rjlb` | P1 | G5/G7 | Two-app + coach TLS heap pressure (standalone G5 24/24 PASS #53; offboarding `4464324` frees `+21 KB` heap; close after final RC G4/G7). |
| `precor-9_3x-8hri` | P1 | G3 | App deadman hold window (verified `3.8–4.1 s` clean / `10.7–10.9 s` silent on `a059bb03`/`59b509d3`; close after G3). |
| `precor-9_3x-ds4` | P1 | G7 | Bearer token + TOFU cert pinning for motion endpoints (**owner gate:** land OR record explicit private-LAN waiver). |
| `precor-9_3x-xvu` | P2 | G3 | Relay auto-re-energizes after short brownout dip unless firmware latches Proxy on feedback loss. |
| `precor-9_3x-sc0c` | P2 | G7 | Motor `inc:FF` decoded as `127.5%` in `safety_core::kv::decode_incline_hex` (still accepts `<= 500`). |
| `precor-9_3x-zt8` | P2 | G7 | Live Gemini endpoint confirmation (verified functionally on `59b509d3` #65; superseded by Android offboarding `7bb9c6e`/`4464324` — close on landing). |
| `precor-9_3x-indx` | P2 | G1 | `ota_deploy.py` hangs silently on `relay engaged` refusal (**Fixed & verified** at `b1a6739` #63; merge & close). |
| `precor-9_3x-xk62` | P2 | G3/G1 | Hold-at-0 keeps K1 energized until console press (blocks unattended OTA; needs owner policy/fix). |
| `precor-9_3x-8yo` | P2 | G6 | BLE tick runs outside NimBLE host task, racing controller reset. |
| `precor-9_3x-w2da` | P3 | G6 | NimBLE HRM scan 25% duty (`120/30 ms`) landed in `c37495a`; kept open for real chest strap discovery check under `l0h`. |

*Recently closed on `main` (`68a24ca` & `c37495a`, #10 & #58):* `precor-9_3x-2ge4`, `precor-9_3x-dn53`, `precor-9_3x-q0ho`, `precor-9_3x-t18x`, `precor-9_3x-xv60`, `precor-9_3x-dwbn`, `precor-9_3x-pwcl`, `precor-9_3x-2a9l`, `precor-9_3x-wxcs`, `precor-9_3x-cuc5`.

*Ready to close (implemented on `main` or `c11f543`, still stale-open in `bd`):*
* `precor-9_3x-iz1z` (P1 — all QEMU scenarios incl. `wsslowack` registered in `c11f543`), `precor-9_3x-wyr` (P1 — `coachrev` promoted to default `sweep` in `c11f543`), `precor-9_3x-3zs` (P1 — HTTPS + NVS TLS persistence shipped), `precor-9_3x-b4m` (P1 — `verify_harness_copy.py` PASS), `precor-9_3x-4uv` (P2 — `RELAY_PULSE` in `hal/pulse.rs`), `precor-9_3x-800` (P2 — LittleFS + torn-write tests shipped), `precor-9_3x-lyf` (P2 — `POST /api/gpx/upload` landed in `38d85c9`), `precor-9_3x-o6w4` (P2 — all-profile backup & per-profile restore landed in `3997fc0`/`6df32bd`).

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
| `precor-9_3x-9aj`, `r7xk`, `kn1p`, `2h4u`, `5iee`, `5xnv`, `a9y`, `bwp`, `e5a`, `l012`, `nrh` | P1/P2 | QEMU harness host-load intermittents & UART1 capture diagnostics (`edfa1f78` hit 6 single-test intermittents across 52 gates). |
| `precor-9_3x-9cz` | P2 | SoftAP / BLE Wi-Fi provisioning (Board 1 uses `hardware/Esp32Tap/firmware/esp32_rs/tools/provision_wifi.py` over USB). |
| `precor-9_3x-6gm` | P2 | Crash-loop Wi-Fi rejoin backoff persisted in RTC memory across reboots. |
| `precor-9_3x-86x1` | P2 | Coach `load_workout` race against concurrent profile switch / HTTP load (mostly obsoleted by offboarding `4464324`). |
| `precor-9_3x-lsx` | P2 | Android coach `202` + `/ws` `"coach"` + `429` landed (`57b82cd`); `GET /api/chat` poll fallback unused once offboarded to direct Gemini (`7bb9c6e`). |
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
scp -o BatchMode=yes hardware/Esp32Tap/tools/{appsim.py,lease_soak.py,ship_check.py,storm_replay.py} 192.168.1.155:~/bringup/tools/
ssh -o BatchMode=yes 192.168.1.155 'iw dev wlan0 get power_save'

# 5. Gate 3 (Belt CLEAR, <= 2.0 mph): ship_check + physical takeover + power-loss + WDT bench proof
ssh -o BatchMode=yes 192.168.1.155 "uv run --no-project --with websocket-client --with bleak \
  python ~/bringup/tools/ship_check.py $BOARD_IP --belt --i-confirm-belt-clear"
# Then run manual physical console takeover (d03), treadmill rail dropout (cyq/xvu), and bench WDT scope check (8bw).

# 6. Gate 4 (Multi-hour rotating soak across >= 24 real router mDNS storms, belt CLEAR, <= 2.0 mph)
ssh -o BatchMode=yes 192.168.1.155 "uv run --no-project --with websocket-client \
  python ~/bringup/tools/lease_soak.py $BOARD_IP --mph 1.0 --minutes 15 --restart 0"
# Repeat rotating with incline step, --no-belt control, and appsim boot bursts to >= 2 h total; verify 0 board-side lapses/alloc fails/over-budget.

# 7. Gate 5 (Multi-client + rogue mute /ws + fresh Stop on Board 1)
# Run 2 apps (live /ws + 1 REST lane) + 1-2 mute /ws + fresh POST /api/program/stop every 5 s (standalone, not after a Pi multicast flood) -> 100% HTTP 200.

# 8. Gate 6 (BLE radio on Board 1 from Pi 4: FTMS GATT/CP + real HRM strap + 50-cycle churn)
# Run FTMS GATT/CP + 50-cycle churn + pair real BLE HR chest strap via /api/hrm/scan + select;
# verify ble stack low-water >= 1,500 B, 50/50 re-advertisements, and live HR BPM + reconnect.

# 9. Gate 7 (Android tablet E2E + offboarded AI coach/voice on real treadmill)
# Wake SM-X115 (192.168.1.171), enable Wireless debugging, read port on-screen or multicast mDNS query,
# install >= 7bb9c6e APK via ADB (NEVER tap Lobby cards/Resume/Quick via adb), provision local API key,
# verify mDNS discovery, moving manual workout, offboarded voice/coach tool call, run persistence across reboot, clean & silent disconnect deadman.
```
