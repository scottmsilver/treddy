package com.precor.treadmill

/**
 * User-selectable sensitivity presets for hands-free "Hey Treddy" wake-word activation.
 *
 * UI labels stay human-centered (never exposing internal model names or raw numeric scores).
 */
enum class WakeWordSensitivity(
    val key: String,
    val label: String,
    val threshold: Float,
    val consecutiveFrames: Int,
    val peakScore: Float,
    val resetThreshold: Float,
) {
    OFF(
        key = "off",
        label = "Off",
        threshold = Float.POSITIVE_INFINITY,
        consecutiveFrames = Int.MAX_VALUE,
        peakScore = Float.POSITIVE_INFINITY,
        resetThreshold = Float.NEGATIVE_INFINITY,
    ),
    LOW(
        key = "low",
        label = "Low",
        threshold = 0.78f,
        consecutiveFrames = 3,
        peakScore = 0.86f,
        resetThreshold = 0.65f,
    ),
    BALANCED(
        key = "balanced",
        label = "Balanced",
        threshold = 0.77f,
        consecutiveFrames = 2,
        peakScore = 0.84f,
        resetThreshold = 0.62f,
    ),
    HIGH(
        key = "high",
        label = "High",
        threshold = 0.72f,
        consecutiveFrames = 2,
        peakScore = 0.80f,
        resetThreshold = 0.58f,
    );

    val isEnabled: Boolean get() = this != OFF

    companion object {
        val DEFAULT: WakeWordSensitivity = BALANCED

        fun fromKey(key: String?): WakeWordSensitivity =
            entries.firstOrNull { it.key.equals(key?.trim(), ignoreCase = true) } ?: DEFAULT
    }
}

/**
 * Filters noisy frames, stale audio/embedding buffers, TTS speaker echo, and repeated
 * wake-word detections on top of the per-frame score stream (~80 ms per frame).
 */
