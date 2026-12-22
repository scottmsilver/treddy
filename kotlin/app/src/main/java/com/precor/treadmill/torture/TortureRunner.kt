package com.precor.treadmill.torture

import com.precor.treadmill.ble.BleSafetyDiagnosticRunner
import com.precor.treadmill.ble.SafetySuiteUiState
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.data.remote.models.LogResponse
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.time.Instant

/** The app's own safety suites, run as torture steps. */
interface SafetySuites {
    suspend fun noBelt(): SafetySuiteUiState
    suspend fun belt(): SafetySuiteUiState
    /** Running now, started from the Debug Console's SAFETY tab. */
    fun busy(): Boolean
}

class DiagnosticSafetySuites(private val runner: BleSafetyDiagnosticRunner) : SafetySuites {
    override suspend fun noBelt() = runner.runNoBeltSuite()
    override suspend fun belt() = runner.runBeltSafetySuite(confirmedBeltClear = true)
    override fun busy() = runner.uiState.value.status == com.precor.treadmill.ble.SafetySuiteStatus.RUNNING
}

/** How long the end of a run waits for a link to read the board's final counts over. */
private const val END_LOG_WAIT_MS = 30_000L

data class StepOutcome(val state: StepState, val summary: String, val numbers: Map<String, Double> = emptyMap())

class StepDef(val id: String, val name: String, val needsBelt: Boolean, val run: suspend StepContext.() -> StepOutcome)

class StepContext(
    val link: TortureLink,
    val belt: BeltGuard,
    val ka: KeepAliveStats,
    val safety: SafetySuites?,
    val scope: CoroutineScope,
    val mph: Double,
    val soakMin: Int,
    val linkWaitMs: Long,
    private val onNote: (String) -> Unit,
    private val onAsk: suspend (String) -> Unit,
) {
    fun note(text: String) = onNote(text)

    /** Shows [text] with a Done button and waits for it. */
    suspend fun ask(text: String) = onAsk(text)

    /** Puts the app on [mode] and waits for a working link labelled [label]; false if it never comes. */
    suspend fun useLink(mode: String, label: String): Boolean {
        val t0 = link.nowMs()
        val before = link.mode()
        link.setMode(mode)
        // The app applies a new mode a moment later by dropping the old link: wait for that,
        // or the old link still looks like the new one.
        if (before != mode) withTimeoutOrNull(3_000L) { link.connected.first { !it } }
        val ok = waitLink(label)
        ka.markFault(t0, link.nowMs()) // changing link drops the old one on purpose
        return ok
    }

    suspend fun waitLink(label: String, ms: Long = linkWaitMs): Boolean = withTimeoutOrNull(ms) {
        while (!(link.connected.value && link.activeTransport.value == label && fresh())) delay(50L)
        true
    } ?: false

    /** A state report from the board in the last 3 s. */
    fun fresh(): Boolean = link.latestFrame()?.let { link.nowMs() - it.atMs <= 3_000L } == true

    suspend fun boardLog(): LogResponse? = runCatching { link.fetchLog(40) }.getOrNull()
}

data class RunState(
    val suite: Suite? = null,
    val running: Boolean = false,
    /** Stop was tapped; the run is stopping the belt and putting things back. */
    val stopping: Boolean = false,
    val mph: Double = BeltGuard.DEFAULT_MPH,
    val notes: List<String> = emptyList(),
    val steps: List<StepResult> = emptyList(),
    val current: String = "",
    val gapsSoFar: Int = 0,
    val prompt: String? = null,
    val verdict: Verdict? = null,
    val reportPath: String? = null,
)

/**
 * Runs one suite at a time over [link]: saves the owner's link mode and puts it back, keeps the
 * runs it makes out of history, times every keep-alive, reads the board's log before and after,
 * and moves the belt only through [belt].
 */
