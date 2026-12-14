package com.precor.treadmill.voice

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.PI
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.math.sqrt

class VoiceAudioFilterTest {

    private fun sinePcm16(freqHz: Double, amplitude: Double, durationSec: Double, sr: Int = 16_000): ByteArray {
        val count = (durationSec * sr).toInt()
        val out = ByteArray(count * 2)
        for (i in 0 until count) {
            val s = (sin(2.0 * PI * freqHz * i / sr) * amplitude).roundToInt()
                .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
            out[i * 2] = (s and 0xFF).toByte()
            out[i * 2 + 1] = ((s shr 8) and 0xFF).toByte()
        }
        return out
    }

    private fun rmsPcm16(bytes: ByteArray, startSample: Int = 0): Double {
        val totalSamples = bytes.size / 2
        if (totalSamples <= startSample) return 0.0
        var sumSq = 0.0
        val count = totalSamples - startSample
        for (i in startSample until totalSamples) {
            val lo = bytes[i * 2].toInt() and 0xFF
            val hi = bytes[i * 2 + 1].toInt()
            val s = ((hi shl 8) or lo).toShort().toDouble()
            sumSq += s * s
        }
        return sqrt(sumSq / count)
    }

    @Test
    fun butterworthHighPass_attenuatesSubCutoffBeltRumble_whilePreservingSpeechBand() {
        val rumble45Hz = sinePcm16(freqHz = 45.0, amplitude = 10_000.0, durationSec = 0.5)
        val speech1kHz = sinePcm16(freqHz = 1_000.0, amplitude = 10_000.0, durationSec = 0.5)

        val rawRumbleRms = rmsPcm16(rumble45Hz, startSample = 1600)
        val rawSpeechRms = rmsPcm16(speech1kHz, startSample = 1600)

        val hpf110 = VoiceAudioFilter(VoiceAudioFilterMode.HPF_110)
        val filtRumble = hpf110.filterCopy(rumble45Hz, modeOverride = VoiceAudioFilterMode.HPF_110)
        hpf110.reset()
        val filtSpeech = hpf110.filterCopy(speech1kHz, modeOverride = VoiceAudioFilterMode.HPF_110)

        val rumbleRatio = rmsPcm16(filtRumble, startSample = 1600) / rawRumbleRms
        val speechRatio = rmsPcm16(filtSpeech, startSample = 1600) / rawSpeechRms

        assertTrue("45 Hz rumble must be strongly attenuated (ratio=$rumbleRatio)", rumbleRatio < 0.22)
        assertTrue("1 kHz speech must stay near unity gain (ratio=$speechRatio)", speechRatio in 0.96..1.04)
    }

    @Test
    fun offMode_isExactBitwisePassThrough() {
        val raw = sinePcm16(freqHz = 45.0, amplitude = 8_000.0, durationSec = 0.1)
        val filter = VoiceAudioFilter(VoiceAudioFilterMode.OFF)
        val out = filter.filterCopy(raw, modeOverride = VoiceAudioFilterMode.OFF)
        assertTrue(raw.contentEquals(out))
    }

    @Test
    fun voiceAudioFilterConfig_parsesModesAndConsumesRawCaptureOnce() {
        assertEquals(VoiceAudioFilterMode.OFF, VoiceAudioFilterMode.fromKey("off"))
        assertEquals(VoiceAudioFilterMode.HPF_85, VoiceAudioFilterMode.fromKey("HPF_85"))
        assertEquals(VoiceAudioFilterMode.HPF_110, VoiceAudioFilterMode.fromKey("hpf_110"))
        assertEquals(VoiceAudioFilterMode.HPF_135_GATE, VoiceAudioFilterMode.fromKey("hpf_135_gate"))
        assertNull(VoiceAudioFilterMode.fromKey("bogus"))

        VoiceAudioFilterConfig.armNextSessionRawCapture("/tmp/test_raw.pcm")
        assertTrue(VoiceAudioFilterConfig.isRawCaptureArmed)
        assertEquals("/tmp/test_raw.pcm", VoiceAudioFilterConfig.consumeNextSessionRawCapture())
        assertFalse(VoiceAudioFilterConfig.isRawCaptureArmed)
        assertNull(VoiceAudioFilterConfig.consumeNextSessionRawCapture())
    }

