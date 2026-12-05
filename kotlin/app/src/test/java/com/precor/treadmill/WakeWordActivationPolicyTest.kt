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
        score: Float = 0.35f,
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
        var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 30) // t = 3_400ms (> 1_000 + 2_200)

        // Ambient treadmill hum / low confidence
        assertFalse(policy.shouldActivate(score = 0.504f, nowMs = t + 80L))
        assertFalse(policy.shouldActivate(score = 0.725f, nowMs = t + 160L))

        // Single-frame high spike (e.g. footstep thump / cough / random word) -> rejected
        t += 240L
        assertFalse(policy.shouldActivate(score = 0.96f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.35f, nowMs = t + 80L))

        // Observed 4.5-min live room ambient peak spike (0.758 from #213) -> rejected
        t += 160L
        assertFalse(policy.shouldActivate(score = 0.758f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.42f, nowMs = t + 80L))

        // Two-frame low-peak burst (peak < 0.84 on Balanced) -> rejected
        t += 160L
        assertFalse(policy.shouldActivate(score = 0.80f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.83f, nowMs = t + 80L))
        assertFalse(policy.shouldActivate(score = 0.42f, nowMs = t + 160L))

        // Non-finite scores reset any active streak
        t += 240L
        assertFalse(policy.shouldActivate(score = 0.86f, nowMs = t))
        assertFalse(policy.shouldActivate(score = Float.NaN, nowMs = t + 80L))
        assertFalse(policy.shouldActivate(score = 0.90f, nowMs = t + 160L)) // only 1 frame since NaN
        assertFalse(policy.shouldActivate(score = 0.35f, nowMs = t + 240L))

        // Large time gap (> MAX_STREAK_GAP_MS) breaks a streak so isolated spikes cannot chain
        t += 320L
        assertFalse(policy.shouldActivate(score = 0.86f, nowMs = t))
        assertFalse(policy.shouldActivate(score = 0.88f, nowMs = t + 500L))
    }

    @Test
    fun balancedFiresOnAllFourRecordedLiveDeviceTriesAndRejectsAmbientSpike() {
        // Exact per-frame score traces recorded from Scott's voice on Galaxy Tab (#213):
        val liveTries = listOf(
            "Try 1" to listOf(0.732f, 0.872f, 0.856f, 0.795f, 0.728f),
            "Try 2" to listOf(0.833f, 0.851f, 0.788f, 0.764f),
            "Try 3" to listOf(0.714f, 0.877f, 0.797f, 0.751f, 0.746f),
            "Try 4" to listOf(0.727f, 0.895f, 0.929f, 0.870f),
        )
        for ((label, scores) in liveTries) {
            val policy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
            policy.onListeningStarted(nowMs = 1_000L)
            var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 30)
            var firedCount = 0
            for (s in scores) {
                t += 80L
                if (policy.shouldActivate(s, t)) firedCount++
            }
            assertEquals("Balanced must fire exactly once on $label ($scores)", 1, firedCount)
        }

        // Single-frame 0.758 ambient spike (#213) must not fire on any preset
        for (preset in listOf(WakeWordSensitivity.LOW, WakeWordSensitivity.BALANCED, WakeWordSensitivity.HIGH)) {
            val policy = WakeWordActivationPolicy(initialSensitivity = preset)
            policy.onListeningStarted(nowMs = 1_000L)
            val t = warmAndFlush(policy, startMs = 1_000L, frameCount = 30)
            assertFalse("Ambient 0.758 spike must not fire on $preset", policy.shouldActivate(0.758f, t + 80L))
            assertFalse(policy.shouldActivate(0.45f, t + 160L))
        }
    }

    @Test
    fun rejectsStaleBuffersDuringFlushAndRequiresQuietBaselineBeforeActivating() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)

        // Simulate stale hot audio/mel/embedding buffers after start.
        // Even after wall-clock time exceeds STARTUP_WARMUP_MS (20 * 150ms = 3_000ms),
        // feeding a quiet frame (0.10f) followed by 3 high frames (0.95f) BEFORE frame 26
        // must still be rejected — proving FLUSH_FRAMES_REQUIRED is enforced independently
        // of seenQuietBaseline and STARTUP_WARMUP_MS.
        var t = 1_000L
        repeat(20) {
            t += 150L
            assertFalse("Stale buffer frame must be suppressed until flush completes", policy.shouldActivate(0.99f, t))
        }
        // Frames 21..25 (wall clock > 4_000ms > 1_000 + 2_200, still < 26 frames)
        t += 80L
        assertFalse(policy.shouldActivate(0.10f, t)) // frame 21
        t += 80L
        assertFalse(policy.shouldActivate(0.95f, t)) // frame 22
        t += 80L
        assertFalse(policy.shouldActivate(0.95f, t)) // frame 23
        t += 80L
        assertFalse("Must still reject before frame 26 even after quiet+3x0.95", policy.shouldActivate(0.95f, t)) // frame 24
        t += 80L
        assertFalse(policy.shouldActivate(0.95f, t)) // frame 25

        // Frame 26+ staying continuously stuck at 0.90 (never drops to quiet baseline) -> STILL rejected!
        repeat(6) {
            t += 80L
            assertFalse("Stuck elevated noise floor without quiet baseline must never trigger", policy.shouldActivate(0.90f, t))
        }

        // Once score drops below resetThreshold (quiet baseline), a real rising utterance fires cleanly!
        t += 80L
        assertFalse(policy.shouldActivate(0.40f, t))
        assertFalse(policy.shouldActivate(0.72f, t + 80L))  // natural rising edge (< 0.77)
        assertFalse(policy.shouldActivate(0.81f, t + 160L)) // frame 1
        assertTrue(policy.shouldActivate(0.87f, t + 240L))  // frame 2 (peak 0.87 >= 0.84) -> fires!
        // Immediate 3rd frame must NOT double-fire
        assertFalse(policy.shouldActivate(0.89f, t + 320L))
    }

    @Test
    fun rejectsRapidShortReadBurstsFasterThanMinFrameInterval() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)

        // Rapid 10 ms short-read bursts (40 frames in 400 ms) must NOT fast-forward FLUSH_FRAMES_REQUIRED
        var t = 1_000L
        repeat(40) {
            t += 10L
            assertFalse(policy.shouldActivate(0.35f, t))
        }
        // Jump past STARTUP_WARMUP_MS (t = 4_000ms); only ~8 frames were spaced >= 50ms apart,
        // so flush is NOT complete yet and high frames at 80ms spacing must still be rejected.
        assertFalse(policy.shouldActivate(0.35f, 4_000L))
        assertFalse(policy.shouldActivate(0.92f, 4_080L))
        assertFalse(policy.shouldActivate(0.92f, 4_160L))
        assertFalse(policy.shouldActivate(0.92f, 4_240L))

        // Properly flush & arm, then verify rapid 10 ms burst of 5 high scores (same hot window)
        // counts as only 1 frame and cannot trigger a 2-frame Balanced activation.
        val armedPolicy = WakeWordActivationPolicy()
        armedPolicy.onListeningStarted(nowMs = 1_000L)
        val tArmed = warmAndFlush(armedPolicy, startMs = 1_000L, frameCount = 30)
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
        var t = warmAndFlush(policy, startMs = 1_000L, frameCount = 30)

        // Genuine wake-word activation (2 consecutive frames >= 0.77, peak >= 0.84)
        assertFalse(policy.shouldActivate(0.82f, t + 80L))
        assertTrue(policy.shouldActivate(0.88f, t + 160L))

        // Late in-flight frames after stop() are ignored and cannot advance flush count
        policy.onListeningStopped()
        repeat(30) { idx ->
            assertFalse(policy.shouldActivate(0.95f, t + 240L + idx * 80L))
        }

        // Resume listening after voice session -> requires full REARM_INTERVAL_MS (10s) AND flush frames
        val resumeMs = 60_000L
        policy.onListeningStarted(nowMs = resumeMs)
        // Flush 26 quiet frames (ends at 62_080ms)
        warmAndFlush(policy, startMs = resumeMs, frameCount = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED)

        // Still inside 10s rearm cooldown (69_700..69_860 < 70_000) -> suppressed
        assertFalse(policy.shouldActivate(0.86f, 69_700L))
        assertFalse(policy.shouldActivate(0.88f, 69_780L))
        assertFalse(policy.shouldActivate(0.87f, 69_860L))

        // Elevated tail during cooldown cleared quiet baseline; right at 70_000ms must drop quiet first
        assertFalse(policy.shouldActivate(0.87f, 70_000L))
        assertFalse(policy.shouldActivate(0.88f, 70_080L))
        assertFalse(policy.shouldActivate(0.89f, 70_160L))

        // Drop to quiet baseline, then genuine utterance activates cleanly
        assertFalse(policy.shouldActivate(0.38f, 70_240L))
        assertFalse(policy.shouldActivate(0.82f, 70_320L))
        assertTrue(policy.shouldActivate(0.87f, 70_400L))

        // Manual tap-to-talk / TTS voice session end (without prior wake trigger):
        val manualPolicy = WakeWordActivationPolicy()
        manualPolicy.onListeningStarted(nowMs = 1_000L)
        warmAndFlush(manualPolicy, startMs = 1_000L, frameCount = 30)
        manualPolicy.onListeningStopped()
        manualPolicy.onVoiceSessionEnded(nowMs = 20_000L)
        manualPolicy.onListeningStarted(nowMs = 20_000L)
        warmAndFlush(manualPolicy, startMs = 20_000L, frameCount = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED)

        // Inside POST_VOICE_COOLDOWN_MS (23_500 < 24_000) -> TTS echo rejected
        assertFalse(manualPolicy.shouldActivate(0.88f, 23_500L))
        assertFalse(manualPolicy.shouldActivate(0.90f, 23_580L))
        assertFalse(manualPolicy.shouldActivate(0.89f, 23_660L))

        // After POST_VOICE_COOLDOWN_MS (24_000) + quiet baseline -> genuine utterance activates
        assertFalse(manualPolicy.shouldActivate(0.35f, 24_000L))
        assertFalse(manualPolicy.shouldActivate(0.83f, 24_080L))
        assertTrue(manualPolicy.shouldActivate(0.86f, 24_160L))
    }

    @Test
    fun respectsSensitivityPresetsOffLowBalancedAndHigh() {
        // OFF never activates
        val offPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.OFF)
        offPolicy.onListeningStarted(nowMs = 1_000L)
        val tOff = warmAndFlush(offPolicy, startMs = 1_000L, frameCount = 30)
        repeat(6) { i ->
            assertFalse(offPolicy.shouldActivate(0.99f, tOff + (i + 1) * 80L))
        }

        // BALANCED (0.77 x 2, peak 0.84) rejects 2 frames that stay below peakScore (0.84)
        val balPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.BALANCED)
        balPolicy.onListeningStarted(nowMs = 1_000L)
        val tBal = warmAndFlush(balPolicy, startMs = 1_000L, frameCount = 30)
        assertFalse(balPolicy.shouldActivate(0.80f, tBal + 80L))
        assertFalse(balPolicy.shouldActivate(0.83f, tBal + 160L)) // 2 frames, peak 0.83 < 0.84
        // 3rd frame reaches peak >= 0.84 -> activates
        assertTrue(balPolicy.shouldActivate(0.85f, tBal + 240L))

        // LOW (0.78 x 3, peak 0.86) rejects 2 frames and fires on 3rd frame with peak >= 0.86
        val lowPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.LOW)
        lowPolicy.onListeningStarted(nowMs = 1_000L)
        val tLow = warmAndFlush(lowPolicy, startMs = 1_000L, frameCount = 30)
        assertFalse(lowPolicy.shouldActivate(0.86f, tLow + 80L))
        assertFalse(lowPolicy.shouldActivate(0.89f, tLow + 160L)) // only 2 frames -> still false
        assertTrue(lowPolicy.shouldActivate(0.79f, tLow + 240L))  // 3rd frame >= 0.78, peak 0.89 >= 0.86 -> fires

        // HIGH (0.72 x 2, peak 0.80) activates on 2 consecutive frames >= 0.72 with peak >= 0.80, still rejects 1-frame spike
        val highPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.HIGH)
        highPolicy.onListeningStarted(nowMs = 1_000L)
        val tHigh = warmAndFlush(highPolicy, startMs = 1_000L, frameCount = 30)
        assertFalse(highPolicy.shouldActivate(0.85f, tHigh + 80L))  // 1 frame -> rejected
        assertFalse(highPolicy.shouldActivate(0.40f, tHigh + 160L))
        assertFalse(highPolicy.shouldActivate(0.73f, tHigh + 240L)) // frame 1
        assertTrue(highPolicy.shouldActivate(0.81f, tHigh + 320L))  // frame 2 -> fires

        // Changing sensitivity mid-streak resets both streak AND quiet baseline
        // (so a LOW baseline 0.63 < 0.65 cannot carry over to HIGH where resetThreshold is 0.58).
        val switchPolicy = WakeWordActivationPolicy(initialSensitivity = WakeWordSensitivity.LOW)
        switchPolicy.onListeningStarted(nowMs = 1_000L)
        val tSw = warmAndFlush(switchPolicy, startMs = 1_000L, frameCount = 30, score = 0.63f)
        assertFalse(switchPolicy.shouldActivate(0.86f, tSw + 80L))
        assertFalse(switchPolicy.shouldActivate(0.86f, tSw + 160L))
        switchPolicy.setSensitivity(WakeWordSensitivity.HIGH)
        // Must not fire without first seeing a fresh quiet frame < HIGH.resetThreshold (0.58)
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 240L))
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 320L))
        assertFalse(switchPolicy.shouldActivate(0.60f, tSw + 400L)) // >= 0.58, still not quiet for HIGH
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 480L))
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 560L))
        // After dropping below HIGH.resetThreshold (0.58), 2 consecutive frames activate cleanly
        assertFalse(switchPolicy.shouldActivate(0.45f, tSw + 640L))
        assertFalse(switchPolicy.shouldActivate(0.85f, tSw + 720L))
        assertTrue(switchPolicy.shouldActivate(0.85f, tSw + 800L))
    }

    @Test
    fun invalidatesAcceptedHandoffAcrossDisableAndReenable() {
        val policy = WakeWordActivationPolicy()
        policy.onListeningStarted(nowMs = 1_000L)
        val t = warmAndFlush(policy, startMs = 1_000L, frameCount = 30)

        assertFalse(policy.shouldActivate(score = 0.82f, nowMs = t + 80L))
        assertTrue(policy.shouldActivate(score = 0.87f, nowMs = t + 160L))
        val staleHandoff = policy.currentHandoffGeneration()

        policy.invalidatePendingHandoffs()
        policy.onListeningStopped()
        policy.onListeningStarted(nowMs = 5_000L)

        assertFalse(policy.isHandoffCurrent(staleHandoff))
        warmAndFlush(policy, startMs = 5_000L, frameCount = WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED)

        // Still inside 10s rearm interval (< 15_000)
        assertFalse(policy.shouldActivate(score = 0.86f, nowMs = 14_800L))
        assertFalse(policy.shouldActivate(score = 0.88f, nowMs = 14_880L))
        assertFalse(policy.shouldActivate(score = 0.87f, nowMs = 14_960L))

        // After 15_000 + quiet baseline (80ms after 14_960) -> allowed again
        assertFalse(policy.shouldActivate(score = 0.35f, nowMs = 15_040L))
        assertFalse(policy.shouldActivate(score = 0.83f, nowMs = 15_120L))
        assertTrue(policy.shouldActivate(score = 0.87f, nowMs = 15_200L))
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
    fun mainActivityAndSettingsWireScoreStreamFlushCooldownAndCleanUiCopy() {
        val activity = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        val settings = File("src/main/java/com/precor/treadmill/ui/components/SettingsSheet.kt").readText()
        val prefs = File("src/main/java/com/precor/treadmill/data/preferences/ServerPreferences.kt").readText()

        assertTrue(
            "MainActivity must collect per-frame engine.scores (not single-frame engine.detections)",
            activity.contains("engine.scores.collect") && !activity.contains("engine.detections.collect"),
        )
        assertTrue(
            "MainActivity must observe persisted wakeWordSensitivity",
            activity.contains("serverPreferences.wakeWordSensitivity.collect"),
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
            .substringBefore("} catch (e: Exception)")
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
