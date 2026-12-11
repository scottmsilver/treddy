package com.precor.treadmill.voice.system1

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.res.AssetManager
import android.util.Log
import com.precor.treadmill.voice.WakeWordFeaturePipeline
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.floatOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull
import java.nio.FloatBuffer

/**
 * Direct-audio quick-control classes for `quick_controls.onnx` (`[1, 16, 96] -> [1, 9]`).
 */
enum class QuickControlLabel {
    NONE,
    STOP,
    PAUSE,
    RESUME,
    SPEED_UP,
    SPEED_DOWN,
    INCLINE_UP,
    INCLINE_DOWN,
    SKIP_INTERVAL;

    fun toSystem1Action(): Pair<System1Intent, System1ParsedSlot>? = when (this) {
        NONE -> null
        STOP -> System1Intent.STOP to System1ParsedSlot.None
        PAUSE -> System1Intent.PAUSE to System1ParsedSlot.None
        RESUME -> System1Intent.RESUME to System1ParsedSlot.None
        SPEED_UP -> System1Intent.SPEED_UP to System1ParsedSlot.SpeedDelta(System1SlotParser.DEFAULT_SPEED_STEP_MPH)
        SPEED_DOWN -> System1Intent.SPEED_DOWN to System1ParsedSlot.SpeedDelta(-System1SlotParser.DEFAULT_SPEED_STEP_MPH)
        INCLINE_UP -> System1Intent.INCLINE_UP to System1ParsedSlot.InclineDelta(System1SlotParser.DEFAULT_INCLINE_STEP_PCT)
        INCLINE_DOWN -> System1Intent.INCLINE_DOWN to System1ParsedSlot.InclineDelta(-System1SlotParser.DEFAULT_INCLINE_STEP_PCT)
        SKIP_INTERVAL -> System1Intent.SKIP_INTERVAL to System1ParsedSlot.None
    }

    companion object {
        val ORDERED: List<QuickControlLabel> = entries.toList()

        fun fromLabel(label: String): QuickControlLabel? =
            entries.firstOrNull { it.name.equals(label.trim(), ignoreCase = true) }
    }
}

/**
 * Single 80 ms hop prediction from [QuickControlSpotter].
 */
data class QuickControlPrediction(
    val label: QuickControlLabel,
    val confidence: Float,
    val secondBestConfidence: Float = 0f,
) {
    val margin: Float get() = confidence - secondBestConfidence
}

/**
 * Operating-mode thresholds for direct-audio quick-control spotting (`post_wake` vs `hands_free`).
 */
data class QuickControlModeThresholds(
    val minSilenceFrames: Int,
    val maxSpeechMs: Long,
    val minMargin: Float,
    val safetyMinMargin: Float,
    val perClass: Map<QuickControlLabel, Float>,
    val defaultThreshold: Float = 0.92f,
) {
    fun thresholdFor(label: QuickControlLabel): Float =
        perClass[label] ?: defaultThreshold

    fun marginFor(label: QuickControlLabel): Float =
        if (label == QuickControlLabel.STOP || label == QuickControlLabel.PAUSE) {
            safetyMinMargin
        } else {
            minMargin
        }
}

/**
 * Parsed configuration for `assets/quick_controls_config.json` (R8-safe via `Json.parseToJsonElement`).
 */