    @Test
    fun liveSpeechGate_ignoresLoudBeltNoise_opensImmediatelyOnListeningSpeech_andGuardsSpeakingBargeIn() {
        val gate = LiveSpeechGate()

        // 1. Pure belt noise (RMS 4500, Silero prob 0.12) in LISTENING -> attenuated, NOT user speech
        val beltEval = gate.evaluate(speechProb = 0.12f, postFilterRms = 4_500, isAssistantSpeaking = false)
        assertFalse(beltEval.forwardFullVolume)
        assertFalse(beltEval.isRealUserSpeech)

        // 2. Gentle user speech onset in LISTENING (prob 0.45, RMS 900) -> opens immediately + 8-chunk hangover
        val onset = gate.evaluate(speechProb = 0.45f, postFilterRms = 900, isAssistantSpeaking = false)
        assertTrue(onset.forwardFullVolume)
        assertTrue(onset.isRealUserSpeech)

        repeat(LiveSpeechGate.LISTENING_HANGOVER_CHUNKS) {
            val hangover = gate.evaluate(speechProb = 0.05f, postFilterRms = 500, isAssistantSpeaking = false)
            assertTrue("Hangover chunk ${it + 1} must stay open", hangover.forwardFullVolume)
            assertFalse(hangover.isRealUserSpeech)
        }
        val afterHangover = gate.evaluate(speechProb = 0.05f, postFilterRms = 500, isAssistantSpeaking = false)
        assertFalse("Gate must close after hangover expires", afterHangover.forwardFullVolume)

        // 3. While assistant is SPEAKING: loud belt noise and quiet distant murmur stay gated
        val beltSpeaking = gate.evaluate(speechProb = 0.12f, postFilterRms = 4_500, isAssistantSpeaking = true)
        assertFalse(beltSpeaking.forwardFullVolume)
        assertFalse(beltSpeaking.isRealUserSpeech)
        assertFalse(beltSpeaking.triggerLocalBargeIn)

        val distantMurmur = gate.evaluate(speechProb = 0.72f, postFilterRms = 320, isAssistantSpeaking = true)
        assertFalse(distantMurmur.forwardFullVolume)
        assertFalse(distantMurmur.isRealUserSpeech)
        assertFalse(distantMurmur.triggerLocalBargeIn)

        // Single 128ms cough/onset forwards full volume (0 ms onset clipping) without ducking or flushing
        val singleBurst = gate.evaluate(speechProb = 0.72f, postFilterRms = 1_100, isAssistantSpeaking = true)
        assertTrue("Chunk 1 speech onset must forward full volume so 0 ms of the word is clipped", singleBurst.forwardFullVolume)
        assertFalse("Single 128ms burst must not mark confirmed user speech yet", singleBurst.isRealUserSpeech)
        assertFalse("Single 128ms cough must not duck local playback", singleBurst.shouldDuckLocalPlayback)
        assertFalse("Single 128ms cough must not flush local speaker playback", singleBurst.triggerLocalBargeIn)

        // Silence after single cough resets streak without ducking or flushing
        val afterCough = gate.evaluate(speechProb = 0.10f, postFilterRms = 1_200, isAssistantSpeaking = true)
        assertFalse(afterCough.isRealUserSpeech)
        assertFalse(afterCough.shouldDuckLocalPlayback)
        assertFalse(afterCough.triggerLocalBargeIn)

        // Quiet residual echo (RMS 809 < 900) passes upstream (>= 450) without ducking local speaker
        val quietEcho1 = gate.evaluate(speechProb = 0.72f, postFilterRms = 809, isAssistantSpeaking = true)
        val quietEcho2 = gate.evaluate(speechProb = 0.74f, postFilterRms = 809, isAssistantSpeaking = true)
        assertTrue(quietEcho1.forwardFullVolume && quietEcho2.forwardFullVolume)
        assertFalse("Quiet residual echo (RMS 809) must not duck local playback", quietEcho2.shouldDuckLocalPlayback)
        assertFalse(quietEcho2.triggerLocalBargeIn)

        // Two consecutive near-field speech chunks (RMS >= 900, prob >= 0.55) duck locally WITHOUT flushing
        val chunk1 = gate.evaluate(speechProb = 0.72f, postFilterRms = 950, isAssistantSpeaking = true)
        assertTrue(chunk1.forwardFullVolume)
        assertFalse(chunk1.shouldDuckLocalPlayback)
        assertFalse(chunk1.triggerLocalBargeIn)

        val chunk2 = gate.evaluate(speechProb = 0.74f, postFilterRms = 1_096, isAssistantSpeaking = true)
        assertTrue("2 consecutive near-field speech chunks must forward full volume", chunk2.forwardFullVolume)
        assertTrue("2 consecutive near-field speech chunks must confirm user speech", chunk2.isRealUserSpeech)
        assertTrue("2 consecutive near-field speech chunks must duck local playback", chunk2.shouldDuckLocalPlayback)
        assertFalse("2 chunks must duck, NOT destructively flush local playback", chunk2.triggerLocalBargeIn)

        // Brief silence (4 chunks = 512 ms) smoothly restores volume back to 100%
        repeat(LiveSpeechGate.BARGE_IN_UNDUCK_HOLD_CHUNKS - 1) {
            val hold = gate.evaluate(speechProb = 0.05f, postFilterRms = 200, isAssistantSpeaking = true)
            assertTrue("Duck hold chunk ${it + 1} stays ducked", hold.shouldDuckLocalPlayback)
        }
        val restored = gate.evaluate(speechProb = 0.05f, postFilterRms = 200, isAssistantSpeaking = true)
        assertFalse("Volume must restore to 100% after unduck hold expires", restored.shouldDuckLocalPlayback)

        // Missing/null VAD frame resets streak so non-consecutive speech chunks cannot confirm duck/flush
        val freshGate = LiveSpeechGate()
        assertFalse(freshGate.evaluate(speechProb = 0.60f, postFilterRms = 1_100, isAssistantSpeaking = true, speakingTurnEpoch = 1L).shouldDuckLocalPlayback)
        assertFalse(freshGate.evaluate(speechProb = null, postFilterRms = 1_100, isAssistantSpeaking = true, speakingTurnEpoch = 1L).shouldDuckLocalPlayback)
        assertFalse(freshGate.evaluate(speechProb = 0.60f, postFilterRms = 1_100, isAssistantSpeaking = true, speakingTurnEpoch = 1L).shouldDuckLocalPlayback)
    }

