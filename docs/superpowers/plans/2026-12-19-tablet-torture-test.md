# Tablet Torture Test Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A debug-only torture test inside the Android app that drives the real link code against the real board (belt-still, belt, 45-min empty-belt soak, guided walk-away), times every keep-alive, compares with the board's log, and saves a JSON report.

**Architecture:** A `torture/` package. Steps talk to the hardware only through a `TortureLink` interface (real impl wraps `BleTreadmillEngine`, `SmartGattPort`, `ServerPreferences`), so the runner, belt guard and steps are unit-tested on fakes. Existing `BleSafetyDiagnosticRunner` suites are reused as steps (stop timing, preemption, belt start/pause/E-stop) rather than rewritten. UI is a new Debug Console tab plus an app-wide strip while a run is live; adb starts it through a debuggable-only `MainActivity` action.

**Tech Stack:** Kotlin, coroutines/Flow, Compose, Koin, kotlinx.serialization, JUnit4 (JVM unit tests).

**Spec:** `docs/superpowers/specs/2026-12-19-tablet-torture-test-design.md`

## Global Constraints

- Debuggable builds only: every entry point checks `ApplicationInfo.FLAG_DEBUGGABLE`.
- The belt never moves without the on-screen "belt is clear" tap in that run, even when started by adb.
- Belt cap 2.0 mph hard, 1.5 mph default; incline 0.
- Every belt step ends with Stop → (no 0 within 2 s) EmergencyStop → wait for a board frame not RUNNING with speed 0.
- A step needing an unavailable link is SKIPPED; the suite verdict is then INCOMPLETE, never PASS. No retries to make a step pass.
- Transport mode saved at start and restored at the end; restored on next launch if the app died.
- No history/profile/saved-workout edits. No new dependencies. No hard-coded URLs.
- Keep-alive gap bound 2 000 ms (`KeepAliveWatch.GAP_MS`); board lease 4 000 ms; heartbeat 1 000 ms.
- Board counters: `LogResponse.safety["deadman_expiries"]`; peer lines contain `ble: peripheral peer connected` and `expiring app deadman`.

## Review Focus

1. Run cancelled mid-belt-step (Stop button, backgrounding, exception) → belt guard still stops and confirms 0. (Task 3 tests.)
2. Board never reports 0 after Stop → guard escalates to EmergencyStop, keeps stopping, step FAILS loudly, run ends. (Task 3.)
3. App killed mid-run → next launch restores the saved transport mode. (Task 2 test on `ModeRestore`.)
4. Link not available (Pi off / out of range) → SKIPPED + INCOMPLETE, not a hang. Each wait has a bound. (Task 4 test.)
5. adb start of a belt suite with no tap → waits, never moves the belt; times out to "not confirmed". (Task 3 test.)

---

### Task 1: Engine and link hooks

**Files:**
- Modify: `kotlin/app/src/main/java/com/precor/treadmill/ble/BleTreadmillEngine.kt` (heartbeat loop ~726, frame decode ~546)
- Modify: `ble/GattPort.kt`, `ble/SmartGattPort.kt`, `ble/AndroidBleGattPort.kt`, `ble/BridgeGattPort.kt`
- Test: `kotlin/app/src/test/java/com/precor/treadmill/ble/TortureHooksTest.kt`

**Interfaces — Produces:**
- `data class KeepAliveSample(val sentAtMs: Long, val doneAtMs: Long, val link: String, val error: String?)`; `BleTreadmillEngine.keepAlives: SharedFlow<KeepAliveSample>` (extraBufferCapacity 256, emitted for every heartbeat write).
- `data class TimedFrame(val frame: TreddyBleProtocol.StateNotifyFrame, val atMs: Long)`; `BleTreadmillEngine.latestFrame(): TimedFrame?`.
- `GattPort.dropLinkForTest()` default no-op. Android: `gattRef.get()?.disconnect()` (real link-loss path). Bridge: `webSocket?.cancel()`. Smart: forwards to the active port.
- `SmartGattPort.autoTimingOverride: AutoTiming?` (`@Volatile var`, read by `runAuto`) and `startAutoOnBridgeForTest: Boolean` (when true, `selectAutoPort` picks the bridge once).

- [ ] Test `everyKeepAliveIsPublishedWithItsLink` (fake port; 3 beats → 3 samples, link label set, error carried on a failing write).
- [ ] Test `latestFrameCarriesItsArrivalTime`.
- [ ] Test `smartForwardsDropLinkToTheActivePort` and `autoStartsOnTheBridgeWhenAskedForATest` (extend `SmartGattPortTest` fakes).
- [ ] Run, see them fail; implement; run full `:app:testDebugUnitTest`; commit.

### Task 2: Report model, keep-alive stats, board log, mode restore

**Files:** Create `torture/TortureModel.kt`, `torture/KeepAliveStats.kt`, `torture/BoardLog.kt`, `torture/ModeRestore.kt`; modify `data/preferences/ServerPreferences.kt` (one key `torture_saved_mode`). Tests: `test/.../torture/KeepAliveStatsTest.kt`, `BoardLogTest.kt`, `ModeRestoreTest.kt`.

