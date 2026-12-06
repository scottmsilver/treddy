package com.precor.treadmill.voice

import com.precor.treadmill.WakeWordActivationPolicy
import com.precor.treadmill.WakeWordSensitivity
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.abs
import kotlin.math.sin

class NativeOnnxWakeRunnerTest {

    private fun pcm16BytesFromShorts(samples: ShortArray): ByteArray {
        val out = ByteArray(samples.size * 2)
        val bb = ByteBuffer.wrap(out).order(ByteOrder.LITTLE_ENDIAN)
        for (s in samples) bb.putShort(s)
        return out
    }

    private fun syntheticSpeechWave(totalSamples: Int): ShortArray =
        ShortArray(totalSamples) { i ->
            val v = sin(2.0 * Math.PI * 310.0 * i / 16000.0) * 12000.0 +
                sin(2.0 * Math.PI * 1140.0 * i / 16000.0) * 5000.0
            v.toInt().coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort()
        }

    private data class CapturedRun(
        val melInputs: List<FloatArray>,
        val embInputs: List<Array<FloatArray>>,
        val clsInputs: List<Array<FloatArray>>,
        val scores: List<Float>,
    )

    private fun runDeterministicPipeline(
        pcmBytes: ByteArray,
        chunkSamples: Int,
        pcmScale: Float = WakeWordFeaturePipeline.PCM_SCALE_INT16,
    ): CapturedRun {
        val melInputs = mutableListOf<FloatArray>()
        val embInputs = mutableListOf<Array<FloatArray>>()
        val clsInputs = mutableListOf<Array<FloatArray>>()

        val pipeline = WakeWordFeaturePipeline(
            pcmScale = pcmScale,
            melRunner = WakeWordFeaturePipeline.MelSpectrogramRunner { samples1760 ->
                assertEquals(WakeWordFeaturePipeline.MEL_INPUT_SAMPLES, samples1760.size)
                melInputs.add(samples1760.copyOf())
                // Produce 8 frames x 32 bins deterministically from input samples
                Array(8) { frameIdx ->
                    FloatArray(WakeWordFeaturePipeline.MEL_BINS) { binIdx ->
                        val sampleIdx = (frameIdx * 160 + binIdx * 13) % samples1760.size
                        (samples1760[sampleIdx] * 0.001f) + frameIdx * 0.1f + binIdx * 0.01f
                    }
                }
            },
            embeddingRunner = WakeWordFeaturePipeline.EmbeddingRunner { mel76x32 ->
                assertEquals(WakeWordFeaturePipeline.MEL_WINDOW_FRAMES, mel76x32.size)
                assertEquals(WakeWordFeaturePipeline.MEL_BINS, mel76x32[0].size)
                embInputs.add(Array(mel76x32.size) { mel76x32[it].copyOf() })
                FloatArray(WakeWordFeaturePipeline.EMBEDDING_DIM) { dim ->
                    var acc = 0f
                    for (t in 0 until 76 step 8) {
                        acc += mel76x32[t][dim % 32]
                    }
                    acc * 0.01f + dim * 0.0001f
                }
            },
            classifierRunner = WakeWordFeaturePipeline.ClassifierRunner { emb16x96 ->
                assertEquals(WakeWordFeaturePipeline.EMBEDDING_WINDOW_FRAMES, emb16x96.size)
                assertEquals(WakeWordFeaturePipeline.EMBEDDING_DIM, emb16x96[0].size)
                clsInputs.add(Array(emb16x96.size) { emb16x96[it].copyOf() })
                var sum = 0f
                for (row in emb16x96) {
                    sum += row[0] + row[47] + row[95]
                }
                (1f / (1f + kotlin.math.exp((-sum).toDouble()).toFloat()))
            },
        )

        val scores = mutableListOf<Float>()
        val chunkBytes = chunkSamples * 2
        var offset = 0
        while (offset < pcmBytes.size) {
            val len = minOf(chunkBytes, pcmBytes.size - offset)
            val slice = pcmBytes.copyOfRange(offset, offset + len)
            val out = pipeline.processPcm16(slice, len)
            for (s in out) scores.add(s)
            offset += len
        }

        return CapturedRun(melInputs, embInputs, clsInputs, scores)
    }

