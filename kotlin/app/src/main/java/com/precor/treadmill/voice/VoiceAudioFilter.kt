package com.precor.treadmill.voice

import java.util.concurrent.atomic.AtomicReference
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Selectable client-side acoustic belt-rumble filter modes for Treddy's STT + Gemini Live path.
 *
 * Never applied to the raw `AudioCapture.onRawPcmChunk` tap used by `OnnxWakeWordDetector`
 * (`hey_treddy.onnx` v3) or Stage 2 wake pre-roll verification so wake calibration stays intact.
 */
enum class VoiceAudioFilterMode(val key: String) {
    OFF("off"),
    HPF_85("hpf_85"),
    HPF_110("hpf_110"),
    HPF_135_GATE("hpf_135_gate");

    companion object {
        val DEFAULT: VoiceAudioFilterMode = HPF_110

        fun fromKey(key: String?): VoiceAudioFilterMode? {
            val normalized = key?.trim()?.lowercase() ?: return null
            return entries.firstOrNull { it.key == normalized }
        }
    }
}

/**
 * Runtime-switchable filter configuration and bounded 1-shot debug raw-PCM capture trigger
 * (only armed via debuggable-build ADB intent `com.precor.treadmill.VOICE_AUDIO_FILTER`).
 */
object VoiceAudioFilterConfig {
    /** Strict 30-second cap (16 kHz * 2 B * 30 s = 960 KB) for debug raw-PCM session capture. */
    const val MAX_DEBUG_CAPTURE_BYTES: Int = 16_000 * 2 * 30

    @Volatile
    var mode: VoiceAudioFilterMode = VoiceAudioFilterMode.DEFAULT

    private val pendingRawCapturePath = AtomicReference<String?>(null)

    val isRawCaptureArmed: Boolean
        get() = pendingRawCapturePath.get() != null

    fun armNextSessionRawCapture(path: String?) {
        pendingRawCapturePath.set(path?.trim()?.takeIf { it.isNotEmpty() })
    }

    fun consumeNextSessionRawCapture(): String? = pendingRawCapturePath.getAndSet(null)
}

/**
 * Pure-Kotlin, zero-steady-state-allocation 16 kHz mono PCM16 belt-rumble filter.
 *
 * Implements exact RBJ Audio EQ Cookbook 2nd-order Butterworth high-pass biquads
 * (`Q = 1 / sqrt(2)`) at 85 Hz, 110 Hz, or 135 Hz (+ optional soft -10 dB noise-floor
 * expander in [VoiceAudioFilterMode.HPF_135_GATE]).
 *
 * Single-threaded stateful DSP instance: confine each instance to one audio thread
 * (one in `AudioCapture` under `dispatchLock`, one on `System1VoicePipeline`'s worker).
 */