data class QuickControlConfig(
    val labels: List<QuickControlLabel> = QuickControlLabel.ORDERED,
    val temperature: Float = DEFAULT_TEMPERATURE,
    val postWake: QuickControlModeThresholds = DEFAULT_POST_WAKE_THRESHOLDS,
    val handsFree: QuickControlModeThresholds = DEFAULT_HANDS_FREE_THRESHOLDS,
) {
    companion object {
        const val DEFAULT_TEMPERATURE = 1.0f
        const val MIN_TEMPERATURE = 0.05f
        const val MAX_THRESHOLD = 1.01f

        val DEFAULT_POST_WAKE_THRESHOLDS = QuickControlModeThresholds(
            minSilenceFrames = 2,
            maxSpeechMs = 1_600L,
            minMargin = 0.15f,
            safetyMinMargin = 0.10f,
            perClass = mapOf(
                QuickControlLabel.NONE to 0.0f,
                QuickControlLabel.STOP to 0.88f,
                QuickControlLabel.PAUSE to 0.88f,
                QuickControlLabel.RESUME to 0.92f,
                QuickControlLabel.SPEED_UP to 0.90f,
                QuickControlLabel.SPEED_DOWN to 0.90f,
                QuickControlLabel.INCLINE_UP to 0.90f,
                QuickControlLabel.INCLINE_DOWN to 0.90f,
                QuickControlLabel.SKIP_INTERVAL to 0.90f,
            ),
        )

        val DEFAULT_HANDS_FREE_THRESHOLDS = QuickControlModeThresholds(
            minSilenceFrames = 3,
            maxSpeechMs = 1_400L,
            minMargin = 0.25f,
            safetyMinMargin = 0.18f,
            perClass = mapOf(
                QuickControlLabel.NONE to 0.0f,
                QuickControlLabel.STOP to 0.93f,
                QuickControlLabel.PAUSE to 0.93f,
                QuickControlLabel.RESUME to 1.01f,
                QuickControlLabel.SPEED_UP to 0.95f,
                QuickControlLabel.SPEED_DOWN to 0.95f,
                QuickControlLabel.INCLINE_UP to 0.95f,
                QuickControlLabel.INCLINE_DOWN to 0.95f,
                QuickControlLabel.SKIP_INTERVAL to 0.95f,
            ),
        )

        private val json = Json { ignoreUnknownKeys = true }

        fun parseJson(raw: String): QuickControlConfig {
            val root = json.parseToJsonElement(raw).jsonObject
            val rawLabels = root["labels"]?.jsonArray
            val labels = if (rawLabels != null) {
                val parsed = rawLabels.mapNotNull { el ->
                    QuickControlLabel.fromLabel(el.jsonPrimitive.content)
                }
                require(
                    rawLabels.size == QuickControlLabel.ORDERED.size &&
                        parsed.size == QuickControlLabel.ORDERED.size &&
                        parsed.distinct().size == QuickControlLabel.ORDERED.size,
                ) {
                    "Invalid quick_controls_config.json labels: expected ${QuickControlLabel.ORDERED.size} unique known labels"
                }
                parsed
            } else {
                QuickControlLabel.ORDERED
            }

            val temperature = root["temperature"]?.jsonPrimitive?.floatOrNull
                ?.takeIf { it.isFinite() && it > 0f }
                ?.coerceAtLeast(MIN_TEMPERATURE)
                ?: DEFAULT_TEMPERATURE

            val postWake = parseModeThresholds(
                root["post_wake"]?.jsonObject,
                DEFAULT_POST_WAKE_THRESHOLDS,
            )
            val handsFree = parseModeThresholds(
                root["hands_free"]?.jsonObject,
                DEFAULT_HANDS_FREE_THRESHOLDS,
            )

            return QuickControlConfig(
                labels = labels,
                temperature = temperature,
                postWake = postWake,
                handsFree = handsFree,
            )
        }

        private fun parseModeThresholds(
            obj: JsonObject?,
            defaults: QuickControlModeThresholds,
        ): QuickControlModeThresholds {
            if (obj == null) return defaults
            val minSilenceFrames = obj["min_silence_frames"]?.jsonPrimitive?.intOrNull
                ?.coerceAtLeast(1)
                ?: defaults.minSilenceFrames
            val maxSpeechMs = obj["max_speech_ms"]?.jsonPrimitive?.longOrNull
                ?.coerceAtLeast(160L)
                ?: defaults.maxSpeechMs
            val minMargin = obj["min_margin"]?.jsonPrimitive?.floatOrNull
                ?.takeIf { it.isFinite() && it in 0f..1f }
                ?: defaults.minMargin
            val safetyMinMargin = obj["safety_min_margin"]?.jsonPrimitive?.floatOrNull
                ?.takeIf { it.isFinite() && it in 0f..1f }
                ?: defaults.safetyMinMargin
            val perClassObj = obj["per_class"]?.jsonObject
            val perClass = buildMap {
                putAll(defaults.perClass)
                if (perClassObj != null) {
                    for ((k, v) in perClassObj) {
                        val f = v.jsonPrimitive.floatOrNull
                            ?.takeIf { it.isFinite() && it in 0f..MAX_THRESHOLD }
                            ?: continue
                        QuickControlLabel.fromLabel(k)?.let { put(it, f) }
                    }
                }
            }
            return QuickControlModeThresholds(
                minSilenceFrames = minSilenceFrames,
                maxSpeechMs = maxSpeechMs,
                minMargin = minMargin,
                safetyMinMargin = safetyMinMargin,
                perClass = perClass,
                defaultThreshold = defaults.defaultThreshold,
            )
        }
    }
}

