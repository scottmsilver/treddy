package com.precor.treadmill.voice.system1

import android.content.res.AssetManager
import android.os.SystemClock
import android.util.Log
import com.precor.treadmill.voice.PreRollAudioBuffer
import com.precor.treadmill.data.remote.StopFence
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

data class System1PipelineResult(
    val decision: System1Decision,
    val transcript: String,
    val postWakeWord: Boolean,
    val utterancePcmChunks: List<ByteArray>,
    val stopGeneration: Long = 0L,
)

/**
 * Pure-Kotlin state machine driving VAD -> STT -> System 1 Router on a single worker thread.
 *
 * Extracted as a testable engine so every operating mode (hands-free workout fail-closed,
 * post-wake fast path + full-utterance System 2 escalation, dismiss phrases, and local TTS
 * echo suppression) can be verified deterministically on the JVM without native JNI.
 */
internal class System1UtteranceEngine(
    private val vadProcess: (ByteArray, Int) -> List<VadEvent>,
    private val vadReset: () -> Unit,
    private val stt: StreamingSttEngine,
    private val router: System1IntentClassifier?,
    private val postWakeNoSpeechTimeoutMs: Long = POST_WAKE_NO_SPEECH_TIMEOUT_MS,
    private val stopGenerationProvider: () -> Long = { 0L },
    private val onImmediateStopDetected: () -> Unit = {},
) {
    companion object {
        const val POST_WAKE_NO_SPEECH_TIMEOUT_MS = 1_600L
        private const val ONSET_PAD_CHUNKS = 2
        private const val MAX_UTTERANCE_CHUNKS = PreRollAudioBuffer.DEFAULT_MAX_CHUNKS
    }

    private val onsetPad = PreRollAudioBuffer(maxChunks = ONSET_PAD_CHUNKS)
    private val utterancePcm = PreRollAudioBuffer(maxChunks = MAX_UTTERANCE_CHUNKS)
    private var capturingSpeech = false
    private var postWakeActive = false
    private var postWakeStartedMs = 0L
    private var utteranceStopGeneration = 0L

    val isPostWakeActive: Boolean get() = postWakeActive
    val isCapturingSpeech: Boolean get() = capturingSpeech

    fun reset() {
        vadReset()
        stt.reset()
        onsetPad.clear()
        utterancePcm.clear()
        capturingSpeech = false
        postWakeActive = false
        postWakeStartedMs = 0L
        utteranceStopGeneration = 0L
    }

    /**
     * Begins a post-wake local evaluation window, seeding the utterance audio buffer with
     * trailing same-breath pre-roll chunks so System 2 escalation preserves the full command.
     */
    fun beginPostWakeCapture(nowMs: Long, preRollChunks: List<ByteArray>) {
        reset()
        postWakeActive = true
        postWakeStartedMs = nowMs
        utteranceStopGeneration = stopGenerationProvider()
        for (chunk in preRollChunks) {
            onsetPad.push(chunk, chunk.size)
            utterancePcm.push(chunk, chunk.size)
        }
    }

    /**
     * Processes one raw 16 kHz mono PCM16 chunk and returns a [System1PipelineResult]
     * whenever an utterance endpoints (or post-wake silence timeout escalates to System 2).
     */
    fun onPcmChunk(
        pcmBytes: ByteArray,
        length: Int,
        nowMs: Long,
        workoutActive: Boolean,
        programPaused: Boolean,
        hadRecentTreddyTurn: Boolean,
        handsFreeEnabled: Boolean,
    ): System1PipelineResult? {
        val inPostWake = postWakeActive
        val handsFreeActive = !inPostWake && handsFreeEnabled && workoutActive && (router?.isAvailable == true)
        if (!inPostWake && !handsFreeActive) {
            if (capturingSpeech) reset()
            return null
        }

        val chunkCopy = pcmBytes.copyOf(minOf(length, pcmBytes.size))
        if (inPostWake) {
            utterancePcm.push(chunkCopy, chunkCopy.size)
        }

        val events = vadProcess(chunkCopy, chunkCopy.size)
        var speechEnded = false
        var chunkFedToStt = false
        var chunkFedToUtterance = inPostWake
        for (event in events) {
            when (event) {
                VadEvent.SILENCE -> Unit
                VadEvent.SPEECH_START -> {
                    if (!capturingSpeech) {
                        capturingSpeech = true
                        utteranceStopGeneration = stopGenerationProvider()
                        stt.beginUtterance()
                        val padChunks = onsetPad.snapshotRecent(ONSET_PAD_CHUNKS)
                        for (pad in padChunks) {
                            stt.acceptPcm16(pad, pad.size)
                            if (!inPostWake) utterancePcm.push(pad, pad.size)
                        }
                        if (!chunkFedToStt) {
                            stt.acceptPcm16(chunkCopy, chunkCopy.size)
                            chunkFedToStt = true
                        }
                        if (!chunkFedToUtterance) {
                            utterancePcm.push(chunkCopy, chunkCopy.size)
                            chunkFedToUtterance = true
                        }
                    }
                }
                VadEvent.SPEECH_CONTINUE -> {
                    if (capturingSpeech) {
                        if (!chunkFedToStt) {
                            stt.acceptPcm16(chunkCopy, chunkCopy.size)
                            chunkFedToStt = true
                        }
                        if (!chunkFedToUtterance) {
                            utterancePcm.push(chunkCopy, chunkCopy.size)
                            chunkFedToUtterance = true
                        }
                    }
                }
                VadEvent.SPEECH_END -> {
                    if (capturingSpeech) {
                        speechEnded = true
                        break
                    }
                }
            }
        }

        if (!capturingSpeech) {
            onsetPad.push(chunkCopy, chunkCopy.size)
            // If user said "Hey Treddy" and paused without speaking a follow-up phrase right away,
            // seamlessly open System 2 (Gemini Live) so conversational interaction feels natural.
            if (inPostWake && nowMs - postWakeStartedMs >= postWakeNoSpeechTimeoutMs) {
                val buffered = utterancePcm.drainAll()
                val stopGen = utteranceStopGeneration
                reset()
                return System1PipelineResult(
                    decision = System1Decision.EscalateToSystem2("post_wake_silence_timeout"),
                    transcript = "",
                    postWakeWord = true,
                    utterancePcmChunks = buffered,
                    stopGeneration = stopGen,
                )
            }
            return null
        }

        if (!speechEnded) return null

        val transcript = stt.finishUtterance().trim()
        val buffered = utterancePcm.drainAll()
        val stopGen = utteranceStopGeneration
        val ctx = System1Context(
            isWorkoutActive = workoutActive,
            isPaused = programPaused,
            postWakeWord = inPostWake,
            hadRecentTreddyTurn = hadRecentTreddyTurn,
        )
        val prediction = if (transcript.isNotEmpty() && router != null && router.isAvailable) {
            router.classify(transcript, ctx)
        } else {
            null
        }
        val config = router?.config
        val decision = System1DecisionEngine.decide(
            transcript = transcript,
            prediction = prediction,
            context = ctx,
            handsFreeThresholds = config?.handsFreeThresholds ?: System1VocabConfig.DEFAULT_HANDS_FREE_THRESHOLDS,
            postWakeThresholds = config?.postWakeThresholds ?: System1VocabConfig.DEFAULT_POST_WAKE_THRESHOLDS,
        )
        if (decision is System1Decision.ExecuteLocal && decision.intent == System1Intent.STOP) {
            // Trip shared StopFence immediately on the worker thread so any in-flight
            // non-stop speed/incline/program request aborts without head-of-line delay.
            onImmediateStopDetected()
        }
        reset()
        return System1PipelineResult(
            decision = decision,
            transcript = transcript,
            postWakeWord = inPostWake,
            utterancePcmChunks = buffered,
            stopGeneration = stopGen,
        )
    }
}

