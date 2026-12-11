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

        // 3. While assistant is SPEAKING: single-chunk or distant TV spike must NOT barge-in
        val distantTv = gate.evaluate(speechProb = 0.70f, postFilterRms = 1_000, isAssistantSpeaking = true)
        assertFalse(distantTv.forwardFullVolume)
        assertFalse(distantTv.isRealUserSpeech)

        val singleBurst = gate.evaluate(speechProb = 0.75f, postFilterRms = 2_200, isAssistantSpeaking = true)
        assertFalse("Single 128ms burst during SPEAKING must not barge-in yet", singleBurst.forwardFullVolume)

        // Second consecutive strong near-field chunk -> genuine barge-in opens gate!
        val confirmedBargeIn = gate.evaluate(speechProb = 0.78f, postFilterRms = 2_400, isAssistantSpeaking = true)
        assertTrue("2 consecutive strong chunks during SPEAKING must allow barge-in", confirmedBargeIn.forwardFullVolume)
        assertTrue(confirmedBargeIn.isRealUserSpeech)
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