class VoiceAudioFilter(
    initialMode: VoiceAudioFilterMode = VoiceAudioFilterConfig.mode,
    private val sampleRateHz: Double = 16_000.0,
) {
    private data class BiquadCoeffs(
        val b0: Double,
        val b1: Double,
        val b2: Double,
        val a1: Double,
        val a2: Double,
    )

    companion object {
        private const val GATE_FRAME_SAMPLES = 320 // 20 ms @ 16 kHz
        private const val GATE_HOLD_FRAMES = 6     // 120 ms hold
        private const val GATE_ATTENUATION_GAIN = 0.316227766 // -10 dB

        private fun butterworthHighPass(cutoffHz: Double, fs: Double): BiquadCoeffs {
            val q = sqrt(0.5)
            val w0 = 2.0 * PI * cutoffHz / fs
            val cosW0 = cos(w0)
            val alpha = sin(w0) / (2.0 * q)
            val a0 = 1.0 + alpha
            return BiquadCoeffs(
                b0 = ((1.0 + cosW0) * 0.5) / a0,
                b1 = (-(1.0 + cosW0)) / a0,
                b2 = ((1.0 + cosW0) * 0.5) / a0,
                a1 = (-2.0 * cosW0) / a0,
                a2 = (1.0 - alpha) / a0,
            )
        }
    }

    private val coeffs85 = butterworthHighPass(85.0, sampleRateHz)
    private val coeffs110 = butterworthHighPass(110.0, sampleRateHz)
    private val coeffs135 = butterworthHighPass(135.0, sampleRateHz)

    private var activeMode: VoiceAudioFilterMode = initialMode
    private var x1 = 0.0
    private var x2 = 0.0
    private var y1 = 0.0
    private var y2 = 0.0

    // Soft noise-floor expander state (HPF_135_GATE only)
    private var noiseFloorRms = 0.0
    private var gateHoldFrames = 0
    private var gateGain = 1.0

    fun reset() {
        x1 = 0.0
        x2 = 0.0
        y1 = 0.0
        y2 = 0.0
        noiseFloorRms = 0.0
        gateHoldFrames = 0
        gateGain = 1.0
    }

    /**
     * Filters [length] bytes of little-endian 16-bit mono PCM from [src] into [dst].
     * Returns the number of bytes written (even byte count `<= min(length, src.size, dst.size)`).
     */
    fun processPcm16(
        src: ByteArray,
        length: Int,
        dst: ByteArray,
        modeOverride: VoiceAudioFilterMode = VoiceAudioFilterConfig.mode,
    ): Int {
        val evenBytes = minOf(length, src.size, dst.size) and -2
        if (evenBytes <= 0) return 0
        if (modeOverride != activeMode) {
            activeMode = modeOverride
            reset()
        }
        if (modeOverride == VoiceAudioFilterMode.OFF) {
            if (src !== dst) {
                src.copyInto(dst, destinationOffset = 0, startIndex = 0, endIndex = evenBytes)
            }
            return evenBytes
        }

        val c = when (modeOverride) {
            VoiceAudioFilterMode.HPF_85 -> coeffs85
            VoiceAudioFilterMode.HPF_110 -> coeffs110
            VoiceAudioFilterMode.HPF_135_GATE -> coeffs135
            VoiceAudioFilterMode.OFF -> return evenBytes
        }

        var bx1 = x1
        var bx2 = x2
        var by1 = y1
        var by2 = y2

        var i = 0
        while (i < evenBytes) {
            val lo = src[i].toInt() and 0xFF
            val hi = src[i + 1].toInt()
            val x0 = ((hi shl 8) or lo).toShort().toDouble()
            val y0 = c.b0 * x0 + c.b1 * bx1 + c.b2 * bx2 - c.a1 * by1 - c.a2 * by2
            bx2 = bx1
            bx1 = x0
            by2 = by1
            by1 = y0

            val clamped = y0.roundToInt().coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
            dst[i] = (clamped and 0xFF).toByte()
            dst[i + 1] = ((clamped shr 8) and 0xFF).toByte()
            i += 2
        }
        x1 = bx1
        x2 = bx2
        y1 = by1
        y2 = by2

        if (modeOverride == VoiceAudioFilterMode.HPF_135_GATE) {
            applySoftNoiseGateInPlace(dst, evenBytes)
        }
        return evenBytes
    }

    fun filterCopy(
        src: ByteArray,
        length: Int = src.size,
        modeOverride: VoiceAudioFilterMode = VoiceAudioFilterConfig.mode,
    ): ByteArray {
        val evenBytes = minOf(length, src.size) and -2
        if (evenBytes <= 0) return ByteArray(0)
        val out = ByteArray(evenBytes)
        processPcm16(src, evenBytes, out, modeOverride)
        return out
    }

    private fun applySoftNoiseGateInPlace(buf: ByteArray, evenBytes: Int) {
        val frameBytes = GATE_FRAME_SAMPLES * 2
        var offset = 0
        while (offset < evenBytes) {
            val end = minOf(offset + frameBytes, evenBytes)
            val sampleCount = (end - offset) / 2
            var sumSq = 0.0
            var p = offset
            while (p < end) {
                val lo = buf[p].toInt() and 0xFF
                val hi = buf[p + 1].toInt()
                val s = ((hi shl 8) or lo).toShort().toDouble()
                sumSq += s * s
                p += 2
            }
            val rms = sqrt(sumSq / maxOf(sampleCount, 1) + 1e-12)
            noiseFloorRms = when {
                noiseFloorRms <= 0.0 -> maxOf(rms, 150.0)
                rms < noiseFloorRms * 1.4 -> 0.92 * noiseFloorRms + 0.08 * rms
                else -> 0.995 * noiseFloorRms + 0.005 * rms
            }

            val targetGain = if (rms >= maxOf(noiseFloorRms * 1.6, 350.0)) {
                gateHoldFrames = GATE_HOLD_FRAMES
                1.0
            } else if (gateHoldFrames > 0) {
                gateHoldFrames--
                1.0
            } else {
                GATE_ATTENUATION_GAIN
            }

            val alpha = if (targetGain > gateGain) 0.65 else 0.25
            gateGain += alpha * (targetGain - gateGain)

            if (gateGain < 0.999) {
                var q = offset
                while (q < end) {
                    val lo = buf[q].toInt() and 0xFF
                    val hi = buf[q + 1].toInt()
                    val s = ((hi shl 8) or lo).toShort().toDouble()
                    val scaled = (s * gateGain).roundToInt().coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
                    buf[q] = (scaled and 0xFF).toByte()
                    buf[q + 1] = ((scaled shr 8) and 0xFF).toByte()
                    q += 2
                }
            }
            offset = end
        }
    }
}

