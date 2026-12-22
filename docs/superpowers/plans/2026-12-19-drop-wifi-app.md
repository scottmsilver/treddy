# Drop Wi-Fi from the Android app: implementation plan

> **Done** (landed 2026-12-22). Kept for the reasoning.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** the app reaches the treadmill only over BLE (direct, bridge or Auto). It has no HTTP or `/ws` client to the treadmill, no `wifi_legacy` mode, no mDNS and no server URL.

**Architecture:** `BleTreadmillApi` is already the BLE implementation of `TreadmillApi`, and `RoutingTreadmillApi` (`di/AppModule.kt:463-538`) only picks Retrofit in `wifi_legacy`.
1. Fix the two places that still use HTTP in BLE mode: avatar display and setup.
2. Give the emulator a fake board.
3. Bind `BleTreadmillApi` directly and delete the HTTP side.

**Tech stack:** Kotlin, Jetpack Compose, Koin (`di/AppModule.kt`), DataStore, JUnit unit tests (`./gradlew :app:testDebugUnitTest`).

**Spec:** `docs/superpowers/specs/2026-12-19-drop-wifi-design.md`. The firmware side is a separate plan: `2026-12-19-drop-wifi-firmware.md`.

## Global constraints

- Same branch as the firmware plan, `feat/ble-only`. The two plans are independent and may interleave. No commit or push without the owner's OK.
- Keep the internet clients: `GeminiDirectClient`, `GeminiLiveClient`, the `gemini` OkHttpClient (`AppModule.kt:117-126`), and the bridge's `BridgeGattPort` WebSocket with its `bleBridgeHttp` client.
- Never hard-code a server URL or a model ID (global CLAUDE.md).
- Before installing on the tablet, check the belt is idle. Never tap belt-starting controls via adb.
- Review with agy (`agy -p "<prompt>" --model "Orchestrator (Neon)" </dev/null`) for ordinary code. Use codex for Task 3, because the fake board must never reach a release build.

## Review focus

1. **An existing install saved `transport_mode = "wifi_legacy"`.** Expected: it reads as `ble_auto` and the app connects, rather than sitting idle in a mode that no longer exists. Pinned in Task 4.
2. **An existing install has a `server_url` saved and no BLE board in range.** Expected: no Setup screen; the profile picker opens and the connection status says the treadmill isn't found. Pinned in Task 2.
3. **A profile whose avatar file is missing or corrupt.** Expected: the initials placeholder, no crash and no network attempt. Pinned in Task 1.
4. **The torture runner's mode restore when the saved mode was `wifi_legacy`.** Expected: it restores `ble_auto`. Pinned in Task 4.
5. **Voice start-up after `/api/config` is gone** (`VoiceViewModel.kt:1422` and `:1503`). Expected: voice uses the key from preferences exactly as in BLE mode today, and a missing key gives the existing "add a key" message. Pinned in Task 4.

---

### Task 1: Avatars display from the tablet's own files

**Files:**
- Modify: `ui/components/ProfileAvatar.kt` (replace `rememberAvatarBitmap(avatarUrl)`, lines 41-61)
- Modify: the callers at `ProfileAvatar.kt:80-82` and `SettingsSheet.kt:1131` and `:1212`
- Test: `kotlin/app/src/test/java/com/precor/treadmill/ui/components/AvatarFileTest.kt`

**Interfaces:**
- Consumes: `LocalTreadmillStore.AVATARS_DIR` (`files/local_store/avatars/<id>.jpg`).
- Produces:
  - `fun avatarFile(filesDir: File, profileId: String): File`
  - `@Composable fun rememberAvatarBitmap(profileId: String?, version: Long): Bitmap?`. `version` changes when the avatar is replaced, so the image reloads.

- [ ] **Step 1:** Write the tests:
  - `avatarFile` resolves to `<filesDir>/local_store/avatars/<id>.jpg`;
  - a profile id containing `/` or `..` is refused;
  - a missing or zero-byte file decodes to `null` (Review focus 3).