**Interfaces — Produces:**
- `enum class StepState { PENDING, RUNNING, PASS, FAIL, SKIP }`; `enum class Verdict { PASS, FAIL, INCOMPLETE }`
- `@Serializable data class StepResult(val id: String, val name: String, val state: StepState, val summary: String, val numbers: Map<String, Double> = emptyMap(), val startedMs: Long = 0, val endedMs: Long = 0)`
- `@Serializable data class TortureReport(val suite: String, val build: String, val startedAt: String, val endedAt: String, val verdict: Verdict, val steps: List<StepResult>, val keepAlive: KeepAliveSummary, val board: BoardSummary, val flightLines: List<Int>)`
- `class KeepAliveStats { fun add(s: KeepAliveSample); fun markFault(fromMs: Long, toMs: Long); fun summary(): KeepAliveSummary }` — `KeepAliveSummary(count, failures, p50Ms, p95Ms, maxMs, gaps: List<Gap>, gapsOutsideFaults: Int)`; a gap = time between consecutive successful acks ≥ 2 000 ms; "outside faults" = gap not overlapping any marked fault window (+5 s after).
- `object BoardLog { fun deadmanExpiries(log: LogResponse): Int?; fun peerEvents(log: LogResponse): List<String> }`; `BoardSummary(expiriesAtStart, expiriesAtEnd, peerEvents)`.
- `class ModeRestore(prefs) { suspend fun save(current: String); suspend fun restoreIfPending(): String? }`.
- `fun verdictOf(steps: List<StepResult>): Verdict` — any FAIL → FAIL; else any SKIP → INCOMPLETE; else PASS.

- [ ] Tests: gap detection (acks at 0,1,2,5 s → one 3 s gap), fault exclusion, failures not counted as acks; `deadman_expiries` parse incl. missing → null; verdict table; ModeRestore save→restore→cleared, restore with nothing saved → null.
- [ ] RED, implement, GREEN, commit.

### Task 3: TortureLink and BeltGuard

**Files:** Create `torture/TortureLink.kt`, `torture/BeltGuard.kt`. Test: `test/.../torture/BeltGuardTest.kt` with `FakeTortureLink`.

**Interfaces — Produces:**
```kotlin
interface TortureLink {
    val connected: StateFlow<Boolean>
    val activeTransport: StateFlow<String>
    val keepAlives: SharedFlow<KeepAliveSample>
    fun latestFrame(): TimedFrame?
    suspend fun mode(): String
    suspend fun setMode(mode: String)
    fun dropLink()
    suspend fun quickStart(mph: Double, minutes: Int)
    suspend fun stop()
    suspend fun emergencyStop()
    suspend fun fetchLog(lines: Int): LogResponse
    fun setAutoTiming(t: SmartGattPort.AutoTiming?)
    fun startAutoOnBridge(on: Boolean)
}
class EngineTortureLink(engine, smart: SmartGattPort, prefs: ServerPreferences, profileMetrics: suspend () -> Pair<Int, Int>) : TortureLink
class BeltGuard(link: TortureLink, clockMs: () -> Long, val capMph: Double = 2.0) {
    fun confirmClear()                       // the on-screen tap
    suspend fun awaitConfirm(timeoutMs: Long): Boolean
    suspend fun <T> use(mph: Double, block: suspend () -> T): T  // throws BeltRefused
    suspend fun stopAndConfirm(): Boolean    // Stop → EStop after 2 s → wait frame !RUNNING && speeds<=0, 10 s
}
```
- `use` refuses (BeltRefused) unless confirmed, fresh frame (≤ 3 s) shows idle, `mph <= capMph`. `finally` (NonCancellable) calls `stopAndConfirm()`.

- [ ] Tests: refuses without tap; refuses when moving; refuses mph 2.1; stops on normal end, on exception, on cancellation; escalates to EmergencyStop when no 0 frame within 2 s; `awaitConfirm` times out false without tap.
- [ ] RED, implement, GREEN, commit.

### Task 4: Runner and belt-still steps

**Files:** Create `torture/TortureRunner.kt`, `torture/QuickSteps.kt`, `torture/Load.kt`. Test: `test/.../torture/TortureRunnerTest.kt`.

