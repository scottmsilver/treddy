# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Treddy turns a Precor 9.31 treadmill into a smart one. The **Treddy board** (ESP32-S3; Rev E is
printed "Esp32Tap rev E", its old name) sits
inline between the console and the motor controller. The **Android app** on the console
tablet drives it over Bluetooth.

The earlier Raspberry Pi controller stack (not the BLE bridge, which is current), iOS app and Wi-Fi firmware are archived: see
[`ARCHIVE.md`](ARCHIVE.md). Don't add new code against them.

| Path | What |
|---|---|
| `hardware/rev-e/` | The current board, **Rev E**: design, fab files, simulation, tests ([README](hardware/rev-e/README.md)) |
| `firmware/` | The current firmware, Rust, BLE-only ([README](firmware/README.md)) |
| `firmware/captures/` | Recorded bus traffic replayed by tests, and [how the bus was decoded](firmware/captures/RS485_DISCOVERY.md) |
| `hardware/rev-e/tools/` | Board generators and bring-up |
| `firmware/tools/` | Firmware build and QEMU gates, the BLE bridge, BLE firmware update |
| `hardware/{rev-i,cost-study}/` | **In progress:** the smaller next-generation coupler board, Rev I, and the size/cost study. No firmware port yet |
| `kotlin/` | The Android app |
| `server/` | The sync server (Rust, SQLite): sign-in, households, and everyone's runs on a website. Its deployment files are in a private repo. Only runs go up so far; nothing comes back down ([README](server/README.md)) |
| `tools/` | Training and evaluation for the on-device voice models |

## Architecture

```
Console ──> Treddy board (ESP32-S3) ──> Motor
                 │ BLE: Treddy GATT, FTMS, heart rate, firmware update
                 ├── Android app (direct)
                 ├── Pi BLE bridge ── Wi-Fi ── Android app
                 └── Zwift, watches (FTMS)
```

- **Board.** A relay passes the console straight through (Proxy) until the firmware takes
  over (Emulate). The safety controller, interval executor and deadmen run on the board,
  so they work even if the app dies. The board is not a certified safety
  controller; the treadmill's safety key stays authoritative.
- **App.** Reaches the board over BLE directly, through the bridge, or Auto. Each
  person's runs, history, workouts and display/voice settings (`PersonPrefs`) live on the tablet
  in their own directory (`LocalTreadmillStore`); `ServerPreferences` holds only the tablet's own
  settings. Screens reload when the store's `revision` moves. A finished run goes to whoever started it, and the board is told to
  forget it only once it is on disk. It calls Gemini directly for chat and voice.
- **Sync.** `data/sync/SyncEngine` sends people and finished runs to `server/` in the background, once the treadmill was added to
  a household by QR code. Never during a workout, and nothing on the tablet waits for it. `ble/` may not use it (`SyncBoundaryTest`).
  Both sides' tests load the messages in `docs/sync/device-api.json`. The address is `syncBaseUrl` in the git-ignored
  `kotlin/sync.properties`; without one, there are no household screens and no requests.
- **Bridge.** `firmware/tools/ble_wifi_bridge.py` on a Pi near the treadmill
  forwards BLE frames. It never makes up a heartbeat.

### RS-485 Inverted Polarity (Critical)

The serial bus uses RS-485 signaling which idles LOW (opposite of standard UART). The board inverts its UARTs. See `firmware/captures/RS485_DISCOVERY.md` for the full investigation. The key takeaway: **both pins carry the same `[key:value]` KV text protocol** — earlier "binary frame" interpretations were caused by polarity confusion.

### Protocol

Both directions use `[key:value]` text framing at 9600 baud, 8N1.

- **Console→Motor** (pin 6): `[key:value]\xff` or `[key]\xff`, repeating 14-key cycle in 5 bursts
- **Motor→Console** (pin 3): `[key:value]` responses (no `\xff` delimiter)
- **Speed encoding**: `hmph` key = mph × 100 in uppercase hex (e.g., 1.2 mph = `78`)
- **Incline encoding**: `inc` key = half-percent units in uppercase hex (e.g., 5% incline = `A`, 15% incline = `1E`)
- **14-key cycle**: `inc, hmph, amps, err, belt, vbus, lift, lfts, lftg, part, ver, type, diag, loop`

### Adaptive Text Readability (on-photo legibility)

The running screen draws a full-bleed background photo; all text/widgets over it are made legible by an adaptive system rather than hand-tuned opacities. Design: [`docs/superpowers/specs/2026-06-03-adaptive-text-readability-design.md`](docs/superpowers/specs/2026-06-03-adaptive-text-readability-design.md).