internal class WakeWordActivationPolicy(
    initialSensitivity: WakeWordSensitivity = WakeWordSensitivity.DEFAULT,
) {
    companion object {
        val MINIMUM_SCORE: Float = WakeWordSensitivity.DEFAULT.threshold

        /**
         * OpenWakeWord's AudioProcessor keeps a 76-frame mel window (10 x 80 ms steps)
         * feeding a 16-frame embedding window (16 x 80 ms steps) and never clears those
         * buffers on stop(). Requiring 26 processed frames (~2.08 s) guarantees 100% of
         * the classifier input is fresh post-resume audio even if CPU inference lags.
         */
        const val FLUSH_FRAMES_REQUIRED = 26

        /** Minimum wall-clock warmup on every listening start (AudioRecord open pop + flush). */
        const val STARTUP_WARMUP_MS = 2_200L

        /** Post-voice-session cooldown (covers AudioPlayer's 1.5 s tail drain + room TTS echo). */
        const val POST_VOICE_COOLDOWN_MS = 4_000L

        /** Refractory cooldown after a wake-word activation returns to listening. */
        const val REARM_INTERVAL_MS = 10_000L

        /** Max gap between adjacent 80 ms frames before resetting an in-progress streak. */
        const val MAX_STREAK_GAP_MS = 300L

        /**
         * Minimum spacing between distinct 80 ms feature frames.
         * Guards against short AudioRecord.read() bursts re-scoring the same feature window
         * multiple times inside a single 80 ms hop.
         */
        const val MIN_FRAME_INTERVAL_MS = 50L
    }

    private var sensitivity: WakeWordSensitivity = initialSensitivity
    private var listening = false
    private var waitingForListeningRestart = false
    private var suppressUntilMs = Long.MIN_VALUE
    private var framesSinceListeningStarted = 0
    private var lastAcceptedFrameMs = Long.MIN_VALUE
    private var seenQuietBaseline = false
    private var consecutiveHits = 0
    private var streakPeak = 0f
    private var lastScoreMs = Long.MIN_VALUE
    private var handoffGeneration = 0L

    @Synchronized
    fun setSensitivity(next: WakeWordSensitivity) {
        if (sensitivity == next) return
        sensitivity = next
        seenQuietBaseline = false
        resetStreak()
        if (!next.isEnabled) {
            listening = false
            framesSinceListeningStarted = 0
            lastAcceptedFrameMs = Long.MIN_VALUE
        }
    }

    @Synchronized
    fun currentSensitivity(): WakeWordSensitivity = sensitivity

    @Synchronized
    fun currentHandoffGeneration(): Long = handoffGeneration

    @Synchronized
    fun invalidatePendingHandoffs() {
        handoffGeneration++
    }

    @Synchronized
    fun isHandoffCurrent(generation: Long): Boolean = generation == handoffGeneration

    @Synchronized
    fun onListeningStopped() {
        listening = false
        framesSinceListeningStarted = 0
        lastAcceptedFrameMs = Long.MIN_VALUE
        seenQuietBaseline = false
        resetStreak()
    }

    @Synchronized
    fun onVoiceSessionEnded(nowMs: Long) {
        suppressUntilMs = maxOf(suppressUntilMs, nowMs + POST_VOICE_COOLDOWN_MS)
        seenQuietBaseline = false
        resetStreak()
    }

    @Synchronized
    fun onListeningStarted(nowMs: Long) {
        listening = true
        framesSinceListeningStarted = 0
        lastAcceptedFrameMs = Long.MIN_VALUE
        seenQuietBaseline = false
        resetStreak()
        if (waitingForListeningRestart) {
            waitingForListeningRestart = false
            suppressUntilMs = maxOf(suppressUntilMs, nowMs + REARM_INTERVAL_MS)
        } else {
            suppressUntilMs = maxOf(suppressUntilMs, nowMs + STARTUP_WARMUP_MS)
        }
    }

    @Synchronized
    fun shouldActivate(score: Float, nowMs: Long): Boolean {
        if (!sensitivity.isEnabled || !listening || waitingForListeningRestart) {
            resetStreak()
            return false
        }
        if (!score.isFinite()) {
            resetStreak()
            return false
        }
        if (lastAcceptedFrameMs != Long.MIN_VALUE && (nowMs < lastAcceptedFrameMs || nowMs - lastAcceptedFrameMs < MIN_FRAME_INTERVAL_MS)) {
            return false
        }
        lastAcceptedFrameMs = nowMs

        if (framesSinceListeningStarted < FLUSH_FRAMES_REQUIRED) {
            framesSinceListeningStarted++
        }
        if (framesSinceListeningStarted < FLUSH_FRAMES_REQUIRED) {
            resetStreak()
            return false
        }

        if (score < sensitivity.resetThreshold) {
            seenQuietBaseline = true
            resetStreak()
            return false
        }

        if (nowMs < suppressUntilMs) {
            // Score is elevated during cooldown (e.g. TTS echo tail); require dropping
            // back to quiet baseline before a new utterance can activate.
            seenQuietBaseline = false
            resetStreak()
            return false
        }

        if (!seenQuietBaseline) {
            resetStreak()
            return false
        }

        if (score < sensitivity.threshold) {
            resetStreak()
            return false
        }

        if (lastScoreMs != Long.MIN_VALUE && (nowMs < lastScoreMs || nowMs - lastScoreMs > MAX_STREAK_GAP_MS)) {
            resetStreak()
        }
        lastScoreMs = nowMs
        consecutiveHits++
        streakPeak = maxOf(streakPeak, score)

        if (consecutiveHits >= sensitivity.consecutiveFrames && streakPeak >= sensitivity.peakScore) {
            waitingForListeningRestart = true
            seenQuietBaseline = false
            resetStreak()
            return true
        }
        return false
    }

    private fun resetStreak() {
        consecutiveHits = 0
        streakPeak = 0f
        lastScoreMs = Long.MIN_VALUE
    }
}