    @Test
    fun featurePipelineIsChunkSizeInvariantAcross1280And2048And512SamplesWithExact480Overlap() {
        val totalSamples = 40_960 // 20 x 2048 = 32 x 1280 = 80 x 512
        val pcm = pcm16BytesFromShorts(syntheticSpeechWave(totalSamples))

        val ref1280 = runDeterministicPipeline(pcm, chunkSamples = 1280)
        val audioCapture2048 = runDeterministicPipeline(pcm, chunkSamples = 2048)
        val subHop512 = runDeterministicPipeline(pcm, chunkSamples = 512)

        assertEquals(32, ref1280.scores.size)
        assertEquals(32, audioCapture2048.scores.size)
        assertEquals(32, subHop512.scores.size)

        // Hop 0 left context (first 480 samples) must be zero-padded
        for (i in 0 until WakeWordFeaturePipeline.CONTEXT_SAMPLES) {
            assertEquals(0f, ref1280.melInputs[0][i], 1e-6f)
        }
        // Hop k left context (first 480 samples) must equal last 480 samples of Hop k-1
        for (hop in 1 until ref1280.melInputs.size) {
            val prev = ref1280.melInputs[hop - 1]
            val curr = ref1280.melInputs[hop]
            for (i in 0 until WakeWordFeaturePipeline.CONTEXT_SAMPLES) {
                assertEquals(
                    "480-sample overlap mismatch at hop=$hop idx=$i",
                    prev[WakeWordFeaturePipeline.MEL_INPUT_SAMPLES - WakeWordFeaturePipeline.CONTEXT_SAMPLES + i],
                    curr[i],
                    1e-6f,
                )
            }
        }

        // Exact numerical parity (< 1e-6) across 1280-sample, 2048-sample, and 512-sample chunking
        for (hop in 0 until 32) {
            assertArrayEquals(ref1280.melInputs[hop], audioCapture2048.melInputs[hop], 1e-6f)
            assertArrayEquals(ref1280.melInputs[hop], subHop512.melInputs[hop], 1e-6f)
            assertEquals(ref1280.scores[hop], audioCapture2048.scores[hop], 1e-6f)
            assertEquals(ref1280.scores[hop], subHop512.scores[hop], 1e-6f)
        }
    }

    @Test
    fun featurePipelineAppliesMelTransformAndSupportsInt16AndNormalizedScales() {
        val capturedMelInputs = mutableListOf<FloatArray>()
        val capturedEmbWindows = mutableListOf<Array<FloatArray>>()

        val samples = ShortArray(WakeWordFeaturePipeline.HOP_SAMPLES) { i ->
            when (i) {
                0 -> Short.MIN_VALUE // -32768
                1 -> -1
                2 -> 0
                3 -> 1
                4 -> Short.MAX_VALUE // +32767
                else -> 1000
            }
        }
        val bytes = pcm16BytesFromShorts(samples)

        val int16Pipeline = WakeWordFeaturePipeline(
            melRunner = WakeWordFeaturePipeline.MelSpectrogramRunner { input ->
                capturedMelInputs.add(input.copyOf())
                // Return raw mel value 40.0f -> transformed must be 40/10 + 2 = 6.0f
                Array(8) { FloatArray(WakeWordFeaturePipeline.MEL_BINS) { 40.0f } }
            },
            embeddingRunner = WakeWordFeaturePipeline.EmbeddingRunner { mel76 ->
                capturedEmbWindows.add(Array(mel76.size) { mel76[it].copyOf() })
                FloatArray(WakeWordFeaturePipeline.EMBEDDING_DIM) { 0.25f }
            },
            classifierRunner = WakeWordFeaturePipeline.ClassifierRunner { 0.12f },
        )

        val scores = int16Pipeline.processPcm16(bytes)
        assertEquals(1, scores.size)
        assertEquals(0.12f, scores[0], 1e-6f)

        val hopInput = capturedMelInputs.single()
        val ctx = WakeWordFeaturePipeline.CONTEXT_SAMPLES
        assertEquals(-32768f, hopInput[ctx + 0], 1e-5f)
        assertEquals(-1f, hopInput[ctx + 1], 1e-5f)
        assertEquals(0f, hopInput[ctx + 2], 1e-5f)
        assertEquals(1f, hopInput[ctx + 3], 1e-5f)
        assertEquals(32767f, hopInput[ctx + 4], 1e-5f)

        // Embedding call #0 was baseline init (76 frames of -8.0f); call #1 is hop #0
        // where frames 0..67 are baseline (-8.0f) and frames 68..75 are transformed mel (40/10 + 2 = 6.0f).
        assertEquals(2, capturedEmbWindows.size)
        assertEquals(-8.0f, capturedEmbWindows[1][67][0], 1e-6f)
        assertEquals(6.0f, capturedEmbWindows[1][68][0], 1e-6f)
        assertEquals(6.0f, capturedEmbWindows[1][75][31], 1e-6f)

        // Normalized scale option divides shorts by 32768f
        var normFirst: FloatArray? = null
        val normPipeline = WakeWordFeaturePipeline(
            pcmScale = WakeWordFeaturePipeline.PCM_SCALE_NORMALIZED,
            melRunner = WakeWordFeaturePipeline.MelSpectrogramRunner { input ->
                normFirst = input.copyOf()
                Array(8) { FloatArray(WakeWordFeaturePipeline.MEL_BINS) }
            },
            embeddingRunner = WakeWordFeaturePipeline.EmbeddingRunner { FloatArray(WakeWordFeaturePipeline.EMBEDDING_DIM) },
            classifierRunner = WakeWordFeaturePipeline.ClassifierRunner { 0.0f },
        )
        normPipeline.processPcm16(bytes)
        assertEquals(-1.0f, normFirst!![ctx + 0], 1e-6f)
        assertEquals(32767f / 32768f, normFirst!![ctx + 4], 1e-6f)
    }