    @Test
    fun liveSpeechGate_honorsSpeakerOnsetGraceWindow_backgroundMediaFloor_andSustainedFallbackFlush() {
        val gate = LiveSpeechGate()

        // 1. Inside 400 ms physical speaker-onset grace window: forwards upstream without ducking/flushing
        val g1 = gate.evaluate(
            speechProb = 0.80f,
            postFilterRms = 2_500,
            isAssistantSpeaking = true,
            speakingTurnEpoch = 1L,
            msSinceSpeakerOutputStart = 120L,
        )
        val g2 = gate.evaluate(
            speechProb = 0.82f,
            postFilterRms = 2_500,
            isAssistantSpeaking = true,
            speakingTurnEpoch = 1L,
            msSinceSpeakerOutputStart = 248L,
        )
        assertTrue("Grace window still forwards speech upstream so 0 ms is clipped", g1.forwardFullVolume && g2.forwardFullVolume)
        assertFalse("Grace window must never duck local playback", g2.shouldDuckLocalPlayback)
        assertFalse("Grace window must never flush local playback", g2.triggerLocalBargeIn)

        // 2. Sustained loud speech (8 consecutive chunks = 1,024 ms) triggers fallback hard-flush once
        var flushCount = 0
        for (i in 1..10) {
            val ev = gate.evaluate(
                speechProb = 0.80f,
                postFilterRms = 3_500,
                isAssistantSpeaking = true,
                speakingTurnEpoch = 1L,
                msSinceSpeakerOutputStart = 500L + i * 128L,
            )
            if (ev.triggerLocalBargeIn) flushCount++
            if (i >= 2) assertTrue("Chunk $i should keep playback ducked", ev.shouldDuckLocalPlayback)
        }
        assertEquals("Sustained loud speech must fire fallback flush exactly once per turn", 1, flushCount)

        // 3. When background video/media is active, console-level dialogue (RMS 1,600) does NOT duck Treddy
        val mediaGate = LiveSpeechGate()
        repeat(4) { i ->
            val ev = mediaGate.evaluate(
                speechProb = 0.72f,
                postFilterRms = 1_600,
                isAssistantSpeaking = true,
                speakingTurnEpoch = 2L,
                msSinceSpeakerOutputStart = 600L + i * 128L,
                backgroundMediaActive = true,
            )
            assertFalse("Console video dialogue (RMS 1600) must not duck Treddy", ev.shouldDuckLocalPlayback)
        }
        // Loud near-field user speech (3 chunks at RMS 2,500, prob >= 0.62) ducks cleanly
        assertFalse(mediaGate.evaluate(0.75f, 2_500, true, 2L, 1_200L, true).shouldDuckLocalPlayback)
        assertFalse(mediaGate.evaluate(0.75f, 2_500, true, 2L, 1_328L, true).shouldDuckLocalPlayback)
        assertTrue(mediaGate.evaluate(0.75f, 2_500, true, 2L, 1_456L, true).shouldDuckLocalPlayback)
    }

