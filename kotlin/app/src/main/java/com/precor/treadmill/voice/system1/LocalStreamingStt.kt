package com.precor.treadmill.voice.system1

import android.content.res.AssetManager
import android.util.Log
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineRecognizer
import com.k2fsa.sherpa.onnx.OnlineRecognizerConfig
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineTransducerModelConfig
import kotlin.math.abs
import kotlin.math.min
import kotlin.math.sqrt

internal const val TARGET_STT_RMS = 0.08f
internal const val MAX_STT_GAIN = 12.0f
internal const val STT_ACTIVE_FRAME_SAMPLES = 320 // 20 ms @ 16 kHz
internal const val STT_ACTIVE_FRAME_RMS_FLOOR = 0.0025f
internal const val STT_NOISE_FLOOR_RMS = 0.0018f
internal const val QUIET_SPEECH_RECOVERY_RMS = 0.03f

/**
 * Computes active-speech RMS across 20 ms (320-sample) frames with frame RMS >= 0.0025,
 * falling back to whole-clip RMS if no frame exceeds the active threshold.
 */
internal fun computeActiveSpeechRms(samples: FloatArray): Float {
    if (samples.isEmpty()) return 0f
    var activeSumSq = 0.0
    var activeSamples = 0
    var totalSumSq = 0.0
    var idx = 0
    while (idx < samples.size) {
        val end = min(idx + STT_ACTIVE_FRAME_SAMPLES, samples.size)
        var frameSumSq = 0.0
        for (i in idx until end) {
            val s = samples[i].toDouble()
            frameSumSq += s * s
        }
        val frameLen = end - idx
        totalSumSq += frameSumSq
        val frameRms = sqrt(frameSumSq / frameLen).toFloat()
        if (frameRms >= STT_ACTIVE_FRAME_RMS_FLOOR) {
            activeSumSq += frameSumSq
            activeSamples += frameLen
        }
        idx = end
    }
    return if (activeSamples > 0) {
        sqrt(activeSumSq / activeSamples).toFloat()
    } else {
        sqrt(totalSumSq / samples.size).toFloat()
    }
}

/** Computes active-speech RMS directly from 16-bit little-endian mono PCM chunks. */
internal fun computeActiveSpeechRmsFromPcm16(chunks: List<ByteArray>): Float {
    val totalSamples = chunks.sumOf { it.size / 2 }
    if (totalSamples <= 0) return 0f
    val samples = FloatArray(totalSamples)
    var outPos = 0
    for (chunk in chunks) {
        val count = chunk.size / 2
        var bytePos = 0
        for (i in 0 until count) {
            val lo = chunk[bytePos].toInt() and 0xFF
            val hi = chunk[bytePos + 1].toInt()
            val s = ((hi shl 8) or lo).toShort()
            samples[outPos++] = s.toFloat() / 32768.0f
            bytePos += 2
        }
    }
    return computeActiveSpeechRms(samples)
}

/**
 * Normalizes quiet speech toward [TARGET_STT_RMS] (~-22 dBFS) capped by [MAX_STT_GAIN] and
 * peak headroom (`0.92f / maxAbs`), while leaving silence/hiss below [STT_NOISE_FLOOR_RMS]
 * (`~-55 dBFS`) completely unamplified.
 */
internal fun normalizeSpeechSamplesForStt(samples: FloatArray): FloatArray {
    if (samples.isEmpty()) return samples
    val activeRms = computeActiveSpeechRms(samples)
    if (!activeRms.isFinite() || activeRms < STT_NOISE_FLOOR_RMS || activeRms >= TARGET_STT_RMS) {
        return samples
    }
    var maxAbs = 0f
    for (s in samples) {
        val a = abs(s)
        if (a > maxAbs) maxAbs = a
    }
    if (!maxAbs.isFinite() || maxAbs <= 1e-7f) return samples
    val gain = min(MAX_STT_GAIN, min(TARGET_STT_RMS / activeRms, 0.92f / maxAbs))
    if (!gain.isFinite() || gain <= 1.05f) return samples
    return FloatArray(samples.size) { i ->
        (samples[i] * gain).coerceIn(-0.98f, 0.98f)
    }
}

/**
 * Clean streaming English STT interface (allows full JVM testing without native JNI).
 */