    @Test
    fun featurePipelineResetClearsAllRingBuffersInstantlyWithZeroStaleCarryoverAndZeroExtraOnnxCalls() {
        var embCalls = 0
        var lastMelInput: FloatArray? = null
        var lastEmbWindow: Array<FloatArray>? = null
        var lastClsWindow: Array<FloatArray>? = null

        val pipeline = WakeWordFeaturePipeline(
            melRunner = WakeWordFeaturePipeline.MelSpectrogramRunner { input ->
                lastMelInput = input.copyOf()
                val peak = input.maxOf { abs(it) }
                // Loud input -> raw mel 80.0f (transformed 10.0f); quiet input -> raw mel -10.0f (transformed 1.0f)
                val raw = if (peak > 1000f) 80.0f else -10.0f
                Array(8) { FloatArray(WakeWordFeaturePipeline.MEL_BINS) { raw } }
            },
            embeddingRunner = WakeWordFeaturePipeline.EmbeddingRunner { mel76 ->
                embCalls++
                lastEmbWindow = Array(mel76.size) { mel76[it].copyOf() }
                val avg = mel76.map { it[0] }.average().toFloat()
                FloatArray(WakeWordFeaturePipeline.EMBEDDING_DIM) { avg }
            },
            classifierRunner = WakeWordFeaturePipeline.ClassifierRunner { emb16 ->
                lastClsWindow = Array(emb16.size) { emb16[it].copyOf() }
                // Score is high if ANY of the 16 embedding frames is elevated (> 2.0f)
                val maxEmb = emb16.maxOf { it[0] }
                if (maxEmb > 2.0f) 0.95f else 0.05f
            },
        )
        assertEquals("Init must precompute baseline embedding exactly once", 1, embCalls)

        // Drive 20 loud hops + 768 trailing remainder samples (saturates mel + embedding + context + remainder)
        val loudBytes = pcm16BytesFromShorts(ShortArray(20 * 1280 + 768) { 20_000 })
        val loudScores = pipeline.processPcm16(loudBytes)
        assertEquals(20, loudScores.size)
        assertEquals(0.95f, loudScores.last(), 1e-6f)

        val embCallsBeforeReset = embCalls
        pipeline.reset()
        assertEquals("reset() must reuse cached baseline with ZERO ONNX calls", embCallsBeforeReset, embCalls)

        // Feed a single quiet 1280-sample hop right after reset() -> must immediately score 0.05f!
        val quietBytes = pcm16BytesFromShorts(ShortArray(1280) { 0 })
        val postResetScores = pipeline.processPcm16(quietBytes)
        assertEquals("Remainder must be cleared on reset()", 1, postResetScores.size)
        assertEquals("Score must drop to quiet baseline on the VERY FIRST frame after reset()", 0.05f, postResetScores[0], 1e-6f)

        // Verify left context (480 samples) is zeroed, mel frames 0..67 are baseline (-8.0f), and emb frames 0..14 are baseline (-8.0f)
        for (i in 0 until WakeWordFeaturePipeline.CONTEXT_SAMPLES) {
            assertEquals(0f, lastMelInput!![i], 1e-6f)
        }
        assertEquals(-8.0f, lastEmbWindow!![0][0], 1e-6f)
        assertEquals(-8.0f, lastEmbWindow!![67][0], 1e-6f)
        assertEquals(-8.0f, lastClsWindow!![0][0], 1e-6f)
        assertEquals(-8.0f, lastClsWindow!![14][0], 1e-6f)
    }

