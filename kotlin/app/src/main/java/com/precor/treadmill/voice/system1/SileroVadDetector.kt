package com.precor.treadmill.voice.system1

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.res.AssetManager
import android.util.Log
import java.nio.FloatBuffer
import java.nio.LongBuffer

enum class VadEvent {
    SILENCE,
    SPEECH_START,
    SPEECH_CONTINUE,
    SPEECH_END,
    SPEECH_END_TRUNCATED,
}

/**
 * Pure-Kotlin endpointing state machine on top of 32 ms (512-sample @ 16 kHz) Silero VAD frames.
 *
 * Ensures local STT only runs while speech is active, prevents single-frame noise clicks from
 * opening STT, detects crisp end-of-utterance (~576 ms trailing silence), and caps runaway
 * loud-room captures at [maxUtteranceFrames] (~6 s).
 */
internal class VadEndpointTracker(
    private val speechStartThreshold: Float = 0.50f,
    private val speechContinueThreshold: Float = 0.35f,
    private val minStartFrames: Int = 2,          // 2 x 32 ms = 64 ms speech onset
    private val minSilenceEndFrames: Int = HANDS_FREE_SILENCE_END_FRAMES,
    private val maxUtteranceFrames: Int = 188,    // 188 x 32 ms = ~6.0 s max utterance
) {
    companion object {
        const val FRAME_DURATION_MS = 32L
        /** 18 x 32 ms = 576 ms trailing silence for hands-free chatter safety. */
        const val HANDS_FREE_SILENCE_END_FRAMES = 18
        /** 10 x 32 ms = 320 ms crisp trailing silence during explicit post-wake capture. */
        const val POST_WAKE_SILENCE_END_FRAMES = 10
        /** 6 x 32 ms = 192 ms early trailing silence when EOT classifier confirms a complete atomic command. */
        const val FAST_COMPLETE_POST_WAKE_SILENCE_FRAMES = 6
    }

    private var inSpeech = false
    private var onsetFrames = 0
    private var silentFrames = 0
    private var speechFrames = 0

    val isSpeaking: Boolean get() = inSpeech
    val currentSilentFrames: Int get() = silentFrames

    fun reset() {
        inSpeech = false
        onsetFrames = 0
        silentFrames = 0
        speechFrames = 0
    }

    fun onProbability(
        prob: Float,
        minSilenceEndFramesOverride: Int = minSilenceEndFrames,
    ): VadEvent {
        if (!prob.isFinite()) return if (inSpeech) VadEvent.SPEECH_CONTINUE else VadEvent.SILENCE

        if (!inSpeech) {
            if (prob >= speechStartThreshold) {
                onsetFrames++
                if (onsetFrames >= minStartFrames) {
                    inSpeech = true
                    onsetFrames = 0
                    silentFrames = 0
                    speechFrames = minStartFrames
                    return VadEvent.SPEECH_START
                }
            } else {
                onsetFrames = 0
            }
            return VadEvent.SILENCE
        }

        // Currently in speech
        speechFrames++
        if (prob >= speechContinueThreshold) {
            silentFrames = 0
        } else {
            silentFrames++
        }

        val endFrames = minSilenceEndFramesOverride.coerceAtLeast(1)
        if (silentFrames >= endFrames) {
            reset()
            return VadEvent.SPEECH_END
        }
        if (speechFrames >= maxUtteranceFrames) {
            reset()
            return VadEvent.SPEECH_END_TRUNCATED
        }
        return VadEvent.SPEECH_CONTINUE
    }
}

/**
 * Pure-Kotlin 512-sample (32 ms) Silero VAD v5 framer with 64-sample left context (`[1, 576]`).
 *
 * Accepts arbitrary-length 16 kHz mono PCM16 LE chunks (e.g. AudioCapture's 2048-sample reads),
 * normalizes shorts to `[-1, 1]` float32, and invokes [frameRunner] on exact 576-sample windows.
 */
internal class SileroVadFramePipeline(
    private val frameRunner: (FloatArray) -> Float,
) {
    companion object {
        const val SAMPLE_RATE = 16_000L
        const val FRAME_SAMPLES = 512      // 32 ms @ 16 kHz
        const val CONTEXT_SAMPLES = 64     // Silero VAD v5 left context
        const val INPUT_SAMPLES = FRAME_SAMPLES + CONTEXT_SAMPLES // 576
    }

    private val context = FloatArray(CONTEXT_SAMPLES)
    private val remainder = FloatArray(FRAME_SAMPLES)
    private var remainderLen = 0
    private val frameInput = FloatArray(INPUT_SAMPLES)

    fun reset() {
        context.fill(0f)
        remainderLen = 0
    }

    fun processPcm16(pcmBytes: ByteArray, length: Int = pcmBytes.size): FloatArray {
        val sampleCount = minOf(length, pcmBytes.size) / 2
        if (sampleCount <= 0) return FloatArray(0)

        val totalFrames = (remainderLen + sampleCount) / FRAME_SAMPLES
        val probs = if (totalFrames > 0) FloatArray(totalFrames) else FloatArray(0)
        var outIdx = 0
        var bytePos = 0
        var remaining = sampleCount

        while (remaining > 0) {
            val need = FRAME_SAMPLES - remainderLen
            val take = minOf(need, remaining)
            for (i in 0 until take) {
                val lo = pcmBytes[bytePos].toInt() and 0xFF
                val hi = pcmBytes[bytePos + 1].toInt()
                val sample = ((hi shl 8) or lo).toShort()
                remainder[remainderLen + i] = sample.toFloat() / 32768.0f
                bytePos += 2
            }
            remainderLen += take
            remaining -= take

            if (remainderLen == FRAME_SAMPLES) {
                context.copyInto(frameInput, destinationOffset = 0, startIndex = 0, endIndex = CONTEXT_SAMPLES)
                remainder.copyInto(frameInput, destinationOffset = CONTEXT_SAMPLES, startIndex = 0, endIndex = FRAME_SAMPLES)
                remainder.copyInto(
                    destination = context,
                    destinationOffset = 0,
                    startIndex = FRAME_SAMPLES - CONTEXT_SAMPLES,
                    endIndex = FRAME_SAMPLES,
                )
                probs[outIdx++] = frameRunner(frameInput)
                remainderLen = 0
            }
        }
        return probs
    }
}

