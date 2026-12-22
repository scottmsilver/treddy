package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.ExtendRequest
import com.precor.treadmill.data.remote.models.InclineRequest
import com.precor.treadmill.data.remote.models.LoadHistoryResponse
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.SpeedRequest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import retrofit2.HttpException
import java.io.IOException
import kotlin.math.roundToInt

data class ToolExecutionResult(
    val message: String,
    val succeeded: Boolean,
)

private fun safeNonNeg(value: Double): Double =
    if (value.isFinite() && value > 0.0) value else 0.0

private fun fmtOverviewTime(seconds: Double): String {
    val total = safeNonNeg(seconds).roundToInt().coerceAtLeast(0)
    val hrs = total / 3600
    val mins = (total % 3600) / 60
    val secs = total % 60
    return if (hrs > 0) "%d:%02d:%02d".format(hrs, mins, secs) else "%d:%02d".format(mins, secs)
}

/**
 * Formats a bounded, human- and LLM-readable full workout overview including name, interval count,
 * total duration, planned distance, planned vertical climb, top speed (with interval), max incline
 * (with interval), active progress if running, and interval-by-interval schedule capped cleanly at
 * [maxInlineIntervals] so dense GPX routes stay token-bounded.
 */
fun formatProgramOverview(
    program: Program,
    running: Boolean = false,
    paused: Boolean = false,
    currentInterval: Int = 0,
    intervalElapsed: Double = 0.0,
    totalElapsed: Double = 0.0,
    maxInlineIntervals: Int = 20,
): String {
    val progName = program.name.trim().ifEmpty { "Workout" }
    val intervals = program.intervals
    if (intervals.isEmpty()) {
        return "Program '$progName': 0 intervals."
    }
    var totalDuration = 0.0
    var plannedMiles = 0.0
    var plannedClimbFt = 0.0
    var topSpeedIv = intervals[0]
    var topSpeedVal = safeNonNeg(topSpeedIv.speed)
    var maxInclineIv = intervals[0]
    var maxInclineVal = safeNonNeg(maxInclineIv.incline)
    val starts = DoubleArray(intervals.size)
    for (i in intervals.indices) {
        val iv = intervals[i]
        starts[i] = totalDuration
        val dur = safeNonNeg(iv.duration)
        val spd = safeNonNeg(iv.speed)
        val inc = safeNonNeg(iv.incline)
        totalDuration += dur
        val segMiles = (dur / 3600.0) * spd
        plannedMiles += segMiles
        plannedClimbFt += segMiles * (inc / 100.0) * 5280.0
        if (spd > topSpeedVal) {
            topSpeedIv = iv
            topSpeedVal = spd
        }
        if (inc > maxInclineVal) {
            maxInclineIv = iv
            maxInclineVal = inc
        }
    }

    val lines = mutableListOf<String>()
    lines += "'$progName': ${intervals.size} ${if (intervals.size == 1) "interval" else "intervals"}, " +
        "${fmtOverviewTime(totalDuration)}, ${"%.2f".format(plannedMiles)} mi, " +
        "${"%,d".format(safeNonNeg(plannedClimbFt).roundToInt())} ft climb | " +
        "Top speed: ${"%.1f".format(topSpeedVal)} mph in \"${topSpeedIv.name}\" | " +
        "Max incline: ${"%.1f".format(maxInclineVal)}% in \"${maxInclineIv.name}\""

    val clampedIdx = currentInterval.coerceIn(0, intervals.lastIndex)
    if (running || paused) {
        val cur = intervals[clampedIdx]
        val stateLabel = if (paused) "PAUSED" else "RUNNING"
        lines += "Status: $stateLabel — interval ${clampedIdx + 1}/${intervals.size} \"${cur.name}\" " +
            "(${fmtOverviewTime(intervalElapsed)} / ${fmtOverviewTime(cur.duration)}), " +
            "total ${fmtOverviewTime(totalElapsed)} / ${fmtOverviewTime(totalDuration)}"
    }

    fun formatRow(i: Int): String {
        val iv = intervals[i]
        val start = starts[i]
        val end = start + safeNonNeg(iv.duration)
        val marker = if ((running || paused) && i == clampedIdx) " [CURRENT]" else ""
        return "${i + 1}/${intervals.size} ${iv.name} ${fmtOverviewTime(start)}-${fmtOverviewTime(end)}: " +
            "${"%.1f".format(safeNonNeg(iv.speed))} mph @ ${"%.1f".format(safeNonNeg(iv.incline))}%$marker"
    }

    val cap = maxInlineIntervals.coerceAtLeast(4)
    if (intervals.size <= cap) {
        for (i in intervals.indices) lines += formatRow(i)
    } else {
        val headCount = (cap * 2) / 3
        val tailCount = (cap - headCount).coerceAtLeast(2)
        val tailStart = intervals.size - tailCount
        val peakNote = "peak speed ${"%.1f".format(topSpeedVal)} mph in \"${topSpeedIv.name}\", " +
            "peak incline ${"%.1f".format(maxInclineVal)}% in \"${maxInclineIv.name}\""
        for (i in 0 until headCount) lines += formatRow(i)

        val middleFocus = if (running || paused) {
            buildList {
                if (clampedIdx in headCount until tailStart) add(clampedIdx)
                if (clampedIdx + 1 in headCount until tailStart) add(clampedIdx + 1)
            }
        } else {
            emptyList()
        }

        if (middleFocus.isEmpty()) {
            val omitted = tailStart - headCount
            lines += "... ($omitted more intervals omitted; $peakNote) ..."
        } else {
            val before = middleFocus.first() - headCount
            val after = tailStart - (middleFocus.last() + 1)
            if (before > 0) {
                lines += if (after == 0) {
                    "... ($before more intervals omitted; $peakNote) ..."
                } else {
                    "... ($before intervals omitted) ..."
                }
            }
            for (idx in middleFocus) lines += formatRow(idx)
            if (after > 0) {
                lines += "... ($after more intervals omitted; $peakNote) ..."
            }
        }

        for (i in tailStart until intervals.size) lines += formatRow(i)
    }

    return lines.joinToString("\n")
}