    @Test
    fun preRollAudioBufferPreservesFifoOrderBoundsCapacityAndDefensiveCopies() {
        val preRoll = PreRollAudioBuffer(maxChunks = 3)
        assertEquals(0, preRoll.size())

        preRoll.push(byteArrayOf(1, 2, 3, 4), 4)
        val retainedScratch = byteArrayOf(5, 6)
        preRoll.push(retainedScratch, 2)
        // Mutating caller's scratch buffer on a RETAINED chunk must not corrupt stored audio
        retainedScratch[0] = 99
        retainedScratch[1] = 88
        preRoll.push(byteArrayOf(7, 8), 2)
        assertEquals(3, preRoll.size())

        // Overflow drops oldest chunk (1,2,3,4), retaining (5,6), (7,8), (9,10)
        preRoll.push(byteArrayOf(9, 10), 2)
        assertEquals(3, preRoll.size())

        val drained = preRoll.drainAll()
        assertEquals(0, preRoll.size())
        assertEquals(3, drained.size)
        assertArrayEquals(byteArrayOf(5, 6), drained[0])
        assertArrayEquals(byteArrayOf(7, 8), drained[1])
        assertArrayEquals(byteArrayOf(9, 10), drained[2])

        preRoll.push(byteArrayOf(11, 12), 2)
        preRoll.clear()
        assertEquals(0, preRoll.size())
        assertTrue(preRoll.drainAll().isEmpty())
    }

    @Test
    fun consecutive2048SampleReadsEmitMonotonic80MsTimestampsWithoutDroppingHopsInPolicy() {
        val policy = WakeWordActivationPolicy(WakeWordSensitivity.BALANCED)
        policy.onListeningStarted(nowMs = 1_000L)

        // Simulate real 2048-sample (128 ms) AudioCapture reads producing alternating 1-hop / 2-hop chunks:
        // Read 0 (t=1_128): 1 hop -> quiet (0.20)
        // Read 1 (t=1_256): 2 hops -> quiet (0.20), quiet (0.20)
        // Read 2 (t=1_384): 1 hop -> wake frame 1 (0.82)
        // Read 3 (t=1_512): 2 hops -> wake frame 2 (0.87) on FIRST hop of 2-hop read!
        // Previously nowMs - 80 = 1_512 - 80 = 1_432 -> delta = 48 ms < MIN_FRAME_INTERVAL_MS (50 ms)
        // silently dropped wake frame 2! With computeWakeFrameTimestampMs, every hop is >= 80 ms apart.
        val reads = listOf(
            1_128L to floatArrayOf(0.15f),
            1_256L to floatArrayOf(0.15f, 0.15f),
            1_384L to floatArrayOf(0.84f),
            1_512L to floatArrayOf(0.93f, 0.25f),
        )

        var lastTs = Long.MIN_VALUE
        var firedOnHop = -1
        var globalHop = 0
        for ((readNowMs, hopScores) in reads) {
            for (i in hopScores.indices) {
                val ts = computeWakeFrameTimestampMs(
                    lastEmittedMs = lastTs,
                    nowMs = readNowMs,
                    hopIndex = i,
                    totalHops = hopScores.size,
                )
                if (lastTs != Long.MIN_VALUE) {
                    val delta = ts - lastTs
                    assertTrue(
                        "Adjacent hops must be >= MIN_FRAME_INTERVAL_MS (got ${delta}ms at hop=$globalHop)",
                        delta >= WakeWordActivationPolicy.MIN_FRAME_INTERVAL_MS,
                    )
                    assertTrue(
                        "Adjacent hops must stay <= MAX_STREAK_GAP_MS (got ${delta}ms at hop=$globalHop)",
                        delta <= WakeWordActivationPolicy.MAX_STREAK_GAP_MS,
                    )
                }
                lastTs = ts
                if (policy.shouldActivate(hopScores[i], ts)) {
                    firedOnHop = globalHop
                }
                globalHop++
            }
        }
        assertEquals(
            "2-frame wake utterance straddling 1-hop -> 2-hop 2048-sample boundary must fire on hop #4",
            4,
            firedOnHop,
        )
    }

