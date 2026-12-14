package com.precor.treadmill.voice

/**
 * Lightweight pre-wake background video / podcast detector driven by idle 128 ms mic samples.
 *
 * Uses a pre-allocated ring buffer (zero per-chunk allocations) and evaluates the lookback
 * window `[nowMs - WINDOW_LOOKBACK_MS, nowMs - WAKE_LEAD_EXCLUSION_MS]`, explicitly excluding
 * the trailing 1.5 s right before `"Hey Treddy"` so the user's own wake phrase never counts
 * as background media.
 *
 * Pure treadmill belt / incline motor noise scores `< 0.15` on Silero VAD (0% speech duty
 * cycle), whereas a phone or tablet on the console playing a video or podcast produces
 * sustained or multi-burst human dialogue across the pre-wake window.
 */
internal class BackgroundMediaDetector(
    private val capacity: Int = DEFAULT_CAPACITY,
) {
    companion object {
        const val DEFAULT_CAPACITY = 160 // ~20.5 s at 128 ms/chunk
        const val WINDOW_LOOKBACK_MS = 16_000L
        const val WAKE_LEAD_EXCLUSION_MS = 1_500L
        const val MIN_SAMPLES_IN_WINDOW = 20 // ~2.5 s of idle observation
        const val SPEECH_PROB_THRESHOLD = 0.35f
        const val SPEECH_MIN_RMS = 320
        const val MEDIA_DUTY_CYCLE_THRESHOLD = 0.18f
        const val MIN_SEGMENT_CHUNKS = 3 // 384 ms
        const val MIN_GAP_CHUNKS = 3 // 384 ms
        const val MIN_DISTINCT_SEGMENTS = 2
    }

    private val timestamps = LongArray(capacity)
    private val probs = FloatArray(capacity)
    private val rmsValues = IntArray(capacity)
    private var head = 0
    private var count = 0

    @Synchronized
    fun reset() {
        head = 0
        count = 0
    }

    /** Records a single idle (wake-word listening) chunk sample. */
    @Synchronized
    fun recordIdleSample(nowMs: Long, speechProb: Float, postFilterRms: Int) {
        if (!speechProb.isFinite()) return
        timestamps[head] = nowMs
        probs[head] = speechProb
        rmsValues[head] = postFilterRms
        head = (head + 1) % capacity
        if (count < capacity) count++
    }

    /**
     * Returns true if sustained or multi-burst human speech was present in the room during
     * `[nowMs - WINDOW_LOOKBACK_MS, nowMs - WAKE_LEAD_EXCLUSION_MS]`.
     */
    @Synchronized
    fun isBackgroundMediaPlaying(nowMs: Long): Boolean {
        if (count < MIN_SAMPLES_IN_WINDOW) return false
        val windowStart = nowMs - WINDOW_LOOKBACK_MS
        val windowEnd = nowMs - WAKE_LEAD_EXCLUSION_MS
        if (windowEnd <= windowStart) return false

        val oldest = (head - count + capacity) % capacity
        var totalSamples = 0
        var speechSamples = 0
        var currentSpeechRun = 0
        var currentGapRun = MIN_GAP_CHUNKS // allow first segment immediately
        var distinctSegments = 0
        var segmentCountedInRun = false

        for (i in 0 until count) {
            val idx = (oldest + i) % capacity
            val ts = timestamps[idx]
            if (ts < windowStart || ts > windowEnd) continue

            totalSamples++
            val isSpeech = probs[idx] >= SPEECH_PROB_THRESHOLD && rmsValues[idx] >= SPEECH_MIN_RMS
            if (isSpeech) {
                speechSamples++
                currentSpeechRun++
                if (!segmentCountedInRun && currentSpeechRun >= MIN_SEGMENT_CHUNKS && currentGapRun >= MIN_GAP_CHUNKS) {
                    distinctSegments++
                    segmentCountedInRun = true
                }
            } else {
                if (currentSpeechRun > 0) {
                    currentSpeechRun = 0
                    currentGapRun = 1
                    segmentCountedInRun = false
                } else {
                    currentGapRun++
                }
            }
        }

        if (totalSamples < MIN_SAMPLES_IN_WINDOW) return false
        val dutyCycle = speechSamples.toFloat() / totalSamples.toFloat()
        return dutyCycle >= MEDIA_DUTY_CYCLE_THRESHOLD || distinctSegments >= MIN_DISTINCT_SEGMENTS
    }
}
