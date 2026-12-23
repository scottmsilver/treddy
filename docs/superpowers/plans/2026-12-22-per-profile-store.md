# Per-Profile Tablet Store Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Each person on the tablet has their own runs, history and workouts, and every finished run lands with the person who walked it.

**Architecture:** `LocalTreadmillStore` keeps its public API but reads and writes one directory per profile. A one-time migration turns today's shared files into that layout, with `device.json` as the commit point. The engine tells the store when a session starts, ends or loses its link, and acknowledges a board run only after it is safely on disk.

**Tech Stack:** Kotlin, kotlinx.serialization, JUnit 4 on the JVM. No new dependencies, no network.

**Spec:** `docs/superpowers/specs/2026-12-20-cloud-sync-design.md` sections 7.2 to 7.5. Issue: `precor-9_3x-2laz`.

## Global Constraints

- Layout: `files/local_store/{device.json, profiles/<uuid>/{profile,workouts,history,runs}.json, profiles/<uuid>/avatar.jpg, guest/}`; `store_version = 2`.
- Profile ids are UUIDv4. Existing run ids are kept. New run ids are UUIDv5 of `board_id/run_seq/elapsed_s/distance_mm/calories_tenths/end_reason/program_crc16`. History ids are UUIDv5 of `profile_id`, fingerprint and program name.
- Old runs and history go to profile `"1"` if it exists, else the active profile. Saved workouts are copied to every profile with fresh ids.
- Backup is `local_store.v1-backup/`, deleted on the first successful start more than 30 days later.
- Refusal text while a workout is active: `workout active`.
- Guest defaults: 154 lb, no vest. No profile is ever invented.
- `MAX_HISTORY` (50) and `MAX_RUNS` (200) are removed.
- Sync stamps, `hlc`, `household.json`, `prefs.json` and `sync.json` are phase 1 or later. A missing stamp will mean `t = 0`, so 7.4 step 6 needs no work here.
- All JSON stays tolerant of unknown, null and missing fields (`AppJson`).
- The real tablet's data never goes in the repo. Fixtures are invented.
- No commit, push or tablet install without the owner's OK.

**Deliberate change from the spec (7.5):** switching is refused only while the board is connected and the session is live. With the link down, the stored owner still gets the run, so refusing would only strand people on the wrong profile.

## Review Focus

1. The belt stops and the person immediately picks another profile through "end workout": the switch waits for the run to be saved, then succeeds (Task 5).
2. The tablet is out of range mid-workout: another person can still switch, and the run still goes to the walker (Task 3).
3. A damaged v1 file: the readable files migrate, and the backup is kept forever, not 30 days (Task 2).
4. The disk is full during migration or a run save: nothing is lost, the board keeps the run, and the next attempt works (Tasks 2 and 4).
5. Deleting a profile now deletes that person's runs, which it did not before: the confirmation says so, and the walker can't be deleted mid-workout (Tasks 3 and 5).

---

### Task 1: Ids and files

**Files:**
- Create: `kotlin/app/src/main/java/com/precor/treadmill/data/local/StoreIds.kt`, `StoreFiles.kt`
- Test: `kotlin/app/src/test/java/com/precor/treadmill/data/local/StoreIdsTest.kt`, `StoreFilesTest.kt`

**Interfaces:**
- Produces: `object StoreIds { fun uuid5(ns: UUID, name: String): String; fun programFingerprint(p: Program): String; fun historyId(profileId: String, p: Program): String; fun runId(boardId: String, key: BoardRunKey): String; fun isUuid(s: String): Boolean }`
- Produces: `data class BoardRunKey(val runSeq: Long, val elapsedSec: Long, val distanceMm: Long, val caloriesTenths: Long, val endReason: String, val programCrc16: Int)`
- Produces: `class StoreFiles(val json: Json)` with `inline fun <reified T> read(file: File): ReadResult<T>` (`Missing`, `Ok(value)`, `Corrupt`) and `inline fun <reified T> write(file: File, value: T)`, which writes `<name>.tmp`, fsyncs it, renames it, and throws on failure.

