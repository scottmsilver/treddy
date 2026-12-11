package com.precor.treadmill.voice.system1

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.res.AssetManager
import android.util.Log
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.floatOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.nio.FloatBuffer
import java.nio.LongBuffer

/**
 * Interface for System 1 command-completeness / end-of-turn classification
 * (allows pure-JVM unit tests with fake completeness classifiers).
 */
interface System1CompletenessClassifier : AutoCloseable {
    val isAvailable: Boolean
    val fastPostWakeSilenceFrames: Int
    fun isCompleteAtomic(transcript: String, context: System1Context): Boolean
}

/**
 * Parsed configuration for `assets/system1/system1_eot_config.json` (R8-safe via `Json.parseToJsonElement`).
 */
data class System1EotConfig(
    val temperature: Float = DEFAULT_TEMPERATURE,
    val completeThreshold: Float = DEFAULT_COMPLETE_THRESHOLD,
    val fastPostWakeSilenceFrames: Int = VadEndpointTracker.FAST_COMPLETE_POST_WAKE_SILENCE_FRAMES,
) {
    companion object {
        const val DEFAULT_TEMPERATURE = 1.0f
        const val MIN_TEMPERATURE = 0.05f
        const val DEFAULT_COMPLETE_THRESHOLD = 0.85f
        const val MIN_COMPLETE_THRESHOLD = 0.5f

        private val json = Json { ignoreUnknownKeys = true }

        fun parseJson(raw: String): System1EotConfig {
            val root = json.parseToJsonElement(raw).jsonObject
            val temperature = root["temperature"]?.jsonPrimitive?.floatOrNull
                ?.takeIf { it.isFinite() && it > 0f }
                ?.coerceAtLeast(MIN_TEMPERATURE)
                ?: DEFAULT_TEMPERATURE
            val completeThreshold = root["complete_threshold"]?.jsonPrimitive?.floatOrNull
                ?.takeIf { it.isFinite() && it in MIN_COMPLETE_THRESHOLD..1.0f }
                ?: DEFAULT_COMPLETE_THRESHOLD
            val fastFrames = root["fast_post_wake_silence_frames"]?.jsonPrimitive?.intOrNull
                ?.coerceIn(1, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES)
                ?: VadEndpointTracker.FAST_COMPLETE_POST_WAKE_SILENCE_FRAMES
            return System1EotConfig(
                temperature = temperature,
                completeThreshold = completeThreshold,
                fastPostWakeSilenceFrames = fastFrames,
            )
        }
    }
}

/**
 * Persistent ONNX Runtime wrapper for Treddy's System 1 command-completeness / EOT classifier
 * (`assets/system1/system1_eot.onnx` + `assets/system1/system1_eot_config.json`).
 *
 * Contract:
 * - Inputs: `"token_ids"` `int64 [1, 32]`, `"context"` `float32 [1, 4]`
 * - Output: `"logits"` `float32 [1, 2]` (index `1` = `COMPLETE_ATOMIC`)
 *
 * Loads gracefully (`null` from [tryCreate]) if model, config, or [System1VocabConfig] is absent.
 * Accessed and closed exclusively on the `System1Voice` worker thread.
 */
