package com.precor.treadmill

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import kotlin.io.path.createTempDirectory

class WakeWordActivationPolicyTest {

    /**
     * Drives [WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED] quiet frames across the
     * warmup window so the policy is freshly flushed, past warmup, and quiet-baseline armed.
     */
    private fun warmAndFlush(
        policy: WakeWordActivationPolicy,
        startMs: Long,
        frameCount: Int = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED,
        stepMs: Long = 80L,
        score: Float = 0.15f,
    ): Long {
        var now = startMs
        repeat(frameCount) {
            now += stepMs
            assertFalse("Warmup/flush frame must never activate", policy.shouldActivate(score, now))
        }
        return now
    }

    @Test
    fun rejectsSingleFrameSpikesTwoFrameBurstsAndTreadmillAmbientNoise() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)
        var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)

        // Ambient treadmill hum / low confidence
        assertFalse(policy.shouldActivate(score = 0.05f, nowMs = t + 80L))
        assertFalse(policy.shouldActivate(score = 0.504f, nowMs = t + 160L))
        assertFalse(policy.shouldActivate(score = 0.725f, nowMs = t + 240L))

        // Single-frame high spike (e.g. footstep thump / cough / random word) -> rejected
        t += 320L
        assertFalse(policy.shouldActivate(score = 0.96f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.15f, nowMs = t + 80L))

        // Observed live room ambient peak spike (0.758) -> rejected
        t += 160L
        assertFalse(policy.shouldActivate(score = 0.758f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.15f, nowMs = t + 80L))

        // Two-frame low-peak burst (peak < 0.88 on Balanced) -> rejected
        t += 160L
        assertFalse(policy.shouldActivate(score = 0.80f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.86f, nowMs = t + 80L))
        assertFalse(policy.shouldActivate(score = 0.15f, nowMs = t + 160L))

        // Non-finite scores reset any active streak
        t += 240L
        assertFalse(policy.shouldActivate(score = 0.92f, nowMs = t))
        assertFalse(policy.shouldActivate(score = Float.NaN, nowMs = t + 80L))
        assertFalse(policy.shouldActivate(score = 0.94f, nowMs = t + 160L)) // only 1 frame since NaN
        assertFalse(policy.shouldActivate(score = 0.15f, nowMs = t + 240L))

        // Large time gap (> MAX_STREAK_GAP_MS) breaks a streak so isolated spikes cannot chain
        t += 320L
        assertFalse(policy.shouldActivate(score = 0.92f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.94f, nowMs = t + 500L))
    }

    @Test
    fun balancedFiresOnCalibratedV2WakeTracesAndRejectsAmbientSpikes() {
        // Real live v2 tablet positive traces (7/7 genuine wakes peaking 0.921-0.9999)
        val wakeTries = listOf(
            "Live 1" to listOf(0.900f, 0.921f, 0.25f),
            "Live 2" to listOf(0.814f, 0.932f, 0.974f, 0.20f),
            "Live 3" to listOf(0.984f, 0.996f, 0.20f),
            "Live 4" to listOf(0.996f, 0.9999f, 0.20f),
            "Live 5" to listOf(0.985f, 0.993f, 0.20f),
            "Live 6" to listOf(0.820f, 0.994f, 0.20f),
            "Live 7" to listOf(0.996f, 0.9997f, 0.20f),
        )
        for ((label, scores) in wakeTries) {
            val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
            policy.onListeningStarted(nowMs = 1_000L)
            var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)
            var firedCount = 0
            for (s in scores) {
                t += 80L
                if (policy.shouldActivate(s, t)) firedCount++
            }
            assertEquals("Balanced must fire exactly once on $label ($scores)", 1, firedCount)
        }

        // Live 17:34:32 video-speech misfire (0.401 -> 0.800 -> 0.804 -> 0.906) must be rejected on BALANCED
        run {
            val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
            policy.onListeningStarted(nowMs = 1_000L)
            var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)
            var firedCount = 0
            for (s in listOf(0.401f, 0.800f, 0.804f, 0.906f, 0.20f)) {
                t += 80L
                if (policy.shouldActivate(s, t)) firedCount++
            }
            assertEquals("Balanced must reject the 17:34:32 background speech misfire", 0, firedCount)
        }

        // Single-frame 0.758 ambient spike must not fire on any preset
        for (preset in listOf(WakeWordSensitivity.LOW, WakeWordSensitivity.BALANCED, WakeWordSensitivity.HIGH)) {
            val policy = WakeWordActivationPolicy(initialSensitivity = preset)
            policy.onListeningStarted(nowMs = 1_000L)
            val t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)
            assertFalse("Ambient 0.758 spike must not fire on $preset", policy.shouldActivate(0.758f, t + 80L))
            assertFalse(policy.shouldActivate(0.15f, t + 160L))
        }
    }

    @Test
    fun rejectsStaleBuffersDuringFlushAndRequiresQuietBaselineBeforeActivating() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)

        // Frame 1 (< FLUSH_FRAMES_REQUIRED = 2) is suppressed even past STARTUP_WARMUP_MS
        var t = 1_300L
        assertFalse("Frame 1 before flush completes must be suppressed", policy.shouldActivate(0.99f, t))

        // Frame 2+ staying continuously stuck at 0.94 (never drops to quiet baseline) -> STILL rejected!
        repeat(6) {
            t += 80L
            assertFalse("Stuck elevated noise floor without quiet baseline must never trigger", policy.shouldActivate(0.94f, t))
        }

        // Once score drops below resetThreshold (0.38), a real rising utterance fires cleanly!
        t += 80L
        assertFalse(policy.shouldActivate(0.25f, t))
        assertFalse(policy.shouldActivate(0.72f, t + 80L))  // natural rising edge (< 0.82)
        assertFalse(policy.shouldActivate(0.84f, t + 160L)) // frame 1
        assertTrue(policy.shouldActivate(0.93f, t + 240L))  // frame 2 (peak 0.93 >= 0.92) -> fires!
        // Immediate 3rd frame must NOT double-fire
        assertFalse(policy.shouldActivate(0.95f, t + 320L))
    }

    @Test
    fun rejectsRapidShortReadBurstsFasterThanMinFrameInterval() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)

        // Rapid 10 ms short-read burst (4 frames in 40 ms) counts as only 1 accepted frame (< FLUSH_FRAMES_REQUIRED = 2)
        assertFalse(policy.shouldActivate(0.15f, 1_300L))
        assertFalse(policy.shouldActivate(0.95f, 1_310L))
        assertFalse(policy.shouldActivate(0.95f, 1_320L))
        assertFalse(policy.shouldActivate(0.95f, 1_330L))

        // Properly flush & arm, then verify rapid 10 ms burst of 5 high scores (same hot window)
        // counts as only 1 frame and cannot trigger a 2-frame Balanced activation.
        val armedPolicy = WakeWordActivationPolicy()
        armedPolicy.onListeningStarted(nowMs = 1_000L)
        val tArmed = warmAndFlush(armedPolicy, startMs = 1_000L, frameCount = 5)
        assertFalse(armedPolicy.shouldActivate(0.95f, tArmed + 80L))
        assertFalse(armedPolicy.shouldActivate(0.95f, tArmed + 90L))
        assertFalse(armedPolicy.shouldActivate(0.95f, tArmed + 100L))
        assertFalse(armedPolicy.shouldActivate(0.95f, tArmed + 110L))
        assertFalse(armedPolicy.shouldActivate(0.95f, tArmed + 120L))
        // 2nd properly spaced 80ms frame activates cleanly
        assertTrue(armedPolicy.shouldActivate(0.95f, tArmed + 160L))
    }

    @Test
    fun ignoresScoresWhileStoppedAndEnforcesPostTriggerAndPostVoiceCooldowns() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)
        val t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)

        // Genuine wake-word activation (2 consecutive frames >= 0.82, peak >= 0.92)
        assertFalse(policy.shouldActivate(0.84f, t + 80L))
        assertTrue(policy.shouldActivate(0.93f, t + 160L))

        // Late in-flight frames after stop() are ignored and cannot advance flush count
        policy.onListeningStopped()
        repeat(10) { idx ->
            assertFalse(policy.shouldActivate(0.95f, t + 240L + idx * 80L))
        }

        // Failed wake activation (no onVoiceSessionEnded called) -> requires FAILED_ACTIVATION_REARM_MS (3s)
        val resumeMs = 60_000L
        policy.onListeningStarted(nowMs = resumeMs)
        warmAndFlush(policy, startMs = resumeMs, frameCount = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED)

        // Still inside 3s failed-activation backoff (62_700..62_860 < 63_000) -> suppressed
        assertFalse(policy.shouldActivate(0.86f, 62_700L))
        assertFalse(policy.shouldActivate(0.94f, 62_780L))
        assertFalse(policy.shouldActivate(0.93f, 62_860L))

        // Elevated tail during cooldown cleared quiet baseline; right at 63_000ms must drop quiet first
        assertFalse(policy.shouldActivate(0.87f, 63_000L))
        assertFalse(policy.shouldActivate(0.94f, 63_080L))
        assertFalse(policy.shouldActivate(0.95f, 63_160L))

        // Drop to quiet baseline (< 0.38), then genuine utterance activates cleanly
        assertFalse(policy.shouldActivate(0.20f, 63_240L))
        assertFalse(policy.shouldActivate(0.84f, 63_320L))
        assertTrue(policy.shouldActivate(0.93f, 63_400L))

        // Voice session WITH TTS playback -> enforces POST_TTS_COOLDOWN_MS (1.8s)
        val ttsPolicy = WakeWordActivationPolicy()
        ttsPolicy.onListeningStarted(nowMs = 1_000L)
        warmAndFlush(ttsPolicy, startMs = 1_000L, frameCount = 5)
        ttsPolicy.onListeningStopped()
        ttsPolicy.onVoiceSessionEnded(nowMs = 20_000L, playedTts = true)
        ttsPolicy.onListeningStarted(nowMs = 20_000L)
        warmAndFlush(ttsPolicy, startMs = 20_000L, frameCount = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED)

        // Inside POST_TTS_COOLDOWN_MS (21_500 < 21_800) -> TTS echo rejected
        assertFalse(ttsPolicy.shouldActivate(0.90f, 21_500L))
        assertFalse(ttsPolicy.shouldActivate(0.94f, 21_580L))
        assertFalse(ttsPolicy.shouldActivate(0.93f, 21_660L))

        // After POST_TTS_COOLDOWN_MS (21_800) + quiet baseline -> genuine utterance activates
        assertFalse(ttsPolicy.shouldActivate(0.20f, 21_840L))
        assertFalse(ttsPolicy.shouldActivate(0.84f, 21_920L))
        assertTrue(ttsPolicy.shouldActivate(0.93f, 22_000L))
    }

    @Test
    fun respectsSensitivityPresetsOffLowBalancedAndHigh() {
        // Verify exact calibrated v2 preset constants
        assertEquals(0.85f, WakeWordSensitivity.LOW.threshold, 1e-6f)
        assertEquals(3, WakeWordSensitivity.LOW.consecutiveFrames)
        assertEquals(0.92f, WakeWordSensitivity.LOW.peakScore, 1e-6f)
        assertEquals(0.45f, WakeWordSensitivity.LOW.resetThreshold, 1e-6f)

        assertEquals(0.82f, WakeWordSensitivity.BALANCED.threshold, 1e-6f)
        assertEquals(2, WakeWordSensitivity.BALANCED.consecutiveFrames)
        assertEquals(0.92f, WakeWordSensitivity.BALANCED.peakScore, 1e-6f)
        assertEquals(0.38f, WakeWordSensitivity.BALANCED.resetThreshold, 1e-6f)

        assertEquals(0.65f, WakeWordSensitivity.HIGH.threshold, 1e-6f)
        assertEquals(2, WakeWordSensitivity.HIGH.consecutiveFrames)
        assertEquals(0.78f, WakeWordSensitivity.HIGH.peakScore, 1e-6f)
        assertEquals(0.30f, WakeWordSensitivity.HIGH.resetThreshold, 1e-6f)

        // OFF never activates
        val offPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.OFF)
        offPolicy.onListeningStarted(nowMs = 1_000L)
        val tOff = warmAndFlush(offPolicy, startMs = 1_000L, frameCount = 5)
        repeat(6) { i ->
            assertFalse(offPolicy.shouldActivate(0.99f, tOff + (i + 1) * 80L))
        }

        // BALANCED (0.82 x 2, peak 0.92, reset 0.38) rejects 2 frames that stay below peakScore (0.92)
        val balPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
        balPolicy.onListeningStarted(nowMs = 1_000L)
        val tBal = warmAndFlush(balPolicy, startMs = 1_000L, frameCount = 5)
        assertFalse(balPolicy.shouldActivate(0.84f, tBal + 80L))
        assertFalse(balPolicy.shouldActivate(0.90f, tBal + 160L)) // 2 frames, peak 0.90 < 0.92
        // 3rd frame reaches peak >= 0.92 -> activates
        assertTrue(balPolicy.shouldActivate(0.93f, tBal + 240L))

        // LOW (0.85 x 3, peak 0.92, reset 0.45) rejects 2 frames and fires on 3rd frame with peak >= 0.92
        val lowPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.LOW)
        lowPolicy.onListeningStarted(nowMs = 1_000L)
        val tLow = warmAndFlush(lowPolicy, startMs = 1_000L, frameCount = 5)
        assertFalse(lowPolicy.shouldActivate(0.88f, tLow + 80L))
        assertFalse(lowPolicy.shouldActivate(0.93f, tLow + 160L)) // only 2 frames -> still false
        assertTrue(lowPolicy.shouldActivate(0.86f, tLow + 240L))  // 3rd frame >= 0.85, peak 0.93 >= 0.92 -> fires

        // HIGH (0.65 x 2, peak 0.78, reset 0.30) activates on 2 consecutive frames >= 0.65 with peak >= 0.78, still rejects 1-frame spike
        val highPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.HIGH)
        highPolicy.onListeningStarted(nowMs = 1_000L)
        val tHigh = warmAndFlush(highPolicy, startMs = 1_000L, frameCount = 5)
        assertFalse(highPolicy.shouldActivate(0.85f, tHigh + 80L))  // 1 frame -> rejected
        assertFalse(highPolicy.shouldActivate(0.20f, tHigh + 160L))
        assertFalse(highPolicy.shouldActivate(0.67f, tHigh + 240L)) // frame 1
        assertTrue(highPolicy.shouldActivate(0.79f, tHigh + 320L))  // frame 2 -> fires

        // Changing sensitivity mid-streak resets both streak AND quiet baseline
        // (so a LOW baseline 0.40 < 0.45 cannot carry over to HIGH where resetThreshold is 0.30).
        val switchPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.LOW)
        switchPolicy.onListeningStarted(nowMs = 1_000L)
        val tSw = warmAndFlush(switchPolicy, startMs = 1_000L, frameCount = 5, score = 0.40f)
        assertFalse(switchPolicy.shouldActivate(0.90f, tSw + 80L))
        assertFalse(switchPolicy.shouldActivate(0.93f, tSw + 160L))
        switchPolicy.setSensitivity(WakeWordSensitivity.HIGH)
        // Must not fire without first seeing a fresh quiet frame < HIGH.resetThreshold (0.30)
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 240L))
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 320L))
        assertFalse(switchPolicy.shouldActivate(0.35f, tSw + 400L)) // >= 0.30, still not quiet for HIGH
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 480L))
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 560L))
        // After dropping below HIGH.resetThreshold (0.30), 2 consecutive frames activate cleanly
        assertFalse(switchPolicy.shouldActivate(0.20f, tSw + 640L))
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 720L))
        assertTrue(switchPolicy.shouldActivate(0.85f, tSw + 800L))
    }

    @Test
    fun invalidatesAcceptedHandoffAcrossDisableAndReenable() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)
        val t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)

        assertFalse(policy.shouldActivate(score = 0.84f, nowMs = t + 80L))
        assertTrue(policy.shouldActivate(score = 0.93f, nowMs = t + 160L))
        val staleHandoff = policy.currentHandoffGeneration()

        policy.invalidatePendingHandoffs()
        policy.onListeningStopped()
        policy.onListeningStarted(nowMs = 5_000L)

        assertFalse(policy.isHandoffCurrent(staleHandoff))
        warmAndFlush(policy, startMs = 5_000L, frameCount = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED)

        // Still inside 3s failed-activation backoff (< 8_000)
        assertFalse(policy.shouldActivate(score = 0.86f, nowMs = 7_800L))
        assertFalse(policy.shouldActivate(score = 0.94f, nowMs = 7_880L))
        assertFalse(policy.shouldActivate(score = 0.93f, nowMs = 7_960L))

        // After 8_000 + quiet baseline (80ms after 7_960) -> allowed again
        assertFalse(policy.shouldActivate(score = 0.20f, nowMs = 8_040L))
        assertFalse(policy.shouldActivate(score = 0.84f, nowMs = 8_120L))
        assertTrue(policy.shouldActivate(score = 0.93f, nowMs = 8_200L))
    }

    @Test
    fun serverPreferencesPersistsWakeWordSensitivityAndNormalizesUnknownKeys() = runBlocking<Unit> {
        val dir = createTempDirectory("wake_pref_test").toFile()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val dataStore = PreferenceDataStoreFactory.create(
                scope = scope,
                produceFile = { File(dir, "server_prefs.preferences_pb") },
            )
            val prefs = ServerPreferences(dataStore)

            assertEquals(WakeWordSensitivity.DEFAULT.key, prefs.wakeWordSensitivity.first())
            prefs.setWakeWordSensitivity("low")
            assertEquals("low", prefs.wakeWordSensitivity.first())
            prefs.setWakeWordSensitivity("off")
            assertEquals("off", prefs.wakeWordSensitivity.first())
            prefs.setWakeWordSensitivity("HIGH")
            assertEquals("high", prefs.wakeWordSensitivity.first())
            prefs.setWakeWordSensitivity("bogus-value")
            assertEquals(WakeWordSensitivity.DEFAULT.key, prefs.wakeWordSensitivity.first())
        } finally {
            scope.cancel()
            dir.deleteRecursively()
        }
    }

    @Test
    fun instantFirstBeatWakeFiresOnHighConfidenceAndRespectsLowFlushCooldownAndQuietBaseline() {
        // Verify exact instantFirstBeatScore constants per preset
        assertEquals(Float.POSITIVE_INFINITY, WakeWordSensitivity.OFF.instantFirstBeatScore, 0f)
        assertEquals(Float.POSITIVE_INFINITY, WakeWordSensitivity.LOW.instantFirstBeatScore, 0f)
        assertEquals(0.982f, WakeWordSensitivity.BALANCED.instantFirstBeatScore, 1e-6f)
        assertEquals(0.965f, WakeWordSensitivity.HIGH.instantFirstBeatScore, 1e-6f)

        // BALANCED: Beat-1 instant activation at >= 0.982f, rejects 0.981f on beat 1
        run {
            val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
            policy.onListeningStarted(nowMs = 1_000L)
            var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)

            assertFalse("0.981f on beat 1 must NOT instant-fire on BALANCED", policy.shouldActivate(0.981f, t + 80L))
            assertFalse(policy.shouldActivate(0.15f, t + 160L))
            t += 240L
            assertTrue("0.982f on beat 1 MUST instant-fire on BALANCED", policy.shouldActivate(0.982f, t))
            assertEquals(0.982f, policy.lastActivationPeakScore(), 1e-6f)
            // Follow-up frame right after activation must not double-fire
            assertFalse(policy.shouldActivate(0.999f, t + 80L))
        }

        // HIGH: Beat-1 instant activation at >= 0.965f, rejects 0.964f on beat 1
        run {
            val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.HIGH)
            policy.onListeningStarted(nowMs = 1_000L)
            var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)

            assertFalse("0.964f on beat 1 must NOT instant-fire on HIGH", policy.shouldActivate(0.964f, t + 80L))
            assertFalse(policy.shouldActivate(0.15f, t + 160L))
            t += 240L
            assertTrue("0.965f on beat 1 MUST instant-fire on HIGH", policy.shouldActivate(0.965f, t))
            assertEquals(0.965f, policy.lastActivationPeakScore(), 1e-6f)
        }

        // LOW: still requires 3 consecutive frames even at 0.99f / 0.9999f
        run {
            val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.LOW)
            policy.onListeningStarted(nowMs = 1_000L)
            val t = warmAndFlush(policy, startMs = 1_000L, frameCount = 5)

            assertFalse("LOW frame 1 at 0.999f must NOT instant-fire", policy.shouldActivate(0.999f, t + 80L))
            assertFalse("LOW frame 2 at 0.999f must NOT fire", policy.shouldActivate(0.999f, t + 160L))
            assertTrue("LOW frame 3 at 0.99f must fire", policy.shouldActivate(0.99f, t + 240L))
        }

        // Flush, quiet-baseline, MIN_FRAME_INTERVAL_MS, and cooldown guards still block 0.999f Beat-1 scores!
        run {
            val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
            policy.onListeningStarted(nowMs = 1_000L)

            // Frame 1 (< FLUSH_FRAMES_REQUIRED = 2) rejected even at 0.999f past startup warmup
            assertFalse("Flush frame 1 must block 0.999f Beat-1", policy.shouldActivate(0.999f, 1_300L))
            // Frame 2 without quiet baseline -> still rejected at 0.999f
            assertFalse("Missing quiet baseline must block 0.999f Beat-1", policy.shouldActivate(0.999f, 1_380L))
            // Quiet baseline arrives at 1_460; too-soon frame (+20 ms < MIN_FRAME_INTERVAL_MS) is ignored
            assertFalse(policy.shouldActivate(0.10f, 1_460L))
            assertFalse("Rapid <50ms frame must be ignored even at 0.999f", policy.shouldActivate(0.999f, 1_480L))
            // Properly spaced 80 ms Beat-1 at 0.999f activates cleanly
            assertTrue(policy.shouldActivate(0.999f, 1_540L))

            // Post-TTS cooldown still blocks 0.999f Beat-1 and clears quiet baseline on elevated tail
            policy.onListeningStopped()
            policy.onVoiceSessionEnded(nowMs = 10_000L, playedTts = true)
            policy.onListeningStarted(nowMs = 10_000L)
            warmAndFlush(policy, startMs = 10_000L, frameCount = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED)

            // Inside POST_TTS_COOLDOWN_MS (11_500 < 11_800) -> rejected even at 0.999f
            assertFalse("Cooldown must block 0.999f Beat-1", policy.shouldActivate(0.999f, 11_500L))
            // Elevated score during cooldown cleared quiet baseline; right after cooldown still requires quiet frame
            assertFalse("Cleared quiet baseline must block 0.999f right after cooldown", policy.shouldActivate(0.999f, 11_880L))
            // Fresh quiet baseline -> Beat-1 instant activation works cleanly
            assertFalse(policy.shouldActivate(0.15f, 11_960L))
            assertTrue(policy.shouldActivate(0.995f, 12_040L))
        }
    }

    @Test
    fun mainActivityAndSettingsWireScoreStreamFlushCooldownAndCleanUiCopy() {
        val activity = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        val settings = File("src/main/java/com/precor/treadmill/ui/components/SettingsSheet.kt").readText()
        val prefs = File("src/main/java/com/precor/treadmill/data/preferences/ServerPreferences.kt").readText()

        assertTrue(
            "MainActivity must collect per-frame detector.scores (not single-frame detections)",
            activity.contains("detector.scores.collect") && !activity.contains("engine.detections.collect"),
        )
        assertTrue(
            "MainActivity must observe persisted wakeWordSensitivity with distinctUntilChanged",
            activity.contains("serverPreferences.wakeWordSensitivity.distinctUntilChanged().collect"),
        )
        assertTrue(
            "MainActivity must notify policy when a voice session ends (TTS echo cooldown)",
            activity.contains("wakeWordActivationPolicy.onVoiceSessionEnded("),
        )
        assertTrue(
            "MainActivity must notify policy when wake listening stops",
            activity.contains("wakeWordActivationPolicy.onListeningStopped()"),
        )
        val stateElseBranch = activity
            .substringAfter("voiceViewModel.voiceState.collect")
            .substringAfter("} else {")
            .substringAfter("} else {")
            .substringBefore("private fun startWakeWordListening")
        assertTrue(
            "MainActivity voiceState non-IDLE branch must invalidate pending wake handoffs",
            stateElseBranch.contains("wakeWordHandoffJob?.cancel()") &&
                stateElseBranch.contains("wakeWordActivationPolicy.invalidatePendingHandoffs()"),
        )

        assertTrue(
            "ServerPreferences must persist wake_word_sensitivity",
            prefs.contains("stringPreferencesKey(\"wake_word_sensitivity\")"),
        )

        assertTrue(
            "SettingsSheet must expose Wake Word Sensitivity control",
            settings.contains("Wake Word Sensitivity"),
        )
        assertTrue(
            "SettingsSheet must render human-centered preset labels with RadioButton semantics",
            settings.contains("WakeWordSensitivity.entries") &&
                settings.contains("text = preset.label") &&
                settings.contains(".selectable(") &&
                settings.contains("role = Role.RadioButton"),
        )
        // UI feel rule: never leak internal model names or raw thresholds in Settings UI
        val lowerSettings = settings.lowercase()
        assertFalse("SettingsSheet must not leak openwakeword name", lowerSettings.contains("openwakeword"))
        assertFalse("SettingsSheet must not leak onnx model filename", lowerSettings.contains("hey_treddy"))
        assertFalse("SettingsSheet must not leak melspectrogram", lowerSettings.contains("melspectrogram"))
    }
}