interface StreamingSttEngine : AutoCloseable {
    val isAvailable: Boolean
    fun beginUtterance()
    fun acceptPcm16(pcmBytes: ByteArray, length: Int = pcmBytes.size): String
    fun finishUtterance(): String
    fun reset()
    /**
     * Thread-safe one-shot transcription on a fresh temporary stream without touching the live
     * streaming utterance state (used by Stage 2 wake-word verification).
     * Checks [isCancelled] cooperatively between decode steps so timeout or `onPause` aborts quickly.
     */
    fun transcribeOneShot(
        chunks: List<ByteArray>,
        isCancelled: () -> Boolean = { false },
    ): String = ""
}

/**
 * Internal recognizer backend seam so the stream lifecycle (warm reuse after clean flush vs.
 * fresh stream recreation on mid-utterance abort/StopFence, plus thread-safe one-shot decode)
 * is 100% JVM unit-testable.
 */
internal interface SherpaStreamBackend<S> {
    fun createStream(): S
    fun acceptWaveform(stream: S, samples: FloatArray, sampleRate: Int)
    fun inputFinished(stream: S) {}
    fun isReady(stream: S): Boolean
    fun decode(stream: S)
    fun getResultText(stream: S): String
    fun reset(stream: S)
    fun releaseStream(stream: S)
    fun releaseRecognizer()
}

