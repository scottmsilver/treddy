package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.SpeedRequest
import com.precor.treadmill.data.remote.models.StatusMessage
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import retrofit2.HttpException
import java.lang.reflect.UndeclaredThrowableException
import java.util.concurrent.atomic.AtomicInteger

/**
 * Shared singleton gate coordinating touch Pause/Resume ([PauseResumeController]) and voice
 * Pause/Stop ([TreadmillToolExecutor]) so:
 * 1. A voice pause/stop arriving while a touch pause is in flight uses idempotent `stopProgram()`
 *    instead of racing a second pause request.
 * 2. A voice pause/stop arriving while a touch resume is in flight NEVER short-circuits on stale
 *    cached `paused=true` / `isProgramPausedAtRest`.
 */
class PauseCommandGate {
    private val activeTouchPauses = AtomicInteger(0)
    private val activeTouchResumes = AtomicInteger(0)

    fun acquire() {
        activeTouchPauses.incrementAndGet()
    }

    fun release() {
        activeTouchPauses.updateAndGet { cur -> (cur - 1).coerceAtLeast(0) }
    }

    fun isTouchPauseInFlight(): Boolean = activeTouchPauses.get() > 0

    fun acquireResume() {
        activeTouchResumes.incrementAndGet()
    }

    fun releaseResume() {
        activeTouchResumes.updateAndGet { cur -> (cur - 1).coerceAtLeast(0) }
    }

    fun isTouchResumeInFlight(): Boolean = activeTouchResumes.get() > 0
}

/**
 * Toggle-proof, single-flight coordinator for Pause and Resume on top of Esp32Tap's
 * `POST /api/program/pause` endpoint (sending `?action=pause` / `?action=resume` with an empty
 * body for backward compatibility with older firmware and full idempotency on updated firmware).
 */
