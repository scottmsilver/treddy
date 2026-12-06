package com.precor.treadmill.voice

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.res.AssetManager
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import java.nio.FloatBuffer
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

data class WakeWordFrameScore(
    val name: String,
    val score: Float,
    val timestampMs: Long,
)

/**
 * Computes monotonic frame timestamps spaced by at least [hopDurationMs] (80 ms) so
 * multi-hop chunks from 2048-sample (128 ms) AudioCapture reads never emit adjacent hops
 * closer than [com.precor.treadmill.WakeWordActivationPolicy.MIN_FRAME_INTERVAL_MS] (50 ms).
 */
internal fun computeWakeFrameTimestampMs(
    lastEmittedMs: Long,
    nowMs: Long,
    hopIndex: Int,
    totalHops: Int,
    hopDurationMs: Long = 80L,
): Long {
    val estimated = nowMs - (totalHops - 1 - hopIndex) * hopDurationMs
    return if (lastEmittedMs == Long.MIN_VALUE) {
        estimated
    } else {
        maxOf(lastEmittedMs + hopDurationMs, estimated)
    }
}

/**
 * Native on-device ONNX Runtime wake-word detector using persistent [OrtSession]s.
 *
 * Loads `melspectrogram.onnx`, `embedding_model.onnx`, and the wake-word classifier
 * (`hey_treddy.onnx`) ONCE into long-lived [OrtSession] instances instead of reopening
 * models from assets on every 80 ms frame. Consumes raw PCM16 chunks from the shared
 * [AudioCapture] on a dedicated single-thread background worker so audio capture never
 * stalls, supports instant microsecond [reset] with epoch-stamped queue invalidation,
 * and closes all native ONNX sessions exclusively on the worker thread after inference ends.
 */