internal class ManagedSherpaStreamingStt<S>(
    private val backend: SherpaStreamBackend<S>,
) : StreamingSttEngine {

    companion object {
        internal const val SAMPLE_RATE = 16_000
        // 500 ms trailing silence pad drains all pending Zipformer-20M lookahead frames so
        // recognizer.reset(stream) leaves ZERO undecoded tail audio while preserving warm encoder
        // context for the next completed utterance.
        internal const val TAIL_SILENCE_SAMPLES = SAMPLE_RATE / 2
        // 500 ms quiet baseline warmup primes encoder left-context on init AND after recreation so
        // the very first utterance after idle / abort transcribes cleanly.
        internal const val WARMUP_SAMPLES = SAMPLE_RATE / 2
        // Stage 2 one-shot decode constants (empirically calibrated on zipformer-en-20M):
        // trailing 0.77 s warmup + 0.20 s gap -> reset -> full buffer + 0.40 s tail + inputFinished.
        internal const val ONE_SHOT_WARMUP_SAMPLES = 12_320 // ~0.77 s
        internal const val ONE_SHOT_GAP_SAMPLES = 3_200     // 0.20 s
        internal const val ONE_SHOT_TAIL_SAMPLES = 6_400    // 0.40 s
    }

    override val isAvailable: Boolean = true
    private val recognizerLock = Any()
    @Volatile
    private var closed = false
    private var stream: S? = backend.createStream()
    private var hasUndecodedAudio = false
    private val warmupSilence = FloatArray(WARMUP_SAMPLES)
    private val tailSilence = FloatArray(TAIL_SILENCE_SAMPLES)
    private val oneShotGap = FloatArray(ONE_SHOT_GAP_SAMPLES)
    private val oneShotTail = FloatArray(ONE_SHOT_TAIL_SAMPLES)

    init {
        // Warm encoder left-context buffers once on init thread so even utterance #1 decodes cleanly.
        synchronized(recognizerLock) {
            stream?.let { warmStreamLocked(it) }
        }
    }

    private fun warmStreamLocked(activeStream: S) {
        runCatching {
            backend.acceptWaveform(activeStream, warmupSilence, SAMPLE_RATE)
            while (backend.isReady(activeStream)) {
                backend.decode(activeStream)
            }
            backend.reset(activeStream)
        }
    }

    private fun recreateStreamLocked(): S {
        stream?.let { old -> runCatching { backend.releaseStream(old) } }
        val fresh = backend.createStream()
        stream = fresh
        hasUndecodedAudio = false
        warmStreamLocked(fresh)
        return fresh
    }

    override fun beginUtterance() {
        synchronized(recognizerLock) {
            if (closed) return
            val activeStream = if (hasUndecodedAudio || stream == null) {
                recreateStreamLocked()
            } else {
                stream!!
            }
            backend.reset(activeStream)
        }
    }

    override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String {
        val sampleCount = minOf(length, pcmBytes.size) / 2
        val samples = if (sampleCount > 0) pcm16ToFloatArray(pcmBytes, sampleCount) else null
        synchronized(recognizerLock) {
            if (closed) return ""
            val activeStream = stream ?: recreateStreamLocked()
            if (samples == null) return backend.getResultText(activeStream).trim()
            hasUndecodedAudio = true
            backend.acceptWaveform(activeStream, samples, SAMPLE_RATE)
            while (backend.isReady(activeStream)) {
                backend.decode(activeStream)
            }
            return backend.getResultText(activeStream).trim()
        }
    }

    override fun finishUtterance(): String {
        synchronized(recognizerLock) {
            if (closed) return ""
            val activeStream = stream ?: return ""
            var drainedCleanly = false
            return try {
                backend.acceptWaveform(activeStream, tailSilence, SAMPLE_RATE)
                while (backend.isReady(activeStream)) {
                    backend.decode(activeStream)
                }
                val text = backend.getResultText(activeStream).trim()
                drainedCleanly = true
                text
            } finally {
                if (drainedCleanly) {
                    val resetOk = runCatching { backend.reset(activeStream) }.isSuccess
                    if (resetOk) {
                        hasUndecodedAudio = false
                    } else {
                        runCatching { recreateStreamLocked() }
                    }
                } else {
                    // Failed mid-drain: drop stream and create a clean one so zero stale audio leaks.
                    runCatching { recreateStreamLocked() }
                }
            }
        }
    }

    override fun reset() {
        synchronized(recognizerLock) {
            if (closed) return
            if (hasUndecodedAudio) {
                // Mid-utterance cancel / StopFence: sherpa-onnx recognizer.reset(stream) does not purge
                // queued undecoded feature frames in OnlineStream, so release and allocate a fresh stream
                // to guarantee 0% cross-utterance audio leakage.
                runCatching { recreateStreamLocked() }
            } else {
                stream?.let { activeStream ->
                    runCatching { backend.reset(activeStream) }
                }
            }
        }
    }

    override fun transcribeOneShot(
        chunks: List<ByteArray>,
        isCancelled: () -> Boolean,
    ): String {
        if (closed || chunks.isEmpty() || isCancelled()) return ""
        val totalSamples = chunks.sumOf { it.size / 2 }
        if (totalSamples <= 0) return ""
        val rawSamples = FloatArray(totalSamples)
        var outPos = 0
        for (chunk in chunks) {
            val count = chunk.size / 2
            var bytePos = 0
            for (i in 0 until count) {
                val lo = chunk[bytePos].toInt() and 0xFF
                val hi = chunk[bytePos + 1].toInt()
                val s = ((hi shl 8) or lo).toShort()
                rawSamples[outPos++] = s.toFloat() / 32768.0f
                bytePos += 2
            }
        }
        val samples = normalizeSpeechSamplesForStt(rawSamples)
        val warmStart = (samples.size - ONE_SHOT_WARMUP_SAMPLES).coerceAtLeast(0)
        val warmSlice = if (warmStart == 0) samples else samples.copyOfRange(warmStart, samples.size)

        synchronized(recognizerLock) {
            if (closed || isCancelled()) return ""
            val tempStream = backend.createStream()
            return try {
                // Fast warm pass on trailing ~0.77 s so Zipformer-20M's causal left-context is warm
                // and does not clip the opening "Hey..." syllable on the full decode pass.
                backend.acceptWaveform(tempStream, warmSlice, SAMPLE_RATE)
                backend.acceptWaveform(tempStream, oneShotGap, SAMPLE_RATE)
                while (backend.isReady(tempStream)) {
                    if (isCancelled()) return ""
                    backend.decode(tempStream)
                }
                if (isCancelled()) return ""
                backend.reset(tempStream)

                backend.acceptWaveform(tempStream, samples, SAMPLE_RATE)
                backend.acceptWaveform(tempStream, oneShotTail, SAMPLE_RATE)
                backend.inputFinished(tempStream)
                while (backend.isReady(tempStream)) {
                    if (isCancelled()) return ""
                    backend.decode(tempStream)
                }
                if (isCancelled()) return ""
                backend.getResultText(tempStream).trim()
            } finally {
                runCatching { backend.releaseStream(tempStream) }
            }
        }
    }

    private fun pcm16ToFloatArray(pcmBytes: ByteArray, sampleCount: Int): FloatArray {
        val samples = FloatArray(sampleCount)
        var bytePos = 0
        for (i in 0 until sampleCount) {
            val lo = pcmBytes[bytePos].toInt() and 0xFF
            val hi = pcmBytes[bytePos + 1].toInt()
            val s = ((hi shl 8) or lo).toShort()
            samples[i] = s.toFloat() / 32768.0f
            bytePos += 2
        }
        return samples
    }

    override fun close() {
        synchronized(recognizerLock) {
            if (closed) return
            closed = true
            stream?.let { runCatching { backend.releaseStream(it) } }
            stream = null
            hasUndecodedAudio = false
            runCatching { backend.releaseRecognizer() }
        }
    }
}

