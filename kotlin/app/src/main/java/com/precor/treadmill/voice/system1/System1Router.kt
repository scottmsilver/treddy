package com.precor.treadmill.voice.system1

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.res.AssetManager
import android.util.Log
import java.nio.FloatBuffer
import java.nio.LongBuffer
import kotlin.math.exp

/**
 * Interface for System 1 intent classification (allows pure-JVM unit tests with fake routers).
 */
interface System1IntentClassifier : AutoCloseable {
    val isAvailable: Boolean
    val config: System1VocabConfig
    fun classify(transcript: String, context: System1Context): System1Prediction?
}

/**
 * Persistent ONNX Runtime wrapper for Treddy's System 1 fast intent/addressee router
 * (`assets/system1/system1_router.onnx` + `assets/system1/system1_vocab.json`).
 *
 * Matches `#248` contract:
 * - Inputs: `"token_ids"` `int64 [1, 32]`, `"context"` `float32 [1, 4]`
 * - Output: `"logits"` `float32 [1, 15]`
 *
 * Loads gracefully (`null` from [tryCreate]) if `assets/system1/` is not present yet,
 * so post-wake utterances fall back cleanly to System 2 while hands-free workout mode fails closed.
 */
class System1Router private constructor(
    private val env: OrtEnvironment,
    private val options: OrtSession.SessionOptions,
    private val session: OrtSession,
    override val config: System1VocabConfig,
) : System1IntentClassifier {

    companion object {
        private const val TAG = "System1Router"
        const val DEFAULT_MODEL_ASSET = "system1/system1_router.onnx"
        const val DEFAULT_VOCAB_ASSET = "system1/system1_vocab.json"

        fun tryCreate(
            assetManager: AssetManager,
            modelAssetPath: String = DEFAULT_MODEL_ASSET,
            vocabAssetPath: String = DEFAULT_VOCAB_ASSET,
        ): System1Router? {
            val vocabText = runCatching {
                assetManager.open(vocabAssetPath).bufferedReader().use { it.readText() }
            }.getOrNull() ?: run {
                Log.i(TAG, "System 1 vocab not bundled ($vocabAssetPath); router inactive until model lands")
                return null
            }

            val parsedConfig = runCatching { System1VocabConfig.parseJson(vocabText) }
                .onFailure { Log.w(TAG, "Invalid System 1 vocab config: ${it.message}") }
                .getOrNull() ?: return null

            val env = OrtEnvironment.getEnvironment()
            val options = OrtSession.SessionOptions().apply {
                setIntraOpNumThreads(1)
                setInterOpNumThreads(1)
            }
            return try {
                val modelBytes = assetManager.open(modelAssetPath).use { it.readBytes() }
                val session = env.createSession(modelBytes, options)
                Log.i(TAG, "Loaded persistent System 1 router session ($modelAssetPath, vocab=${parsedConfig.vocab.size})")
                System1Router(env, options, session, parsedConfig)
            } catch (e: Exception) {
                runCatching { options.close() }
                Log.i(TAG, "System 1 ONNX model unavailable ($modelAssetPath): ${e.message}")
                null
            }
        }

        /** Numerically stable temperature-scaled softmax: `softmax(logits / temperature)`. */
        internal fun softmax(logits: FloatArray, temperature: Float = 1.0f): FloatArray {
            if (logits.isEmpty()) return FloatArray(0)
            val temp = if (temperature.isFinite() && temperature > 0f) temperature else 1.0f
            val scaled = FloatArray(logits.size) { i ->
                val v = logits[i]
                if (v.isFinite()) v / temp else Float.NaN
            }
            var maxVal = Float.NEGATIVE_INFINITY
            for (v in scaled) {
                if (v.isFinite() && v > maxVal) maxVal = v
            }
            if (!maxVal.isFinite()) return FloatArray(logits.size)
            val exps = FloatArray(logits.size)
            var sum = 0.0
            for (i in scaled.indices) {
                val v = scaled[i]
                val e = if (v.isFinite()) exp((v - maxVal).toDouble()) else 0.0
                exps[i] = e.toFloat()
                sum += e
            }
            if (sum <= 0.0) return FloatArray(logits.size)
            for (i in exps.indices) {
                exps[i] = (exps[i] / sum).toFloat()
            }
            return exps
        }
    }

    override val isAvailable: Boolean = true

    @Suppress("UNCHECKED_CAST")
    override fun classify(transcript: String, context: System1Context): System1Prediction? {
        val tokenIds = System1Tokenizer.encode(transcript, config)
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
                        if (logits.isEmpty() || !logits.all { it.isFinite() }) {
                            Log.w(TAG, "System 1 router produced non-finite logits; failing safe")
                            return null
                        }
                        val probs = softmax(logits, config.temperature)
                        var bestIdx = 0
                        var bestProb = -1f
                        var secondProb = 0f
                        for (i in probs.indices) {
                            val p = probs[i]
                            if (p > bestProb) {
                                secondProb = if (bestProb >= 0f) bestProb else 0f
                                bestProb = p
                                bestIdx = i
                            } else if (p > secondProb) {
                                secondProb = p
                            }
                        }
                        val intent = config.labels.getOrNull(bestIdx) ?: System1Intent.IGNORE
                        System1Prediction(
                            intent = intent,
                            confidence = bestProb.coerceIn(0f, 1f),
                            secondBestConfidence = secondProb.coerceIn(0f, 1f),
                            probabilities = probs,
                        )
                    }
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "System 1 router inference failed", e)
            null
        }
    }

    override fun close() {
        runCatching { session.close() }
        runCatching { options.close() }
        Log.i(TAG, "Closed System 1 router session")
    }
}