/**
 * Threaded Android System 1 voice pipeline owning Silero VAD v5 + sherpa-onnx streaming STT +
 * System 1 ONNX router on a single dedicated background worker thread (`System1Voice`).
 *
 * All native sessions (`SileroVadDetector`, `SherpaOnnxStreamingStt`, `System1Router`) are
 * accessed and closed exclusively on the `System1Voice` thread (zero cross-thread close race).
 */
class System1VoicePipeline private constructor(
    private val vad: SileroVadDetector,
    private val stt: StreamingSttEngine,
    private val router: System1IntentClassifier?,
    private val stopFence: StopFence,
) : AutoCloseable {

    companion object {
        private const val TAG = "System1Pipeline"
        private const val MAX_QUEUED_CHUNKS = 32

        /**
         * Initializes Silero VAD + local streaming STT + optional System 1 ONNX router.
         * Returns `null` cleanly if Silero VAD or local STT cannot load (app keeps working
         * seamlessly via direct wake -> Gemini Live).
         */
        fun tryCreate(
            assetManager: AssetManager,
            stopFence: StopFence = StopFence(),
        ): System1VoicePipeline? {
            val vad = SileroVadDetector.tryCreate(assetManager) ?: return null
            val stt = SherpaOnnxStreamingStt.tryCreate(assetManager) ?: run {
                vad.close()
                return null
            }
            val router = System1Router.tryCreate(assetManager)
            Log.i(TAG, "System 1 pipeline initialized (routerAvailable=${router != null})")
            return System1VoicePipeline(vad = vad, stt = stt, router = router, stopFence = stopFence)
        }
    }

    data class RuntimeContext(
        val workoutActive: Boolean = false,
        val programPaused: Boolean = false,
        val hadRecentTreddyTurn: Boolean = false,
        val handsFreeEnabled: Boolean = true,
    )

    private sealed interface WorkerItem {
        val epoch: Long
        data class Pcm(override val epoch: Long, val bytes: ByteArray, val nowMs: Long) : WorkerItem
        data class BeginPostWake(override val epoch: Long, val preRoll: List<ByteArray>, val nowMs: Long) : WorkerItem
        data class Reset(override val epoch: Long) : WorkerItem
    }

    val isRouterAvailable: Boolean get() = router?.isAvailable == true

    private val queue = ArrayBlockingQueue<WorkerItem>(MAX_QUEUED_CHUNKS)
    private val epoch = AtomicLong(0L)
    private val active = AtomicBoolean(false)
    private val postWakeRequested = AtomicBoolean(false)
    private val closed = AtomicBoolean(false)
    private val runtimeContext = AtomicReference(RuntimeContext())

    private val engine = System1UtteranceEngine(
        vadProcess = { bytes, len -> vad.processPcm16(bytes, len) },
        vadReset = { vad.reset() },
        stt = stt,
        router = router,
        stopGenerationProvider = { stopFence.current() },
        onImmediateStopDetected = { stopFence.trip() },
    )

    private val _results = MutableSharedFlow<System1PipelineResult>(
        replay = 0,
        extraBufferCapacity = 8,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val results: SharedFlow<System1PipelineResult> = _results.asSharedFlow()

    private val worker = Executors.newSingleThreadExecutor { r ->
        Thread(r, "System1Voice").apply { isDaemon = true }
    }

    init {
        worker.execute(::processLoop)
    }

    fun updateRuntimeContext(ctx: RuntimeContext) {
        val prev = runtimeContext.getAndSet(ctx)
        val wasHandsFree = prev.handsFreeEnabled && prev.workoutActive
        val isHandsFree = ctx.handsFreeEnabled && ctx.workoutActive
        if (wasHandsFree && !isHandsFree && !postWakeRequested.get()) {
            // Immediately clear any in-progress partial utterance so stale speech cannot
            // survive a workout stop / hands-free disable and fire later when re-enabled.
            reset()
        }
    }

    fun setActive(enabled: Boolean) {
        if (closed.get()) return
        active.set(enabled)
        if (!enabled) {
            reset()
        }
    }

    fun reset() {
        if (closed.get()) return
        postWakeRequested.set(false)
        val next = epoch.incrementAndGet()
        queue.clear()
        queue.offer(WorkerItem.Reset(next))
    }

    /** Starts a post-wake local evaluation window seeded with trailing pre-roll PCM chunks. */
    fun beginPostWakeCapture(preRollChunks: List<ByteArray>) {
        if (closed.get()) return
        active.set(true)
        postWakeRequested.set(true)
        val next = epoch.incrementAndGet()
        queue.clear()
        queue.offer(WorkerItem.BeginPostWake(next, preRollChunks, SystemClock.elapsedRealtime()))
    }

    /** Non-blocking raw PCM submission from AudioCapture's shared read thread. */
    fun submitPcm16(bytes: ByteArray, length: Int = bytes.size) {
        if (!active.get() || closed.get()) return
        val ctx = runtimeContext.get()
        // Fast-path skip when neither hands-free workout mode (with router loaded) nor post-wake needs VAD
        val handsFreeNeedsVad = isRouterAvailable && ctx.handsFreeEnabled && ctx.workoutActive
        if (!postWakeRequested.get() && !handsFreeNeedsVad) return
        val len = minOf(length, bytes.size)
        if (len <= 0) return
        val item = WorkerItem.Pcm(epoch.get(), bytes.copyOf(len), SystemClock.elapsedRealtime())
        if (!queue.offer(item)) {
            queue.poll()
            queue.offer(item)
        }
    }

    private fun processLoop() {
        var lastEpoch = epoch.get()
        try {
            while (!closed.get() && !Thread.currentThread().isInterrupted) {
                val item = try {
                    queue.poll(100, TimeUnit.MILLISECONDS)
                } catch (_: InterruptedException) {
                    break
                } ?: continue

                if (closed.get()) break
                if (item.epoch < epoch.get()) continue

                when (item) {
                    is WorkerItem.Reset -> {
                        engine.reset()
                        lastEpoch = item.epoch
                    }
                    is WorkerItem.BeginPostWake -> {
                        engine.beginPostWakeCapture(item.nowMs, item.preRoll)
                        lastEpoch = item.epoch
                    }
                    is WorkerItem.Pcm -> {
                        if (item.epoch != lastEpoch) {
                            engine.reset()
                            lastEpoch = item.epoch
                        }
                        if (!active.get()) continue
                        val ctx = runtimeContext.get()
                        val wasPostWake = engine.isPostWakeActive
                        val result = try {
                            engine.onPcmChunk(
                                pcmBytes = item.bytes,
                                length = item.bytes.size,
                                nowMs = item.nowMs,
                                workoutActive = ctx.workoutActive,
                                programPaused = ctx.programPaused,
                                hadRecentTreddyTurn = ctx.hadRecentTreddyTurn,
                                handsFreeEnabled = ctx.handsFreeEnabled,
                            )
                        } catch (e: Exception) {
                            Log.e(TAG, "System 1 utterance processing error", e)
                            engine.reset()
                            if (wasPostWake) {
                                System1PipelineResult(
                                    decision = System1Decision.EscalateToSystem2("sys1_error"),
                                    transcript = "",
                                    postWakeWord = true,
                                    utterancePcmChunks = emptyList(),
                                    stopGeneration = stopFence.current(),
                                )
                            } else {
                                null
                            }
                        }
                        if (!engine.isPostWakeActive && epoch.get() == lastEpoch) {
                            postWakeRequested.set(false)
                        }
                        if (result != null && active.get() && epoch.get() == lastEpoch) {
                            _results.tryEmit(result)
                        }
                    }
                }
            }
        } finally {
            // Close all native VAD/STT/ONNX resources exclusively on the worker thread.
            runCatching { router?.close() }
            runCatching { stt.close() }
            runCatching { vad.close() }
            Log.i(TAG, "Closed System 1 voice pipeline resources")
        }
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        active.set(false)
        postWakeRequested.set(false)
        val next = epoch.incrementAndGet()
        queue.clear()
        queue.offer(WorkerItem.Reset(next))
        worker.shutdown()
        runCatching { worker.awaitTermination(500, TimeUnit.MILLISECONDS) }
    }
}
