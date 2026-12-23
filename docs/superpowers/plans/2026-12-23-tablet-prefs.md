# Per-Person Settings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Each person on the tablet has their own background, trail and voice settings, and lists on screen update by themselves when something changes.

**Architecture:** Six settings move from the tablet-wide `ServerPreferences` into a `prefs.json` beside each person's runs. `LocalTreadmillStore` publishes the current person's settings and a change counter; screens follow both. No network.

**Tech Stack:** Kotlin, kotlinx.serialization, coroutines, Compose, JUnit 4. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-20-cloud-sync-design.md` phase 1, sections 8.5 to 8.7.

## What changes for people

- Background photo, trail thickness, smart-aleck coach, voice on/off, wake-word sensitivity and hands-free commands belong to the person. Switching person switches them.
- New people and guests start with the app's standard settings. A guest's settings go when the guest does, or stay with them if they become a person.
- The Gemini key, Bluetooth link and microphone permission stay with the tablet.
- A run that finishes while the lobby is showing appears there without leaving and coming back.
- Photos are shrunk when added, and phone photos no longer come out sideways.

## Changes from the spec

1. **Edit stamps, tombstones, the clock and the merge move from phase 1 to phase 4.** They settle which of two copies is newer. Until phase 4 every person exists on one tablet, so there is never a second copy, and data without a stamp already means "older than any stamped edit". Built with phase 4, the tablet and server merges are written and tested together.
2. **No settings are carried over.** The spec seeds the first `prefs.json` from the old tablet-wide settings. The only tablet in use has never changed any of the six (checked 2026-12-23), so there is nothing to carry. The old stored keys are ignored.
3. **One change counter instead of typed change events.** `StateFlow<Int>` can't lose or queue up events, and reloading a list costs a few milliseconds. Phase 3's upload queue can follow the same counter.
4. **Photos already on the tablet are left alone** until phase 4 uploads them.

## Global Constraints

- File: `files/local_store/profiles/<uuid>/prefs.json` and `files/local_store/guest/prefs.json`.
- JSON names, exactly: `background_image`, `trail_thickness`, `smartass_mode`, `voice_input_enabled`, `wake_word_sensitivity`, `hands_free_workout_commands`.
- Standard settings: `ridge`, `TrailThicknessPreset.DEFAULT.key`, `false`, `true`, `WakeWordSensitivity.DEFAULT.key`, `false`, as today.
- Unknown, null, missing or damaged values read as the standard setting; a damaged file is kept beside its replacement, as the store does for every file.
- A setting that can't be saved still applies, and is saved with the next change.
- Nothing here touches belt commands, the engine or the firmware.
- No commit, push or tablet install without the owner's OK.

## Review Focus

1. Switching to someone with voice off stops the microphone at once; switching to someone with it on starts it only if the tablet has permission (Task 2).
2. Lists that were loading when the person changed must not show, or cache, one person's data under another's name (Task 3).
3. A guest who becomes a new person keeps their settings; one who joins an existing person takes on that person's (Task 1).
4. The app restarts: the settings of whoever is active are there before voice starts, with no moment on the defaults (Tasks 1 and 2).
5. A photo that isn't an image, or is huge: refused with a message, and the old photo stays (Task 4).

---

### Task 1: Settings in the store

**Files:**
- Create: `kotlin/app/src/main/java/com/precor/treadmill/data/local/PersonPrefs.kt`
- Modify: `data/local/StoreDocs.kt` (`ProfileData.prefs`, `StorePaths.prefs`), `data/local/LocalTreadmillStore.kt`
- Test: `kotlin/app/src/test/java/com/precor/treadmill/data/local/PersonPrefsTest.kt`

**Interfaces:**
- Produces: `@Serializable data class PersonPrefs(val backgroundImage: String, val trailThickness: String, val smartassMode: Boolean, val voiceInputEnabled: Boolean, val wakeWordSensitivity: String, val handsFreeWorkoutCommands: Boolean)`, every field with its standard default and `@SerialName`
- Produces: `LocalTreadmillStore.prefs: StateFlow<PersonPrefs>` and `fun updatePrefs(change: (PersonPrefs) -> PersonPrefs)`

- [ ] **Step 1: Write failing tests**
  - `eachPersonHasTheirOwn_andSwitchingSwitchesThem`: A sets `voiceInputEnabled = false`, B still reads `true`, selecting A again reads `false`.
  - `theySurviveARestart_andAreRightFromTheFirstRead`: a new store on the same folder has `prefs.value.voiceInputEnabled == false` immediately.
  - `aNewGuestStartsWithTheStandardOnes`
  - `aGuestWhoBecomesAPersonKeepsTheirs`; `aGuestWhoJoinsSomeoneTakesTheirs`
  - `namesOnDiskAreTheOnesInTheSpec`: the file's keys equal the six above.
  - `oddFilesReadAsStandard`: `null` values, an unknown field and a torn file.
  - `aFailedSaveStillApplies`: `prefs.json` is a folder; `prefs.value` has the change and nothing throws.
- [ ] **Step 2: Run, expect unresolved references:** `cd kotlin && ./gradlew :app:testDebugUnitTest --tests '*PersonPrefsTest'`
- [ ] **Step 3: Implement.** `prefs` is part of `ProfileData`. Publish once, as the store's lock is released, so a half-finished switch is never seen.
- [ ] **Step 4: Run with `--tests '*data.local*'`, expect PASS.**

### Task 2: Everything reads the person's settings

**Files:**
- Modify: `ServerPreferences.kt` (delete the six keys, flows and setters), `MainActivity.kt`, `AppNavigation.kt`, `SettingsSheet.kt`, `PhotoBackdrop.kt`, `RunningScreen.kt`, `RidgelineHud.kt`, `TreadmillViewModel.kt`, `VoiceViewModel.kt`, `AppModule.kt`
- Test: `VoiceInputSettingsGuardTest.kt`, `WakeWordLifecycleGuardTest.kt` and `VoiceInputPolicyTest.kt` where they name the old source; `androidTest` `PersonPrefsScreenTest.kt`

**Interfaces:**
- Consumes: `LocalTreadmillStore.prefs`, `updatePrefs` (Task 1)

- [ ] **Step 1: Write failing tests**
  - JVM `serverPreferencesHoldsNothingPersonal`: the six names are absent from `ServerPreferences.kt`.
  - Emulator `switchingPersonChangesTheBackgroundAndVoiceSwitch`: set both as A, switch to B, open Settings, expect the standard ones; switch back, expect A's.
- [ ] **Step 2: Run the JVM test, expect FAIL.**
- [ ] **Step 3: Implement.** The settings sheet follows `prefs` while open, including the coach switch it now reads only once. `voiceInputPreference` no longer starts out unknown, so its loading states go.
- [ ] **Step 4: Run all JVM tests, expect PASS:** `./gradlew :app:testDebugUnitTest`

### Task 3: Screens follow changes

**Files:**
- Modify: `LocalTreadmillStore.kt`, `TreadmillApi.kt`, `BleTreadmillApi.kt`, `TreadmillViewModel.kt`, `ProgramBrowser.kt`, `HistoryList.kt`
- Test: `StoreRevisionTest.kt`, `androidTest` `LobbyRefreshTest.kt`

**Interfaces:**
- Produces: `LocalTreadmillStore.revision: StateFlow<Int>` and `TreadmillApi.revision: StateFlow<Int>` (constant by default, so test fakes need no change)

- [ ] **Step 1: Write failing tests**
  - `everyChangePeopleCanSeeMovesTheRevision`: saving, renaming, deleting and using a workout, a program loaded, a run recorded, a person added, edited, picked and deleted, guest start and conversion, and photos.
  - `readsAndRefusedChangesDoNot`
  - Emulator `aRunStoredWhileTheLobbyShowsAppearsThere`
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** The view model reloads the people and the active person on each change, and the lists reload themselves. Delete the hand-written refreshes this replaces (`workoutListKey`, `historyListKey`, `refreshKey`, `onWorkoutSaved`, and the `fetchProfiles`/`fetchActiveProfile` calls after each edit). Drop a loaded list if the person changed while it loaded.
- [ ] **Step 4: Run all JVM tests, expect PASS.**

### Task 4: Photos

**Files:**
- Create: `kotlin/app/src/main/java/com/precor/treadmill/ui/components/AvatarImage.kt`
- Modify: `SettingsSheet.kt` (both photo launchers)
- Test: `androidTest` `AvatarImageTest.kt`

**Interfaces:**
- Produces: `fun shrinkAvatar(bytes: ByteArray): ByteArray`: a JPEG at quality 85, at most 512 px on its longer side, upright, with no EXIF; throws `IOException` if it isn't an image

- [ ] **Step 1: Write failing emulator tests:** `aLargePhotoIsShrunk` (3000×2000 becomes 512×341), `aSidewaysPhoneShotIsUpright` (EXIF orientation 6 swaps the sides), `locationIsRemoved`, `aSmallOneIsNotEnlarged`, `aTextFileIsRefused`.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** with `ImageDecoder` (the app needs API 28 already), which applies the EXIF rotation itself. Decode off the main thread, at the target size, so a huge photo never fills memory.
- [ ] **Step 4: Run, expect PASS.**

### Task 5: Check and deliver

- [ ] **Step 1:** Emulator, with the `uiTest` build only: `python3 scripts/android_local.py test`. Screenshots of two people with different backgrounds, for the owner.
- [ ] **Step 2:** Review by agy, given the diff and the Review Focus. Fix what it finds, each fix test-first.
- [ ] **Step 3:** Update `CLAUDE.md` (App) and the spec: phase table, 8.4 to 8.6.
- [ ] **Step 4:** With the owner's OK: commit, push, back up the tablet's data, install, compare the data, and put back whatever app was in front. The belt never moves.

**Then phase 3:** households, adding a treadmill with a QR code, and runs online.
