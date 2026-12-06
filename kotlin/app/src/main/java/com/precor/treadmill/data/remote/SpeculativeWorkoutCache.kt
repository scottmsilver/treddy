package com.precor.treadmill.data.remote

import android.os.SystemClock
import com.precor.treadmill.data.remote.models.Program
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import java.util.Locale
import kotlin.math.abs

data class SpeculativeWorkoutHit(
    val program: Program,
    val elapsedMs: Long,
)

/**
 * Single-slot cancellable cache for parallel speculative workout generation.
 *
 * Launched at System 1 -> System 2 escalation time for creative/interval workout requests so
 * `gemini-3-flash-preview` runs concurrently with `gemini-4-live` tool-call planning (~500-700 ms
 * overlap). Strictly bounded by [ttlMs] (15 s) and immediately cancelled on StopFence trips,
 * `onPause`, disconnect, or session teardown.
 */
class SpeculativeWorkoutCache(
    private val ttlMs: Long = DEFAULT_TTL_MS,
    private val stopFence: StopFence = StopFence(),
    private val clockMs: () -> Long = { SystemClock.elapsedRealtime() },
) {
    companion object {
        const val DEFAULT_TTL_MS = 15_000L

        private val ACTION_CUES = Regex(
            "\\b(build|create|make|design|start|give|want|do|generate|plan|set\\s+up|load|run)\\b",
            RegexOption.IGNORE_CASE,
        )

        private val WORKOUT_CUES = Regex(
            "\\b(workout|intervals?|hills?|pyramid|hiit|hit|sprints?|tempo|5k|10k|" +
                "five\\s+k|ten\\s+k|fartlek|climb|climbing|progression|progressive|session|" +
                "program|training|cardio|run|jog|walk)\\b",
            RegexOption.IGNORE_CASE,
        )

        private val NON_WORKOUT_CUES = Regex(
            "^(what|why|how|when|where|who|should|is|are|can\\s+you\\s+explain|tell\\s+me)\\b",
            RegexOption.IGNORE_CASE,
        )

        private val DURATION_MIN_REGEX = Regex(
            "\\b(\\d+(?:\\.\\d+)?)\\s*(?:-|\\s)?\\s*(?:minutes?|mins?|min)\\b",
            RegexOption.IGNORE_CASE,
        )

        private val STOPWORDS = setOf(
            "a", "an", "the", "me", "my", "i", "please", "with", "for", "of", "and", "to",
            "on", "in", "at", "some", "build", "create", "make", "design", "start", "give",
            "want", "do", "generate", "plan", "set", "up", "load", "workout", "session",
            "program", "minute", "minutes", "min", "mins", "treadmill", "training",
        )

        private val TOKEN_SYNONYMS = mapOf(
            "hit" to "hiit",
            "hills" to "hill",
            "intervals" to "interval",
            "sprints" to "sprint",
            "peaks" to "peak",
            "climbs" to "climb",
            "climbing" to "climb",
            "progressive" to "progression",
            "runs" to "run",
            "running" to "run",
            "jogs" to "jog",
            "jogging" to "jog",
            "walks" to "walk",
            "walking" to "walk",
            "warmup" to "warm",
            "cooldown" to "cool",
        )

        /**
         * Returns true when an escalated transcript looks like a creative/interval workout
         * request that benefits from parallel REST workout generation (and is NOT already
         * handled locally in < 1 ms by [SteadyStateWorkoutParser]).
         */
        fun isSpeculativeWorkoutCandidate(transcript: String): Boolean {
            val trimmed = transcript.trim()
            if (trimmed.length < 8) return false
            if (NON_WORKOUT_CUES.containsMatchIn(trimmed)) return false
            if (SteadyStateWorkoutParser.tryBuild(trimmed) != null) return false
            return ACTION_CUES.containsMatchIn(trimmed) && WORKOUT_CUES.containsMatchIn(trimmed)
        }

        /**
         * Verifies that Gemini Live's tool-call [toolDescription] matches the user's escalated
         * [speculativeTranscript] closely enough to reuse the in-flight pre-generated program.
         */
        fun intentsMatch(speculativeTranscript: String, toolDescription: String): Boolean {
            val normSpec = SteadyStateWorkoutParser.normalizeSpokenNumbers(speculativeTranscript)
            val normTool = SteadyStateWorkoutParser.normalizeSpokenNumbers(toolDescription)
            if (normSpec.isBlank() || normTool.isBlank()) return false

            val specMin = SteadyStateWorkoutParser.extractDurationMinutes(normSpec)
                ?: DURATION_MIN_REGEX.find(normSpec)?.groupValues?.get(1)?.toDoubleOrNull()
            val toolMin = SteadyStateWorkoutParser.extractDurationMinutes(normTool)
                ?: DURATION_MIN_REGEX.find(normTool)?.groupValues?.get(1)?.toDoubleOrNull()
            if (specMin != null && toolMin != null && abs(specMin - toolMin) > 1.5) {
                return false
            }

            // Reject mismatched explicit target speeds (e.g. "8 mph" vs "4 mph").
            val specSpeeds = SteadyStateWorkoutParser.extractAllSpeedsMph(normSpec)
            val toolSpeeds = SteadyStateWorkoutParser.extractAllSpeedsMph(normTool)
            if (specSpeeds.isNotEmpty() && toolSpeeds.isNotEmpty()) {
                if (specSpeeds.size != toolSpeeds.size ||
                    specSpeeds.zip(toolSpeeds).any { (a, b) -> abs(a - b) > 0.25 }
                ) {
                    return false
                }
            }

            // Reject mismatched explicit target inclines (e.g. "10% incline" vs "2% incline").
            val specInclines = SteadyStateWorkoutParser.extractAllInclinesPct(normSpec)
            val toolInclines = SteadyStateWorkoutParser.extractAllInclinesPct(normTool)
            if (specInclines.isNotEmpty() && toolInclines.isNotEmpty()) {
                if (specInclines.size != toolInclines.size ||
                    specInclines.zip(toolInclines).any { (a, b) -> abs(a - b) > 0.5 }
                ) {
                    return false
                }
            }

            val specTokens = extractContentTokens(normSpec)
            val toolTokens = extractContentTokens(normTool)
            if (specTokens.isEmpty() || toolTokens.isEmpty()) return false

            val shared = specTokens.intersect(toolTokens).size
            if (shared == 0) return false
            val minSize = minOf(specTokens.size, toolTokens.size)
            val overlap = shared.toDouble() / minSize.toDouble()
            return overlap >= 0.33 || shared >= 2
        }

        private fun extractContentTokens(normalized: String): Set<String> =
            normalized
                .replace(Regex("\\b5\\s+k\\b"), "5k")
                .replace(Regex("\\b10\\s+k\\b"), "10k")
                .split(Regex("[^a-z0-9]+"))
                .asSequence()
                .map { it.lowercase(Locale.ROOT).trim() }
                // Exclude pure numbers (durations are checked separately) so matching "20" alone
                // never causes "20 min hill climb" to match "20 min flat speed pyramid".
                .filter { it.isNotEmpty() && !it.all(Char::isDigit) && it !in STOPWORDS }
                .map { TOKEN_SYNONYMS[it] ?: it }
                .toSet()
    }

    private data class Entry(
        val transcript: String,
        val createdAtMs: Long,
        val stopEpoch: Long,
        val deferred: Deferred<Program>,
    )

    private val lock = Any()
    private var current: Entry? = null

    val hasPending: Boolean
        get() = synchronized(lock) { current != null }

    fun launch(
        scope: CoroutineScope,
        transcript: String,
        stopEpoch: Long = stopFence.current(),
        generate: suspend (String) -> Program,
    ) {
        val startedAt = clockMs()
        val deferred = scope.async(Dispatchers.IO) {
            generate(transcript)
        }
        val previous = synchronized(lock) {
            val old = current
            current = Entry(
                transcript = transcript,
                createdAtMs = startedAt,
                stopEpoch = stopEpoch,
                deferred = deferred,
            )
            old
        }
        previous?.deferred?.cancel()
    }

    /**
     * Atomically consumes and awaits any matching, non-expired speculative workout job.
     * Returns `null` on miss, mismatch, expiry, StopFence trip, staleness, or upstream failure
     * (caller checks `isStale()` before falling back to a fresh REST `generateWorkout` call).
     */
    suspend fun tryAwait(
        description: String,
        isStale: () -> Boolean = { false },
    ): SpeculativeWorkoutHit? {
        if (isStale()) {
            cancelAll()
            return null
        }
        val entry = synchronized(lock) {
            current.also { current = null }
        } ?: return null

        val ageMs = clockMs() - entry.createdAtMs
        if (stopFence.isStale(entry.stopEpoch) ||
            ageMs < 0L ||
            ageMs > ttlMs ||
            !intentsMatch(entry.transcript, description)
        ) {
            entry.deferred.cancel()
            return null
        }

        val program = try {
            entry.deferred.await()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            return null
        }

        if (isStale() || stopFence.isStale(entry.stopEpoch)) return null
        val elapsedMs = (clockMs() - entry.createdAtMs).coerceAtLeast(0L)
        return SpeculativeWorkoutHit(program = program, elapsedMs = elapsedMs)
    }

    fun cancelAll() {
        val toCancel = synchronized(lock) {
            current.also { current = null }
        }
        toCancel?.deferred?.cancel()
    }
}