class System1EotClassifier private constructor(
    private val env: OrtEnvironment,
    private val options: OrtSession.SessionOptions,
    private val session: OrtSession,
    private val vocabConfig: System1VocabConfig,
    val config: System1EotConfig,
) : System1CompletenessClassifier {

    companion object {
        private const val TAG = "System1EotClassifier"
        const val DEFAULT_MODEL_ASSET = "system1/system1_eot.onnx"
        const val DEFAULT_CONFIG_ASSET = "system1/system1_eot_config.json"
        private const val EXPECTED_LOGIT_WIDTH = 2

        /** Pure-Kotlin logit -> completeness boolean conversion (index 1 = COMPLETE_ATOMIC). */
        internal fun isCompleteFromLogits(
            logits: FloatArray,
            config: System1EotConfig,
        ): Boolean {
            if (logits.size != EXPECTED_LOGIT_WIDTH || !logits.all { it.isFinite() }) return false
            if (!config.completeThreshold.isFinite() ||
                config.completeThreshold !in System1EotConfig.MIN_COMPLETE_THRESHOLD..1.0f
            ) {
                return false
            }
            val safeTemp = if (config.temperature.isFinite() && config.temperature > 0f) {
                config.temperature.coerceAtLeast(System1EotConfig.MIN_TEMPERATURE)
            } else {
                System1EotConfig.DEFAULT_TEMPERATURE
            }
            val probs = System1Router.softmax(logits, safeTemp)
            if (probs.size != EXPECTED_LOGIT_WIDTH) return false
            val completeProb = probs[1]
            return completeProb.isFinite() && completeProb >= config.completeThreshold
        }

        fun tryCreate(
            assetManager: AssetManager,
            vocabConfig: System1VocabConfig?,
            modelAssetPath: String = DEFAULT_MODEL_ASSET,
            configAssetPath: String = DEFAULT_CONFIG_ASSET,
        ): System1EotClassifier? {
            if (vocabConfig == null) return null

            val configText = runCatching {
                assetManager.open(configAssetPath).bufferedReader().use { it.readText() }
            }.getOrNull() ?: run {
                runCatching { Log.i(TAG, "System 1 EOT config not bundled ($configAssetPath); EOT early endpoint inactive") }
                return null
            }

            val parsedConfig = runCatching { System1EotConfig.parseJson(configText) }
                .onFailure { err -> runCatching { Log.w(TAG, "Invalid System 1 EOT config: ${err.message}") } }
                .getOrNull() ?: return null

            val modelBytes = runCatching {
                assetManager.open(modelAssetPath).use { it.readBytes() }
            }.getOrNull() ?: run {
                runCatching { Log.i(TAG, "System 1 EOT model not bundled ($modelAssetPath); EOT early endpoint inactive") }
                return null
            }

            var options: OrtSession.SessionOptions? = null
            var session: OrtSession? = null
            return try {
                val env = OrtEnvironment.getEnvironment()
                val opts = OrtSession.SessionOptions()
                options = opts
                opts.setIntraOpNumThreads(1)
                opts.setInterOpNumThreads(1)
                val createdSession = env.createSession(modelBytes, opts)
                session = createdSession
                val classifier = System1EotClassifier(env, opts, createdSession, vocabConfig, parsedConfig)
                runCatching {
                    Log.i(
                        TAG,
                        "Loaded persistent System 1 EOT classifier ($modelAssetPath, threshold=${parsedConfig.completeThreshold}, fastFrames=${parsedConfig.fastPostWakeSilenceFrames})",
                    )
                }
                classifier
            } catch (t: Throwable) {
                runCatching { session?.close() }
                runCatching { options?.close() }
                runCatching { Log.w(TAG, "System 1 EOT model unavailable ($modelAssetPath): ${t.message}") }
                null
            }
        }
    }

    override val isAvailable: Boolean = true
    override val fastPostWakeSilenceFrames: Int get() = config.fastPostWakeSilenceFrames

    @Suppress("UNCHECKED_CAST")
    override fun isCompleteAtomic(transcript: String, context: System1Context): Boolean {
        val tokenIds = System1Tokenizer.encode(transcript, vocabConfig)
        val contextVec = context.toFloatArray()
        val tokenShape = longArrayOf(1L, tokenIds.size.toLong())
        val contextShape = longArrayOf(1L, contextVec.size.toLong())

        return try {
            OnnxTensor.createTensor(env, LongBuffer.wrap(tokenIds), tokenShape).use { tokenTensor ->
                OnnxTensor.createTensor(env, FloatBuffer.wrap(contextVec), contextShape).use { ctxTensor ->
                    val feeds = mapOf(
                        "token_ids" to tokenTensor,
                        "context" to ctxTensor,
                    )
                    session.run(feeds).use { result ->
                        val raw = result[0].value as Array<FloatArray>
                        val logits = raw[0]
                        isCompleteFromLogits(logits, config)
                    }
                }
            }
        } catch (e: Exception) {
            runCatching { Log.e(TAG, "System 1 EOT inference failed", e) }
            false
        }
    }

    override fun close() {
        runCatching { session.close() }
        runCatching { options.close() }
        runCatching { Log.i(TAG, "Closed System 1 EOT classifier session") }
    }
}
