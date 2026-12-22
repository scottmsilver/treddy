# Drop Wi-Fi from the board firmware: implementation plan

> **Done** (landed 2026-12-22). Kept for the reasoning.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** the Esp32Tap firmware has no `net` feature, and its QEMU tests drive the board only over BLE and run the same code the board ships.

**Architecture:**
1. Move the shared BLE test helpers into one module and fix the stale FTMS shim.
2. Port each belt-safety test from HTTP to Treddy GATT, FTMS or the shim, and see it pass on today's `qemu-test,net,ble` image.
3. Switch the QEMU image to `qemu-test,ble` and delete the HTTP tests in the same commit. A ported test that fails after the switch has found a difference in the code the board ships: debug it, don't loosen it.
4. Delete `net/`.

**Tech stack:** Rust (esp-idf, xtensa), Python 3 pytest QEMU scenarios, the containerised `tools/build.sh`.

**Spec:** `docs/superpowers/specs/2026-12-19-drop-wifi-design.md`. The app side is a separate plan: `2026-12-19-drop-wifi-app.md`.

## Global constraints

- Work on branch `feat/ble-only`, cut from `feat/lobby-redesign` after today's work is committed. Never commit or push without the owner's OK; the commit password is the owner's to give.
- No commit may drop belt-safety coverage. A ported test lands and passes before its HTTP original is deleted.
- The shipped image's features stay `["ble"]`. Its behaviour changes only where a task says so.
- Never edit source while `tools/build.sh` runs: it refuses to publish.
- Python gates run as `uv run -q --no-project --with pytest [--with pytest-xdist] python -m pytest ...` from `tools/qemu_scenarios`. There is no system pytest.
- Bug fixes are test-first: a RED run on the broken state, then GREEN (project CLAUDE.md).
- Codex reviews each task's firmware diff (`codex exec --sandbox read-only ... </dev/null`). This is belt-safety code.

## Review focus

The five failure modes the spec implies that no existing test covers. Each is pinned by a test in the task named:

1. **An FTMS speed write while a Treddy program runs, on the BLE-only image.** It takes the `not(net)` branch at `ble/ftms.rs:743`, which no test has ever run. Expected: routed into the program exactly as before, refused when the program forbids overrides. Pinned in Task 5.
2. **Session end reason after a safety cut, on the BLE-only image.** `session_runtime` latches the run, not `net::session`. Expected: `LastRunJson.end_reason` is `disconnect` after a link loss and `user_stop` after Stop. Pinned in Task 6.
3. **Supervisor wedge restart with no httpd** (`tasks/supervisor.rs:275` loses its net arm). Expected: a wedged BLE host still restarts the board only with the belt idle and in Proxy. Pinned in Task 6.
4. **Interval executor with no net** (`tasks/interval_executor.rs:379` loses its net arm). Expected: a program that completes still latches a completed run and sets `LAST_RUN_PENDING`. Pinned in Task 2.
5. **BLE advertising with no IP endpoint.** The beacon advertised `<ip>:8000`. Expected: the board still advertises the Treddy service and name, with no endpoint field and no error loop. Pinned in Task 7.

---

### Task 1: Shared BLE test helpers, and a fix for the FTMS shim (precor-9_3x-igts)

**Files:**
- Create: `tools/qemu_scenarios/blec.py`
- Modify:
  - `esp32tap/src/qemu_test/shim_task.rs` (`ble_cp`, around line 712)
  - `esp32tap/src/ble/ftms.rs` (`apply`, around line 590)
  - `esp32tap/src/control.rs` (`LEGACY_FTMS_HANDLE`, `command_ble`, `keep_ble_lease`, the legacy `ble_link_lost`)
- Modify: `tools/qemu_scenarios/test_ble_treddy.py` and `test_ble_control_point.py`, to import from `blec`.

**Interfaces:**
- Produces, in `blec.py`, with each name below defined once:
  - `boot(qemu, net: bool = False) -> QemuSession`: armed, pacer running, `complete_console_frame` seen.
  - `gatt_write(s, conn, char_id, payload) -> int`
  - `gatt_read(s, conn, char_id) -> tuple[int, bytes]`
  - `frame(s, conn) -> dict`: the decoded 44-byte STATE_NOTIFY.
  - `stage_and_start_program(s, conn, name: bytes, intervals)`
  - `heartbeat_until(s, conn, predicate, timeout) -> dict`
  - `stop_op(s, conn, op) -> int`
  - `ble_cp(s, conn, *octets) -> tuple[int, int]`
  - `read_log_json(s, conn, req_id) -> dict`
  - `read_last_run(s, conn, req_id) -> dict`
  - constants: `CHAR_*`, `OP_*`, `FLAG_*`, `ATT_ERR_*`