/**
 * Neural speech gate for outbound Gemini Live audio and speech-anchored watchdog tracking.
 *
 * Uses on-device Silero VAD speech probability (when available) so steady/rhythmic treadmill
 * belt noise (`RMS 1,300–5,900`, Silero prob `< 0.25`):
 *  1. Does NOT mark `AudioCapture.isSpeaking = true` (letting the 6.5 s post-turn auto-sleep
 *     fire reliably while running),
 *  2. Attenuates non-speech outbound chunks to `-24 dB` comfort floor (`sample shr 4`) rather
 *     than dropping packets, keeping Gemini's `audioOffset` clock continuous while preventing
 *     belt thumps / distant TV from triggering server VAD or mid-sentence barge-in cutoffs,
 *  3. Opens immediately (1 chunk, `1,024 ms` hangover) on gentle user speech during `LISTENING`;
 *     while Treddy is `SPEAKING`, forwards Chunk 1 at full volume immediately on neural speech
 *     (`prob >= 0.48`, `rms >= 450`, accommodating hardware-AEC double-talk attenuation so `0 ms`
 *     of the opening syllable is clipped) and confirms local barge-in on 2 consecutive chunks
 *     (`256 ms`, `prob >= 0.55`, `rms >= 450`) so a single cough never cuts off Treddy locally.
 */
class LiveSpeechGate {
    companion object {
        const val FALLBACK_RMS_THRESHOLD = 800
        const val LISTENING_ONSET_PROB = 0.35f
        const val LISTENING_CONTINUE_PROB = 0.28f
        const val LISTENING_MIN_RMS = 350
        const val LISTENING_HANGOVER_CHUNKS = 8 // 8 x 128 ms = 1,024 ms

        const val BARGE_IN_PASS_PROB = 0.48f
        const val BARGE_IN_ONSET_PROB = 0.55f
        const val BARGE_IN_CONSECUTIVE_CHUNKS = 2 // 2 x 128 ms = 256 ms
        const val BARGE_IN_MIN_RMS = 450
        const val BARGE_IN_PASS_HANGOVER_CHUNKS = 2 // 2 x 128 ms = 256 ms
        const val BARGE_IN_HANGOVER_CHUNKS = 6 // 6 x 128 ms = 768 ms

        const val WATCHDOG_SPEECH_PROB = 0.42f
        const val WATCHDOG_MIN_RMS = 450

        /** Writes `-24 dB` comfort-attenuated PCM16 (`sample >> 4`) from [src] into [dst]. */
        fun attenuateComfortNoisePcm16(src: ByteArray, length: Int, dst: ByteArray): Int {
            val evenBytes = minOf(length, src.size, dst.size) and -2
            var i = 0
            while (i < evenBytes) {
                val lo = src[i].toInt() and 0xFF
                val hi = src[i + 1].toInt()
                val attenuated = ((hi shl 8) or lo).toShort().toInt() shr 4
                dst[i] = (attenuated and 0xFF).toByte()
                dst[i + 1] = ((attenuated shr 8) and 0xFF).toByte()
                i += 2
            }
            return evenBytes
        }
    }

    data class Evaluation(
        val forwardFullVolume: Boolean,
        val isRealUserSpeech: Boolean,
        val triggerLocalBargeIn: Boolean = false,
    )

