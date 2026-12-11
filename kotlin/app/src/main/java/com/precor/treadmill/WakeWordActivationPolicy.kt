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
    val instantFirstBeatScore: Float = Float.POSITIVE_INFINITY,
) {
    OFF(
        key = "off",
        label = "Off",
        threshold = Float.POSITIVE_INFINITY,
        consecutiveFrames = Int.MAX_VALUE,
        peakScore = Float.POSITIVE_INFINITY,
        resetThreshold = Float.NEGATIVE_INFINITY,
        instantFirstBeatScore = Float.POSITIVE_INFINITY,
    ),
    LOW(
        key = "low",
        label = "Low",
        threshold = 0.85f,
        consecutiveFrames = 3,
        peakScore = 0.92f,
        resetThreshold = 0.45f,
        instantFirstBeatScore = Float.POSITIVE_INFINITY,
    ),
    BALANCED(
        key = "balanced",
        label = "Balanced",
        threshold = 0.82f,
        consecutiveFrames = 2,
        peakScore = 0.92f,
        resetThreshold = 0.38f,
        instantFirstBeatScore = 0.982f,
    ),
    HIGH(
        key = "high",
        label = "High",
        threshold = 0.65f,
        consecutiveFrames = 2,
        peakScore = 0.78f,
        resetThreshold = 0.30f,
        instantFirstBeatScore = 0.965f,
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
         * With our native ONNX runner calling instant reset() on all mel/embedding buffers
         * before re-arming, zero stale audio carries across sessions. Requiring 2 frames
         * (~160 ms) guards only against initial AudioRecord open transient pops.
         */
        const val FLUSH_FRAMES_REQUIRED = 2

        /** Minimum wall-clock warmup on initial listening start (AudioRecord open transient). */
        const val STARTUP_WARMUP_MS = 200L

        /** Post-TTS cooldown when Gemini actually spoke (covers AudioPlayer 1.5 s tail + room echo). */
        const val POST_TTS_COOLDOWN_MS = 1_800L

        /** Brief debounce after manual tap-stop or silent timeout when zero TTS played. */
        const val POST_MANUAL_STOP_COOLDOWN_MS = 400L

        /** Backoff if wake activation could not leave IDLE (e.g. server disconnected). */
        const val FAILED_ACTIVATION_REARM_MS = 3_000L

        /** Backward-compatible alias for post-TTS cooldown. */
        const val POST_VOICE_COOLDOWN_MS = POST_TTS_COOLDOWN_MS

        /** Backward-compatible alias for failed-activation backoff. */
        const val REARM_INTERVAL_MS = FAILED_ACTIVATION_REARM_MS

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
    private var lastActivationPeak = 0f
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

    /** Peak score observed across the streak that triggered the most recent activation. */
    @Synchronized
    fun lastActivationPeakScore(): Float = lastActivationPeak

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
    fun onVoiceSessionEnded(nowMs: Long, playedTts: Boolean = true) {
        waitingForListeningRestart = false
        val cooldownMs = if (playedTts) POST_TTS_COOLDOWN_MS else POST_MANUAL_STOP_COOLDOWN_MS
        suppressUntilMs = maxOf(suppressUntilMs, nowMs + cooldownMs)
        seenQuietBaseline = false
        resetStreak()
    }

    /**
     * Re-arms wake detection after a borderline Stage 1 spike is rejected by Stage 2 STT
     * verification, applying a brief cooldown so the same acoustic burst cannot re-trigger
     * without imposing the full 3 s failed-activation backoff.
     */
    @Synchronized
    fun onStage2Rejected(
        nowMs: Long,
        cooldownMs: Long = com.precor.treadmill.voice.WakeWordSecondStageVerifier.REJECT_COOLDOWN_MS,
    ) {
        waitingForListeningRestart = false
        suppressUntilMs = maxOf(suppressUntilMs, nowMs + cooldownMs)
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
            suppressUntilMs = maxOf(suppressUntilMs, nowMs + FAILED_ACTIVATION_REARM_MS)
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

        val sustainedMatch = consecutiveHits >= sensitivity.consecutiveFrames && streakPeak >= sensitivity.peakScore
        val instantFirstBeatMatch = consecutiveHits == 1 && score >= sensitivity.instantFirstBeatScore
        if (sustainedMatch || instantFirstBeatMatch) {
            lastActivationPeak = streakPeak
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