- Produces, in the shim: `QT ble_cp <conn> <hex>...` calls `ble::ftms::apply_for(conn, ..)`. Reply format unchanged: `QTOK ble_cp op=<n> result=<n>`.

- [ ] **Step 1:** Record RED. On the current image, `test_ble_identity.py::test_an_ftms_only_run_keeps_its_belt_while_the_link_is_up` and `::test_a_ble_drop_stops_a_ble_commanded_belt_even_with_the_app_open` fail with `hold_zero:lease_expired`. Keep the command and its output for the igts evidence comment.
- [ ] **Step 2:** Change the `ble_cp` shim to take `<conn>` first, and update every `QT ble_cp` caller to pass the handle its test linked with `QT ble_link up <h>`.
- [ ] **Step 3:** Delete `ftms::apply`, `control::command_ble`, `keep_ble_lease`, the legacy `ble_link_lost` wrapper and `LEGACY_FTMS_HANDLE`, once the compiler shows no caller is left.
- [ ] **Step 4:** Create `blec.py` from the helpers in `test_ble_treddy.py` and `test_ble_control_point.py`, and switch both files to it.
  - Boot `test_ble_treddy.py` with `boot(qemu)` (`net=False`), replacing its HTTPS wait.
  - If BLE dispatch does not work without net, stop and report: the port plan depends on it.
- [ ] **Step 5:** `ONLY=qemu tools/build.sh`, then run `test_ble_treddy.py`, `test_ble_control_point.py` and `test_ble_identity.py`. Expected: all pass, including the two from Step 1.
- [ ] **Step 6:** Commit: "esp32tap tests: shared BLE helpers; QT ble_cp takes a connection handle (igts)".

### Task 2: Port `test_program.py` (about 18 tests) to BLE

**Files:**
- Create: `tools/qemu_scenarios/test_ble_program.py`

**Interfaces:**
- Consumes: `blec` (Task 1).

**Porting rule (Tasks 2-6):** one BLE test per "A" test, named after the original with `http` or `app` changed to `ble` or `treddy`, and with the original's docstring.
- Drive the board with Treddy ops (start through `stage_and_start_program`; Stop, Pause, Resume, Skip and Prev through their ops), FTMS `ble_cp`, or the existing shim verbs.
- Observe it through `frame()`, `s.state()` (QTSTATE: mode, relay, fault, speed, incline), audit events, the wire (`wait_tx_contains`), `read_log_json` and `read_last_run`. Never through HTTP.
- Leave the HTTP original in place until Task 7.
- A test whose behaviour has no BLE command: list it in the commit message as "not ported: <why>". Don't invent one.

- [ ] **Step 1:** Port these tests:
  - start enters at zero
  - failed-start rollback
  - ownership conflict
  - intervals advance on the guest clock
  - pause/resume and its three failure modes
  - skip and prev, including while paused
  - stop
  - stop then immediate start
  - natural completion then start
  - repeated commands do not cycle the relay
  - quick start
  - extend
  - stale console start
  - a non-console safety stop does not reacquire the belt
- [ ] **Step 2 (Review focus 4):** add `test_a_completed_ble_program_latches_its_run`. A 2-interval program of 3 s each runs to the end. Assert: `frame()["flags"] & FLAG_LAST_RUN_PENDING`, and `read_last_run()["end_reason"] == "program_complete"`.
- [ ] **Step 3:** Run `test_ble_program.py -n 4` on the current image. Expected: all pass. A failure that reproduces serially is a difference between HTTP and BLE: report it with its RED output. Do not adjust the test to pass.
- [ ] **Step 4:** Commit.

### Task 3: Port `test_reviewer_attacks.py` (10) and `test_handback_hold.py` (3)

**Files:**
- Create: `tools/qemu_scenarios/test_ble_attacks.py` and `tools/qemu_scenarios/test_ble_handback.py`

- [ ] **Step 1:** Port the 10 "A" attacks:
  - speed held 10 s
  - the lease stops the belt with no peer
  - program stop zeroes a manual belt
  - console takeover is not undone
  - the three lease/takeover no-latch tests
  - a welded relay stays latched
  - motion never acks a latched fault
  - unhealthy resets keep the fault
  - incline wrap

  Port all 3 hand-back hold tests. The fault and latch states come from QTSTATE `fault=`. Reset goes through Treddy `ResetFault` (op 6).