    @Test
    fun policyDifferentiatesPostTtsVsManualStopCooldownAndRemoves26FrameFlushLag() {
        assertTrue(
            "Native reset() removes the 26-frame (2.2s) flush lag",
            WakeWordActivationPolicy.FLUSH_FRAMES_REQUIRED <= 4 &&
                WakeWordActivationPolicy.STARTUP_WARMUP_MS <= 500L,
        )
        assertTrue(
            "Manual stop / non-TTS cooldown must be <= 500ms so rapid retry (#228 Try #3) succeeds",
            WakeWordActivationPolicy.POST_MANUAL_STOP_COOLDOWN_MS <= 500L,
        )
        assertTrue(
            "Post-TTS echo cooldown must remain >= 1500ms to cover speaker drain",
            WakeWordActivationPolicy.POST_TTS_COOLDOWN_MS >= 1_500L,
        )

        // Scenario A: Manual tap-stop with ZERO TTS played -> Try #3 (+2.0s) fires cleanly!
        val manualPolicy = WakeWordActivationPolicy(WakeWordSensitivity.BALANCED)
        manualPolicy.onListeningStarted(nowMs = 1_000L)
        manualPolicy.onListeningStopped()
        manualPolicy.onVoiceSessionEnded(nowMs = 10_000L, playedTts = false)
        manualPolicy.onListeningStarted(nowMs = 10_050L)

        // 2 quiet frames after reset (10_130, 10_210), then quiet baseline at 10_500 (past 400ms cooldown)
        assertFalse(manualPolicy.shouldActivate(0.20f, 10_130L))
        assertFalse(manualPolicy.shouldActivate(0.20f, 10_210L))
        // Still inside 400ms manual debounce at 10_350 -> blocked
        assertFalse(manualPolicy.shouldActivate(0.90f, 10_290L))
        assertFalse(manualPolicy.shouldActivate(0.90f, 10_370L))
        // Quiet baseline + Try #3 at +2.0s (12_000ms) -> fires immediately!
        assertFalse(manualPolicy.shouldActivate(0.15f, 11_800L))
        assertFalse(manualPolicy.shouldActivate(0.851f, 11_920L))
        assertTrue(manualPolicy.shouldActivate(0.93f, 12_000L))

        // Scenario B: Session WITH TTS played -> echo at +1.0s is blocked, genuine try at +2.2s fires!
        val ttsPolicy = WakeWordActivationPolicy(WakeWordSensitivity.BALANCED)
        ttsPolicy.onListeningStarted(nowMs = 1_000L)
        ttsPolicy.onListeningStopped()
        ttsPolicy.onVoiceSessionEnded(nowMs = 20_000L, playedTts = true)
        ttsPolicy.onListeningStarted(nowMs = 20_050L)
        assertFalse(ttsPolicy.shouldActivate(0.20f, 20_130L))
        assertFalse(ttsPolicy.shouldActivate(0.20f, 20_210L))
        // TTS echo at +1.0s -> suppressed
        assertFalse(ttsPolicy.shouldActivate(0.92f, 21_000L))
        assertFalse(ttsPolicy.shouldActivate(0.93f, 21_080L))
        // After POST_TTS_COOLDOWN_MS + quiet baseline -> fires cleanly
        val afterTts = 20_000L + WakeWordActivationPolicy.POST_TTS_COOLDOWN_MS + 100L
        assertFalse(ttsPolicy.shouldActivate(0.20f, afterTts))
        assertFalse(ttsPolicy.shouldActivate(0.84f, afterTts + 80L))
        assertTrue(ttsPolicy.shouldActivate(0.93f, afterTts + 160L))
    }

