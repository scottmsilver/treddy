package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.ExtendRequest
import com.precor.treadmill.data.remote.models.InclineRequest
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.SpeedRequest
import kotlinx.coroutines.CancellationException
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import java.io.IOException
import kotlin.math.roundToInt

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
    private val onWorkoutStarted: () -> Unit = {},
) {
    companion object {
        const val STALE_STOP_REFUSAL = "Refused: treadmill was stopped while the request was in flight."
    }

    suspend fun execute(
        name: String,
        args: Map<String, JsonElement>,
        isStale: () -> Boolean = { false },
    ): String {
        if (name != "stop_treadmill" && isStale()) {
            return STALE_STOP_REFUSAL
        }
        return try {
            when (name) {
                "set_speed" -> handleSetSpeed(args)
                "set_incline" -> handleSetIncline(args)
                "stop_treadmill" -> handleStop()
                "pause_program", "pause" -> handlePause()
                "resume_program", "resume" -> handleResume()
                "skip_interval" -> handleSkip()
                "prev_interval" -> handlePrev()
                "extend_interval" -> handleExtend(args)
                "generate_workout" -> handleGenerateWorkout(args, isStale)
                "start_workout" -> handleStartWorkout(args, isStale)
                "load_workout" -> handleLoadWorkout(args, isStale)
                "add_time" -> "Adding extra intervals is not supported directly on this treadmill; use extend_interval instead"
                else -> "Unsupported tool: $name"
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            // Surface controlled, neutral I/O status messages without raw secrets/headers.
            val msg = e.message?.takeIf { it.startsWith("AI coach ") || it.startsWith("Generated workout ") || it.startsWith("Empty workout ") || it.startsWith("Malformed workout ") }
            if (msg != null) "Error executing $name: $msg" else "Error executing $name: request failed"
        } catch (e: IllegalArgumentException) {
            val msg = e.message?.takeIf { it.startsWith("Invalid API key") || it.startsWith("Missing AI coach") || it.startsWith("Live session token") }
            if (msg != null) "Error executing $name: $msg" else "Error executing $name: invalid arguments"
        } catch (_: Exception) {
            "Error executing $name: request failed"
        }
    }

    private suspend fun handleSetSpeed(args: Map<String, JsonElement>): String {
        val raw = args["mph"]?.jsonPrimitive?.doubleOrNull
            ?: return "Invalid speed value"
        if (raw.isNaN() || raw.isInfinite() || raw < 0.0 || raw > 12.0) {
            return "Speed out of safe range (0.0-12.0 mph)"
        }
        val rounded = (raw * 10.0).roundToInt() / 10.0
        api.setSpeed(SpeedRequest(rounded))
        return "Speed set to $rounded mph"
    }

    private suspend fun handleSetIncline(args: Map<String, JsonElement>): String {
        val raw = args["incline"]?.jsonPrimitive?.doubleOrNull
            ?: return "Invalid incline value"
        if (raw.isNaN() || raw.isInfinite() || raw < 0.0 || raw > 15.0) {
            return "Incline out of safe range (0.0-15.0%)"
        }
        // Safety: enforce 0..15% in 0.5% steps (mirrors server.py / TreadmillViewModel).
        val snapped = (raw * 2.0).roundToInt() / 2.0
        api.setIncline(InclineRequest(snapped))
        return "Incline set to $snapped%"
    }

    private suspend fun handleStop(): String {
        api.stopProgram()
        return "Treadmill stopped"
    }

    private suspend fun handlePause(): String {
        val current = runCatching { api.getProgram() }.getOrNull()
            ?: return "Unable to verify program state; pause refused for safety"
        if (!current.running) return "No program running"
        if (current.paused) return "Program already paused"
        api.pauseProgram()
        return "Program paused"
    }

    private suspend fun handleResume(): String {
        val current = runCatching { api.getProgram() }.getOrNull()
            ?: return "Unable to verify program state; resume refused for safety"
        if (!current.running || !current.paused) return "No paused program"
        val res = api.pauseProgram()
        if (!res.error.isNullOrBlank() || !res.running || res.paused) {
            val reason = res.error?.takeIf { it.isNotBlank() } ?: "treadmill refused resume"
            return "Failed to resume program: $reason"
        }
        onWorkoutStarted()
        return "Program resumed"
    }

    private suspend fun handleSkip(): String {
        val state = api.skipInterval()
        val nextName = state.program?.intervals?.getOrNull(state.currentInterval)?.name
        return if (nextName != null) "Skipped to: $nextName" else "Skipped interval"
    }

    private suspend fun handlePrev(): String {
        val state = api.prevInterval()
        val prevName = state.program?.intervals?.getOrNull(state.currentInterval)?.name
        return if (prevName != null) "Returned to: $prevName" else "Returned to previous interval"
    }

    private suspend fun handleExtend(args: Map<String, JsonElement>): String {
        val raw = args["seconds"]?.jsonPrimitive?.intOrNull
            ?: args["seconds"]?.jsonPrimitive?.doubleOrNull?.roundToInt()
            ?: return "Invalid seconds value"
        val secs = raw.coerceIn(-3600, 3600)
        val res = api.extendInterval(ExtendRequest(secs))
        if (!res.error.isNullOrBlank()) {
            return "Failed to adjust interval: ${res.error}"
        }
        val sign = if (secs > 0) "+" else ""
        return "Adjusted current interval by ${sign}${secs}s"
    }

    private suspend fun handleGenerateWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): String {
        val description = args["description"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        if (description.isEmpty()) return "Missing workout description"
        val generator = workoutGenerator ?: return "Workout generator is not configured"

        val program = generator(description)
        if (isStale()) return STALE_STOP_REFUSAL
        api.loadProgram(program)
        val mins = (program.intervals.sumOf { it.duration } / 60.0).roundToInt()
        val summary = program.intervals.take(6).joinToString(", ") { iv ->
            "${iv.name} (${(iv.duration / 60.0).roundToInt()}m, ${iv.speed}mph, ${iv.incline}%)"
        }
        return "Generated '${program.name}': ${program.intervals.size} intervals, $mins min ($summary). Loaded and ready; call start_workout immediately if the user already asked or confirmed to start, otherwise ask."
    }

    private suspend fun handleStartWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): String {
        val description = args["description"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        if (description.isNotEmpty() && workoutGenerator != null) {
            val program = workoutGenerator.invoke(description)
            if (isStale()) return STALE_STOP_REFUSAL
            api.loadProgram(program)
            if (isStale()) return STALE_STOP_REFUSAL
            val state = api.startProgram()
            if (!state.running) {
                val reason = state.error?.takeIf { it.isNotBlank() } ?: "treadmill refused start"
                return "Failed to start workout '${program.name}': $reason"
            }
            onWorkoutStarted()
            val mins = (program.intervals.sumOf { it.duration } / 60.0).roundToInt()
            return "Started '${program.name}': ${program.intervals.size} intervals, $mins min"
        }
        if (isStale()) return STALE_STOP_REFUSAL
        val state = api.startProgram()
        if (!state.running) {
            val reason = state.error?.takeIf { it.isNotBlank() }
                ?: "no program loaded or treadmill refused start"
            return "Failed to start workout: $reason"
        }
        onWorkoutStarted()
        val progName = state.program?.name?.ifBlank { null } ?: "loaded workout"
        return "Started '$progName'"
    }

    private suspend fun handleLoadWorkout(
        args: Map<String, JsonElement>,
        isStale: () -> Boolean,
    ): String {
        val idOrName = args["id"]?.jsonPrimitive?.contentOrNull?.trim()
            ?: args["name"]?.jsonPrimitive?.contentOrNull?.trim()
            ?: return "Missing workout id"
        // Default to true ONLY when omitted; any present non-boolean (0, null, "true") is false.
        val start = if ("start" !in args) {
            true
        } else {
            val el = args["start"]
            el is JsonPrimitive && !el.isString && el.booleanOrNull == true
        }

        var loadedName: String? = null
        val savedAttempt = runCatching { api.loadWorkout(idOrName) }.getOrNull()
        if (savedAttempt?.ok == true) {
            loadedName = savedAttempt.program?.name ?: idOrName
        }

        if (loadedName == null) {
            val histAttempt = runCatching { api.loadFromHistory(idOrName) }.getOrNull()
            if (histAttempt?.ok == true) {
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
                if (res.ok) loadedName = res.program?.name ?: matchedSaved.name
            }
        }

        if (loadedName == null) {
            val history = runCatching { api.getHistory() }.getOrDefault(emptyList())
            val matchedHistory = history.firstOrNull {
                it.program?.name?.equals(idOrName, ignoreCase = true) == true
            }
            if (matchedHistory != null) {
                val res = api.loadFromHistory(matchedHistory.id)
                if (res.ok) loadedName = res.program?.name ?: idOrName
            }
        }

        if (loadedName == null) return "Workout '$idOrName' not found"
        if (start) {
            if (isStale()) return STALE_STOP_REFUSAL
            val state = api.startProgram()
            if (!state.running) {
                val reason = state.error?.takeIf { it.isNotBlank() } ?: "treadmill refused start"
                return "Loaded '$loadedName', but failed to start: $reason"
            }
            onWorkoutStarted()
            return "Loaded and started '$loadedName'"
        }
        return "Loaded '$loadedName' (not started yet)"
    }
}
