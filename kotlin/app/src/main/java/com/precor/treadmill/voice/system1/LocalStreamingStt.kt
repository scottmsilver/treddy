package com.precor.treadmill.voice.system1

import android.content.res.AssetManager
import android.util.Log
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineRecognizer
import com.k2fsa.sherpa.onnx.OnlineRecognizerConfig
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineTransducerModelConfig

/**
 * Clean streaming English STT interface (allows full JVM testing without native JNI).
 */
interface StreamingSttEngine : AutoCloseable {
    val isAvailable: Boolean
    fun beginUtterance()
    fun acceptPcm16(pcmBytes: ByteArray, length: Int = pcmBytes.size): String
    fun finishUtterance(): String
    fun reset()
}

/**
 * On-device Apache-2.0 streaming English Zipformer-20M Int8 recognizer via `sherpa-onnx`.
 *
 * Only fed audio while Silero VAD reports active speech, keeping idle CPU near zero.
 * Must be driven and closed on a single worker thread.
 */
class SherpaOnnxStreamingStt private constructor(
    private val recognizer: OnlineRecognizer,
) : StreamingSttEngine {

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
                SherpaOnnxStreamingStt(recognizer)
            } catch (e: Throwable) {
                Log.w(TAG, "Local streaming STT unavailable ($assetDir): ${e.message}")
                null
            }
        }
    }

    override val isAvailable: Boolean = true
    // Keep ONE persistent OnlineStream and call recognizer.reset(stream) between utterances
    // instead of destroying/recreating the stream, so Zipformer-20M retains warm encoder context
    // and never clips the opening 0.5-1.2 s of commands.
    private var stream: OnlineStream? = recognizer.createStream()
    private val tailSilence = FloatArray(SAMPLE_RATE / 4) // 250 ms zero pad for final decoder flush

    init {
        // Warm encoder left-context buffers once on init thread so even utterance #1 decodes cleanly.
        runCatching {
            val activeStream = stream ?: return@runCatching
            val warmup = FloatArray(SAMPLE_RATE) // 1.0 s quiet baseline
            activeStream.acceptWaveform(warmup, SAMPLE_RATE)
            while (recognizer.isReady(activeStream)) {
                recognizer.decode(activeStream)
            }
            recognizer.reset(activeStream)
        }
    }

    override fun beginUtterance() {
        val activeStream = stream ?: recognizer.createStream().also { stream = it }
        recognizer.reset(activeStream)
    }

    override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String {
        val activeStream = stream ?: recognizer.createStream().also { stream = it }
        val sampleCount = minOf(length, pcmBytes.size) / 2
        if (sampleCount <= 0) return recognizer.getResult(activeStream).text.trim()

        val samples = FloatArray(sampleCount)
        var bytePos = 0
        for (i in 0 until sampleCount) {
            val lo = pcmBytes[bytePos].toInt() and 0xFF
            val hi = pcmBytes[bytePos + 1].toInt()
            val s = ((hi shl 8) or lo).toShort()
            samples[i] = s.toFloat() / 32768.0f
            bytePos += 2
        }
        activeStream.acceptWaveform(samples, SAMPLE_RATE)
        while (recognizer.isReady(activeStream)) {
            recognizer.decode(activeStream)
        }
        return recognizer.getResult(activeStream).text.trim()
    }

    override fun finishUtterance(): String {
        val activeStream = stream ?: return ""
        return try {
            activeStream.acceptWaveform(tailSilence, SAMPLE_RATE)
            while (recognizer.isReady(activeStream)) {
                recognizer.decode(activeStream)
            }
            recognizer.getResult(activeStream).text.trim()
        } finally {
            runCatching { recognizer.reset(activeStream) }
        }
    }

    override fun reset() {
        stream?.let { activeStream ->
            runCatching { recognizer.reset(activeStream) }
        }
    }

    override fun close() {
        stream?.let {
            runCatching { it.release() }
        }
        stream = null
        runCatching { recognizer.release() }
        Log.i(TAG, "Closed local streaming STT")
    }
}