**Interfaces:**
- `fun interface TortureStep { suspend fun run(ctx: StepContext): StepResult }` with `id`, `name`, `needsBelt` passed at registration: `data class StepDef(val id: String, val name: String, val needsBelt: Boolean, val step: TortureStep)`.
- `class StepContext(val link: TortureLink, val belt: BeltGuard, val ka: KeepAliveStats, val clockMs: () -> Long, val safety: BleSafetyDiagnosticRunner?, val log: (String) -> Unit, val ask: suspend (String) -> Unit)` (`ask` shows a guided prompt and waits for "Done").
- `class TortureRunner(...) { val state: StateFlow<RunState>; suspend fun run(suite: Suite, mph: Double, soakMin: Int): TortureReport; fun cancel() }`; `enum class Suite { QUICK, BELT, SOAK, WALKAWAY }`; `RunState(suite, running, steps: List<StepResult>, current: String, gapsSoFar: Int, awaitingConfirm: Boolean, prompt: String?)`.
- Runner: saves mode (ModeRestore), collects `keepAlives` into `KeepAliveStats` for the whole run, pulls board log at start/end, runs steps in order (a failed belt-still step does not stop later ones; a failed belt step ends belt steps), restores mode, writes report via `ReportWriter` (Task 6).
- `waitLink(link, label, timeoutMs = 15_000)`: connected && activeTransport == label within bound, else SKIP.
- Steps: Q1 baseline; Q2 = `safety.runNoBeltSuite()` on Direct then Bridge (map its checks into numbers: p50/p95/max); Q3 churn 10× per link (`dropLink` → reconnected + fresh frame, bound 15 s each; numbers: max reconnect ms); Q4 20 random flips 0–3 s apart (seeded `Random(19)`), each must settle within 15 s; Q5 keep-alives 2 min each idle / `Load.cpu()` + `Load.flood(link)` — pass: no gap outside faults and `deadman_expiries` unchanged.
- `object Load { fun cpu(scope, threads = availableProcessors): Job; fun flood(scope, link): Job }` (flood = repeated `fetchLog(20)`).

- [ ] Tests: order and verdict; SKIP when link never comes up → INCOMPLETE, bounded; mode restored after run and after cancel; belt step failure stops remaining belt steps but run still restores mode.
- [ ] RED, implement, GREEN, commit.

### Task 5: Belt steps, soak, walk-away

**Files:** Create `torture/BeltSteps.kt`, `torture/SoakSteps.kt`. Test: `test/.../torture/BeltStepsTest.kt` (fake link that simulates belt speed and board stop on drop).

- B1 = `safety.runBeltSafetySuite(confirmedBeltClear = true)` inside `belt.use` (it already covers start, pause, double pause, E-stop timings).
- B2 per link (Direct, Bridge): `belt.use { quickStart(mph, 10); wait speed ≥ mph-0.1 (20 s); dropLink(); measure ms to frame speed 0 (bound 4 000 + 1 500); wait reconnect (15 s) }`.
- B3: `startAutoOnBridge(true)`, `setAutoTiming(AutoTiming(recheckMs = 3_000))`, mode Auto; belt.use { quickStart; run 30 s; pass if activeTransport stayed bridge }; then stop and expect a move to direct within 15 s (Auto switches when idle). Reset overrides in finally.
- Soak(min): belt.use for the whole soak; every 5 min a fault in turn: flood 30 s, cpu 60 s, dropLink (then quickStart again — covered by the run's tap), forced mode flip (Direct↔Bridge). Each fault window passed to `ka.markFault`. Board log every 5 min. Pass per spec.
- Walk-away: `ask("Carry the tablet out of range, then tap Done")` → expect activeTransport bridge within 90 s with smart_select/fallback; `ask("Bring it back, then tap Done")` → direct within 90 s.

- [ ] Tests: B2 passes when fake board stops within bound and fails when it doesn't; soak marks fault windows and keeps a gap during a fault from failing; belt always stopped after each.
- [ ] RED, implement, GREEN, commit.

### Task 6: Report writer, UI, adb entry

**Files:** Create `torture/ReportWriter.kt`, `ui/screens/debug/TorturePanel.kt`, `ui/components/TortureStrip.kt`; modify `ui/screens/debug/DebugScreen.kt` (new `DebugTab.TORTURE`), `MainActivity.kt` (`ACTION_TORTURE`, keep-screen-on while running, `onStop` → `runner.cancel()`, launch-time `ModeRestore.restoreIfPending()`), app root (strip overlay), `di/AppModule.kt` (singletons: `EngineTortureLink`, `BeltGuard`, `TortureRunner`).

- ReportWriter: `files/torture/<yyyyMMdd-HHmmss>-<suite>.json` (kotlinx.serialization, pretty).
- Panel: suite buttons (Quick / Belt / Soak [min field, default 45] / Walk-away), mph field (default 1.5, max 2.0), "Belt is clear" button shown when `awaitingConfirm`, prompt + "Done" when `prompt != null`, live step list (state icon, name, summary), big Stop, verdict + report path.
- Strip: shown app-wide while `running`: current step, gaps so far, Stop.
- adb: `am start -n com.precor.treadmill/.MainActivity -a com.precor.treadmill.TORTURE --es suite quick|belt|soak|walkaway [--ei soak_min N] [--ef mph X]` → navigates to the Torture tab and starts; belt suites wait for the tap (awaitConfirm 10 min).

- [ ] Build `:app:assembleDebug`, full unit suite green; install on tablet; commit.

### Task 7: Run it on the tablet

- [ ] Quick suite (belt still) via adb; pull report; fix real failures (bugs, not bounds) with tests.
- [ ] Set the latency/reconnect bounds from the first run's numbers into code; commit.
- [ ] Belt suite: owner at the treadmill taps "belt is clear".
- [ ] Soak 10 min, then 45 min, empty belt, owner nearby.
- [ ] Walk-away with the owner.
- [ ] Review (agy: UI and ordinary code; codex: belt guard and link hooks), fix, commit, push with OK.