/**
 * On-device Apache-2.0 streaming English Zipformer-20M Int8 recognizer via `sherpa-onnx`.
 *
 * Only fed audio while Silero VAD reports active speech, keeping idle CPU near zero.
 * Must be driven and closed on a single worker thread.
 */
class SherpaOnnxStreamingStt private constructor(
    private val delegate: ManagedSherpaStreamingStt<OnlineStream>,
) : StreamingSttEngine by delegate {

    companion object {
        private const val TAG = "LocalStreamingStt"
        private const val SAMPLE_RATE = 16_000
        const val DEFAULT_ASSET_DIR = "stt"
        const val ENCODER_FILE = "encoder-epoch-99-avg-1.int8.onnx"
        const val DECODER_FILE = "decoder-epoch-99-avg-1.int8.onnx"
        const val JOINER_FILE = "joiner-epoch-99-avg-1.int8.onnx"
        const val TOKENS_FILE = "tokens.txt"

        fun tryCreate(
            assetManager: AssetManager,
            assetDir: String = DEFAULT_ASSET_DIR,
        ): SherpaOnnxStreamingStt? {
            return try {
                // Quick existence probe so missing assets fail fast and cleanly
                assetManager.open("$assetDir/$TOKENS_FILE").close()

                val config = OnlineRecognizerConfig(
                    featConfig = FeatureConfig(
                        sampleRate = SAMPLE_RATE,
                        featureDim = 80,
                    ),
                    modelConfig = OnlineModelConfig(
                        transducer = OnlineTransducerModelConfig(
                            encoder = "$assetDir/$ENCODER_FILE",
                            decoder = "$assetDir/$DECODER_FILE",
                            joiner = "$assetDir/$JOINER_FILE",
                        ),
                        tokens = "$assetDir/$TOKENS_FILE",
                        numThreads = 2,
                        debug = false,
                        provider = "cpu",
                    ),
                    decodingMethod = "greedy_search",
                    enableEndpoint = false, // Endpointing owned by Silero VAD for tighter control
                )
                val recognizer = OnlineRecognizer(assetManager = assetManager, config = config)
                Log.i(TAG, "Loaded local streaming English STT ($assetDir)")
                val backend = object : SherpaStreamBackend<OnlineStream> {
                    override fun createStream(): OnlineStream = recognizer.createStream()
                    override fun acceptWaveform(stream: OnlineStream, samples: FloatArray, sampleRate: Int) =
                        stream.acceptWaveform(samples, sampleRate)
                    override fun inputFinished(stream: OnlineStream) = stream.inputFinished()
                    override fun isReady(stream: OnlineStream): Boolean = recognizer.isReady(stream)
                    override fun decode(stream: OnlineStream) = recognizer.decode(stream)
                    override fun getResultText(stream: OnlineStream): String = recognizer.getResult(stream).text
                    override fun reset(stream: OnlineStream) = recognizer.reset(stream)
                    override fun releaseStream(stream: OnlineStream) = stream.release()
                    override fun releaseRecognizer() = recognizer.release()
                }
                SherpaOnnxStreamingStt(ManagedSherpaStreamingStt(backend))
            } catch (e: Throwable) {
                Log.w(TAG, "Local streaming STT unavailable ($assetDir): ${e.message}")
                null
            }
        }
    }

    override fun close() {
        delegate.close()
        Log.i(TAG, "Closed local streaming STT")
    }
}