- [ ] **Step 2:** Run the new files with `-n 4` on the current image. Expected: all pass.
- [ ] **Step 3:** Commit.

### Task 4: Port `test_stop_and_lease.py` (about 8) and `test_deadman.py` (about 6)

**Files:**
- Create: `tools/qemu_scenarios/test_ble_stop_and_lease.py` and `tools/qemu_scenarios/test_ble_deadman.py`

- [ ] **Step 1:** Port the stop tests:
  - stop in an entry gap
  - stop during a normal exit
  - stop after a lost lease
  - the five BLE stop and refused-write tests

  Port the deadman tests:
  - a manual run's deadman
  - split survival
  - quick start plus resume
  - a structured workout
  - the three disconnect and user-stop end-reason tests

  The "app over `/ws`" deadman becomes "Treddy heartbeats stop", and a WS drop becomes `QT ble_gatt_disc`. Where `test_ble_treddy.py` already covers a case, note the merge in the commit message instead of duplicating it.
- [ ] **Step 2:** Run the new files with `-n 4`. Expected: all pass.
- [ ] **Step 3:** Commit.

### Task 5: Remove HTTP from `test_ble_control_point.py`, `test_ble_identity.py` and `test_program_motion.py`

**Files:**
- Modify: `test_ble_control_point.py` and `test_ble_identity.py`
- Create: `test_ble_program_motion.py`, replacing `test_program_motion.py`

- [ ] **Step 1:** Replace every `http(...)`, `WsClient` and `app_present` use with `blec` observations.
  - Delete the 3 "app lease" identity tests (`the_app_does_not_renew...` and `a_ble_drop_leaves_an_app...` ×2), noting it in the commit message.
  - Port the 6 program-motion tests as Treddy/FTMS speed changes, where speed 0 ends the session as `user_stop`.
- [ ] **Step 2 (Review focus 1):** add `test_an_ftms_speed_write_during_a_treddy_program_is_routed_into_it`:
  1. Start a Treddy program at 3.0 mph.
  2. Send `ble_cp(conn_ftms, SET_TARGET_SPEED, 4.0 mph)` and assert result `RESULT_SUCCESS` and `frame()["emu_speed_tenths"] == 40` while `FLAG_RUNNING` holds.
  3. With overrides off (`session_runtime::set_ftms_override_allowed(false)`, through the same Treddy op the app uses), the same write returns `RESULT_FAILED` and the speed stays 30.
- [ ] **Step 3:** Run with `-n 4`. Expected: all pass.
- [ ] **Step 4:** Commit.

### Task 6: Port the safety parts of the mixed files

**Files:**
- Create: `test_ble_session.py`, `test_ble_bus.py`, `test_ble_adversarial.py`, `test_ble_supervisor.py` and `test_ble_degraded_safety.py`

- [ ] **Step 1:** Port these:
  - `test_session_lifecycle`: pause/resume is one session; a safety cut ends as `disconnect`; the connection flag.
  - `test_bus_observe`: motor decode; undecodable values; motor KV never moves the safety state. Read these through `QT bus_state` or audit.
  - `test_adversarial`: quick start moves the belt; manual overrides do not steal the lease; quick start from idle; switching workouts; clamps.
  - `test_supervisor`: all 3. The state probe is QTSTATE or audit, not HTTP.
  - `test_ble_degraded`: radio refused and no reboot; belt still moves; failed advertising is retried with backoff.
  - `test_http_entry::positive_speed_reports_rejected_recovery`, through FTMS.
- [ ] **Step 2 (Review focus 2):** add `test_a_ble_link_loss_ends_the_session_as_disconnect`:
  1. Start a Treddy program and drop the link with `QT ble_gatt_disc`.
  2. Reconnect: `read_last_run()["end_reason"] == "disconnect"`.
  3. Repeat with Treddy Stop: `"user_stop"`.
- [ ] **Step 3 (Review focus 3):** add `test_a_wedged_ble_host_restarts_only_when_idle`:
  1. `QT sup_wedge` with a program running: no restart; audit shows the deferral.
  2. After Stop and the hand-back to Proxy (op 5): the board restarts. The reboot is visible as a new boot banner.
- [ ] **Step 4:** Run all `test_ble_*.py` with `-n 4` on the current image. Expected: all pass. Record the count.
- [ ] **Step 5:** Commit.

### Task 7: Switch the QEMU image to BLE-only, and delete the HTTP tests