/**
 * Interface for direct-audio quick-control spotting (allows pure-JVM tests with fake spotters).
 */
interface QuickControlSpotter : AutoCloseable {
    val isAvailable: Boolean
    val config: QuickControlConfig
    fun reset()
    fun processPcm16(pcmBytes: ByteArray, length: Int = pcmBytes.size): List<QuickControlPrediction>
}

/**
 * Persistent ONNX Runtime wrapper for direct-audio quick-control spotting on openWakeWord
 * embeddings (`melspectrogram.onnx` + `embedding_model.onnx` + `quick_controls.onnx`).
 *
 * Single-thread worker usage only (accessed & closed exclusively on `System1Voice`).
 * Loads gracefully (`null` from [tryCreate]) if `quick_controls.onnx` or
 * `quick_controls_config.json` is not bundled yet.
 */
class OnnxQuickControlSpotter private constructor(
    private val env: OrtEnvironment,
    private val sessionOptions: OrtSession.SessionOptions,
    private val melSession: OrtSession,
    private val embeddingSession: OrtSession,
    private val classifierSession: OrtSession,
    private val melInputName: String,
    private val embeddingInputName: String,
    private val classifierInputName: String,
    override val config: QuickControlConfig,
) : QuickControlSpotter {

    companion object {
        private const val TAG = "QuickControlSpotter"
        const val DEFAULT_MODEL_ASSET = "quick_controls.onnx"
        const val DEFAULT_CONFIG_ASSET = "quick_controls_config.json"
        const val DEFAULT_MEL_ASSET = "melspectrogram.onnx"
        const val DEFAULT_EMBEDDING_ASSET = "embedding_model.onnx"

        /** Pure-Kotlin logit -> calibrated prediction conversion (shared by ONNX & unit tests). */
        internal fun predictionFromLogits(
            logits: FloatArray,
            config: QuickControlConfig,
        ): QuickControlPrediction? {
            if (config.labels.size != QuickControlLabel.ORDERED.size ||
                config.labels.distinct().size != QuickControlLabel.ORDERED.size
            ) {
                return null
            }
            if (logits.size != config.labels.size || !logits.all { it.isFinite() }) return null
            val safeTemp = if (config.temperature.isFinite() && config.temperature > 0f) {
                config.temperature.coerceAtLeast(QuickControlConfig.MIN_TEMPERATURE)
            } else {
                QuickControlConfig.DEFAULT_TEMPERATURE
            }
            val probs = System1Router.softmax(logits, safeTemp)
            if (probs.size != config.labels.size) return null
            var bestIdx = 0
            var bestProb = -1f
            var secondProb = 0f
            for (i in probs.indices) {
                val p = probs[i]
                if (!p.isFinite()) return null
                if (p > bestProb) {
                    secondProb = if (bestProb >= 0f) bestProb else 0f
                    bestProb = p
                    bestIdx = i
                } else if (p > secondProb) {
                    secondProb = p
                }
            }
            val label = config.labels[bestIdx]
            return QuickControlPrediction(
                label = label,
                confidence = bestProb.coerceIn(0f, 1f),
                secondBestConfidence = secondProb.coerceIn(0f, 1f),
            )
        }

        fun tryCreate(
            assetManager: AssetManager,
            modelAssetPath: String = DEFAULT_MODEL_ASSET,
            configAssetPath: String = DEFAULT_CONFIG_ASSET,
            melAssetPath: String = DEFAULT_MEL_ASSET,
            embeddingAssetPath: String = DEFAULT_EMBEDDING_ASSET,
        ): OnnxQuickControlSpotter? {
            val configText = runCatching {
                assetManager.open(configAssetPath).bufferedReader().use { it.readText() }
            }.getOrNull() ?: run {
                runCatching { Log.i(TAG, "Quick-control config not bundled ($configAssetPath); spotter inactive") }
                return null
            }

            val parsedConfig = runCatching { QuickControlConfig.parseJson(configText) }
                .onFailure { err -> runCatching { Log.w(TAG, "Invalid quick-control config: ${err.message}") } }
                .getOrNull() ?: return null

            val clsBytes = runCatching {
                assetManager.open(modelAssetPath).use { it.readBytes() }
            }.getOrNull() ?: run {
                runCatching { Log.i(TAG, "Quick-control model not bundled ($modelAssetPath); spotter inactive") }
                return null
            }

            var options: OrtSession.SessionOptions? = null
            var mel: OrtSession? = null
            var emb: OrtSession? = null
            var cls: OrtSession? = null
            return try {
                val env = OrtEnvironment.getEnvironment()
                val opts = OrtSession.SessionOptions()
                options = opts
                opts.setIntraOpNumThreads(1)
                opts.setInterOpNumThreads(1)
                val melBytes = assetManager.open(melAssetPath).use { it.readBytes() }
                val embBytes = assetManager.open(embeddingAssetPath).use { it.readBytes() }
                mel = env.createSession(melBytes, opts)
                emb = env.createSession(embBytes, opts)
                cls = env.createSession(clsBytes, opts)
                val spotter = OnnxQuickControlSpotter(
                    env = env,
                    sessionOptions = opts,
                    melSession = mel,
                    embeddingSession = emb,
                    classifierSession = cls,
                    melInputName = mel.inputNames.first(),
                    embeddingInputName = emb.inputNames.first(),
                    classifierInputName = cls.inputNames.first(),
                    config = parsedConfig,
                )
                runCatching { Log.i(TAG, "Loaded persistent quick-control spotter ($modelAssetPath)") }
                spotter
            } catch (t: Throwable) {
                runCatching { cls?.close() }
                runCatching { emb?.close() }
                runCatching { mel?.close() }
                runCatching { options?.close() }
                runCatching { Log.w(TAG, "Quick-control spotter unavailable ($modelAssetPath): ${t.message}") }
                null
            }
        }
    }

    override val isAvailable: Boolean = true

    // Reusable flat staging buffers (owned exclusively by the single System1Voice worker thread)
    private val embInputFlat = FloatArray(WakeWordFeaturePipeline.MEL_WINDOW_FRAMES * WakeWordFeaturePipeline.MEL_BINS)
    private val clsInputFlat = FloatArray(WakeWordFeaturePipeline.EMBEDDING_WINDOW_FRAMES * WakeWordFeaturePipeline.EMBEDDING_DIM)
    private val hopPredictions = mutableListOf<QuickControlPrediction>()

    private val pipeline = WakeWordFeaturePipeline(
        melRunner = WakeWordFeaturePipeline.MelSpectrogramRunner { samples1760 ->
            runMel(samples1760)
        },
        embeddingRunner = WakeWordFeaturePipeline.EmbeddingRunner { mel76x32 ->
            runEmbedding(mel76x32)
        },
        classifierRunner = WakeWordFeaturePipeline.ClassifierRunner { emb16x96 ->
            val pred = runClassifier(emb16x96)
            if (pred != null) {
                hopPredictions.add(pred)
                pred.confidence
            } else {
                0f
            }
        },
        pcmScale = WakeWordFeaturePipeline.PCM_SCALE_INT16,
    )

    override fun reset() {
        hopPredictions.clear()
        pipeline.reset()
    }

    override fun processPcm16(pcmBytes: ByteArray, length: Int): List<QuickControlPrediction> {
        hopPredictions.clear()
        return try {
            pipeline.processPcm16(pcmBytes, length)
            if (hopPredictions.isEmpty()) emptyList() else hopPredictions.toList()
        } catch (e: Exception) {
            runCatching { Log.e(TAG, "Quick-control spotter inference error", e) }
            emptyList()
        } finally {
            hopPredictions.clear()
        }
    }

    @Suppress("UNCHECKED_CAST")
    private fun runMel(samples1760: FloatArray): Array<FloatArray> {
        val shape = longArrayOf(1L, samples1760.size.toLong())
        OnnxTensor.createTensor(env, FloatBuffer.wrap(samples1760), shape).use { tensor ->
            melSession.run(mapOf(melInputName to tensor)).use { result ->
                val raw = result[0].value as Array<Array<Array<FloatArray>>>
                return raw[0][0]
            }
        }
    }

    @Suppress("UNCHECKED_CAST")
    private fun runEmbedding(mel76x32: Array<FloatArray>): FloatArray {
        var idx = 0
        for (t in 0 until WakeWordFeaturePipeline.MEL_WINDOW_FRAMES) {
            val row = mel76x32[t]
            for (b in 0 until WakeWordFeaturePipeline.MEL_BINS) {
                embInputFlat[idx++] = row[b]
            }
        }
        val shape = longArrayOf(
            1L,
            WakeWordFeaturePipeline.MEL_WINDOW_FRAMES.toLong(),
            WakeWordFeaturePipeline.MEL_BINS.toLong(),
            1L,
        )
        OnnxTensor.createTensor(env, FloatBuffer.wrap(embInputFlat), shape).use { tensor ->
            embeddingSession.run(mapOf(embeddingInputName to tensor)).use { result ->
                val raw = result[0].value as Array<Array<Array<FloatArray>>>
                return raw[0][0][0]
            }
        }
    }

    @Suppress("UNCHECKED_CAST")
    private fun runClassifier(emb16x96: Array<FloatArray>): QuickControlPrediction? {
        var idx = 0
        for (t in 0 until WakeWordFeaturePipeline.EMBEDDING_WINDOW_FRAMES) {
            val row = emb16x96[t]
            for (d in 0 until WakeWordFeaturePipeline.EMBEDDING_DIM) {
                clsInputFlat[idx++] = row[d]
            }
        }
        val shape = longArrayOf(
            1L,
            WakeWordFeaturePipeline.EMBEDDING_WINDOW_FRAMES.toLong(),
            WakeWordFeaturePipeline.EMBEDDING_DIM.toLong(),
        )
        OnnxTensor.createTensor(env, FloatBuffer.wrap(clsInputFlat), shape).use { tensor ->
            classifierSession.run(mapOf(classifierInputName to tensor)).use { result ->
                val raw = result[0].value as Array<FloatArray>
                val logits = raw[0]
                return predictionFromLogits(logits, config)
            }
        }
    }

    override fun close() {
        runCatching { classifierSession.close() }
        runCatching { embeddingSession.close() }
        runCatching { melSession.close() }
        runCatching { sessionOptions.close() }
        runCatching { Log.i(TAG, "Closed quick-control spotter sessions") }
    }
}
