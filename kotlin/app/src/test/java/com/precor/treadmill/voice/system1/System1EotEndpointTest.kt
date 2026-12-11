package com.precor.treadmill.voice.system1

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class System1EotEndpointTest {

    private class FakeEotClassifier(
        override val isAvailable: Boolean = true,
        override val fastPostWakeSilenceFrames: Int = VadEndpointTracker.FAST_COMPLETE_POST_WAKE_SILENCE_FRAMES,
        private val completeProvider: (String, System1Context) -> Boolean,
    ) : System1CompletenessClassifier {
        override fun isCompleteAtomic(transcript: String, context: System1Context): Boolean =
            completeProvider(transcript, context)

        override fun close() {}
    }

    private class FakeRouter(
        private val classifier: (String, System1Context) -> System1Prediction?,
    ) : System1IntentClassifier {
        override val isAvailable: Boolean = true
        override val config: System1VocabConfig = System1VocabConfig(
            vocab = mapOf("<PAD>" to 0, "<UNK>" to 1),
            labels = System1Intent.ORDERED,
        )

        override fun classify(transcript: String, context: System1Context): System1Prediction? =
            classifier(transcript, context)

        override fun close() {}
    }

    private class FakeStt(
        private val partialProvider: () -> String,
        private val finalProvider: () -> String = partialProvider,
    ) : StreamingSttEngine {
        override val isAvailable: Boolean = true
        override fun beginUtterance() {}
        override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = partialProvider()
        override fun finishUtterance(): String = finalProvider()
        override fun reset() {}
        override fun close() {}
    }

    @Test
    fun `System1EotConfig parseJson, constant 192ms, and isCompleteFromLogits work cleanly`() {
        assertEquals(6, VadEndpointTracker.FAST_COMPLETE_POST_WAKE_SILENCE_FRAMES)
        assertEquals(192L, VadEndpointTracker.FAST_COMPLETE_POST_WAKE_SILENCE_FRAMES * VadEndpointTracker.FRAME_DURATION_MS)

        val cfg = System1EotConfig.parseJson(
            """{"temperature": 1.15, "complete_threshold": 0.82, "fast_post_wake_silence_frames": 6}""",
        )
        assertEquals(1.15f, cfg.temperature, 1e-5f)
        assertEquals(0.82f, cfg.completeThreshold, 1e-5f)
        assertEquals(6, cfg.fastPostWakeSilenceFrames)

        // Index 1 = COMPLETE_ATOMIC
        assertTrue(System1EotClassifier.isCompleteFromLogits(floatArrayOf(-1.5f, 2.5f), cfg))
        assertFalse(System1EotClassifier.isCompleteFromLogits(floatArrayOf(2.5f, -1.5f), cfg))
        // Non-finite logits and wrong logit width (!= 2) fail safe to false
        assertFalse(System1EotClassifier.isCompleteFromLogits(floatArrayOf(0f, Float.NaN), cfg))
        assertFalse(System1EotClassifier.isCompleteFromLogits(floatArrayOf(0f), cfg))
        assertFalse(System1EotClassifier.isCompleteFromLogits(floatArrayOf(-2f, 5f, -2f), cfg))

        // Out-of-bounds temperature / fail-open complete_threshold (0.0) are bounded safely
        val clampedCfg = System1EotConfig.parseJson(
            """{"temperature": 0.000001, "complete_threshold": 0.0, "fast_post_wake_silence_frames": 6}""",
        )
        assertEquals(System1EotConfig.MIN_TEMPERATURE, clampedCfg.temperature, 1e-6f)
        assertEquals(System1EotConfig.DEFAULT_COMPLETE_THRESHOLD, clampedCfg.completeThreshold, 1e-6f)
    }

    @Test
    fun `post-wake complete atomic command endpoints early at 192ms instead of waiting 320ms`() {
        val vadQueue = ArrayDeque<List<VadEvent>>()
        var silentFrames = 0
        val router = FakeRouter { _, _ ->
            System1Prediction(System1Intent.SET_SPEED, confidence = 0.95f, secondBestConfidence = 0.02f)
        }
        val eot = FakeEotClassifier { _, _ -> true }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "set speed to four" }),
            router = router,
            vadSilentFramesProvider = { silentFrames },
            eotClassifier = eot,
        )

        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        val pcm = ByteArray(64)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))

        // 5 silent frames (160 ms) < 6 -> must NOT endpoint yet
        silentFrames = 5
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_500L, true, false, false, true))

        // 6 silent frames (192 ms) -> endpoints early via EOT with vadEndMs = 192!
        silentFrames = 6
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        val res = engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true)
        assertNotNull("Complete atomic post-wake command must endpoint early at 6 frames (192 ms)", res)
        assertEquals(
            System1Decision.ExecuteLocal(System1Intent.SET_SPEED, System1ParsedSlot.Speed(4.0), 0.95f),
            res!!.decision,
        )
        assertEquals(192L, res.vadEndMs)
    }

    @Test
    fun `early EOT also completes SpeakStatus and DismissSession at 192ms`() {
        val pcm = ByteArray(64)

        // 1. SpeakStatus
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "what is my speed" }),
                router = FakeRouter { _, _ ->
                    System1Prediction(System1Intent.STATUS_QUERY, confidence = 0.94f, secondBestConfidence = 0.02f)
                },
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> true },
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            val res = engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true)
            assertNotNull(res)
            assertTrue(res!!.decision is System1Decision.SpeakStatus)
            assertEquals(192L, res.vadEndMs)
        }

        // 2. DismissSession
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "never mind" }),
                router = null,
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> true },
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            val res = engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true)
            assertNotNull(res)
            assertTrue(res!!.decision is System1Decision.DismissSession)
            assertEquals(192L, res.vadEndMs)
        }
    }

    @Test
    fun `early EOT rejects dangling tails, odd-teen durations, EscalateToSystem2, eot=false, and hands-free mode`() {
        val pcm = ByteArray(64)

        // 1. Dangling tail tokens must NEVER cut off early at 192 ms
        val danglingPartials = listOf(
            "set speed to",
            "set speed four point",
            "speed four and",
            "incline up please",
            "speed minus",
            "speed four dot",
        )
        for (partial in danglingPartials) {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { partial }),
                router = FakeRouter { _, _ ->
                    System1Prediction(System1Intent.SET_SPEED, confidence = 0.96f, secondBestConfidence = 0.01f)
                },
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> true },
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            assertNull(
                "Dangling tail '$partial' must NOT endpoint early at 192 ms",
                engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true),
            )
        }

        // 2. Ambiguous odd -teen duration ("extend thirteen minutes") must NOT cut off early
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "extend thirteen minutes" }),
                router = FakeRouter { _, _ ->
                    System1Prediction(System1Intent.EXTEND_INTERVAL, confidence = 0.95f, secondBestConfidence = 0.01f)
                },
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> true },
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            assertNull(
                "Ambiguous odd -teen duration must NOT endpoint early",
                engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true),
            )
        }

        // 3. EscalateToSystem2 must NOT cut off early (let user finish speaking to System 2)
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "build me a hill workout" }),
                router = FakeRouter { _, _ ->
                    System1Prediction(System1Intent.ESCALATE_SYS2, confidence = 0.98f, secondBestConfidence = 0.01f)
                },
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> true },
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            assertNull(
                "EscalateToSystem2 must NOT endpoint early at 192 ms",
                engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true),
            )
        }

        // 4. EOT classifier returning false blocks early endpoint
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "set speed to four" }),
                router = FakeRouter { _, _ ->
                    System1Prediction(System1Intent.SET_SPEED, confidence = 0.96f, secondBestConfidence = 0.01f)
                },
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> false },
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            assertNull(
                "EOT returning false must NOT endpoint early",
                engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true),
            )
        }

        // 5. Hands-free mode must NEVER endpoint early at 192 ms (keeps 576 ms chatter safety)
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "set speed to four" }),
                router = FakeRouter { _, _ ->
                    System1Prediction(System1Intent.SET_SPEED, confidence = 0.96f, secondBestConfidence = 0.01f)
                },
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> true },
            )
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, handsFreeEnabled = true))
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            assertNull(
                "Hands-free mode must NOT use 192 ms post-wake EOT early endpoint",
                engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, handsFreeEnabled = true),
            )
        }

        // 6. Withdrawn / blanked STT hypothesis must NEVER trigger early EOT or resurrect stale partial
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            var currentPartial = "set speed to four"
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { currentPartial }, finalProvider = { "" }),
                router = FakeRouter { _, _ ->
                    System1Prediction(System1Intent.SET_SPEED, confidence = 0.96f, secondBestConfidence = 0.01f)
                },
                vadSilentFramesProvider = { silentFrames },
                eotClassifier = FakeEotClassifier { _, _ -> true },
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))

            // STT withdraws partial back to blank by silent frame 6 -> early EOT MUST NOT fire!
            currentPartial = ""
            silentFrames = 6
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            assertNull(
                "Withdrawn blank STT partial must NOT trigger early EOT",
                engine.onPcmChunk(pcm, pcm.size, 1_532L, true, false, false, true),
            )

            // Even if partial stayed non-blank until EOT triggered, empty finishUtterance() must NOT resurrect partial!
            currentPartial = "set speed to four"
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            val res = engine.onPcmChunk(pcm, pcm.size, 1_564L, true, false, false, true)
            assertNotNull(res)
            assertEquals(
                "Empty finishUtterance() must escalate empty_transcript instead of executing withdrawn partial",
                System1Decision.EscalateToSystem2("empty_transcript"),
                res!!.decision,
            )
            assertEquals("", res.transcript)
        }
    }

    @Test
    fun `pipeline closes optional spotter and EOT on worker thread and build registers opt-in Theta Gradle task`() {
        val pipeSrc = File("src/main/java/com/precor/treadmill/voice/system1/System1VoicePipeline.kt").readText()
        val finallyBlock = pipeSrc.substringAfter("} finally {").substringBefore("override fun close()")
        assertTrue("Worker finally must close quickControlSpotter", finallyBlock.contains("quickControlSpotter?.close()"))
        assertTrue("Worker finally must close eotClassifier", finallyBlock.contains("eotClassifier?.close()"))
        val closeMethod = pipeSrc.substringAfter("override fun close()")
        assertFalse(
            "close() must never close spotter/EOT on caller thread",
            closeMethod.contains("quickControlSpotter?.close()") || closeMethod.contains("eotClassifier?.close()"),
        )

        val buildGradle = File("build.gradle.kts").readText()
        assertTrue(
            "build.gradle.kts must register opt-in trainVoiceModelsWithTheta Exec task",
            buildGradle.contains("val trainVoiceModelsWithTheta by tasks.registering(Exec::class)"),
        )
        assertTrue(
            "trainVoiceModelsWithTheta must switch between voice-rebuild-all and voice-train-theta on voiceFromScratch",
            buildGradle.contains("voiceFromScratch") &&
                buildGradle.contains("voice-rebuild-all") &&
                buildGradle.contains("voice-train-theta"),
        )
        val preBuildBlock = buildGradle.substringAfter("tasks.named(\"preBuild\")").substringBefore("val trainVoiceModelsWithTheta")
        assertFalse(
            "trainVoiceModelsWithTheta must stay opt-in and NEVER be wired into preBuild",
            preBuildBlock.contains("trainVoiceModelsWithTheta"),
        )
    }

    @Test
    fun `bundled ONNX voice assets and Theta JSON configs parse cleanly with strict schema`() {
        val assetsDir = File("src/main/assets")
        assertTrue("hey_treddy.onnx must exist", File(assetsDir, "hey_treddy.onnx").length() > 10_000)
        assertTrue("quick_controls.onnx must exist", File(assetsDir, "quick_controls.onnx").length() > 10_000)
        assertTrue("system1_router.onnx must exist", File(assetsDir, "system1/system1_router.onnx").length() > 10_000)
        assertTrue("system1_eot.onnx must exist", File(assetsDir, "system1/system1_eot.onnx").length() > 10_000)

        val qcJson = File(assetsDir, "quick_controls_config.json").readText()
        val qcCfg = QuickControlConfig.parseJson(qcJson)
        assertEquals(QuickControlLabel.ORDERED, qcCfg.labels)
        assertTrue("Hands-free RESUME must stay disabled (> 1.0)", qcCfg.handsFree.thresholdFor(QuickControlLabel.RESUME) > 1.0f)

        val eotJson = File(assetsDir, "system1/system1_eot_config.json").readText()
        val eotCfg = System1EotConfig.parseJson(eotJson)
        assertEquals(VadEndpointTracker.FAST_COMPLETE_POST_WAKE_SILENCE_FRAMES, eotCfg.fastPostWakeSilenceFrames)
        assertTrue("EOT completeThreshold must be in [0.5, 1.0]", eotCfg.completeThreshold in 0.5f..1.0f)
    }
}