    @Test
    fun backgroundMediaDetector_distinguishesBeltNoiseAndWakeLeadIn_fromConsoleVideoDialogue() {
        // 1. Loud treadmill belt/incline noise (RMS 4,500, Silero prob 0.12) -> false
        val beltDetector = BackgroundMediaDetector()
        for (i in 0 until 120) {
            beltDetector.recordIdleSample(nowMs = 10_000L + i * 128L, speechProb = 0.12f, postFilterRms = 4_500)
        }
        assertFalse("Belt noise must not register as background video", beltDetector.isBackgroundMediaPlaying(10_000L + 120 * 128L))

        // 2. Quiet room with user saying "Hey Treddy" ONLY in trailing 1.5 s -> false
        val wakeLeadDetector = BackgroundMediaDetector()
        val wakeNow = 30_000L
        for (i in 0 until 120) {
            val ts = wakeNow - (120 - i) * 128L
            val inTrailingWake = ts > wakeNow - BackgroundMediaDetector.WAKE_LEAD_EXCLUSION_MS
            wakeLeadDetector.recordIdleSample(
                nowMs = ts,
                speechProb = if (inTrailingWake) 0.92f else 0.05f,
                postFilterRms = if (inTrailingWake) 5_000 else 180,
            )
        }
        assertFalse("User's own wake phrase in trailing 1.5s must not trigger background media", wakeLeadDetector.isBackgroundMediaPlaying(wakeNow))

        // 3. Console phone playing YouTube/podcast dialogue (~25% speech across pre-wake 16s) -> true
        val videoDetector = BackgroundMediaDetector()
        val videoNow = 50_000L
        for (i in 0 until 120) {
            val ts = videoNow - (120 - i) * 128L
            val dialogueChunk = (i % 16) in 2..5 // 4/16 = 25% duty cycle across multiple bursts
            videoDetector.recordIdleSample(
                nowMs = ts,
                speechProb = if (dialogueChunk) 0.72f else 0.08f,
                postFilterRms = if (dialogueChunk) 1_400 else 450,
            )
        }
        assertTrue("Sustained console video dialogue must be detected", videoDetector.isBackgroundMediaPlaying(videoNow))
    }

    @Test
    fun comfortNoiseAttenuation_reducesAmplitudeBy24dBWithoutZeroLengthDrop() {
        val raw = sinePcm16(freqHz = 440.0, amplitude = 4_000.0, durationSec = 0.1)
        val comfort = ByteArray(raw.size)
        val written = LiveSpeechGate.attenuateComfortNoisePcm16(raw, raw.size, comfort)
        assertEquals(raw.size, written)
        val ratio = rmsPcm16(comfort) / rmsPcm16(raw)
        assertTrue("Comfort attenuation must be ~1/16 (-24 dB), got ratio=$ratio", ratio in 0.05..0.08)
    }
}