**Files:**
- Modify:
  - `tools/build.sh` (`_TREADMILL_KINDS["qemu"]` features become `("qemu-test", "ble")`)
  - `tools/build_image.sh:279`
  - `esp32tap/src/qemu_test/shim_task.rs` and `qemu_test/ext/*.rs`: gate or delete the net-only verbs (`store_*`, `stop_race`, `entry_http`, `exit_http`, `ws_slow`, `ext/records.rs`, `ext/ota.rs`, `ext/hs.rs`, the net parts of `ext/i2.rs`)
  - `tools/qemu_harness/qemu_session.py`: delete `net=True` and `-nic ... open_eth`
- Delete:
  - the HTTP scenario files and the HTTP originals of everything ported in Tasks 2-6
  - `httpc.py`, `wsc.py`, `mdnsq.py`, `tools/provision_wifi.py`, `tools/test_mdns_capture_hook.py`
- Modify (gates): `tools/sweep.sh`, `tools/fast.sh`, `tools/fast_select.py`, `tools/test_fast_select.py`, `tools/test_sweep_contract.py`, `tools/run_harness.sh`, `tools/check_ram_budget.py`
- Modify: `test_ble_beacon.py`

- [ ] **Step 1 (Review focus 5):** rewrite `test_ble_beacon.py` for no IP: the board advertises its name and the Treddy service UUID, with no endpoint field, and the log shows no retry loop over 60 s.
- [ ] **Step 2:** Switch the features and gate the net-only shim code. Then run `ONLY=qemu tools/build.sh`. Expected: it builds.
- [ ] **Step 3:** Run every remaining `test_*.py` with `-n 4`.
  - Expected: the ported suite passes.
  - Each failure is a behaviour difference in the shipped BLE-only code. Keep its RED output, fix the firmware test-first in its own commit, and have codex review that fix.
- [ ] **Step 4:** Delete the HTTP test files and helpers. Update the gate lists and their contract tests so that `tools/sweep.sh` and `tools/fast.sh` name only files that exist. Then run `tools/sweep.sh`. Expected: green.
- [ ] **Step 5:** Commit: "esp32tap: QEMU image is BLE-only; drop the HTTP scenario tests".

### Task 8: Delete the `net` tier

**Files:**
- Delete: `esp32tap/src/net/`
- Modify:
  - `esp32tap/Cargo.toml` (remove `net = []`)
  - `esp32tap/src/main.rs`: drop `mod net`, every `cfg(feature = "net")` block, and the `any(net, ble)` forms, which become `ble`
  - `ble/ftms.rs`: keep only the `not(net)` arms
  - `tasks/interval_executor.rs:379` and `tasks/supervisor.rs:275`: drop the net arms
  - `control.rs`: delete the app-only items left without callers. `keep_app_leases`, `keep_http_lease`, `Via::App` and `command` go only if the compiler shows them unused; `Surface::Http` stays, because BLE shares the manual lease.
  - `sdkconfig.defaults*`: drop the Wi-Fi, TLS and httpd components the hw image no longer needs, only where `check_sdkconfig.py` agrees.

- [ ] **Step 1:** Delete, then run `ONLY=hw tools/build.sh` and `ONLY=qemu tools/build.sh`. Expected: both build, with no `net` mention in either feature list. Record the hw image size before and after.
- [ ] **Step 2:** Run `tools/sweep.sh` and the host crates (`cargo test` in `safety_core`, `program_core`, `ble_core`, `reqbudget`, `coach_core`; `difftest`). Expected: green. If `coach_core` or `reqbudget` only served `net/`, delete them in this task and say so.
- [ ] **Step 3:** Codex review of the deletion diff. The concern: nothing BLE uses was deleted, and no `cfg` arm dropped a safety call.
- [ ] **Step 4:** Commit.

### Task 9: Docs and device check

**Files:**
- Modify: `hardware/Esp32Tap/firmware/esp32_rs/README.md`, project `CLAUDE.md` (Esp32Tap mentions), and memory `esp32tap-ble-ota-via-bridge`.

- [ ] **Step 1:** Rewrite the README's test and build sections for the BLE-only tier and delete the HTTP, TLS and mDNS sections.
- [ ] **Step 2:** OTA the new hw image through the bridge (memory `esp32tap-ble-ota-via-bridge`; release the relay with ProxyHandback first). Run the tablet Belt suite, with the owner's "belt is clear". Expected: PASS on both links.
- [ ] **Step 3:** Commit. Then add the igts evidence comment (RED from Task 1 Step 1, GREEN from Step 5, commit ids) and close igts.