- **Pure engine** — APCA Lc contrast + a minimized "beauty cost" pick one coherent screen `Theme` (photo-derived tint + ivory/charcoal text + blur) plus per-region scrim. The single implementation is `kotlin/.../ui/theme/readability/` (Kotlin), asserting against the canonical spec vectors in `docs/bg-lab/golden.json` (**load-bearing**: `GoldenSyncTest` hard-codes that path and fails the Kotlin build if it drifts — do not move or delete it). APCA is the on-device guarantee. (A TS twin in `web/src/bglab/` and its `/bg-lab` tuning bench were retired with the web UI.)
- **Compose bridge** (`kotlin/.../ui/theme/GlassTheme.kt`) — `LegibleGlassPanel` darkens each panel just enough for its accents to clear APCA over the real pixels behind it (`PhotoSampler`); `LegibleText` solves text color (photo-aware: passthrough off-photo); `LegibleFreeText` does the same for panel-less text on the photo (the lobby greeting), solving polarity plus a feathered shade via `solveFreeText`; `PhotoBackdrop` (screens/running) gives the lobby the run screen's cached photo and sampler, so both screens sit on the same photo; buttons solve their brand-color opacity *as a scrim* with the same math (`OpacityGroup` keeps a row uniform); the hero timer solves its own polarity (`solveFreeText`) and sits below a display cutout.
- **Structural guard** — `OverlayLegibilityGuardTest` scans `screens/running/` and `screens/lobby/` and **fails the build** on raw `Text(`/`BasicText(`/`ClickableText(`/`drawText(` not routed through the system (or marked `// legible-exempt: why`), so on-photo text can't be added without the guarantee.


## Build and Test

```bash
make test              # firmware host tests: safety core, programs, BLE
make board-test        # board design, fab and enclosure tests
make tools-test        # firmware tool, BLE bridge and update tests (no QEMU)
make app-test          # Android unit tests
make server-test       # sync server: lints, unit and live tests
make sync-live-test    # the tablet's sync code against the real server, on this computer
make voice-test        # voice model tooling tests
make firmware          # hardware image (Docker) -> firmware/build_hw/
```

`board-test` and `tools-test` use the `python3` on PATH. Without installing anything:

```bash
uv run -q --no-project --with pytest --with jsonschema --with trimesh --with manifold3d --with shapely \
  --with networkx --with rtree make board-test
uv run -q --no-project --with pytest --with pytest-asyncio --with jsonschema \
  --with websockets make tools-test
```

The QEMU gates and the full firmware sweep are in the firmware README. Update the board
over the air with `firmware/tools/ble_ota_deploy.py`.

**Fast local Android tests:** Follow [the warm-emulator workflow](docs/local-android-testing.md).
Builds may run in parallel; emulator jobs must use `scripts/android_local.py`
(`start`, `test`, `view`) for exclusive access to the dedicated test AVD. It
installs only the `uiTest` build, whose fake board (`src/uiTest`) replaces both
the direct BLE and the Pi-bridge ports, so the emulator cannot reach a real belt.
Do not bypass an active job's lock with raw adb commands.
This workflow never deploys to the physical tablet or real treadmill.

**Verifying UI changes:** The UI is the Android app (`kotlin/`). Build and install it on the emulator (the `uiTest` build with its fake board, see `docs/local-android-testing.md`) or on the tablet (real board over BLE). It reaches the board over BLE, directly or through the Pi bridge.

**On-tablet link stress test (debug builds only).** Debug Console → TORTURE, or
`adb shell am start --activity-single-top -n com.precor.treadmill/.MainActivity -a com.precor.treadmill.TORTURE --es suite quick`
(`quick` never moves the belt; `belt`, `soak` [`--ei soak_min N`] and `walkaway` move an EMPTY belt at
≤2.0 mph and wait for an on-screen "Belt is clear" tap). It drives the app's real link code against the
board on direct BLE and the bridge, then restores the owner's link mode. Reports:
`adb shell run-as com.precor.treadmill ls files/torture`. Design:
`docs/superpowers/specs/2026-12-19-tablet-torture-test-design.md`.

## Issue Closure Evidence

Before closing an issue, add an evidence comment that explains the observed problem and its root cause or implementation gap, identifies the landed commit and PR, and records the relevant test and delivery context (including the exact device/build when applicable).

For a bug, show a focused RED test run against the broken state. Preserve the command, real nonzero status, and unedited output demonstrating that it failed for the intended reason. Then show the corresponding GREEN run against the fix and the broader relevant quality gates. Do not manufacture a failing test after the fact or present an unrelated historical failure as evidence.

For visual bugs, safely reproduce and attach a before screenshot when practical, followed by an after screenshot of the fix. For visual features, attach a post-fix screenshot when relevant. Upload screenshots as native GitHub attachments; do not add evidence images to the repository unless the user explicitly requests that. If a before-state screenshot would be unsafe, destructive, or no longer reproducible, state that limitation honestly and provide the strongest safe post-fix evidence available.

An issue is ready to close only after the implementation is landed and delivered to the requested environment, its focused and broad checks are GREEN, relevant device validation has passed, and the evidence comment has been posted and verified.

## Code Review Standards

When reviewing or writing code in this project, enforce these principles:

### Postel's Law (Robustness Principle)
**Be conservative in what you send, be liberal in what you accept.**

The app must tolerate unexpected data from the board or the Pi bridge: unknown fields, null where a value was expected, missing optional fields, extra fields added later. The board and app update separately, so an app that crashes on unfamiliar input is a bug.

In practice:
- **Kotlin**: kotlinx.serialization uses `ignoreUnknownKeys`, `coerceInputValues` (null → default), `isLenient`, `explicitNulls = false`. All model fields that could ever be null in external or persisted payloads (board over BLE, Gemini, local JSON) must be nullable with a default. See `AppModule.kt` Json config.


### Docs Stay Current
- **CLAUDE.md must reflect reality.** If you add a feature, mode, or dependency, update this file. Stale docs are a bug.
- **README screenshots must reflect main.** When a change that alters UI shown in
  `docs/screenshots/` lands on main, recapture those screenshots (prefer the real
  tablet) and land the refreshed images too. A landing isn't complete while the
  README shows the old UI.
- Inline comments only where the "why" isn't obvious. Don't comment the "what."

### Tests Are Real
- Unit tests check logic in isolation. QEMU scenarios and on-device tests show the system works with real timing. Belt-safety changes need both.
- Every behavior-changing PR should have at least one test that would fail without the change.
- **Bug fix workflow: test first, then fix.** When fixing a bug, write a regression test that reproduces the failure *before* writing the fix. Run it to verify it fails, then apply the fix and confirm the test passes. Never fix a bug without a test that proves it was broken.

### DRY
- Constants live in one place. Pins come from `hardware/rev-e/tools/design.py`.
- If you see the same 3+ lines in two places, extract it.

### Clear Layers
- **Firmware** owns belt safety, the bus and program timing. `safety_core`, `program_core` and `ble_core` stay `no_std` and host-testable.
- **Bridge** moves bytes. No treadmill logic.
- **App** owns the UI, workouts, history and voice. It asks the board and renders what the board reports.
- **UI:** Stop is always visible while the belt moves. Touch targets 44px+. Warm, quiet palette. All assets are bundled, because the treadmill may have no internet.

## Working Principles (earned the hard way — see git history)

**Reuse before you build.** Check whether the platform already does it. A
hand-rolled flash record store produced two real bugs in an hour (a 4 KB sector
erase destroying the 15 records packed into it; an erased 0xFFFFFFFF sequence
sorting as the newest record) — LittleFS would have had neither. If you find
yourself reimplementing power-loss safety, a filesystem, an HTTP server or an
mDNS responder, stop and find the component.

**Read before you probe.** Signatures come from generated bindings, not C
headers or memory. Build-system questions come from the crate's documentation
read ONCE. Two blockers were filed as "impossible" and both turned out to be a
single line found by reading BUILD-OPTIONS.md: TLS needed one Kconfig symbol,
mDNS needed `extra_components` (which adds) rather than `esp_idf_components`
(which is an exclusive whitelist and trims). Each probe costs a 60-180s
rebuild; a doc read costs one minute.

**Guard iteration speed actively.** Measure what a gate costs and cut what does
not earn it. Do NOT run the full sweep after every edit — run the gates the
change can actually reach. Feature-gated work needs only its feature's gates.
The full sweep belongs at commit boundaries; the 5-minute soak belongs behind
DEEP=1. When something gets slow, interrogate the cause rather than tolerating
it: "CPU starvation" on a 20-core machine turned out to be a TOCTOU in port
allocation and a shared flash image two sessions raced on.

**An intermittent is worse than a hard failure.** It costs an investigation
every time and the investigations land on wrong theories. Never add a retry, a
sleep, or a loosened bound to make one pass — find the mechanism. Silence is
the worst failure mode of all: a command ring that dropped silently looked
exactly like a wedged device.

**Simplify toward less code.** Deleted code has no bugs. Prefer the thin device
over the clever one, the fixed budget over the growing pool, the single path to
the belt over two paths that agree today.

**Right-size the model.** Research, inventory and mechanical edits go to a cheap
model; only hard design and adversarial review need the expensive one.

## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md for details and anti-patterns.

## Session Completion

**When ending a work session**, you MUST complete ALL steps below. Work is NOT complete until `git push` succeeds.

**MANDATORY WORKFLOW:**

1. **File issues for remaining work** - Create issues for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **PUSH TO REMOTE** - This is MANDATORY:
   ```bash
   git pull --rebase
   git push
   git status  # MUST show "up to date with origin"
   ```
5. **Clean up** - Clear stashes, prune remote branches
6. **Verify** - All changes committed AND pushed
7. **Hand off** - Provide context for next session

**CRITICAL RULES:**
- Work is NOT complete until `git push` succeeds
- NEVER stop before pushing - that leaves work stranded locally
- NEVER say "ready to push when you are" - YOU must push
- If push fails, resolve and retry until it succeeds
<!-- END BEADS INTEGRATION -->