- [ ] **Step 1: Write failing tests**
  - `uuid5_matchesTheRfcVector`: DNS namespace `6ba7b810-9dad-11d1-80b4-00c04fd430c8` + `www.example.com` gives `2ed6657d-e927-568b-95e1-2665a8aea6a2`.
  - `runId_isStableAcrossReplays_andChangesWithEachField`
  - `historyId_differsByProfileAndName_butNotByIntervalNames`
  - `read_tellsMissingFromCorrupt`; `write_leavesTheOldFileWhenItFails` (target's parent is a regular file); `aTornTmpIsIgnored`.
- [ ] **Step 2: Run, expect unresolved references:** `cd kotlin && ./gradlew :app:testDebugUnitTest --tests '*StoreIdsTest' --tests '*StoreFilesTest'`
- [ ] **Step 3: Implement.** SHA-1 with version and variant bits for v5. Move `programFingerprint` out of the store unchanged.
- [ ] **Step 4: Run, expect PASS.**

### Task 2: Migration

**Files:**
- Create: `kotlin/app/src/main/java/com/precor/treadmill/data/local/StoreDocs.kt`, `StoreMigration.kt`
- Test: `kotlin/app/src/test/java/com/precor/treadmill/data/local/StoreMigrationTest.kt`; fixtures under `kotlin/app/src/test/resources/store-v1/<case>/`

**Interfaces:**
- Produces, in `StoreDocs.kt` (all `@Serializable internal`, snake_case on disk): `DeviceDoc(installId, storeVersion, activeProfileId: String?, guestMode, activeHistoryId: String?, activeWalkedSec, sessionOwnerProfileId: String?, lastBoardId: String?, migratedAt: String?, keepBackup: Boolean)`, `WorkoutsDoc(workouts)`, `HistoryDoc(history)`, `RunsDoc(runs)`; plain class `ProfileData(profile: Profile, workouts, history, runs)`; `const val GUEST_ID = "guest"`.
- Produces: `class StoreMigration(filesDir: File, files: StoreFiles, now: () -> Instant, newUuid: () -> String)` with `fun plan(): MigrationPlan?` (null when already v2), `fun commit(plan: MigrationPlan)` (throws on IO failure, safe to repeat), `fun cleanUp(device: DeviceDoc)`; `data class MigrationPlan(val device: DeviceDoc, val profiles: List<ProfileData>)`.

- [ ] **Step 1: Write fixtures and failing tests** with injected clock and ids, each comparing the whole v2 tree:
  - `oneProfile`, `threeProfiles_runsGoToProfile1_workoutsGoToAll`, `noProfile1_runsGoToTheActiveProfile`, `guestActive_staysGuest`, `tornTmpIsIgnored`, `freshInstall_hasNoProfiles`
  - `twoOldEntriesForOneProgram_becomeOne_keepingTheNewest`; `activeHistoryIdIsRemapped`; `avatarMovesWithItsProfile`
  - `crashBeforeDeviceJson_redoesTheMigration` (delete `device.json` after commit, restore v1 from backup, rerun: same runs, no duplicates, no leftover profile directories)
  - `corruptHistory_migratesTheRest_andKeepsTheBackupForever`
  - `backupIsDeletedAfter30Days_notBefore`
- [ ] **Step 2: Run, expect FAIL:** `./gradlew :app:testDebugUnitTest --tests '*StoreMigrationTest'`
- [ ] **Step 3: Implement.** Commit order: backup (written to a temporary name, then renamed; never overwritten once complete), clear any partial `profiles/`, write the profiles, write `device.json`, delete the v1 flat files. `cleanUp` removes v1 leftovers if a crash hit after the commit.
- [ ] **Step 4: Run, expect PASS.**

### Task 3: Store on the per-profile layout

**Files:**
- Modify: `kotlin/app/src/main/java/com/precor/treadmill/data/local/LocalTreadmillStore.kt`, `ui/components/ProfileAvatar.kt:34-40`, `data/remote/models/ApiModels.kt:260,301` (`UserProfile.id` default becomes `""`; add `ConvertGuestRequest.intoProfileId: String? = null`, serial name `into_profile_id`)
- Test: `ble/LocalTreadmillStoreTest.kt` (update), create `data/local/PerProfileStoreTest.kt`, update `ui/components/AvatarFileTest.kt`

**Interfaces:**
- Consumes: Tasks 1 and 2.
- Produces: `noteSessionStarted()`, `noteSessionIdle()`, `noteLinkLost()`, `val sessionLive: StateFlow<Boolean>`, `const val WORKOUT_ACTIVE = "workout active"`, `boardId(portBoardId: String?): String` (port's id, else the last one seen, else `installId`), and `recordCompletedRun(...): Boolean`, true only when the run is durably stored.

- [ ] **Step 1: Write failing tests**
  - `eachProfileSeesOnlyItsOwnRunsHistoryAndWorkouts`; `guestStartsEmptyEachTime`; `reenteringGuestWhileGuestKeepsItsRuns`
  - `runGoesToWhoeverStartedTheSession_evenAfterARestartAndASwitch`
  - `switchingIsRefusedWhileLive` for `selectProfile` and `startGuest`; `switchingIsAllowedWithTheLinkDown_andTheRunStillGoesToTheWalker`; `cannotDeleteTheWalkerMidWorkout`
  - `ownerClearsWhenTheRunIsStored_orTheBoardIsIdle`
  - `replayedRunIsStoredOnce`; `failedRunWriteReturnsFalse_andTheRetryStoresIt`
  - `noProfiles_staysEmpty_andUserIsGuestDefaults`
  - `convertGuest_toNewProfile_movesRuns`; `convertGuest_intoExisting_mergesWithoutDuplicates_andRekeysHistory`
  - `moreThan200RunsAnd50HistoryEntriesAreKept`
  - `failedMigrationKeepsDataInMemory_refusesDurableWrites_thenCommitsOnTheNextWrite`
  - `at5000RunsAnd2000Entries_aWriteAndAHistoryReadEachStayUnder100ms` (warm up, then take the median of 5)
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Every write first commits a pending migration. `getHistory` builds its last-run and workout lookups once per call. Board backup import goes to the profile the migration chose, or the active one afterwards; with no profile, the import file stays in place.
- [ ] **Step 4: Run both store test classes and `AvatarFileTest`, expect PASS.**

### Task 4: Engine

**Files:**
- Modify: `kotlin/app/src/main/java/com/precor/treadmill/ble/BleTreadmillEngine.kt` (`init`, `handleStateNotify`, `pullAndAckLastRun`), `GattPort.kt`, `AndroidBleGattPort.kt`, `SmartGattPort.kt`
- Test: create `kotlin/app/src/test/java/com/precor/treadmill/ble/RunAttributionTest.kt`

**Interfaces:**
- Consumes: Task 3's store methods, `StoreIds.runId`.
- Produces: `GattPort.boardId: String?` (default null; the BLE address on direct Bluetooth; delegated by `SmartGattPort`).

- [ ] **Step 1: Write failing tests** with a fake port:
  - `ackIsSentOnlyAfterTheRunIsStored`; `noAckWhenTheWriteFails_andTheNextFrameRetries`
  - `theWalkerGetsTheRun_whenSomeoneElseIsActiveAtReconnect`
  - `aRunPendingAtIdleKeepsTheOwner`; `idleWithNothingPendingClearsIt`
  - `tortureRunsAreAckedButNotStored_andReleaseTheOwner`
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Call the store only when session state changes, not on every frame, and never let a store failure escape into frame handling or keep-alives.
- [ ] **Step 4: Run `--tests 'com.precor.treadmill.ble.*'`, expect PASS.**

### Task 5: Screens

**Files:**
- Modify: `ui/viewmodel/TreadmillViewModel.kt` (`stopAndReset`, `selectProfile`, `startGuest`, `convertGuest`), `ui/screens/profiles/ProfilePickerScreen.kt:120-131`, `ui/components/SettingsSheet.kt` (delete confirmation, guest row), `ble/BleTreadmillApi.kt`
- Test: extend `ui/screens/profiles` tests; create `ble/ProfileSwitchTest.kt`

**Interfaces:**
- Consumes: `WORKOUT_ACTIVE`, `sessionLive`, `ConvertGuestRequest.intoProfileId`.
- Produces: `TreadmillApi.awaitSessionEnd(timeoutMs: Long = 5_000): Boolean`.

- [ ] **Step 1: Write failing tests:** `workoutActiveRefusalAsksToEndTheWorkout`; `afterEndingTheWorkout_theSwitchWaitsForTheRunThenSucceeds`; `switchingProfileSendsTheNewWeight_andGuestSendsGuestDefaults`; `historyAndWorkoutsRefreshAfterASwitch`.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Delete confirmation copy: `Delete <name>? This also deletes their runs and workouts from this tablet.` Guest row in Settings: `Keep these runs`, then a list of people plus `New person`. With no profiles the app opens on the picker.
- [ ] **Step 4: Run, expect PASS.**

### Task 6: Prove it and document it

- [ ] **Step 1:** `make app-test`, expect all green.
- [ ] **Step 2:** Migrate a scratch copy of the owner's real tablet store in a throwaway test outside the repo. Expect Scott 59 runs and 28 history entries, Joy 0 and 0, and every run field unchanged.
- [ ] **Step 3:** On the emulator (`scripts/android_local.py`, fake board): install over a v1 store, walk as one person, switch, walk as another, and check each person's history. Take screenshots.
- [ ] **Step 4:** Update `CLAUDE.md` (the App bullet) and mark phase 0 in the design, including the link-down change above.
- [ ] **Step 5:** codex review of the diff, aimed at data loss in `StoreMigration.commit`, the ack order, and the owner's life cycle. Fix or answer each finding.
- [ ] **Step 6:** Ask the owner before committing, pushing, and installing on the tablet. Take a fresh tablet backup just before installing.