/**
 * Persistent ONNX Runtime wrapper for MIT-licensed Silero VAD v5 (`assets/vad/silero_vad.onnx`).
 *
 * Must be driven and closed from a single dedicated worker thread (no concurrent session.run/close).
 */
class SileroVadDetector private constructor(
    private val env: OrtEnvironment,
    private val options: OrtSession.SessionOptions,
    private val session: OrtSession,
) : AutoCloseable {

    companion object {
        private const val TAG = "SileroVad"
        const val DEFAULT_ASSET_PATH = "vad/silero_vad.onnx"
        private const val STATE_SIZE = 2 * 1 * 128

        fun tryCreate(
            assetManager: AssetManager,
            assetPath: String = DEFAULT_ASSET_PATH,
        ): SileroVadDetector? {
            val env = OrtEnvironment.getEnvironment()
            val options = OrtSession.SessionOptions().apply {
                setIntraOpNumThreads(1)
                setInterOpNumThreads(1)
            }
            return try {
                val bytes = assetManager.open(assetPath).use { it.readBytes() }
                val session = env.createSession(bytes, options)
                Log.i(TAG, "Loaded persistent Silero VAD v5 session ($assetPath)")
                SileroVadDetector(env, options, session)
            } catch (e: Exception) {
                runCatching { options.close() }
                Log.w(TAG, "Silero VAD unavailable ($assetPath): ${e.message}")
                null
            }
        }
    }

    private var stateFlat = FloatArray(STATE_SIZE)
    private val srArray = longArrayOf(SileroVadFramePipeline.SAMPLE_RATE)
    private val pipeline = SileroVadFramePipeline(::runFrame)
    private val tracker = VadEndpointTracker()

    val isSpeaking: Boolean get() = tracker.isSpeaking
    val currentSilentFrames: Int get() = tracker.currentSilentFrames

    fun reset() {
        stateFlat.fill(0f)
        pipeline.reset()
        tracker.reset()
    }

    /** Processes raw 16 kHz mono PCM16 LE bytes and returns VAD events for each 32 ms frame. */
    fun processPcm16(
        pcmBytes: ByteArray,
        length: Int = pcmBytes.size,
        postWakeWord: Boolean = false,
    ): List<VadEvent> {
        val probs = pipeline.processPcm16(pcmBytes, length)
        if (probs.isEmpty()) return emptyList()
        val endFrames = if (postWakeWord) {
            VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES
        } else {
            VadEndpointTracker.HANDS_FREE_SILENCE_END_FRAMES
        }
        return probs.map { tracker.onProbability(it, minSilenceEndFramesOverride = endFrames) }
    }

    /** Returns max 32 ms Silero speech probability across [pcmBytes] without mutating [tracker]. */
    fun maxSpeechProbability(
        pcmBytes: ByteArray,
        length: Int = pcmBytes.size,
    ): Float {
        val probs = pipeline.processPcm16(pcmBytes, length)
        var maxProb = 0f
        for (p in probs) {
            if (p.isFinite() && p > maxProb) maxProb = p
        }
        return maxProb
    }

    @Suppress("UNCHECKED_CAST")
    private fun runFrame(samples576: FloatArray): Float {
        val inputShape = longArrayOf(1L, samples576.size.toLong())
        val stateShape = longArrayOf(2L, 1L, 128L)
        val srShape = longArrayOf() // scalar int64

        OnnxTensor.createTensor(env, FloatBuffer.wrap(samples576), inputShape).use { inputTensor ->
            OnnxTensor.createTensor(env, FloatBuffer.wrap(stateFlat), stateShape).use { stateTensor ->
                OnnxTensor.createTensor(env, LongBuffer.wrap(srArray), srShape).use { srTensor ->
                    val feeds = mapOf(
                        "input" to inputTensor,
                        "state" to stateTensor,
                        "sr" to srTensor,
                    )
                    session.run(feeds).use { result ->
                        val out = result[0].value as Array<FloatArray>
                        val nextState = result[1].value as Array<Array<FloatArray>>
                        var idx = 0
                        for (i in 0 until 2) {
                            val row = nextState[i][0]
                            for (j in 0 until 128) {
                                stateFlat[idx++] = row[j]
                            }
                        }
                        return out[0][0]
                    }
                }
            }
        }
    }

    override fun close() {
        runCatching { session.close() }
        runCatching { options.close() }
        Log.i(TAG, "Closed Silero VAD session")
    }
}
