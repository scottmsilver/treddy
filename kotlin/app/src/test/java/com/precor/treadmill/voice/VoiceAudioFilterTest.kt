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

        // Single 128ms cough/onset forwards full volume (0 ms onset clipping) without cutting off local playback
        val singleBurst = gate.evaluate(speechProb = 0.72f, postFilterRms = 900, isAssistantSpeaking = true)
        assertTrue("Chunk 1 speech onset must forward full volume so 0 ms of the word is clipped", singleBurst.forwardFullVolume)
        assertFalse("Single 128ms burst must not mark confirmed user speech yet", singleBurst.isRealUserSpeech)
        assertFalse("Single 128ms cough must not flush local speaker playback", singleBurst.triggerLocalBargeIn)

        // Silence after single cough resets streak without firing local barge-in
        val afterCough = gate.evaluate(speechProb = 0.10f, postFilterRms = 1_200, isAssistantSpeaking = true)
        assertFalse(afterCough.isRealUserSpeech)
        assertFalse(afterCough.triggerLocalBargeIn)

        // Two consecutive AEC-attenuated near-field speech chunks (RMS ~950..1096, prob >= 0.55) confirm local barge-in once
        val chunk1 = gate.evaluate(speechProb = 0.72f, postFilterRms = 950, isAssistantSpeaking = true)
        assertTrue(chunk1.forwardFullVolume)
        assertFalse(chunk1.triggerLocalBargeIn)

        val chunk2 = gate.evaluate(speechProb = 0.74f, postFilterRms = 1_096, isAssistantSpeaking = true)
        assertTrue("2 consecutive AEC-attenuated speech chunks must forward full volume", chunk2.forwardFullVolume)
        assertTrue("2 consecutive AEC-attenuated speech chunks must confirm user speech", chunk2.isRealUserSpeech)
        assertTrue("2 consecutive AEC-attenuated speech chunks must fire local barge-in flush once", chunk2.triggerLocalBargeIn)

        // Third consecutive chunk stays open but does NOT re-fire triggerLocalBargeIn in the same speaking turn
        val chunk3 = gate.evaluate(speechProb = 0.76f, postFilterRms = 1_150, isAssistantSpeaking = true)
        assertTrue(chunk3.forwardFullVolume)
        assertTrue(chunk3.isRealUserSpeech)
        assertFalse("triggerLocalBargeIn must fire once per assistant speaking turn", chunk3.triggerLocalBargeIn)

        // Missing/null VAD frame resets bargeInStreak so non-consecutive speech chunks cannot confirm barge-in
        val freshGate = LiveSpeechGate()
        assertFalse(freshGate.evaluate(speechProb = 0.60f, postFilterRms = 900, isAssistantSpeaking = true, speakingTurnEpoch = 1L).triggerLocalBargeIn)
        assertFalse(freshGate.evaluate(speechProb = null, postFilterRms = 900, isAssistantSpeaking = true, speakingTurnEpoch = 1L).triggerLocalBargeIn)
        assertFalse(freshGate.evaluate(speechProb = 0.60f, postFilterRms = 900, isAssistantSpeaking = true, speakingTurnEpoch = 1L).triggerLocalBargeIn)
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
