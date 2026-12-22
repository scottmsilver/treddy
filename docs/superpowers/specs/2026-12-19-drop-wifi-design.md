# Drop Wi-Fi: BLE-only board and app

**Decision (owner, 2026-12-19):** remove every Wi-Fi path to the treadmill, from the board firmware, its tests and the Android app. Port the belt-safety tests to BLE first, then delete.

**Status:** done, landed 2026-12-22. The Pi stack listed under non-goals has since been archived too
(see [`ARCHIVE.md`](../../../ARCHIVE.md)).

## Why

The treadmill board ships as a BLE-only image, and the app already runs entirely over BLE in its BLE modes. The Wi-Fi tier is 13,400 lines of firmware, about 230 QEMU tests and a second app transport that nothing on the treadmill uses. It costs build time and review time, and it hides bugs. Today's interval-change pause (precor-9_3x-o1u7) came from one function doing double duty for both tiers.

## Goals

- The board firmware has no `net` feature: no Wi-Fi, HTTP, `/ws`, TLS, mDNS, network OTA, network backup, coach or GPX endpoints.
- The QEMU test image runs the same tier as the shipped board (`ble`, plus the test shim), so the QEMU tests exercise the code that ships.
- Belt-safety behaviour stays covered. About 100 tests are ported to drive the board over Treddy BLE or FTMS, then the HTTP versions go.
- The app has one transport, BLE (direct, bridge or Auto). No Retrofit/HTTP client to the treadmill, no `/ws`, no `wifi_legacy` mode, no mDNS discovery and no server URL.

## Non-goals

- The Pi's Python server, `treadmill_io`, and the FTMS/HRM daemons (the old Pi controller stack). They are untouched here. Retiring them is a separate decision.
- Anything that talks to the internet rather than to the treadmill stays: Gemini (REST and Live), on-tablet TTS, and the Pi BLE bridge WebSocket (`ble_bridge` mode).

## Anti-goals

- No drop in safety coverage at any commit. Port, see it pass, then delete.
- No behaviour change on the board's shipped image. Its features are already `["ble"]`, so its code should not change except for the dead-code cleanups below.

## Approach

**Picked: port the safety tests, then delete.** The other option was to delete everything at once and write BLE tests afterwards. It was rejected because it leaves the safety logic (`control.rs`, the safety controller, the interval executor) with about 4 tests in the meantime.

## Phases

1. **Land today's work.** Commit the torture test, the o1u7 firmware fix and the end-count fix (needs the owner's OK). Wi-Fi removal goes on a new branch from there.
2. **Test plumbing.**
   - Fix the `QT ble_cp` shim to take a connection handle (precor-9_3x-igts), and delete the legacy single-peer FTMS wrappers it leaves unused.
   - Add the QEMU shim reads the BLE tests need and HTTP gave them: fault/latch state, session end reason, and last run.
   - Add a shared Python BLE helper module (taken from `test_ble_treddy.py`).
3. **Port the safety tests (about 100).**
   - About 25 already use BLE and only need their HTTP observation swapped.
   - About 75 are rewritten to drive Treddy `CMD_CONTROL` / `CMD_STOP_PAUSE` or FTMS. These files: `test_program`, `test_reviewer_attacks`, `test_stop_and_lease`, `test_deadman`, `test_handback_hold`, `test_program_motion`, plus the safety parts of `test_ble_identity`, `test_ble_degraded`, `test_session_lifecycle`, `test_bus_observe`, `test_adversarial`, `test_supervisor` and `test_http_entry`.
   - The "app lease over `/ws`" tests become their Treddy-heartbeat equivalents, or go if one already covers it.
   - Every ported test passes against the current firmware before anything is deleted.
4. **Delete the board's Wi-Fi tier.**
   - Code: `net/`, the `net` feature, its `cfg` branches, and the net parts of the QEMU shim.
   - Test infrastructure: `httpc.py`, `wsc.py`, `mdnsq.py`, `provision_wifi.py`, and the HTTP-only scenario files.
   - Build and gate config: `sweep.sh`, `fast.sh`, `fast_select.py`, and the contract tests that pin them.
   - The QEMU image becomes `ble,qemu-test` and uses `session_runtime` like the board does.
   - Update the README, CLAUDE.md and `check_ram_budget`.
5. **Delete the app's Wi-Fi path.**
   - Make `BleTreadmillApi` the only `TreadmillApi`, and shrink the interface to what BLE serves.
   - Remove Retrofit/OkHttp for the treadmill, `TreadmillWebSocket`, `RoutingTreadmillApi`, `wifi_legacy` and its Settings button, mDNS discovery, DHCP-recovery URL rewriting, and the HTTP-only tests.
   - Two fixes before the deletion:
     - avatars display from the local files (today they are fetched over HTTP);
     - Setup and navigation no longer need a server URL.
6. **Emulator testing without Wi-Fi.**
   - The emulator flow (`scripts/android_local.py`) drives the app against the Pi mock server over HTTP today.
   - Replace that with a fake board inside the app's test build: a `GattPort` that behaves like the board, in the uiTest build type, never compiled into release.
   - Delete the mock-server wiring. This also removes the rule that the emulator must use `wifi_legacy`.
7. **Verify on the real treadmill.** Rebuild the hw image (expected byte-identical apart from the dead-code cleanup), run the tablet Belt and Quick suites, recapture the Settings screenshot if it changed.

## Builder's calls

These are left to the builder:
- exact shim verb names;
- how ported tests are grouped into files;
- whether a ported test is merged into an existing BLE test that already covers it (keep a note of each merge);
- the fake board's fidelity: enough for the UI flows the emulator tests use, not a second firmware.

## Sizes

| Part | Size |
|---|---|
| Board firmware `net/` | about 13,400 lines |
| QEMU tests to port | about 100 |
| QEMU tests to delete | about 230 |
| App HTTP-only test files | 7 |

The app has no features to port: everything HTTP served either runs on BLE already or is a no-op stub in BLE mode.