    @Test
    fun gradleAndSourceGuardsVerifyOpenWakeWordRemovedPersistentOnnxAndZeroHandoffSharedMic() {
        val gradle = File("build.gradle.kts").readText()
        val activity = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        val voiceVm = File("src/main/java/com/precor/treadmill/ui/viewmodel/VoiceViewModel.kt").readText()
        val detector = File("src/main/java/com/precor/treadmill/voice/OnnxWakeWordDetector.kt").readText()
        val audioCapture = File("src/main/java/com/precor/treadmill/voice/AudioCapture.kt").readText()

        // 1. Third-party openwakeword wrapper completely removed; direct onnxruntime-android added
        assertFalse("build.gradle.kts must remove xyz.rementia:openwakeword", gradle.contains("openwakeword"))
        assertTrue(
            "build.gradle.kts must depend directly on com.microsoft.onnxruntime:onnxruntime-android:1.18.0",
            gradle.contains("com.microsoft.onnxruntime:onnxruntime-android:1.18.0"),
        )
        assertFalse("MainActivity must have zero com.rementia.openwakeword imports", activity.contains("com.rementia.openwakeword"))

        // 2. Persistent OrtSessions loaded once (never recreated per frame), dynamic input names,
        //    and worker-owned closeNativeSessions() in processLoop() finally block (no caller-thread close race)
        assertTrue("OnnxWakeWordDetector must hold persistent OrtSessions", detector.contains("melSession: OrtSession") && detector.contains("embeddingSession: OrtSession") && detector.contains("classifierSession: OrtSession"))
        assertTrue("OnnxWakeWordDetector must query inputNames dynamically", detector.contains("inputNames.first()"))
        assertFalse("OnnxWakeWordDetector must not hardcode classifier input name onnx::Flatten_0", detector.contains("onnx::Flatten_0"))
        val closeBody = detector.substringAfter("override fun close()")
        assertFalse("close() must not call OrtSession.close() directly from caller thread", closeBody.contains("Session.close()"))
        assertTrue("processLoop() must close native sessions in finally on worker thread", detector.contains("} finally {") && detector.contains("closeNativeSessions()"))

        // 3. Single shared AudioCapture tee with atomic zero-handoff wake activation & pre-roll forwarding
        assertTrue("AudioCapture must support raw PCM tap callback for wake word", audioCapture.contains("setRawPcmCallback"))
        assertTrue("AudioCapture must support atomic handoffRawTapToGemini between chunks", audioCapture.contains("fun handoffRawTapToGemini("))
        assertTrue("AudioCapture must support resetSpeechTracking for continuous mic handoff", audioCapture.contains("fun resetSpeechTracking()"))
        assertTrue("VoiceViewModel must expose attachWakeWordTap/detachWakeWordTap on shared AudioCapture", voiceVm.contains("fun attachWakeWordTap(") && voiceVm.contains("fun detachWakeWordTap("))
        assertTrue("VoiceViewModel.activateAfterWakeWord must atomically drain pre-roll via handoffRawTapToGemini", voiceVm.contains("fun activateAfterWakeWord(drainPreRollBase64:") && voiceVm.contains("capture.handoffRawTapToGemini("))
        assertFalse("VoiceViewModel must no longer use a delayed AudioRecord teardown/reopen micDelayJob", voiceVm.contains("micDelayJob"))
        assertTrue("MainActivity must reset detector and forward pre-roll on wake trigger", activity.contains("preRollBuffer") && activity.contains("detector.reset()"))

        // 4. Concurrency & lifecycle guards (verifier #233)
        val stopMicBody = voiceVm
            .substringAfter("private fun stopMicCapture()")
            .substringBefore("// ── Teardown")
        assertFalse("stopMicCapture() must never clear wake-word raw PCM callback", stopMicBody.contains("setRawPcmCallback"))
        assertTrue("stopMicCapture() must not stop AudioCapture while wakeWordTapActive is true", stopMicBody.contains("if (!wakeWordTapActive)"))

        val startMicSyncBlock = voiceVm
            .substringAfter("private fun startMicCapture(")
            .substringAfter("val started = synchronized(audioLock) {")
            .substringBefore("audioCapture?.updateCallback")
        assertFalse("audioLock must remain a strict leaf lock (never call gate.* inside audioLock)", startMicSyncBlock.contains("gate."))

        val onPause = activity.substringAfter("override fun onPause()").substringBefore("override fun onDestroy()")
        assertTrue(
            "MainActivity.onPause must call cancelPendingWakeHandoff() BEFORE stopWakeWordCapture(releaseMicIfIdle = true)",
            onPause.indexOf("voiceViewModel.cancelPendingWakeHandoff()") in
                0 until onPause.indexOf("stopWakeWordCapture(releaseMicIfIdle = true)"),
        )
        assertTrue(
            "MainActivity wakeWordInitJob must construct OnnxWakeWordDetector under NonCancellable and close on cancellation",
            activity.contains("Dispatchers.Default + NonCancellable") && activity.contains("if (!isActive || isDestroyed || isFinishing)"),
        )
    }
}