- [ ] **Step 2:** Run them. Expected: they fail, because `avatarFile` doesn't exist.
- [ ] **Step 3:** Implement. Decode off the main thread with `BitmapFactory.decodeFile`; `null` on any failure. No `URL` or `HttpURLConnection` is left in the file.
- [ ] **Step 4:** Run the tests. Expected: pass.
- [ ] **Step 5:** Commit.

### Task 2: No Setup screen and no server URL

**Files:**
- Modify:
  - `ui/navigation/IdleReturn.kt:93` (`startDestinationFor`)
  - `ui/navigation/AppNavigation.kt:231`
- Delete: `ui/screens/setup/SetupScreen.kt` and the `Routes.SETUP` route
- Test: the existing navigation tests next to `IdleReturn.kt`

**Interfaces:**
- Produces: `internal fun startDestination(): String`, which always returns `Routes.PROFILES`. Replaces `startDestinationFor(serverUrl)`.

- [ ] **Step 1:** Change the tests: `startDestination()` returns `Routes.PROFILES`, and no route constant `SETUP` exists. Remove the blank-URL test (Review focus 2).
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3:** Implement. Delete the Setup screen and its route, and remove the `serverUrl == null` early return at `AppNavigation.kt:231`. The bridge host stays in Settings, where it is set today.
- [ ] **Step 4:** Run the full unit suite. Expected: green.
- [ ] **Step 5:** Commit.

### Task 3: A fake board for the emulator

**Files:**
- Create: `kotlin/app/src/uiTest/java/com/precor/treadmill/ble/FakeBoardGattPort.kt`, in the uiTest build type only.
- Modify: the uiTest Koin module, to bind `FakeBoardGattPort` in place of `SmartGattPort`'s real ports. Create that module if none exists, wired from the uiTest source set.
- Modify: `scripts/android_local.py` (remove `mock_server`, `wait_for_health` and the `server_url` preference), `scripts/tests/test_android_local.py`, and `docs/local-android-testing.md`.
- Test: `kotlin/app/src/testUiTest/java/com/precor/treadmill/ble/FakeBoardGattPortTest.kt`, run with `./gradlew :app:testUiTestUnitTest`. `src/uiTest` and `src/testUiTest` don't exist yet; the `uiTest` build type does (`build.gradle.kts:112`).

**Interfaces:**
- Consumes: the `GattPort` interface (`ble/GattPort.kt`) and `TreddyBleProtocol` encoders.
- Produces: `class FakeBoardGattPort(scope: CoroutineScope) : GattPort`. It answers a STATE_NOTIFY frame at 1 Hz; accepts ProgBegin, ProgChunk and ProgCommit, Stop, Pause, Resume, SetSpeed and Heartbeat; and moves through intervals on its own clock. The belt speed it reports follows the commanded speed. No radio, and no Android BLE classes.

- [ ] **Step 1:** Write the tests: start a 2-interval program, and frames show `RUNNING` then `cur_iv == 1`; Stop gives speed 0 and not running; with no heartbeat for 4 s the fake safety-pauses, as the board does.
- [ ] **Step 2:** Run them. Expected: fail, because the class doesn't exist.
- [ ] **Step 3:** Implement. Add a release-build check: a unit test or a Gradle check that `FakeBoardGattPort` is absent from the release classes. This is the codex review focus.
- [ ] **Step 4:** Run `python3 scripts/android_local.py test` on the warm emulator (docs workflow, display :98). Expected: the UI flows that ran against the mock server pass against the fake board.
- [ ] **Step 5:** Commit.

### Task 4: Delete the HTTP path