class PauseResumeController(
    private val scope: CoroutineScope,
    private val api: TreadmillApi,
    private val currentProgram: () -> ProgramMessage,
    private val isBeltCommandingMotion: () -> Boolean,
    private val onTripStop: () -> Unit,
    private val onClearTimelineForHardStop: () -> Unit,
    private val onProgramUpdated: (ProgramMessage) -> Unit,
    private val onStatusUpdated: (StatusMessage) -> Unit,
    private val onZeroOptimisticSpeed: () -> Unit,
    private val onToast: (String) -> Unit,
    private val errorLog: (String, Throwable?) -> Unit = { _, _ -> },
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
    private val pauseCommandGate: PauseCommandGate? = null,
    private val flightRecorder: FlightRecorder? = null,
    private val onUnexpectedConflict: (String) -> Unit = {},
) {
    private val lock = Any()
    private var transactionEpoch: Long = 0L
    private var pauseJob: Job? = null
    private var pauseInFlightSinceMs: Long? = null
    private var backupZeroSent = false
    private var parallelZeroJob: Job? = null
    private var resumeJob: Job? = null
    private var resumeBlockedUntilMs: Long = Long.MIN_VALUE

    /**
     * Invalidate any in-flight pause/resume/parallel-zero transactions when an external lifecycle
     * command (emergencyStop, stopProgram, resetAll, startProgram, quickStart, or server switch)
     * takes over.
     */
    fun invalidatePendingTransactions(reason: String) {
        val pauseToCancel: Job?
        val resumeToCancel: Job?
        val parallelToCancel: Job?
        synchronized(lock) {
            transactionEpoch++
            pauseToCancel = pauseJob
            resumeToCancel = resumeJob
            parallelToCancel = parallelZeroJob
            pauseJob = null
            pauseInFlightSinceMs = null
            backupZeroSent = false
            parallelZeroJob = null
            resumeJob = null
            resumeBlockedUntilMs = maxOf(resumeBlockedUntilMs, clockMs() + POST_PAUSE_RESUME_GUARD_MS)
        }
        pauseToCancel?.cancel()
        resumeToCancel?.cancel()
        parallelToCancel?.cancel()
        flightRecorder?.recordPauseCtrl("invalidate", mapOf("reason" to reason))
    }

    private fun isEpochCurrent(expectedEpoch: Long): Boolean =
        synchronized(lock) { transactionEpoch == expectedEpoch }

    /** True for both `New` (`CoroutineStart.LAZY` before `.start()`) and `Active` jobs. */
    private fun Job?.isPendingOrActive(): Boolean = this != null && !isCompleted && !isCancelled

    /**
     * Request a pause/stop of a running program or moving belt.
     *
     * Strictly PAUSE/STOP ONLY — never sends a second toggle `POST /api/program/pause` while one
     * is in flight or when the program is already paused.
     *
     * Captures `pgm` and `moving` BEFORE [onTripStop] zeroes optimistic speed, so manual runs
     * (`!pgm.running`) and `paused=true` moving belts always receive a real stop/zero command.
     */
    fun requestPause(fromRedStopButton: Boolean = false) {
        // Capture live state BEFORE onTripStop() zeroes optimistic emuSpeed!
        val pgm = currentProgram()
        val moving = isBeltCommandingMotion()
        onTripStop()

        val now = clockMs()
        val resumeToCancel: Job?
        var jobToStart: Job? = null
        var parallelJobToStart: Job? = null
        var logEvent: String? = null
        var logDetails: Map<String, Any?> = emptyMap()

        synchronized(lock) {
            resumeToCancel = resumeJob
            val cancelledActiveResume = resumeToCancel.isPendingOrActive()
            resumeJob = null
            resumeBlockedUntilMs = maxOf(resumeBlockedUntilMs, now + POST_PAUSE_RESUME_GUARD_MS)

            val activePause = pauseJob.isPendingOrActive()
            if (activePause) {
                val startedAt = pauseInFlightSinceMs ?: now
                val stalledLongEnough = (now - startedAt) >= SECOND_TAP_MOTION_STOP_MS
                val shouldFireParallelZero = !backupZeroSent && (fromRedStopButton || stalledLongEnough)
                if (shouldFireParallelZero) {
                    backupZeroSent = true
                    val expectedEpoch = transactionEpoch
                    var pSelf: Job? = null
                    val pJob = scope.launch(start = CoroutineStart.LAZY) {
                        try {
                            fireParallelMotionZero(expectedEpoch)
                        } finally {
                            synchronized(lock) {
                                if (parallelZeroJob === pSelf) {
                                    parallelZeroJob = null
                                }
                            }
                        }
                    }
                    pSelf = pJob
                    parallelZeroJob = pJob
                    parallelJobToStart = pJob
                }
                logEvent = "pause_tap_while_in_flight"
                logDetails = mapOf("red_stop" to fromRedStopButton, "parallel_zero" to shouldFireParallelZero)
            } else if (cancelledActiveResume) {
                jobToStart = reservePauseJobLocked(now) { myEpoch ->
                    executeFailSafeHardStop(myEpoch, toastOnSuccess = "Belt stopped")
                }
                logEvent = "pause_cancelled_active_resume"
                logDetails = mapOf("red_stop" to fromRedStopButton)
            } else if (pgm.paused) {
                logEvent = "pause_when_already_paused"
                logDetails = mapOf("moving" to moving, "red_stop" to fromRedStopButton)
                if (moving) {
                    jobToStart = reservePauseJobLocked(now) { myEpoch ->
                        executeFailSafeHardStop(myEpoch, toastOnSuccess = null)
                    }
                }
            } else if (!pgm.running) {
                logEvent = "pause_when_not_running"
                logDetails = mapOf("moving" to moving, "red_stop" to fromRedStopButton)
                if (moving) {
                    jobToStart = reservePauseJobLocked(now) { myEpoch ->
                        executeFailSafeHardStop(myEpoch, toastOnSuccess = null)
                    }
                }
            } else {
                logEvent = "pause_launch"
                logDetails = mapOf("red_stop" to fromRedStopButton, "moving" to moving, "iv" to pgm.currentInterval)
                jobToStart = reservePauseJobLocked(now) { myEpoch ->
                    executePauseRunningProgram(myEpoch, pgm)
                }
            }
        }

        resumeToCancel?.cancel()
        logEvent?.let { flightRecorder?.recordPauseCtrl(it, logDetails) }
        parallelJobToStart?.start()
        jobToStart?.start()
    }

    /**
     * Request a resume of a currently paused program.
     *
     * Strictly RESUME ONLY — blocked while a pause is in flight, during the post-pause
     * anti-bounce window ([POST_PAUSE_RESUME_GUARD_MS]), while another resume is in flight,
     * or whenever the program is not currently paused.
     */
    fun requestResume() {
        val now = clockMs()
        val pgm = currentProgram()
        if (!pgm.running || !pgm.paused) {
            flightRecorder?.recordPauseCtrl(
                "resume_ignored_state",
                mapOf("running" to pgm.running, "paused" to pgm.paused),
            )
            return
        }

        val jobToStart: Job
        synchronized(lock) {
            if (pauseJob.isPendingOrActive() || resumeJob.isPendingOrActive()) {
                flightRecorder?.recordPauseCtrl("resume_ignored_in_flight")
                return
            }
            if (now < resumeBlockedUntilMs) {
                flightRecorder?.recordPauseCtrl(
                    "resume_ignored_guard",
                    mapOf("remaining_ms" to (resumeBlockedUntilMs - now)),
                )
                return
            }
            val myEpoch = ++transactionEpoch
            pauseCommandGate?.acquireResume()
            var selfRef: Job? = null
            val lazyJob = scope.launch(start = CoroutineStart.LAZY) {
                var conflictTrigger: String? = null
                try {
                    val res = api.pauseProgram(action = "resume")
                    if (res.running && !res.paused && res.error.isNullOrBlank()) {
                        flightRecorder?.recordPauseCtrl("resume_ok", mapOf("iv" to res.currentInterval))
                        if (isEpochCurrent(myEpoch)) {
                            onProgramUpdated(res)
                        }
                    } else if (!res.error.isNullOrBlank()) {
                        errorLog("Resume returned error in 200: ${res.error}", null)
                        flightRecorder?.recordPauseCtrl("resume_rejected", mapOf("code" to 200, "err" to res.error))
                        if (isEpochCurrent(myEpoch)) {
                            onToast(friendlyResumeErrorMessage(res.error))
                        }
                    } else {
                        flightRecorder?.recordPauseCtrl(
                            "resume_unexpected_200",
                            mapOf("running" to res.running, "paused" to res.paused),
                        )
                    }
                } catch (t: Throwable) {
                    val unwrapped = unwrapProxyThrowable(t)
                    if (unwrapped is CancellationException) throw unwrapped
                    if (unwrapped is HttpException && unwrapped.code() == 409) {
                        val errText = extractJsonError(readErrorBody(unwrapped))
                        errorLog("Resume returned 409: $errText", unwrapped)
                        flightRecorder?.recordPauseCtrl("resume_rejected", mapOf("code" to 409, "err" to errText))
                        conflictTrigger = "resume_409:$errText"
                        if (isEpochCurrent(myEpoch)) {
                            onToast(friendlyResumeErrorMessage(errText))
                        }
                    } else {
                        errorLog("Failed to resume program", unwrapped)
                        flightRecorder?.recordPauseCtrl(
                            "resume_failed",
                            mapOf("err" to (unwrapped.message ?: unwrapped.javaClass.simpleName)),
                        )
                        if (isEpochCurrent(myEpoch)) {
                            onToast("Couldn't resume workout")
                        }
                    }
                } finally {
                    synchronized(lock) {
                        if (resumeJob === selfRef) {
                            resumeJob = null
                        }
                        resumeBlockedUntilMs = maxOf(resumeBlockedUntilMs, clockMs() + RESUME_COOLDOWN_MS)
                    }
                    conflictTrigger?.let(onUnexpectedConflict)
                }
            }
            // Guaranteed release even if cancelled before .start()!
            lazyJob.invokeOnCompletion { pauseCommandGate?.releaseResume() }
            selfRef = lazyJob
            resumeJob = lazyJob
            jobToStart = lazyJob
        }
        flightRecorder?.recordPauseCtrl("resume_launch", mapOf("iv" to pgm.currentInterval))
        jobToStart.start()
    }

    /** Must be called while holding [lock]. Caller must call `.start()` outside [lock]. */
    private fun reservePauseJobLocked(startedAtMs: Long, block: suspend (Long) -> Unit): Job {
        val myEpoch = ++transactionEpoch
        pauseInFlightSinceMs = startedAtMs
        backupZeroSent = false
        pauseCommandGate?.acquire()
        var selfRef: Job? = null
        val lazyJob = scope.launch(start = CoroutineStart.LAZY) {
            try {
                block(myEpoch)
            } finally {
                synchronized(lock) {
                    if (pauseJob === selfRef) {
                        pauseJob = null
                        pauseInFlightSinceMs = null
                        backupZeroSent = false
                    }
                    resumeBlockedUntilMs = maxOf(
                        resumeBlockedUntilMs,
                        clockMs() + POST_PAUSE_RESUME_GUARD_MS,
                    )
                }
            }
        }
        // Guaranteed release even if cancelled before .start()!
        lazyJob.invokeOnCompletion { pauseCommandGate?.release() }
        selfRef = lazyJob
        pauseJob = lazyJob
        return lazyJob
    }

    private suspend fun executePauseRunningProgram(myEpoch: Long, initialProgram: ProgramMessage) {
        try {
            val res = api.pauseProgram(action = "pause")
            if (res.error.isNullOrBlank() && (res.paused || !res.running)) {
                flightRecorder?.recordPauseCtrl(
                    "pause_ok",
                    mapOf("running" to res.running, "paused" to res.paused),
                )
                if (isEpochCurrent(myEpoch)) {
                    onProgramUpdated(res)
                }
            } else {
                errorLog(
                    "Pause returned 200 without pausing (running=${res.running}, paused=${res.paused}, error=${res.error})",
                    null,
                )
                flightRecorder?.recordPauseCtrl(
                    "pause_unconfirmed_200",
                    mapOf("running" to res.running, "paused" to res.paused, "err" to res.error),
                )
                executeFailSafeHardStop(myEpoch, toastOnSuccess = "Belt stopped")
            }
        } catch (t: Throwable) {
            val unwrapped = unwrapProxyThrowable(t)
            if (unwrapped is CancellationException) throw unwrapped

            if (unwrapped is HttpException && unwrapped.code() == 409) {
                val errBody = readErrorBody(unwrapped)
                flightRecorder?.recordPauseCtrl("pause_409", mapOf("body" to errBody))
                if (errBody.contains("safety-paused", ignoreCase = true)) {
                    val freshPgm = withTimeoutOrNull(SAFETY_CHECK_TIMEOUT_MS) {
                        runCatchingNoCancel { api.getProgram() }
                    }
                    val freshStat = withTimeoutOrNull(SAFETY_CHECK_TIMEOUT_MS) {
                        runCatchingNoCancel { api.getStatus() }
                    }
                    if (freshStat != null && isEpochCurrent(myEpoch)) {
                        onStatusUpdated(freshStat)
                    }
                    // Fail closed: unknown status, unknown physical speed in proxy mode, or nonzero speed.
                    val stillMoving = freshStat == null ||
                        (freshStat.emulate && freshStat.emuSpeed > 0) ||
                        (!freshStat.emulate && freshStat.speed == null) ||
                        ((freshStat.speed ?: 0.0) > 0.05)
                    flightRecorder?.recordPauseCtrl(
                        "pause_safety_paused_check",
                        mapOf(
                            "fresh_stat_present" to (freshStat != null),
                            "still_moving" to stillMoving,
                            "emulate" to freshStat?.emulate,
                            "emu_speed" to freshStat?.emuSpeed,
                            "speed" to freshStat?.speed,
                        ),
                    )
                    if (stillMoving) {
                        errorLog("Pause returned safety-paused 409 while belt still moving or status unknown; failing safe to stop", unwrapped)
                        executeFailSafeHardStop(myEpoch, toastOnSuccess = "Belt stopped")
                    } else if (isEpochCurrent(myEpoch)) {
                        val settled = (freshPgm ?: initialProgram).let { p ->
                            if (p.running && !p.paused) p.copy(paused = true) else p
                        }
                        onProgramUpdated(settled)
                    }
                    // Capture board snapshot AFTER safety verification / hard-stop so /api/log
                    // never competes with getProgram()/getStatus() on the 1-request REST lane.
                    onUnexpectedConflict("pause_409:$errBody")
                    return
                }
                errorLog("Pause returned 409 ($errBody); failing safe to hard stop", unwrapped)
                executeFailSafeHardStop(myEpoch, toastOnSuccess = "Belt stopped")
                onUnexpectedConflict("pause_409:$errBody")
            } else {
                errorLog("Pause failed; failing safe to hard stop", unwrapped)
                flightRecorder?.recordPauseCtrl(
                    "pause_exception",
                    mapOf("err" to (unwrapped.message ?: unwrapped.javaClass.simpleName)),
                )
                executeFailSafeHardStop(myEpoch, toastOnSuccess = "Belt stopped")
            }
        }
    }

    private suspend fun executeFailSafeHardStop(myEpoch: Long, toastOnSuccess: String?) {
        if (isEpochCurrent(myEpoch)) {
            onClearTimelineForHardStop()
        }
        val stopAttempt = try {
            Result.success(api.stopProgram())
        } catch (t: Throwable) {
            val unwrapped = unwrapProxyThrowable(t)
            if (unwrapped is CancellationException) throw unwrapped
            errorLog("Fail-safe stopProgram failed", unwrapped)
            Result.failure(unwrapped)
        }

        val stopRes = stopAttempt.getOrNull()
        val stopClearedProgram = stopRes != null && !stopRes.running && stopRes.error.isNullOrBlank()
        val zeroAttempt = if (!stopClearedProgram) {
            try {
                Result.success(api.setSpeed(SpeedRequest(0.0)))
            } catch (t: Throwable) {
                val unwrapped = unwrapProxyThrowable(t)
                if (unwrapped is CancellationException) throw unwrapped
                errorLog("Fail-safe setSpeed(0.0) failed", unwrapped)
                Result.failure(unwrapped)
            }
        } else {
            null
        }

        val stopped = stopClearedProgram || (zeroAttempt?.isSuccess == true)
        flightRecorder?.recordPauseCtrl(
            "failsafe_hard_stop",
            mapOf(
                "stop_cleared" to stopClearedProgram,
                "zero_ok" to (zeroAttempt?.isSuccess == true),
                "stopped" to stopped,
            ),
        )
        if (!isEpochCurrent(myEpoch)) return

        if (stopped) {
            onZeroOptimisticSpeed()
            val updatedProgram = stopRes?.takeIf { it.error.isNullOrBlank() }
                ?: runCatchingNoCancel { api.getProgram() }
            if (isEpochCurrent(myEpoch)) {
                updatedProgram?.let(onProgramUpdated)
                zeroAttempt?.getOrNull()?.let(onStatusUpdated)
                toastOnSuccess?.let(onToast)
            }
        } else {
            onToast("Couldn't stop belt — use treadmill console")
        }
    }

    private suspend fun fireParallelMotionZero(expectedEpoch: Long) {
        if (!isEpochCurrent(expectedEpoch)) return
        try {
            val status = api.setSpeed(SpeedRequest(0.0))
            flightRecorder?.recordPauseCtrl("parallel_motion_zero_ok")
            if (!isEpochCurrent(expectedEpoch)) return
            onClearTimelineForHardStop()
            onZeroOptimisticSpeed()
            onStatusUpdated(status)
            val pgm = runCatchingNoCancel { api.getProgram() }
            if (isEpochCurrent(expectedEpoch)) {
                pgm?.let(onProgramUpdated)
            }
        } catch (t: Throwable) {
            val unwrapped = unwrapProxyThrowable(t)
            if (unwrapped is CancellationException) throw unwrapped
            errorLog("Parallel motion-lane zero stop failed", unwrapped)
            flightRecorder?.recordPauseCtrl(
                "parallel_motion_zero_failed",
                mapOf("err" to (unwrapped.message ?: unwrapped.javaClass.simpleName)),
            )
        }
    }

    private suspend inline fun <T> runCatchingNoCancel(block: () -> T): T? {
        return try {
            block()
        } catch (t: Throwable) {
            val unwrapped = unwrapProxyThrowable(t)
            if (unwrapped is CancellationException) throw unwrapped
            null
        }
    }

    companion object {
        const val POST_PAUSE_RESUME_GUARD_MS = 650L
        const val RESUME_COOLDOWN_MS = 400L
        const val SECOND_TAP_MOTION_STOP_MS = 400L
        const val SAFETY_CHECK_TIMEOUT_MS = 1_500L

        internal fun friendlyResumeErrorMessage(raw: String): String {
            val lower = raw.lowercase()
            return when {
                "normal safety exit" in lower || "safety-paused" in lower ->
                    "Treadmill still settling — try Resume again"
                "relay fault" in lower || "console" in lower || "another control surface" in lower ->
                    "Press a console button or Reset before resuming"
                "no paused program" in lower || "no program" in lower ->
                    "No paused workout to resume"
                else ->
                    "Couldn't resume workout"
            }
        }

        internal fun unwrapProxyThrowable(t: Throwable): Throwable =
            if (t is UndeclaredThrowableException && t.undeclaredThrowable != null) {
                t.undeclaredThrowable!!
            } else {
                t
            }

        internal fun readErrorBody(e: HttpException): String =
            runCatching { e.response()?.errorBody()?.string().orEmpty() }.getOrDefault("")

        internal fun extractJsonError(raw: String): String {
            if (raw.isBlank()) return ""
            return runCatching {
                Json.parseToJsonElement(raw).jsonObject["error"]?.jsonPrimitive?.content.orEmpty()
            }.getOrDefault("")
        }
    }
}