    private var hangoverRemaining = 0
    private var bargeInStreak = 0
    private var wasAssistantSpeaking = false
    private var localBargeInTriggeredInTurn = false
    private var lastSpeakingTurnEpoch = Long.MIN_VALUE

    fun reset() {
        hangoverRemaining = 0
        bargeInStreak = 0
        wasAssistantSpeaking = false
        localBargeInTriggeredInTurn = false
        lastSpeakingTurnEpoch = Long.MIN_VALUE
    }

    fun evaluate(
        speechProb: Float?,
        postFilterRms: Int,
        isAssistantSpeaking: Boolean,
        speakingTurnEpoch: Long = 0L,
    ): Evaluation {
        if (isAssistantSpeaking && (!wasAssistantSpeaking || speakingTurnEpoch != lastSpeakingTurnEpoch)) {
            // Entering SPEAKING (or starting a new assistant speaking turn): clear stale state cleanly.
            hangoverRemaining = 0
            bargeInStreak = 0
            localBargeInTriggeredInTurn = false
            lastSpeakingTurnEpoch = speakingTurnEpoch
        } else if (!isAssistantSpeaking && wasAssistantSpeaking) {
            bargeInStreak = 0
            localBargeInTriggeredInTurn = false
        }
        wasAssistantSpeaking = isAssistantSpeaking

        if (speechProb == null || !speechProb.isFinite()) {
            bargeInStreak = 0
            return Evaluation(
                forwardFullVolume = true,
                isRealUserSpeech = postFilterRms >= FALLBACK_RMS_THRESHOLD,
            )
        }

        if (isAssistantSpeaking) {
            val passCandidate = speechProb >= BARGE_IN_PASS_PROB && postFilterRms >= BARGE_IN_MIN_RMS
            val confirmCandidate = speechProb >= BARGE_IN_ONSET_PROB && postFilterRms >= BARGE_IN_MIN_RMS
            if (confirmCandidate) {
                bargeInStreak++
                if (bargeInStreak >= BARGE_IN_CONSECUTIVE_CHUNKS) {
                    hangoverRemaining = BARGE_IN_HANGOVER_CHUNKS
                    val fireLocalFlush = !localBargeInTriggeredInTurn
                    localBargeInTriggeredInTurn = true
                    return Evaluation(
                        forwardFullVolume = true,
                        isRealUserSpeech = true,
                        triggerLocalBargeIn = fireLocalFlush,
                    )
                }
                hangoverRemaining = maxOf(hangoverRemaining, BARGE_IN_PASS_HANGOVER_CHUNKS)
                return Evaluation(forwardFullVolume = true, isRealUserSpeech = false, triggerLocalBargeIn = false)
            } else {
                bargeInStreak = 0
                if (passCandidate) {
                    hangoverRemaining = maxOf(hangoverRemaining, BARGE_IN_PASS_HANGOVER_CHUNKS)
                    return Evaluation(forwardFullVolume = true, isRealUserSpeech = false, triggerLocalBargeIn = false)
                }
            }
            if (hangoverRemaining > 0) {
                hangoverRemaining--
                return Evaluation(forwardFullVolume = true, isRealUserSpeech = false, triggerLocalBargeIn = false)
            }
            return Evaluation(forwardFullVolume = false, isRealUserSpeech = false, triggerLocalBargeIn = false)
        }

        val isRealSpeech = speechProb >= WATCHDOG_SPEECH_PROB && postFilterRms >= WATCHDOG_MIN_RMS
        val openOnset = speechProb >= LISTENING_ONSET_PROB && postFilterRms >= LISTENING_MIN_RMS
        val continueSpeech = hangoverRemaining > 0 && speechProb >= LISTENING_CONTINUE_PROB && postFilterRms >= LISTENING_MIN_RMS

        return when {
            openOnset || continueSpeech -> {
                hangoverRemaining = LISTENING_HANGOVER_CHUNKS
                Evaluation(forwardFullVolume = true, isRealUserSpeech = isRealSpeech)
            }
            hangoverRemaining > 0 -> {
                hangoverRemaining--
                Evaluation(forwardFullVolume = true, isRealUserSpeech = isRealSpeech)
            }
            else -> Evaluation(forwardFullVolume = false, isRealUserSpeech = isRealSpeech)
        }
    }
}
