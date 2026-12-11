package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.ExtendRequest
import com.precor.treadmill.data.remote.models.InclineRequest
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.SpeedRequest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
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
 * Executes AI coach / voice tool calls directly against standard treadmill REST
 * endpoints (`/api/speed`, `/api/incline`, `/api/program/...`, `/api/workouts/...`).
 *
 * Used in offboarded mode (Esp32Tap) so neither voice nor text coach relies on
 * ESP32 `/api/tool`, `/api/chat`, or `/api/program/generate`.
 */
class TreadmillToolExecutor(
    private val api: TreadmillApi,
    private val workoutGenerator: (suspend (String) -> Program)? = null,
    private val speculativeWorkoutCache: SpeculativeWorkoutCache? = null,
    private val onWorkoutStarted: () -> Unit = {},
    private val onStopTripped: () -> Unit = {},
    private val onCloseMic: () -> Unit = {},
    private val onWorkoutGenerated: (source: String, elapsedMs: Long) -> Unit = { _, _ -> },
    /** Live `/ws` state supplier so emergency stop never awaits REST_BASE_URL `getProgram()`. */
    private val isProgramRunningUnpaused: (() -> Boolean)? = null,
    /** Live `/ws` state supplier returning true when program is already paused at rest (`speed <= 0.05`). */
    private val isProgramPausedAtRest: (() -> Boolean)? = null,
    /** Live `/ws` program supplier for instant read-only `get_workout` inspection (falls back to `api.getProgram()`). */
    private val liveProgramProvider: (() -> ProgramMessage?)? = null,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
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
        if (name != "stop_treadmill" && name != "pause_program" && name != "pause" && name != "close_mic" && name != "get_workout" && isStale()) {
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
                "pause_program", "pause" -> handlePause()
                "resume_program", "resume" -> handleResume()
                "skip_interval" -> handleSkip()
                "prev_interval" -> handlePrev()
                "extend_interval" -> handleExtend(args)
                "generate_workout" -> handleGenerateWorkout(args, isStale)
                "start_workout" -> handleStartWorkout(args, isStale)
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
        api.setSpeed(SpeedRequest(rounded))
        return ToolExecutionResult("Speed set to $rounded mph", succeeded = true)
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
        return ToolExecutionResult("Incline set to $snapped%", succeeded = true)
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
            if (!reset && isProgramPausedAtRest?.invoke() == true) {
                return@withContext ToolExecutionResult(
                    "Treadmill is already paused — say reset to end the workout",
                    succeeded = true,
                )
            }
            if (!reset && isProgramRunningUnpaused?.invoke() == true) {
                val pausedRes = runCatching { api.pauseProgram() }.getOrNull()
                if (pausedRes != null && pausedRes.error.isNullOrBlank() && pausedRes.paused) {
                    return@withContext ToolExecutionResult(
                        "Treadmill stopped — paused so you can resume",
                        succeeded = true,
                    )
                }
            }
            // Fail-safe guarantee: if reset=true, state unknown/not running-unpaused, or pauseProgram()
            // threw / did not confirm paused=true (including concurrent pause toggle races),
            // IMMEDIATELY call api.stopProgram() on STOP_LANE so belt stops to 0.0 mph.
            api.stopProgram()
            ToolExecutionResult("Treadmill stopped", succeeded = true)
        }
    }

    private suspend fun handlePause(): ToolExecutionResult {
        val current = runCatching { api.getProgram() }.getOrNull()
            ?: return ToolExecutionResult("Unable to verify program state; pause refused for safety", succeeded = false)
        if (!current.running) return ToolExecutionResult("No program running", succeeded = false)
        if (current.paused) {
            onStopTripped()
            return ToolExecutionResult("Program already paused", succeeded = true)
        }
        // Trip StopFence on pause so queued 150 ms speed debounces / stale voice actions cannot restart a paused belt.
        onStopTripped()
        val res = api.pauseProgram()
        if (!res.error.isNullOrBlank() || !res.paused) {
            val reason = res.error?.takeIf { it.isNotBlank() } ?: "treadmill did not confirm pause"
            return ToolExecutionResult("Failed to pause program: $reason", succeeded = false)
        }
        return ToolExecutionResult("Program paused", succeeded = true)
    }

    private suspend fun handleResume(): ToolExecutionResult {
        val current = runCatching { api.getProgram() }.getOrNull()
            ?: return ToolExecutionResult("Unable to verify program state; resume refused for safety", succeeded = false)
        if (!current.running || !current.paused) return ToolExecutionResult("No paused program", succeeded = false)
        val res = api.pauseProgram()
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
        val program = generator(description)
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
        val program = state.program
        if (program == null || program.intervals.isEmpty()) {
            return ToolExecutionResult("No workout program is currently running or loaded.", succeeded = true)
        }
        return ToolExecutionResult(
            formatProgramOverview(
                program = program,
                running = state.running,
                paused = state.paused,
                currentInterval = state.currentInterval,
                intervalElapsed = state.intervalElapsed,
                totalElapsed = state.totalElapsed,
            ),
            succeeded = true,
        )
    }

    private suspend fun handleGenerateWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): ToolExecutionResult {
        val description = args["description"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        if (description.isEmpty()) return ToolExecutionResult("Missing workout description", succeeded = false)

        val program = resolveWorkoutProgram(description, isStale)
        if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
        if (program == null) return ToolExecutionResult("Workout generator is not configured", succeeded = false)
        api.loadProgram(program)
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
            val program = resolveWorkoutProgram(description, isStale)
            if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
            if (program == null) return ToolExecutionResult("Workout generator is not configured", succeeded = false)
            api.loadProgram(program)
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

        var loadedName: String? = null
        var loadedProgram: Program? = null
        val savedAttempt = runCatching { api.loadWorkout(idOrName) }.getOrNull()
        if (savedAttempt?.ok == true) {
            loadedProgram = savedAttempt.program
            loadedName = savedAttempt.program?.name ?: idOrName
        }

        if (loadedName == null) {
            val histAttempt = runCatching { api.loadFromHistory(idOrName) }.getOrNull()
            if (histAttempt?.ok == true) {
                loadedProgram = histAttempt.program
                loadedName = histAttempt.program?.name ?: idOrName
            }
        }

        if (loadedName == null) {
            val saved = runCatching { api.getWorkouts() }.getOrDefault(emptyList())
            val matchedSaved = saved.firstOrNull {
                it.name.equals(idOrName, ignoreCase = true) ||
                    it.program?.name?.equals(idOrName, ignoreCase = true) == true
            }
            if (matchedSaved != null) {
                val res = api.loadWorkout(matchedSaved.id)
                if (res.ok) {
                    loadedProgram = res.program ?: matchedSaved.program
                    loadedName = loadedProgram?.name ?: matchedSaved.name
                }
            }
        }

        if (loadedName == null) {
            val history = runCatching { api.getHistory() }.getOrDefault(emptyList())
            val matchedHistory = history.firstOrNull {
                it.program?.name?.equals(idOrName, ignoreCase = true) == true
            }
            if (matchedHistory != null) {
                val res = api.loadFromHistory(matchedHistory.id)
                if (res.ok) {
                    loadedProgram = res.program ?: matchedHistory.program
                    loadedName = loadedProgram?.name ?: idOrName
                }
            }
        }

        if (loadedName == null) return ToolExecutionResult("Workout '$idOrName' not found", succeeded = false)
        if (start) {
            if (isStale()) return ToolExecutionResult(STALE_STOP_REFUSAL, succeeded = false)
            val state = api.startProgram()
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