**Files:**
- Modify:
  - `di/AppModule.kt`: bind `BleTreadmillApi` as `TreadmillApi`. Delete `RoutingTreadmillApi`, the unnamed OkHttpClient, `trustAllTls`, `DynamicBaseUrlInterceptor`, the Retrofit proxy (`:139`) and `withinDeviceSocketBudget`.
  - `data/remote/TreadmillApi.kt`: drop the methods `BleTreadmillApi` only stubs (`chat`, `chatVoice`, `extractIntent`, `tts`, `tool` and its lanes, `voicePrompt`, `config`, `pingBanner`, `emulate`/`proxy` if unused) and the Retrofit annotations. It becomes a plain interface.
  - `ui/viewmodel/TreadmillViewModel.kt:629-681`: remove `useWifi` and the `/ws` gate.
  - `VoiceViewModel.kt:1422` and `:1503`: use the preference key path directly.
  - `FunctionBridge.kt:148-150`: always use `directExecutor`.
  - `ble/SmartGattPort.kt`: remove `MODE_WIFI_LEGACY` and its branches.
  - `data/preferences/ServerPreferences.kt`: read path at `:95`, allow-list at `:192`; drop `server_url`.
  - `ui/components/SettingsSheet.kt:771`: remove the Wi-Fi button.
  - `torture/TortureRunner.kt:189`, `MainActivity.kt:214`, `discovery/BleTreadmillBeacon.kt:152` (DHCP recovery).
- Delete:
  - `data/remote/TreadmillWebSocket.kt`
  - `discovery/TreadmillDiscovery.kt` and `DiscoveryUrl.kt`
  - `data/BackgroundAdviceClient.kt`
  - `CoachChat` if `/api/chat` was its only route
  - tests: `StopLaneTest`, `DeviceSocketBudgetTest`, `TrustAllTlsTest`, `DiscoveryUrlTest`, `TreadmillForegroundLifecycleTest`, `CoachChatTest`, `BackgroundAdviceClientTest`
  - trim the `wifi_legacy` assertions in `BleSafetyDiagnosticRunnerTest:571-579`, `BleTreadmillBeaconTest:248`, `TortureRunnerTest:93` and the `treadmillServer` in `DirectGeminiCoachTest:35`
- Modify: `build.gradle.kts`. Remove Retrofit, its converter and MockWebServer (`:220`) once nothing imports them. Keep OkHttp, which Gemini and the bridge use.

- [ ] **Step 1:** Write the tests:
  - `ServerPreferencesTest`: a stored `transport_mode = "wifi_legacy"`, or any unknown value, reads as `"ble_auto"` (Review focus 1).
  - `TortureRunnerTest`: a saved mode of `"wifi_legacy"` restores `"ble_auto"` (Review focus 4).
  - `VoiceViewModel` key resolution with no `TreadmillApi.config()` (Review focus 5).
- [ ] **Step 2:** Run them. Expected: the preference and torture tests fail. The voice test may pass already; note it.
- [ ] **Step 3:** Delete and rewire as listed, letting the compiler find the rest. Grep for `retrofit`, `HttpURLConnection`, `/api/`, `serverUrl` and `wifi_legacy` under `kotlin/app/src`. Expected: no hits except Gemini URLs in `GeminiConfigResolver`.
- [ ] **Step 4:** Run `./gradlew :app:testDebugUnitTest :app:assembleDebug :app:assembleRelease`. Expected: green. Record the test count before and after.
- [ ] **Step 5:** agy review of the deletion diff. The concern: nothing BLE-mode uses was removed, and the Stop path is unchanged.
- [ ] **Step 6:** Commit.

### Task 5: Docs, tablet check and screenshots

**Files:**
- Modify:
  - project `CLAUDE.md` (remove `wifi_legacy` and the emulator rule)
  - memory `emulator-ble-bridge-hazard` (delete or rewrite: the emulator now uses the fake board)
  - `docs/screenshots/` Settings capture, if Settings changed

- [ ] **Step 1:** Check the belt is idle, install on the tablet, and run the torture Quick suite (no belt). Then run the Belt suite with the owner's "belt is clear". Expected: PASS.
- [ ] **Step 2:** Recapture the Settings screenshot on the tablet if the transport row changed.
- [ ] **Step 3:** Commit.