/**
 * Executes AI coach / voice tool calls on the tablet through [TreadmillApi]: speed, incline,
 * program control and saved workouts.
 */
class TreadmillToolExecutor(
    private val api: TreadmillApi,
    private val workoutGenerator: (suspend (String) -> Program)? = null,
    private val speculativeWorkoutCache: SpeculativeWorkoutCache? = null,
    private val onWorkoutStarted: () -> Unit = {},
    private val onStopTripped: () -> Unit = {},
    /** A person's speed-zero: counts as their stop for anyone watching (the torture test). */
    private val onOwnerStop: () -> Unit = {},
    private val onCloseMic: () -> Unit = {},
    private val onWorkoutGenerated: (source: String, elapsedMs: Long) -> Unit = { _, _ -> },
    /** Live `/ws` state supplier so emergency stop never awaits REST_BASE_URL `getProgram()`. */
    private val isProgramRunningUnpaused: (() -> Boolean)? = null,
    /** Live `/ws` state supplier returning true when program is already paused at rest (`speed <= 0.05`). */
    private val isProgramPausedAtRest: (() -> Boolean)? = null,
    /** Live `/ws` program supplier for instant read-only `get_workout` inspection (falls back to `api.getProgram()`). */
    private val liveProgramProvider: (() -> ProgramMessage?)? = null,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
    private val timelineState: ActiveRunTimelineState? = null,
    private val workoutSessionNotes: WorkoutSessionNotes? = null,
    private val liveSpeedInclineProvider: (() -> Pair<Double, Double>)? = null,
    private val onProgramModified: ((ProgramMessage) -> Unit)? = null,
    private val pauseCommandGate: PauseCommandGate? = null,
    private val flightRecorder: FlightRecorder? = null,
    private val liveStatusSummaryProvider: (() -> String?)? = null,
) {
    companion object {
        const val STALE_STOP_REFUSAL = "Refused: treadmill was stopped while the request was in flight."
    }

    suspend fun execute(
        name: String,
        args: Map<String, JsonElement>,
        isStale: () -> Boolean = { false },
    ): String = executeTyped(name, args, isStale).message

    suspend fun executeTyped(
        name: String,
        args: Map<String, JsonElement>,
        isStale: () -> Boolean = { false },
    ): ToolExecutionResult {
        if (name != "stop_treadmill" &&
            name != "pause_program" &&
            name != "pause" &&
            name != "close_mic" &&
            name != "get_workout" &&
            name != "get_status" &&
            isStale()
        ) {
            return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
        }
        return try {
            when (name) {
                "set_speed" -> handleSetSpeed(args)
                "set_incline" -> handleSetIncline(args)
                "stop_treadmill" -> handleStop(args)
                "close_mic" -> {
                    onCloseMic()
                    ToolExecutionResult("Microphone closed", succeeded = true)
                }
                "get_workout" -> handleGetWorkout()
                "get_status" -> handleGetStatus()
                "pause_program", "pause" -> handlePause()
                "resume_program", "resume" -> handleResume(isStale)
                "skip_interval" -> handleSkip()
                "prev_interval" -> handlePrev()
                "extend_interval" -> handleExtend(args)
                "generate_workout" -> handleGenerateWorkout(args, isStale)
                "start_workout" -> handleStartWorkout(args, isStale)
                "modify_workout" -> handleModifyWorkout(args, isStale)
                "load_workout" -> handleLoadWorkout(args, isStale)
                "add_time" -> ToolExecutionResult(
                    "Adding extra intervals is not supported directly on this treadmill; use extend_interval instead",
                    succeeded = false,
                )
                else -> ToolExecutionResult("Unsupported tool: $name", succeeded = false)
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            // Surface controlled, neutral I/O status messages without raw secrets/headers.
            val msg = e.message?.takeIf { it.startsWith("AI coach ") || it.startsWith("Generated workout ") || it.startsWith("Empty workout ") || it.startsWith("Malformed workout ") }
            val text = if (msg != null) "Error executing $name: $msg" else "Error executing $name: request failed"
            ToolExecutionResult(text, succeeded = false)
        } catch (e: IllegalArgumentException) {
            val msg = e.message?.takeIf { it.startsWith("Invalid API key") || it.startsWith("Missing AI coach") || it.startsWith("Live session token") }
            val text = if (msg != null) "Error executing $name: $msg" else "Error executing $name: invalid arguments"
            ToolExecutionResult(text, succeeded = false)
        } catch (_: Exception) {
            ToolExecutionResult("Error executing $name: request failed", succeeded = false)
        }
    }

    private suspend fun handleSetSpeed(args: Map<String, JsonElement>): ToolExecutionResult {
        val raw = args["mph"]?.jsonPrimitive?.doubleOrNull
            ?: return ToolExecutionResult("Invalid speed value", succeeded = false)
        if (raw.isNaN() || raw.isInfinite() || raw < 0.0 || raw > 12.0) {
            return ToolExecutionResult("Speed out of safe range (0.0-12.0 mph)", succeeded = false)
        }
        val rounded = (raw * 10.0).roundToInt() / 10.0
        if (rounded == 0.0) onOwnerStop()
        api.setSpeed(SpeedRequest(rounded))
        val hint = if (rounded > 0.0) upcomingStageOverrideHint() else null
        return if (hint != null) {
            ToolExecutionResult("Speed set to $rounded mph $hint", succeeded = true)
        } else {
            ToolExecutionResult("Speed set to $rounded mph", succeeded = true)
        }
    }

    private suspend fun handleSetIncline(args: Map<String, JsonElement>): ToolExecutionResult {
        val raw = args["incline"]?.jsonPrimitive?.doubleOrNull
            ?: return ToolExecutionResult("Invalid incline value", succeeded = false)
        if (raw.isNaN() || raw.isInfinite() || raw < 0.0 || raw > 15.0) {
            return ToolExecutionResult("Incline out of safe range (0.0-15.0%)", succeeded = false)
        }
        // Safety: enforce 0..15% in 0.5% steps (mirrors server.py / TreadmillViewModel).
        val snapped = (raw * 2.0).roundToInt() / 2.0
        api.setIncline(InclineRequest(snapped))
        val hint = upcomingStageOverrideHint()
        return if (hint != null) {
            ToolExecutionResult("Incline set to $snapped% $hint", succeeded = true)
        } else {
            ToolExecutionResult("Incline set to $snapped%", succeeded = true)
        }
    }

    private fun upcomingStageOverrideHint(): String? {
        val raw = liveProgramProvider?.invoke() ?: return null
        val state = timelineState?.project(raw, clockMs()) ?: raw
        val prog = state.program ?: return null
        if (!state.running || prog.manual == true) return null
        val nextIv = prog.intervals.getOrNull(state.currentInterval + 1) ?: return null
        return "for current block (next stage \"${nextIv.name}\" will change to " +
            "${"%.1f".format(nextIv.speed)} mph @ ${"%.1f".format(nextIv.incline)}%). " +
            "Briefly confirm and ask if they want to hold this for the rest of the workout or just this block; " +
            "if they say hold or rest of workout, call modify_workout(steady=true)."
    }

    private suspend fun handleStop(args: Map<String, JsonElement>): ToolExecutionResult {
        onStopTripped()
        val reset = args["reset"]?.let { el ->
            el is JsonPrimitive && !el.isString && el.booleanOrNull == true
        } == true
        // Execute exclusively on STOP_LANE inside NonCancellable (never touching REST_BASE_URL
        // getProgram()), so slow REST calls can never head-of-line block emergency stop and
        // caller/scope cancellation can never prevent the belt from stopping.
        return withContext(NonCancellable) {
            val touchResumeInFlight = pauseCommandGate?.isTouchResumeInFlight() == true
            if (!reset && !touchResumeInFlight && isProgramPausedAtRest?.invoke() == true) {
                return@withContext ToolExecutionResult(
                    "Treadmill is already paused — say reset to end the workout",
                    succeeded = true,
                )
            }
            if (!reset && !touchResumeInFlight && isProgramRunningUnpaused?.invoke() == true && pauseCommandGate?.isTouchPauseInFlight() != true) {
                val pausedRes = runCatching { api.pauseProgram(action = "pause") }.getOrNull()
                if (pausedRes != null && pausedRes.error.isNullOrBlank() && pausedRes.paused) {
                    return@withContext ToolExecutionResult(
                        "Treadmill stopped — paused so you can resume",
                        succeeded = true,
                    )
                }
            }
            // Fail-safe guarantee: if reset=true, touch pause/resume is in flight, state
            // unknown/not running-unpaused, or pauseProgram() threw / did not confirm paused=true,
            // IMMEDIATELY hard-stop via STOP_LANE / MOTION_LANE so belt stops to 0.0 mph.
            if (failSafeHardStopBelt()) {
                ToolExecutionResult("Treadmill stopped", succeeded = true)
            } else {
                ToolExecutionResult("Failed to stop treadmill; use the console", succeeded = false)
            }
        }
    }

    private suspend fun failSafeHardStopBelt(): Boolean {
        timelineState?.clear()
        val stopRes = runCatching { api.stopProgram() }.getOrNull()
        val stopCleared = stopRes != null && !stopRes.running && stopRes.error.isNullOrBlank()
        if (stopCleared) return true
        return runCatching { api.setSpeed(SpeedRequest(0.0)) }.isSuccess
    }

    private suspend fun handlePause(): ToolExecutionResult {
        val touchResumeInFlight = pauseCommandGate?.isTouchResumeInFlight() == true
        if (!touchResumeInFlight && isProgramPausedAtRest?.invoke() == true) {
            onStopTripped()
            return ToolExecutionResult("Program already paused", succeeded = true)
        }
        if (touchResumeInFlight || pauseCommandGate?.isTouchPauseInFlight() == true) {
            onStopTripped()
            flightRecorder?.recordPauseCtrl(
                if (touchResumeInFlight) "voice_pause_while_touch_resume_in_flight" else "voice_pause_while_touch_in_flight",
            )
            return withContext(NonCancellable) {
                if (failSafeHardStopBelt()) {
                    ToolExecutionResult("Treadmill stopped", succeeded = true)
                } else {
                    ToolExecutionResult("Failed to pause or stop treadmill; use the console", succeeded = false)
                }
            }
        }
        val current = liveProgramProvider?.invoke()
            ?: runCatching { api.getProgram() }.getOrNull()
            ?: return ToolExecutionResult("Unable to verify program state; pause refused for safety", succeeded = false)
        if (!current.running) return ToolExecutionResult("No program running", succeeded = false)
        if (current.paused) {
            onStopTripped()
            // Only treat cached paused=true as safe no-op if we do NOT know the belt is still moving.
            if (isProgramPausedAtRest == null || isProgramPausedAtRest.invoke()) {
                return ToolExecutionResult("Program already paused", succeeded = true)
            }
            flightRecorder?.recordPauseCtrl("voice_pause_cached_paused_but_moving")
            return withContext(NonCancellable) {
                if (failSafeHardStopBelt()) {
                    ToolExecutionResult("Treadmill stopped", succeeded = true)
                } else {
                    ToolExecutionResult("Failed to pause or stop treadmill; use the console", succeeded = false)
                }
            }
        }
        // Trip StopFence on pause so queued 150 ms speed debounces / stale voice actions cannot restart a paused belt.
        onStopTripped()
        return withContext(NonCancellable) {
            try {
                val res = api.pauseProgram(action = "pause")
                if (!res.error.isNullOrBlank() || !res.paused) {
                    val reason = res.error?.takeIf { it.isNotBlank() } ?: "treadmill did not confirm pause"
                    flightRecorder?.recordPauseCtrl(
                        "voice_pause_unconfirmed_200",
                        mapOf("running" to res.running, "paused" to res.paused, "err" to res.error),
                    )
                    // Fail-safe guarantee: even if HTTP 200 returned paused=false (e.g. toggle race),
                    // immediately hard-stop the belt before reporting pause failure.
                    val stopped = failSafeHardStopBelt()
                    val suffix = if (stopped) " (belt stopped for safety)" else ""
                    ToolExecutionResult("Failed to pause program: $reason$suffix", succeeded = false)
                } else {
                    ToolExecutionResult("Program paused", succeeded = true)
                }
            } catch (t: Throwable) {
                val unwrapped = PauseResumeController.unwrapProxyThrowable(t)
                if (unwrapped is CancellationException) throw unwrapped
                if (unwrapped is HttpException && unwrapped.code() == 409) {
                    val errBody = PauseResumeController.readErrorBody(unwrapped)
                    flightRecorder?.recordPauseCtrl("voice_pause_409", mapOf("body" to errBody))
                    if (errBody.contains("safety-paused", ignoreCase = true)) {
                        val freshStatus = withTimeoutOrNull(PauseResumeController.SAFETY_CHECK_TIMEOUT_MS) {
                            runCatching { api.getStatus() }.getOrNull()
                        }
                        // Fail closed: null/timeout, unknown physical speed in proxy mode, or nonzero speed.
                        val stillMoving = freshStatus == null ||
                            (freshStatus.emulate && freshStatus.emuSpeed > 0) ||
                            (!freshStatus.emulate && freshStatus.speed == null) ||
                            ((freshStatus.speed ?: 0.0) > 0.05)
                        if (!stillMoving) {
                            return@withContext ToolExecutionResult("Program paused", succeeded = true)
                        }
                    }
                }
                // Fail-safe guarantee: a spoken pause on a moving belt that hits 409 / network error
                // must stop the belt via idempotent STOP_LANE / MOTION_LANE rather than leaving it moving.
                if (failSafeHardStopBelt()) {
                    ToolExecutionResult("Treadmill stopped (pause unavailable)", succeeded = true)
                } else {
                    ToolExecutionResult("Failed to pause or stop treadmill; use the console", succeeded = false)
                }
            }
        }
    }

    private suspend fun handleResume(isStale: () -> Boolean): ToolExecutionResult {
        val current = runCatching { api.getProgram() }.getOrNull()
            ?: return ToolExecutionResult("Unable to verify program state; resume refused for safety", succeeded = false)
        if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
        if (!current.running || !current.paused) return ToolExecutionResult("No paused program", succeeded = false)
        val res = api.pauseProgram(action = "resume")
        if (!res.error.isNullOrBlank() || !res.running || res.paused) {
            val reason = res.error?.takeIf { it.isNotBlank() } ?: "treadmill refused resume"
            return ToolExecutionResult("Failed to resume program: $reason", succeeded = false)
        }
        onWorkoutStarted()
        return ToolExecutionResult("Program resumed", succeeded = true)
    }

    private suspend fun handleSkip(): ToolExecutionResult {
        val state = api.skipInterval()
        if (!state.error.isNullOrBlank()) {
            return ToolExecutionResult("Failed to skip interval: ${state.error}", succeeded = false)
        }
        val nextName = state.program?.intervals?.getOrNull(state.currentInterval)?.name
        val msg = if (nextName != null) "Skipped to: $nextName" else "Skipped interval"
        return ToolExecutionResult(msg, succeeded = true)
    }

    private suspend fun handlePrev(): ToolExecutionResult {
        val state = api.prevInterval()
        if (!state.error.isNullOrBlank()) {
            return ToolExecutionResult("Failed to return to previous interval: ${state.error}", succeeded = false)
        }
        val prevName = state.program?.intervals?.getOrNull(state.currentInterval)?.name
        val msg = if (prevName != null) "Returned to: $prevName" else "Returned to previous interval"
        return ToolExecutionResult(msg, succeeded = true)
    }

    private suspend fun handleExtend(args: Map<String, JsonElement>): ToolExecutionResult {
        val raw = args["seconds"]?.jsonPrimitive?.intOrNull
            ?: args["seconds"]?.jsonPrimitive?.doubleOrNull?.roundToInt()
            ?: return ToolExecutionResult("Invalid seconds value", succeeded = false)
        val secs = raw.coerceIn(-3600, 3600)
        val res = api.extendInterval(ExtendRequest(secs))
        if (!res.error.isNullOrBlank()) {
            return ToolExecutionResult("Failed to adjust interval: ${res.error}", succeeded = false)
        }
        val sign = if (secs > 0) "+" else ""
        return ToolExecutionResult("Adjusted current interval by ${sign}${secs}s", succeeded = true)
    }

    private suspend fun resolveWorkoutProgram(
        description: String,
        isStale: () -> Boolean,
    ): Program? {
        if (isStale()) return null
        val t0 = clockMs()
        // Always run deterministic steady-state parsing on the RAW description first so
        // historical words in WorkoutSessionNotes never trip COMPLEX_KEYWORDS.
        SteadyStateWorkoutParser.tryBuild(description)?.let { localProgram ->
            val elapsed = (clockMs() - t0).coerceAtLeast(0L)
            onWorkoutGenerated("local", elapsed)
            return localProgram
        }
        speculativeWorkoutCache?.tryAwait(description, isStale)?.let { hit ->
            onWorkoutGenerated("speculative_hit", hit.elapsedMs)
            return hit.program
        }
        // Never start a second cold REST call if Stop tripped while awaiting speculative cache.
        if (isStale()) return null
        val generator = workoutGenerator ?: return null
        val notesBlock = workoutSessionNotes?.formattedContextBlock().orEmpty()
        val prompt = if (notesBlock.isNotBlank()) {
            "$description\n\n$notesBlock"
        } else {
            description
        }
        val program = generator(prompt)
        val elapsed = (clockMs() - t0).coerceAtLeast(0L)
        onWorkoutGenerated("cold_rest", elapsed)
        return program
    }

    private suspend fun handleGetWorkout(): ToolExecutionResult {
        val live = liveProgramProvider?.invoke()
        val state = if (live?.program != null && live.program.intervals.isNotEmpty()) {
            live
        } else {
            try {
                api.getProgram()
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                if (live == null) {
                    return ToolExecutionResult(
                        "Error executing get_workout: unable to read workout state",
                        succeeded = false,
                    )
                }
                live
            }
        }
        val projectedState = timelineState?.project(state, clockMs()) ?: state
        val program = projectedState.program
        if (program == null || program.intervals.isEmpty()) {
            return ToolExecutionResult("No workout program is currently running or loaded.", succeeded = true)
        }
        return ToolExecutionResult(
            formatProgramOverview(
                program = program,
                running = projectedState.running,
                paused = projectedState.paused,
                currentInterval = projectedState.currentInterval,
                intervalElapsed = projectedState.intervalElapsed,
                totalElapsed = projectedState.totalElapsed,
            ),
            succeeded = true,
        )
    }

    private suspend fun handleGetStatus(): ToolExecutionResult {
        val liveSummary = liveStatusSummaryProvider?.invoke()?.trim()?.takeIf { it.isNotEmpty() }
        if (liveSummary != null) {
            return ToolExecutionResult(liveSummary, succeeded = true)
        }
        val livePair = liveSpeedInclineProvider?.invoke()
        val fetchedStatus = if (livePair == null) {
            try {
                api.getStatus()
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                null
            }
        } else {
            null
        }
        val rawProg = liveProgramProvider?.invoke() ?: try {
            api.getProgram()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            null
        }
        val projectedProg = rawProg?.let { timelineState?.project(it, clockMs()) ?: it }
        if (livePair == null && fetchedStatus == null && projectedProg == null) {
            return ToolExecutionResult(
                "Error executing get_status: unable to read treadmill status",
                succeeded = false,
            )
        }
        val lines = mutableListOf<String>()
        if (livePair != null) {
            lines += "Speed: ${"%.1f".format(safeNonNeg(livePair.first))} mph"
            lines += "Incline: ${"%.1f".format(safeNonNeg(livePair.second))}%"
        } else if (fetchedStatus != null) {
            val mph = if (fetchedStatus.emulate) fetchedStatus.emuSpeed / 10.0 else (fetchedStatus.speed ?: 0.0)
            val inc = if (fetchedStatus.emulate) fetchedStatus.emuIncline else (fetchedStatus.incline ?: 0.0)
            lines += "Speed: ${"%.1f".format(safeNonNeg(mph))} mph"
            lines += "Incline: ${"%.1f".format(safeNonNeg(inc))}%"
            lines += "Mode: ${if (fetchedStatus.emulate) "emulate" else "proxy"}"
        }
        val activeProgram = projectedProg?.program?.takeIf { it.intervals.isNotEmpty() }
        if (activeProgram != null) {
            lines += formatProgramOverview(
                program = activeProgram,
                running = projectedProg.running,
                paused = projectedProg.paused,
                currentInterval = projectedProg.currentInterval,
                intervalElapsed = projectedProg.intervalElapsed,
                totalElapsed = projectedProg.totalElapsed,
            )
        } else {
            lines += "Program: none running"
        }
        val notesBlock = workoutSessionNotes?.formattedContextBlock().orEmpty()
        if (notesBlock.isNotBlank()) {
            lines += notesBlock
        }
        return ToolExecutionResult(lines.joinToString("\n"), succeeded = true)
    }

    private suspend fun handleGenerateWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): ToolExecutionResult {
        val description = args["description"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        if (description.isEmpty()) return ToolExecutionResult("Missing workout description", succeeded = false)
        workoutSessionNotes?.recordUserNote(description)

        val program = resolveWorkoutProgram(description, isStale)
        if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
        if (program == null) return ToolExecutionResult("Workout generator is not configured", succeeded = false)
        api.loadProgram(program)
        timelineState?.clear()
        val overview = formatProgramOverview(program)
        return ToolExecutionResult(
            "Generated $overview. Loaded and ready to start.",
            succeeded = true,
        )
    }

    private suspend fun handleStartWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): ToolExecutionResult {
        val description = args["description"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        if (description.isNotEmpty()) {
            workoutSessionNotes?.recordUserNote(description)
            val program = resolveWorkoutProgram(description, isStale)
            if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
            if (program == null) return ToolExecutionResult("Workout generator is not configured", succeeded = false)
            api.loadProgram(program)
            timelineState?.clear()
            if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
            val state = api.startProgram()
            if (!state.running) {
                val reason = state.error?.takeIf { it.isNotBlank() } ?: "treadmill refused start"
                return ToolExecutionResult("Failed to start workout '${program.name}': $reason", succeeded = false)
            }
            onWorkoutStarted()
            val activeProgram = state.program?.takeIf { it.intervals.isNotEmpty() } ?: program
            val overview = formatProgramOverview(
                program = activeProgram,
                running = true,
                paused = state.paused,
                currentInterval = state.currentInterval,
                intervalElapsed = state.intervalElapsed,
                totalElapsed = state.totalElapsed,
            )
            return ToolExecutionResult("Started $overview", succeeded = true)
        }
        if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
        val state = api.startProgram()
        if (!state.running) {
            val reason = state.error?.takeIf { it.isNotBlank() }
                ?: "no program loaded or treadmill refused start"
            return ToolExecutionResult("Failed to start workout: $reason", succeeded = false)
        }
        onWorkoutStarted()
        val activeProgram = state.program?.takeIf { it.intervals.isNotEmpty() }
            ?: liveProgramProvider?.invoke()?.program?.takeIf { it.intervals.isNotEmpty() }
        if (activeProgram != null) {
            val overview = formatProgramOverview(
                program = activeProgram,
                running = true,
                paused = state.paused,
                currentInterval = state.currentInterval,
                intervalElapsed = state.intervalElapsed,
                totalElapsed = state.totalElapsed,
            )
            return ToolExecutionResult("Started $overview", succeeded = true)
        }
        val progName = state.program?.name?.ifBlank { null } ?: "loaded workout"
        return ToolExecutionResult("Started '$progName'", succeeded = true)
    }

    private suspend fun handleModifyWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): ToolExecutionResult {
        val steadyArg = args["steady"]?.let { el ->
            el is JsonPrimitive && !el.isString && el.booleanOrNull == true
        } == true
        val remainingMinutes = args["remaining_minutes"]?.jsonPrimitive?.doubleOrNull
        if (remainingMinutes != null && (remainingMinutes.isNaN() || remainingMinutes.isInfinite() || remainingMinutes < 0.2 || remainingMinutes > 240.0)) {
            return ToolExecutionResult("Remaining duration out of range (1-240 minutes)", succeeded = false)
        }
        val mphArg = args["mph"]?.jsonPrimitive?.doubleOrNull
        if (mphArg != null && (mphArg.isNaN() || mphArg.isInfinite() || mphArg < 0.5 || mphArg > 12.0)) {
            return ToolExecutionResult("Speed out of safe range (0.5-12.0 mph)", succeeded = false)
        }
        val inclineArg = args["incline"]?.jsonPrimitive?.doubleOrNull
        if (inclineArg != null && (inclineArg.isNaN() || inclineArg.isInfinite() || inclineArg < 0.0 || inclineArg > 15.0)) {
            return ToolExecutionResult("Incline out of safe range (0.0-15.0%)", succeeded = false)
        }
        val description = args["description"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        if (description.isNotEmpty()) {
            workoutSessionNotes?.recordUserNote(description)
        }

        val rawCurrent = liveProgramProvider?.invoke() ?: runCatching { api.getProgram() }.getOrNull()
        val current = rawCurrent?.let { timelineState?.project(it, clockMs()) ?: it }
        val activeProg = current?.program?.takeIf { it.intervals.isNotEmpty() }

        // Safety (P0): never start a stopped or paused belt from modify_workout.
        if (current == null || activeProg == null || !current.running) {
            return ToolExecutionResult(
                "No workout is currently running — use start_workout to start a new workout.",
                succeeded = false,
            )
        }
        if (current.paused) {
            return ToolExecutionResult(
                "Workout is currently paused — resume first before modifying, or ask to start a new workout.",
                succeeded = false,
            )
        }

        val initialSplit = ActiveRunTimelineState.splitAtNow(current)
        val curIv = activeProg.intervals[current.currentInterval.coerceIn(0, activeProg.intervals.lastIndex)]
        val (liveMph, liveInc) = liveSpeedInclineProvider?.invoke() ?: (curIv.speed to curIv.incline)
        val parsedSteady = description.takeIf { it.isNotEmpty() }?.let { SteadyStateWorkoutParser.tryBuild(it) }
        val isSteadyModify = steadyArg || description.isEmpty() || parsedSteady != null

        val targetRemainingSec = remainingMinutes?.let { (it * 60.0).roundToInt().coerceAtLeast(ActiveRunTimelineState.MIN_FUTURE_INTERVAL_SEC) }
            ?: parsedSteady?.intervals?.sumOf { it.duration }?.roundToInt()?.coerceAtLeast(ActiveRunTimelineState.MIN_FUTURE_INTERVAL_SEC)
            ?: initialSplit.remainingProgramSec

        val revision = timelineState?.beginMutation() ?: 0L

        val futureIntervals: List<Interval> = if (isSteadyModify) {
            val baseMph = mphArg
                ?: parsedSteady?.intervals?.firstOrNull()?.speed
                ?: liveMph.takeIf { it >= 0.5 }
                ?: curIv.speed.coerceAtLeast(0.5)
            val baseInc = inclineArg
                ?: parsedSteady?.intervals?.firstOrNull()?.incline
                ?: liveInc.coerceIn(0.0, 15.0)
            val roundedMph = (baseMph.coerceIn(0.5, 12.0) * 10.0).roundToInt() / 10.0
            val snappedInc = (baseInc.coerceIn(0.0, 15.0) * 2.0).roundToInt() / 2.0
            listOf(
                Interval(
                    name = ActiveRunTimelineState.holdIntervalName(roundedMph, snappedInc),
                    duration = targetRemainingSec.toDouble(),
                    speed = roundedMph,
                    incline = snappedInc,
                ),
            )
        } else {
            val generator = workoutGenerator
                ?: return ToolExecutionResult("Workout generator is not configured", succeeded = false)
            val remMin = (targetRemainingSec / 60.0).roundToInt().coerceAtLeast(1)
            val notesBlock = workoutSessionNotes?.formattedContextBlock().orEmpty()
            val prompt = buildString {
                append("Modify the REMAINING $remMin minutes ($targetRemainingSec seconds) of an in-progress workout. ")
                append("User is currently at ${"%.1f".format(liveMph)} mph and ${"%.1f".format(liveInc)}% incline (already warmed up — do NOT add a slow warm-up unless requested). ")
                append("Modification request: $description")
                if (notesBlock.isNotBlank()) {
                    append("\n\n")
                    append(notesBlock)
                }
            }
            val generated = generator(prompt)
            if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
            normalizeFutureIntervals(generated.intervals, targetRemainingSec, avoidFirstName = activeProg.intervals.firstOrNull()?.name)
        }

        if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
        if (timelineState != null && timelineState.currentRevision() != revision) {
            return ToolExecutionResult("Workout was updated by a newer change; skipping stale modification.", succeeded = false)
        }

        // Re-split right before sending so elapsed time during LLM generation is reflected accurately.
        val freshCurrent = (liveProgramProvider?.invoke() ?: current).let { timelineState?.project(it, clockMs()) ?: it }
        if (!freshCurrent.running || freshCurrent.paused) {
            return ToolExecutionResult("Workout is no longer running — modification cancelled.", succeeded = false)
        }
        val finalSplit = ActiveRunTimelineState.splitAtNow(freshCurrent)
        val progName = activeProg.name.trim().ifEmpty { "Workout" }.take(40)
        // Preserve manual=true on Quick Start / manual runs so Esp32Tap keeps LeaseKind::AppDeadman.
        val preserveManual = activeProg.manual == true
        val futureProgram = fitWithinBoardJsonBudget(
            Program(
                name = progName,
                manual = preserveManual,
                intervals = futureIntervals,
            ),
        )

        val prevSnapshot = timelineState?.snapshot()
        val optimistic = timelineState?.installSplice(
            prefix = finalSplit.walkedPrefix,
            futureProgram = futureProgram,
            nowMs = clockMs(),
            paused = false,
        )
        val boardState = try {
            replaceRunningProgramAtomically(api, futureProgram, isStale)
        } catch (e: CancellationException) {
            if (prevSnapshot != null) timelineState.rollbackIfRevision(revision, prevSnapshot)
            throw e
        } catch (e: Exception) {
            if (prevSnapshot != null) timelineState.rollbackIfRevision(revision, prevSnapshot)
            throw e
        }
        if (boardState == null ||
            !boardState.running ||
            isStale() ||
            (timelineState != null && timelineState.currentRevision() != revision)
        ) {
            if (prevSnapshot != null) timelineState.rollbackIfRevision(revision, prevSnapshot)
            val msg = when {
                isStale() -> STALE_STOP_REFUSAL
                timelineState != null && timelineState.currentRevision() != revision ->
                    "Workout was updated by a newer change; skipping stale modification."
                else -> "Failed to modify workout: ${boardState?.error?.takeIf { it.isNotBlank() } ?: "treadmill refused update"}"
            }
            return ToolExecutionResult(msg, succeeded = false)
        }
        val projected = timelineState?.project(boardState, clockMs()) ?: optimistic ?: boardState
        timelineState?.notifyProgramModified(projected)
        onProgramModified?.invoke(projected)
        onWorkoutStarted()
        val finalProg = projected.program?.takeIf { it.intervals.isNotEmpty() } ?: futureProgram
        val overview = formatProgramOverview(
            program = finalProg,
            running = projected.running,
            paused = projected.paused,
            currentInterval = projected.currentInterval,
            intervalElapsed = projected.intervalElapsed,
            totalElapsed = projected.totalElapsed,
        )
        return ToolExecutionResult("Modified workout from current position: $overview", succeeded = true)
    }

    private fun normalizeFutureIntervals(
        raw: List<Interval>,
        targetTotalSec: Int,
        avoidFirstName: String?,
    ): List<Interval> {
        val maxStagesForDuration = (targetTotalSec / ActiveRunTimelineState.MIN_FUTURE_INTERVAL_SEC)
            .coerceIn(1, ActiveRunTimelineState.MAX_BOARD_INTERVALS)
        val bounded = raw.take(maxStagesForDuration).ifEmpty {
            return listOf(
                Interval(
                    name = "Modified",
                    duration = targetTotalSec.toDouble(),
                    speed = 3.0,
                    incline = 0.0,
                ),
            )
        }
        val rawSum = bounded.sumOf { it.duration.coerceAtLeast(10.0) }.coerceAtLeast(10.0)
        val scale = targetTotalSec.toDouble() / rawSum
        val scaled = bounded.mapIndexed { idx, iv ->
            val dur = (iv.duration.coerceAtLeast(10.0) * scale).roundToInt()
                .coerceAtLeast(ActiveRunTimelineState.MIN_FUTURE_INTERVAL_SEC)
            var name = iv.name.trim().ifEmpty { "Stage ${idx + 1}" }.take(16)
            if (idx == 0 && !avoidFirstName.isNullOrBlank() && name == avoidFirstName) {
                name = "Mod $name".take(16)
            }
            Interval(
                name = name,
                duration = dur.toDouble(),
                speed = (iv.speed.coerceIn(0.5, 12.0) * 10.0).roundToInt() / 10.0,
                incline = (iv.incline.coerceIn(0.0, 15.0) * 2.0).roundToInt() / 2.0,
            )
        }.toMutableList()
        var diff = targetTotalSec - scaled.sumOf { it.duration.roundToInt() }
        // Distribute remainder safely without dropping any interval below MIN_FUTURE_INTERVAL_SEC.
        for (idx in scaled.lastIndex downTo 0) {
            if (diff == 0) break
            val cur = scaled[idx].duration.roundToInt()
            val next = (cur + diff).coerceAtLeast(ActiveRunTimelineState.MIN_FUTURE_INTERVAL_SEC)
            diff -= (next - cur)
            scaled[idx] = scaled[idx].copy(duration = next.toDouble())
        }
        return scaled
    }

    private fun fitWithinBoardJsonBudget(program: Program, maxBytes: Int = 2048): Program {
        var current = program
        fun encodedSize(p: Program): Int =
            com.precor.treadmill.di.AppJson.encodeToString(Program.serializer(), p)
                .toByteArray(Charsets.UTF_8).size
        while (encodedSize(current) > maxBytes && current.intervals.size > 1) {
            val list = current.intervals.toMutableList()
            // Prefer merging adjacent interior stages when >= 3 stages so any final cool-down stays intact.
            val mergeSecondIdx = if (list.size >= 3) list.lastIndex - 1 else list.lastIndex
            val second = list.removeAt(mergeSecondIdx)
            val first = list.removeAt(mergeSecondIdx - 1)
            list.add(mergeSecondIdx - 1, first.copy(duration = first.duration + second.duration))
            current = current.copy(intervals = list)
        }
        return current
    }

    private class LoadRejected(val reason: String) : Exception(reason)

    private class LoadedWorkout(val name: String, val program: Program?)

    /** One lookup step: not-found (404) falls through as null; any other failure, and cancellation, propagates. */
    private suspend fun <T : Any> lookupOrNull(block: suspend () -> T): T? = try {
        block()
    } catch (t: Throwable) {
        val unwrapped = PauseResumeController.unwrapProxyThrowable(t)
        if (unwrapped is CancellationException) throw unwrapped
        if (unwrapped is HttpException && unwrapped.code() == 404) null else throw unwrapped
    }

    /** `ok=false` is not-found unless the response names another reason ("Workout has no program"). */
    private fun acceptedOrNull(res: LoadHistoryResponse): LoadHistoryResponse? {
        if (res.ok) return res
        val err = res.error?.takeIf { it.isNotBlank() }
        if (err == null || err.contains("not found", ignoreCase = true)) return null
        throw LoadRejected(err)
    }

    private suspend fun <T> listOrEmpty(block: suspend () -> List<T>): List<T> = try {
        block()
    } catch (t: Throwable) {
        val unwrapped = PauseResumeController.unwrapProxyThrowable(t)
        if (unwrapped is CancellationException) throw unwrapped
        emptyList()
    }

    /** Loads by saved-workout id, history id, then by name. Null when nothing matched. */
    private suspend fun loadByIdOrName(idOrName: String): LoadedWorkout? {
        lookupOrNull { api.loadWorkout(idOrName) }?.let(::acceptedOrNull)?.let {
            return LoadedWorkout(it.program?.name ?: idOrName, it.program)
        }
        lookupOrNull { api.loadFromHistory(idOrName) }?.let(::acceptedOrNull)?.let {
            return LoadedWorkout(it.program?.name ?: idOrName, it.program)
        }
        val matchedSaved = listOrEmpty { api.getWorkouts() }.firstOrNull {
            it.name.equals(idOrName, ignoreCase = true) ||
                it.program?.name?.equals(idOrName, ignoreCase = true) == true
        }
        if (matchedSaved != null) {
            lookupOrNull { api.loadWorkout(matchedSaved.id) }?.let(::acceptedOrNull)?.let {
                val program = it.program ?: matchedSaved.program
                return LoadedWorkout(program?.name ?: matchedSaved.name, program)
            }
        }
        val matchedHistory = listOrEmpty { api.getHistory() }.firstOrNull {
            it.program?.name?.equals(idOrName, ignoreCase = true) == true
        }
        if (matchedHistory != null) {
            lookupOrNull { api.loadFromHistory(matchedHistory.id) }?.let(::acceptedOrNull)?.let {
                val program = it.program ?: matchedHistory.program
                return LoadedWorkout(program?.name ?: idOrName, program)
            }
        }
        return null
    }

    private suspend fun handleLoadWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): ToolExecutionResult {
        val idOrName = args["id"]?.jsonPrimitive?.contentOrNull?.trim()
            ?: args["name"]?.jsonPrimitive?.contentOrNull?.trim()
            ?: return ToolExecutionResult("Missing workout id", succeeded = false)
        // Default to true ONLY when omitted; any present non-boolean (0, null, "true") is false.
        val start = if ("start" !in args) {
            true
        } else {
            val el = args["start"]
            el is JsonPrimitive && !el.isString && el.booleanOrNull == true
        }

        // A board refusal (HTTP 409) or a rejected load is reported as a failure; cancellation propagates.
        val loaded = try {
            loadByIdOrName(idOrName)
        } catch (e: LoadRejected) {
            return ToolExecutionResult("Failed to load workout: ${e.reason}", succeeded = false)
        } catch (e: HttpException) {
            val reason = PauseResumeController.extractJsonError(PauseResumeController.readErrorBody(e))
                .ifBlank { "HTTP ${e.code()}" }
            return ToolExecutionResult("Failed to load workout: $reason", succeeded = false)
        }
        if (loaded == null) return ToolExecutionResult("Workout '$idOrName' not found", succeeded = false)
        val loadedName = loaded.name
        val loadedProgram = loaded.program
        timelineState?.clear()
        if (start) {
            if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
            val state = try {
                api.startProgram()
            } catch (e: HttpException) {
                val reason = PauseResumeController.extractJsonError(PauseResumeController.readErrorBody(e))
                    .ifBlank { "treadmill refused start" }
                return ToolExecutionResult("Loaded '$loadedName', but failed to start: $reason", succeeded = false)
            }
            if (!state.running) {
                val reason = state.error?.takeIf { it.isNotBlank() } ?: "treadmill refused start"
                return ToolExecutionResult("Loaded '$loadedName', but failed to start: $reason", succeeded = false)
            }
            onWorkoutStarted()
            val activeProgram = state.program?.takeIf { it.intervals.isNotEmpty() } ?: loadedProgram
            if (activeProgram != null && activeProgram.intervals.isNotEmpty()) {
                val overview = formatProgramOverview(
                    program = activeProgram,
                    running = true,
                    paused = state.paused,
                    currentInterval = state.currentInterval,
                    intervalElapsed = state.intervalElapsed,
                    totalElapsed = state.totalElapsed,
                )
                return ToolExecutionResult("Loaded and started $overview", succeeded = true)
            }
            return ToolExecutionResult("Loaded and started '$loadedName'", succeeded = true)
        }
        val activeProgram = loadedProgram?.takeIf { it.intervals.isNotEmpty() }
        if (activeProgram != null) {
            return ToolExecutionResult("Loaded (not started yet): ${formatProgramOverview(activeProgram)}", succeeded = true)
        }
        return ToolExecutionResult("Loaded '$loadedName' (not started yet)", succeeded = true)
    }
}