class OnnxWakeWordDetector(
    assetManager: AssetManager,
    private val wakeWordName: String = "Hey Treddy",
    classifierAssetPath: String = "hey_treddy.onnx",
    melAssetPath: String = "melspectrogram.onnx",
    embeddingAssetPath: String = "embedding_model.onnx",
    pcmScale: Float = WakeWordFeaturePipeline.PCM_SCALE_INT16,
) : AutoCloseable {

    companion object {
        private const val TAG = "OnnxWakeWord"
        private const val MAX_QUEUED_CHUNKS = 16
        private const val LOG_HEARTBEAT_FRAMES = 100
        private const val LOG_ELEVATED_SCORE = 0.35f
        private const val HOP_DURATION_MS = 80L
    }

    private data class QueuedPcmChunk(
        val epoch: Long,
        val bytes: ByteArray,
    )

    private val env: OrtEnvironment = OrtEnvironment.getEnvironment()
    private val sessionOptions: OrtSession.SessionOptions = OrtSession.SessionOptions().apply {
        setIntraOpNumThreads(2)
        setInterOpNumThreads(1)
    }

    private val melSession: OrtSession
    private val embeddingSession: OrtSession
    private val classifierSession: OrtSession

    private val melInputName: String
    private val embeddingInputName: String
    private val classifierInputName: String

    // Reusable flat staging buffers (owned exclusively by the single worker thread)
    private val embInputFlat = FloatArray(WakeWordFeaturePipeline.MEL_WINDOW_FRAMES * WakeWordFeaturePipeline.MEL_BINS)
    private val clsInputFlat = FloatArray(WakeWordFeaturePipeline.EMBEDDING_WINDOW_FRAMES * WakeWordFeaturePipeline.EMBEDDING_DIM)

    private val pipeline: WakeWordFeaturePipeline
    private val queue = ArrayBlockingQueue<QueuedPcmChunk>(MAX_QUEUED_CHUNKS)
    private val epoch = AtomicLong(0L)
    private val active = AtomicBoolean(false)
    private val closed = AtomicBoolean(false)
    private var framesLogged = 0L

    private val _scores = MutableSharedFlow<WakeWordFrameScore>(
        replay = 0,
        extraBufferCapacity = 32,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val scores: SharedFlow<WakeWordFrameScore> = _scores.asSharedFlow()

    private val worker = Executors.newSingleThreadExecutor { r ->
        Thread(r, "WakeWordOnnx").apply { isDaemon = true }
    }

    init {
        var mel: OrtSession? = null
        var emb: OrtSession? = null
        var cls: OrtSession? = null
        try {
            mel = loadSession(assetManager, melAssetPath)
            emb = loadSession(assetManager, embeddingAssetPath)
            cls = loadSession(assetManager, classifierAssetPath)
            melSession = mel
            embeddingSession = emb
            classifierSession = cls
            melInputName = melSession.inputNames.first()
            embeddingInputName = embeddingSession.inputNames.first()
            classifierInputName = classifierSession.inputNames.first()

            pipeline = WakeWordFeaturePipeline(
                melRunner = WakeWordFeaturePipeline.MelSpectrogramRunner { samples1760 ->
                    runMel(samples1760)
                },
                embeddingRunner = WakeWordFeaturePipeline.EmbeddingRunner { mel76x32 ->
                    runEmbedding(mel76x32)
                },
                classifierRunner = WakeWordFeaturePipeline.ClassifierRunner { emb16x96 ->
                    runClassifier(emb16x96)
                },
                pcmScale = pcmScale,
            )
            Log.i(TAG, "Loaded persistent ONNX wake-word sessions ($classifierAssetPath)")
        } catch (t: Throwable) {
            runCatching { cls?.close() }
            runCatching { emb?.close() }
            runCatching { mel?.close() }
            runCatching { sessionOptions.close() }
            worker.shutdownNow()
            throw t
        }

        worker.execute(::processLoop)
    }

    private fun loadSession(assetManager: AssetManager, path: String): OrtSession {
        val bytes = assetManager.open(path).use { it.readBytes() }
        return env.createSession(bytes, sessionOptions)
    }

    /** Enables or pauses wake-word scoring without closing persistent ONNX sessions. */
    fun setActive(enabled: Boolean) {
        if (closed.get()) return
        active.set(enabled)
        if (!enabled) {
            epoch.incrementAndGet()
            queue.clear()
        }
    }

    /**
     * Immediately drops any queued pre-reset audio and schedules a microsecond pipeline
     * ring-buffer reset on the inference worker thread.
     */
    fun reset() {
        if (closed.get()) return
        val nextEpoch = epoch.incrementAndGet()
        queue.clear()
        // Sentinel empty chunk triggers immediate reset on worker even if no audio arrives yet
        queue.offer(QueuedPcmChunk(epoch = nextEpoch, bytes = ByteArray(0)))
    }

    /** Non-blocking submission from AudioCapture's read thread. */
    fun submitPcm16(bytes: ByteArray, length: Int = bytes.size) {
        if (!active.get() || closed.get()) return
        val len = minOf(length, bytes.size)
        if (len <= 0) return
        val chunk = QueuedPcmChunk(epoch = epoch.get(), bytes = bytes.copyOf(len))
        if (!queue.offer(chunk)) {
            // Drop oldest queued chunk so inference never falls behind real time
            queue.poll()
            queue.offer(chunk)
        }
    }

    private fun processLoop() {
        var lastProcessedEpoch = epoch.get()
        var lastEmittedFrameTs = Long.MIN_VALUE
        try {
            while (!closed.get() && !Thread.currentThread().isInterrupted) {
                val item = try {
                    // Block cleanly until PCM arrives or reset()/close() enqueues a sentinel (zero idle polling).
                    queue.take()
                } catch (_: InterruptedException) {
                    break
                }

                if (closed.get()) break

                val currentEpoch = epoch.get()
                if (item.epoch < currentEpoch) {
                    continue
                }
                if (item.epoch != lastProcessedEpoch) {
                    pipeline.reset()
                    lastProcessedEpoch = item.epoch
                    lastEmittedFrameTs = Long.MIN_VALUE
                }
                if (item.bytes.isEmpty() || !active.get()) {
                    continue
                }

                try {
                    val frameScores = pipeline.processPcm16(item.bytes, item.bytes.size)
                    val nowMs = SystemClock.elapsedRealtime()
                    for (i in frameScores.indices) {
                        if (closed.get() || !active.get() || epoch.get() != lastProcessedEpoch) break
                        val score = frameScores[i]
                        val frameTs = computeWakeFrameTimestampMs(
                            lastEmittedMs = lastEmittedFrameTs,
                            nowMs = nowMs,
                            hopIndex = i,
                            totalHops = frameScores.size,
                            hopDurationMs = HOP_DURATION_MS,
                        )
                        lastEmittedFrameTs = frameTs
                        framesLogged++
                        if (score >= LOG_ELEVATED_SCORE || framesLogged % LOG_HEARTBEAT_FRAMES == 0L) {
                            Log.d(TAG, "score=${"%.5f".format(score)} frames=$framesLogged")
                        }
                        _scores.tryEmit(WakeWordFrameScore(name = wakeWordName, score = score, timestampMs = frameTs))
                    }
                } catch (e: Exception) {
                    Log.e(TAG, "ONNX wake-word inference error", e)
                }
            }
        } finally {
            // Close all native OrtSessions exclusively on the worker thread after any
            // in-flight session.run() has returned — never racing caller-thread close().
            closeNativeSessions()
        }
    }

    private fun closeNativeSessions() {
        runCatching { classifierSession.close() }
        runCatching { embeddingSession.close() }
        runCatching { melSession.close() }
        runCatching { sessionOptions.close() }
        Log.i(TAG, "Closed persistent ONNX wake-word sessions")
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
    private fun runClassifier(emb16x96: Array<FloatArray>): Float {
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
                return raw[0][0]
            }
        }
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        active.set(false)
        val nextEpoch = epoch.incrementAndGet()
        queue.clear()
        queue.offer(QueuedPcmChunk(epoch = nextEpoch, bytes = ByteArray(0)))
        worker.shutdown()
        runCatching { worker.awaitTermination(500, TimeUnit.MILLISECONDS) }
    }
}