class TortureRunner(
    private val link: TortureLink,
    val belt: BeltGuard,
    private val modes: ModeRestore,
    private val safety: SafetySuites?,
    private val scope: CoroutineScope,
    private val build: String,
    private val writeReport: (TortureReport) -> String?,
    private val stepsFor: (Suite) -> List<StepDef> = ::defaultSteps,
    private val confirmWaitMs: Long = 10 * 60_000L,
    private val linkWaitMs: Long = 15_000L,
) {
    private val _state = MutableStateFlow(RunState())
    val state: StateFlow<RunState> = _state.asStateFlow()
    private val answered = MutableStateFlow(0)
    @Volatile private var job: Job? = null
    /** One run, or one recovery, at a time. */
    private val runLock = Mutex()

    /**
     * Starts [suite] unless a run (or its clean-up) is still going, the SAFETY tab's suite runs,
     * or [mph] is not a speed the belt guard allows. [soakMin] is held to 1..240.
     */
    fun start(suite: Suite, mph: Double = BeltGuard.DEFAULT_MPH, soakMin: Int = 45): Boolean {
        if (!mph.isFinite() || mph <= 0.0 || mph > belt.capMph) return false
        val minutes = soakMin.coerceIn(1, 240)
        synchronized(this) {
            if (job?.isCompleted == false) return false
            if (safety?.busy() == true) return false
            _state.value = RunState(suite = suite, running = true, current = "Starting", mph = mph)
            job = scope.launch {
                try {
                    runLock.withLock { run(suite, mph, minutes) }
                } finally {
                    _state.update { it.copy(running = false, stopping = false, prompt = null) }
                }
            }
            return true
        }
    }

    /** A run, or its clean-up, is still going. */
    fun isActive(): Boolean = job?.isCompleted == false

    /** Ends the run; the belt guard stops the belt on the way out. */
    fun cancel() {
        _state.update { if (it.running) it.copy(stopping = true) else it }
        job?.cancel()
    }

    /** The owner tapped Done on a guided prompt. */
    fun answer() { answered.update { it + 1 } }

    /** After the app died mid-run: put the owner's link mode back, once no run holds the lock. */
    fun recoverInterruptedRun(onRestored: (String) -> Unit = {}) {
        scope.launch {
            runLock.withLock { runCatching { modes.restoreIfPending() }.getOrNull()?.let(onRestored) }
        }
    }

    suspend fun run(suite: Suite, mph: Double, soakMin: Int): TortureReport {
        val steps = stepsFor(suite)
        val results = steps.map { StepResult(it.id, it.name, StepState.PENDING) }.toMutableList()
        val notes = java.util.Collections.synchronizedList(mutableListOf<String>())
        fun note(text: String) { notes += text; _state.update { it.copy(notes = notes.toList()) } }
        fun skipRest(summary: String) {
            for (i in results.indices) {
                if (results[i].state == StepState.PENDING || results[i].state == StepState.RUNNING) {
                    results[i] = results[i].copy(state = StepState.SKIP, summary = summary)
                }
            }
        }
        val ka = KeepAliveStats()
        val startedAt = Instant.now().toString()
        _state.update { RunState(suite = suite, running = true, steps = results.toList(), current = "Starting", mph = mph, stopping = it.stopping) }
        val kaJob = scope.launch { link.keepAlives.collect { ka.add(it); _state.update { s -> s.copy(gapsSoFar = ka.unexplainedGaps()) } } }
        val needsBelt = steps.any { it.needsBelt }
        var board = BoardSummary()
        var beltUsed = false
        var modeSaved = false
        var historyOff = false
        var stopFailed = false
        try {
            if (link.mode() == SmartGattPort.MODE_WIFI_LEGACY) {
                note("The app is in Wi-Fi mode: pick a Bluetooth mode and run again.")
                skipRest("Wi-Fi mode")
                return finish(suite, mph, startedAt, results, ka, board, notes)
            }
            notReady()?.let {
                note(it)
                skipRest("treadmill not free")
                return finish(suite, mph, startedAt, results, ka, board, notes)
            }
            if (needsBelt) {
                // The owner's own finished workout may still wait on the board to be saved: let
                // the app save it before test runs are kept out of history.
                if (!awaitNoPendingRun(10_000L)) {
                    note("A finished workout is still waiting to be saved to history: nothing was run.")
                    skipRest("a workout record is still being saved")
                    return finish(suite, mph, startedAt, results, ka, board, notes)
                }
                link.keepRunsOutOfHistory(true)
                historyOff = true
            }
            modes.save()
            modeSaved = true
            belt.reset()
            board = board.copy(expiriesAtStart = boardLogOrNull()?.let(BoardLog::deadmanExpiries))
            if (needsBelt) {
                _state.update { it.copy(current = "Waiting for \"belt is clear\"") }
                if (!belt.awaitConfirm(confirmWaitMs)) note("The belt was never confirmed clear: belt steps skipped.")
            }
            val ctx = StepContext(link, belt, ka, safety, scope, mph, soakMin, linkWaitMs,
                onNote = { note(it) },
                onAsk = { text ->
                    val before = answered.value
                    _state.update { it.copy(prompt = text) }
                    try { answered.first { it != before } } finally { _state.update { it.copy(prompt = null) } }
                })
            var beltBroken = false
            for ((i, step) in steps.withIndex()) {
                if (step.needsBelt && (beltBroken || !beltConfirmed())) {
                    results[i] = results[i].copy(state = StepState.SKIP, summary = if (beltBroken) "an earlier belt step failed" else "belt not confirmed clear")
                    publish(results, "")
                    continue
                }
                val t0 = link.nowMs()
                results[i] = results[i].copy(state = StepState.RUNNING, startedMs = t0)
                publish(results, step.name)
                if (step.needsBelt) beltUsed = true
                var interrupted: BeltInterrupted? = null
                val outcome = try {
                    step.run(ctx)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: BeltInterrupted) {
                    interrupted = e
                    if (e.ownerStop) StepOutcome(StepState.SKIP, "stopped by the owner") else StepOutcome(StepState.FAIL, "STOPPED: ${e.message}")
                } catch (e: BeltNotStopped) {
                    StepOutcome(StepState.FAIL, "BELT DID NOT STOP: ${e.message}")
                } catch (e: Throwable) {
                    StepOutcome(StepState.FAIL, "${e.javaClass.simpleName}: ${e.message}")
                }
                if (step.needsBelt && outcome.state == StepState.FAIL) beltBroken = true
                results[i] = results[i].copy(state = outcome.state, summary = outcome.summary, numbers = outcome.numbers, endedMs = link.nowMs())
                publish(results, "")
                if (interrupted != null || belt.ownerStopped()) {
                    note(if (interrupted?.ownerStop == false) "Run ended: ${interrupted.message}" else "The owner stopped the belt: run ended.")
                    skipRest("run ended")
                    break
                }
            }
        } catch (e: CancellationException) {
            skipRest("run stopped")
            note("Run stopped before the end.")
        } finally {
            withContext(NonCancellable) {
                if (beltUsed) stopFailed = !runCatching { belt.stopAndConfirm() }.getOrDefault(false)
                if (stopFailed) note("BELT DID NOT REPORT STOPPED AT THE END")
                runCatching { link.setAutoTiming(null) }
                runCatching { link.startAutoOnBridge(false) }
                if (historyOff && beltUsed) {
                    // The board latches the finished test run about a second after it stops; the
                    // link that is up now must take it (unrecorded) before the mode changes back.
                    withTimeoutOrNull(3_000L) { while (!pendingRun()) delay(100L) }
                    if (withTimeoutOrNull(10_000L) { while (pendingRun()) delay(100L) } == null) {
                        note("A test run was still on the board at the end; it may appear in history.")
                    }
                }
                if (modeSaved) runCatching { modes.restoreIfPending() }.onFailure { note("Could not put the link mode back: ${it.message}") }
                if (historyOff) runCatching { link.keepRunsOutOfHistory(false) }
                kaJob.cancel()
            }
        }
        // Also after a cancel: the report is the point.
        return withContext(NonCancellable) {
            val endLog = boardLogAtEnd()
            val final = board.copy(
                expiriesAtEnd = endLog?.let(BoardLog::deadmanExpiries),
                peerEvents = endLog?.let(BoardLog::peerEvents).orEmpty(),
            )
            finish(suite, mph, startedAt, results, ka, final, notes, failed = stopFailed)
        }
    }

    /** Why the treadmill is not free for a run, or null if it is: a fresh report, belt at rest, no workout. */
    private suspend fun notReady(): String? {
        val f = link.frameAfter(link.nowMs(), linkWaitMs)
            ?: return "No report from the board within ${linkWaitMs / 1000}s: nothing was run."
        if (!f.frame.atRest()) return "The treadmill is in use (a workout runs or the belt moves): nothing was run."
        return null
    }

    private fun pendingRun(): Boolean = link.latestFrame()?.frame?.lastRunPending() == true

    private suspend fun awaitNoPendingRun(ms: Long): Boolean =
        withTimeoutOrNull(ms) { while (pendingRun()) delay(100L) } != null

    private fun beltConfirmed(): Boolean = runCatching { belt.isConfirmed() }.getOrDefault(false)

    private suspend fun boardLogOrNull(): LogResponse? = withTimeoutOrNull(8_000L) { runCatching { link.fetchLog(40) }.getOrNull() }

    /**
     * The board's log once the run is over. The run often ends with the link reconnecting (Auto
     * moving back to direct after the bridge steps, or the saved mode being put back), so wait
     * for a fresh report and try again until [END_LOG_WAIT_MS] passes.
     */
    private suspend fun boardLogAtEnd(): LogResponse? = withTimeoutOrNull(END_LOG_WAIT_MS) {
        var log: LogResponse? = null
        while (log == null) {
            link.frameAfter(link.nowMs(), linkWaitMs)
            log = boardLogOrNull()
            if (log == null) delay(500L)
        }
        log
    }

    private fun publish(results: List<StepResult>, current: String) {
        _state.update { it.copy(steps = results.toList(), current = current) }
    }

    private fun finish(
        suite: Suite, mph: Double, startedAt: String, results: List<StepResult>,
        ka: KeepAliveStats, board: BoardSummary, notes: List<String>, failed: Boolean = false,
    ): TortureReport {
        val report = TortureReport(
            suite = suite.name.lowercase(), build = build, startedAt = startedAt, endedAt = Instant.now().toString(),
            verdict = if (failed) Verdict.FAIL else verdictOf(results), steps = results, keepAlive = ka.summary(), board = board, mph = mph, notes = notes.toList(),
        )
        val path = runCatching { writeReport(report) }.getOrNull()
        _state.update { it.copy(running = false, stopping = false, steps = results.toList(), current = "", verdict = report.verdict, reportPath = path, prompt = null, notes = report.notes) }
        return report
    }
}
