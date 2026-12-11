package com.precor.treadmill.voice.system1

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicInteger

class QuickControlAudioSpotterTest {

    private class FakeSpotter(
        override val config: QuickControlConfig = QuickControlConfig(),
        override val isAvailable: Boolean = true,
        private val onChunk: (ByteArray) -> List<QuickControlPrediction> = { emptyList() },
    ) : QuickControlSpotter {
        val resetCount = AtomicInteger(0)
        val receivedChunks = mutableListOf<ByteArray>()

        override fun reset() {
            resetCount.incrementAndGet()
        }

        override fun processPcm16(pcmBytes: ByteArray, length: Int): List<QuickControlPrediction> {
            val copy = pcmBytes.copyOf(minOf(length, pcmBytes.size))
            receivedChunks.add(copy)
            return onChunk(copy)
        }

        override fun close() {}
    }

    private class FakeStt(
        private val partialProvider: () -> String = { "" },
        private val finalProvider: () -> String = { partialProvider() },
    ) : StreamingSttEngine {
        override val isAvailable: Boolean = true
        override fun beginUtterance() {}
        override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = partialProvider()
        override fun finishUtterance(): String = finalProvider()
        override fun reset() {}
        override fun close() {}
    }

    @Test
    fun `QuickControlLabel maps all 9 labels to expected System1Intent and System1ParsedSlot`() {
        assertNull(QuickControlLabel.NONE.toSystem1Action())
        assertEquals(System1Intent.STOP to System1ParsedSlot.None, QuickControlLabel.STOP.toSystem1Action())
        assertEquals(System1Intent.PAUSE to System1ParsedSlot.None, QuickControlLabel.PAUSE.toSystem1Action())
        assertEquals(System1Intent.RESUME to System1ParsedSlot.None, QuickControlLabel.RESUME.toSystem1Action())
        assertEquals(
            System1Intent.SPEED_UP to System1ParsedSlot.SpeedDelta(0.5),
            QuickControlLabel.SPEED_UP.toSystem1Action(),
        )
        assertEquals(
            System1Intent.SPEED_DOWN to System1ParsedSlot.SpeedDelta(-0.5),
            QuickControlLabel.SPEED_DOWN.toSystem1Action(),
        )
        assertEquals(
            System1Intent.INCLINE_UP to System1ParsedSlot.InclineDelta(1.0),
            QuickControlLabel.INCLINE_UP.toSystem1Action(),
        )
        assertEquals(
            System1Intent.INCLINE_DOWN to System1ParsedSlot.InclineDelta(-1.0),
            QuickControlLabel.INCLINE_DOWN.toSystem1Action(),
        )
        assertEquals(
            System1Intent.SKIP_INTERVAL to System1ParsedSlot.None,
            QuickControlLabel.SKIP_INTERVAL.toSystem1Action(),
        )
    }

    @Test
    fun `QuickControlConfig parseJson and logit softmax handle valid configs and non-finite guards`() {
        val json = """
            {
              "labels": ["NONE", "STOP", "PAUSE", "RESUME", "SPEED_UP", "SPEED_DOWN", "INCLINE_UP", "INCLINE_DOWN", "SKIP_INTERVAL"],
              "temperature": 1.25,
              "post_wake": {
                "min_silence_frames": 2,
                "max_speech_ms": 1500,
                "min_margin": 0.14,
                "safety_min_margin": 0.08,
                "per_class": { "STOP": 0.84, "SPEED_UP": 0.89 }
              },
              "hands_free": {
                "min_silence_frames": 3,
                "max_speech_ms": 1300,
                "min_margin": 0.22,
                "safety_min_margin": 0.16,
                "per_class": { "STOP": 0.91, "SPEED_UP": 0.94 }
              }
            }
        """.trimIndent()
        val cfg = QuickControlConfig.parseJson(json)
        assertEquals(9, cfg.labels.size)
        assertEquals(1.25f, cfg.temperature, 1e-5f)
        assertEquals(2, cfg.postWake.minSilenceFrames)
        assertEquals(1_500L, cfg.postWake.maxSpeechMs)
        assertEquals(0.14f, cfg.postWake.minMargin, 1e-5f)
        assertEquals(0.08f, cfg.postWake.safetyMinMargin, 1e-5f)
        assertEquals(0.84f, cfg.postWake.thresholdFor(QuickControlLabel.STOP), 1e-5f)
        assertEquals(0.89f, cfg.postWake.thresholdFor(QuickControlLabel.SPEED_UP), 1e-5f)
        assertEquals(0.08f, cfg.postWake.marginFor(QuickControlLabel.PAUSE), 1e-5f)
        assertEquals(0.14f, cfg.postWake.marginFor(QuickControlLabel.SPEED_UP), 1e-5f)

        assertEquals(3, cfg.handsFree.minSilenceFrames)
        assertEquals(1_300L, cfg.handsFree.maxSpeechMs)
        assertEquals(0.22f, cfg.handsFree.minMargin, 1e-5f)
        assertEquals(0.16f, cfg.handsFree.safetyMinMargin, 1e-5f)
        assertEquals(0.91f, cfg.handsFree.thresholdFor(QuickControlLabel.STOP), 1e-5f)

        // Logit -> calibrated prediction
        val logits = floatArrayOf(-2f, -2f, -2f, -2f, 6.0f, -2f, -2f, -2f, -2f)
        val pred = OnnxQuickControlSpotter.predictionFromLogits(logits, cfg)
        assertNotNull(pred)
        assertEquals(QuickControlLabel.SPEED_UP, pred!!.label)
        assertTrue("Expected high softmax confidence, got ${pred.confidence}", pred.confidence > 0.95f)
        assertTrue("Expected wide margin, got ${pred.margin}", pred.margin > 0.90f)

        // Non-finite logits must fail safe to null
        assertNull(OnnxQuickControlSpotter.predictionFromLogits(floatArrayOf(0f, Float.NaN, 0f, 0f, 0f, 0f, 0f, 0f, 0f), cfg))
        assertNull(OnnxQuickControlSpotter.predictionFromLogits(floatArrayOf(Float.POSITIVE_INFINITY, 0f, 0f, 0f, 0f, 0f, 0f, 0f, 0f), cfg))
        // Wrong logit width (!= 9) must fail safe to null
        assertNull(OnnxQuickControlSpotter.predictionFromLogits(floatArrayOf(0f, 5f, 0f), cfg))
        assertNull(OnnxQuickControlSpotter.predictionFromLogits(FloatArray(10) { 0f }, cfg))

        // Duplicate labels in config must be rejected (never silently map index 0 NONE -> SPEED_UP)
        val duplicateLabelsJson = """
            {
              "labels": ["SPEED_UP", "SPEED_UP", "PAUSE", "RESUME", "SPEED_DOWN", "INCLINE_UP", "INCLINE_DOWN", "SKIP_INTERVAL", "STOP"]
            }
        """.trimIndent()
        var duplicateRejected = false
        try {
            QuickControlConfig.parseJson(duplicateLabelsJson)
        } catch (_: IllegalArgumentException) {
            duplicateRejected = true
        }
        assertTrue("Duplicate labels in quick_controls_config.json must be rejected", duplicateRejected)

        // Unknown extra label in a 10-element labels array must be rejected (no silent index shift)
        val unknownShiftedLabelsJson = """
            {
              "labels": ["BOGUS_EXTRA", "NONE", "STOP", "PAUSE", "RESUME", "SPEED_UP", "SPEED_DOWN", "INCLINE_UP", "INCLINE_DOWN", "SKIP_INTERVAL"]
            }
        """.trimIndent()
        var unknownRejected = false
        try {
            QuickControlConfig.parseJson(unknownShiftedLabelsJson)
        } catch (_: IllegalArgumentException) {
            unknownRejected = true
        }
        assertTrue("Unknown label shifting class indices must be rejected", unknownRejected)

        // Extreme temperature clamps to MIN_TEMPERATURE (0.05f) and per_class validates [0f..1.01f]
        val clampedCfg = QuickControlConfig.parseJson(
            """
            {
              "temperature": 0.000001,
              "hands_free": {
                "per_class": { "RESUME": 1.01, "STOP": -0.5, "PAUSE": 2.5 }
              }
            }
            """.trimIndent(),
        )
        assertEquals(QuickControlConfig.MIN_TEMPERATURE, clampedCfg.temperature, 1e-6f)
        assertEquals(1.01f, clampedCfg.handsFree.thresholdFor(QuickControlLabel.RESUME), 1e-6f)
        assertEquals(
            QuickControlConfig.DEFAULT_HANDS_FREE_THRESHOLDS.thresholdFor(QuickControlLabel.STOP),
            clampedCfg.handsFree.thresholdFor(QuickControlLabel.STOP),
            1e-6f,
        )
        assertEquals(
            QuickControlConfig.DEFAULT_HANDS_FREE_THRESHOLDS.thresholdFor(QuickControlLabel.PAUSE),
            clampedCfg.handsFree.thresholdFor(QuickControlLabel.PAUSE),
            1e-6f,
        )
    }

    @Test
    fun `post-wake quick control fires at 64ms trailing silence with raw PCM and trips StopFence on STOP or PAUSE`() {
        val vadQueue = ArrayDeque<List<VadEvent>>()
        var silentFrames = 0
        var stopTripped = 0
        var spotterPred: List<QuickControlPrediction> = emptyList()
        val spotter = FakeSpotter(onChunk = { spotterPred })
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "" }, finalProvider = { "" }),
            router = null,
            onImmediateStopDetected = { stopTripped++ },
            vadSilentFramesProvider = { silentFrames },
            quickControlSpotter = spotter,
        )

        val rawPreRoll = byteArrayOf(11, 22, 33, 44)
        val filteredPreRoll = byteArrayOf(1, 2, 3, 4)
        engine.beginPostWakeCapture(
            nowMs = 1_000L,
            preRollChunks = listOf(filteredPreRoll),
            rawPreRollChunks = listOf(rawPreRoll),
        )

        // Speech onset after earcon blank window (t = 1_300): spotter resets and receives raw pre-roll + raw chunk
        val rawChunk1 = byteArrayOf(55, 66, 77, 88)
        val filteredChunk1 = byteArrayOf(5, 6, 7, 8)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.PAUSE, confidence = 0.94f, secondBestConfidence = 0.03f))
        assertNull(
            engine.onPcmChunk(
                pcmBytes = filteredChunk1,
                length = filteredChunk1.size,
                nowMs = 1_300L,
                workoutActive = true,
                programPaused = false,
                hadRecentTreddyTurn = false,
                handsFreeEnabled = true,
                rawPcmBytes = rawChunk1,
                rawLength = rawChunk1.size,
            ),
        )
        assertTrue("Spotter must receive raw onset pre-roll chunk", spotter.receivedChunks.any { it.contentEquals(rawPreRoll) })
        assertTrue("Spotter must receive raw speech chunk (not filtered)", spotter.receivedChunks.any { it.contentEquals(rawChunk1) })
        assertFalse("Spotter must NOT receive filtered chunk", spotter.receivedChunks.any { it.contentEquals(filteredChunk1) })

        // At +160 ms with only 1 silent frame (< 2 post-wake min_silence_frames) -> must wait
        silentFrames = 1
        spotterPred = emptyList()
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(
            engine.onPcmChunk(
                pcmBytes = filteredChunk1,
                length = filteredChunk1.size,
                nowMs = 1_460L,
                workoutActive = true,
                programPaused = false,
                hadRecentTreddyTurn = false,
                handsFreeEnabled = true,
                rawPcmBytes = rawChunk1,
                rawLength = rawChunk1.size,
            ),
        )

        // At +192 ms with 2 silent frames (64 ms) -> fires PAUSE immediately and trips StopFence!
        silentFrames = 2
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        val res = engine.onPcmChunk(
            pcmBytes = filteredChunk1,
            length = filteredChunk1.size,
            nowMs = 1_492L,
            workoutActive = true,
            programPaused = false,
            hadRecentTreddyTurn = false,
            handsFreeEnabled = true,
            rawPcmBytes = rawChunk1,
            rawLength = rawChunk1.size,
        )
        assertNotNull(res)
        assertEquals(
            System1Decision.ExecuteLocal(System1Intent.PAUSE, System1ParsedSlot.None, 0.94f),
            res!!.decision,
        )
        assertEquals("Empty STT must fall back to lowercase label name", "pause", res.transcript)
        assertEquals(64L, res.vadEndMs)
        assertEquals("PAUSE quick control must call onImmediateStopDetected()", 1, stopTripped)
    }

    @Test
    fun `hands-free mode requires 3 silent frames, blocks RESUME, and emergencyStopOnly never runs spotter`() {
        val vadQueue = ArrayDeque<List<VadEvent>>()
        var silentFrames = 0
        var spotterPred: List<QuickControlPrediction> = emptyList()
        val spotter = FakeSpotter(onChunk = { spotterPred })
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "" }),
            router = null,
            vadSilentFramesProvider = { silentFrames },
            quickControlSpotter = spotter,
        )

        val pcm = ByteArray(64)

        // 1. Hands-free SPEED_UP: 2 silent frames is NOT enough; 3 silent frames (96 ms) fires!
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.97f, secondBestConfidence = 0.01f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_000L, true, false, false, handsFreeEnabled = true))

        silentFrames = 2
        spotterPred = emptyList()
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(
            "Hands-free must wait for 3 silent frames (96 ms)",
            engine.onPcmChunk(pcm, pcm.size, 1_180L, true, false, false, handsFreeEnabled = true),
        )

        silentFrames = 3
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        val hfSpeed = engine.onPcmChunk(pcm, pcm.size, 1_212L, true, false, false, handsFreeEnabled = true)
        assertNotNull(hfSpeed)
        assertEquals(
            System1Decision.ExecuteLocal(System1Intent.SPEED_UP, System1ParsedSlot.SpeedDelta(0.5), 0.97f),
            hfSpeed!!.decision,
        )
        assertEquals(96L, hfSpeed.vadEndMs)

        // 2. Hands-free RESUME must NEVER fire even with 0.999 confidence and 3 silent frames
        silentFrames = 0
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.RESUME, confidence = 0.999f, secondBestConfidence = 0.0f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 2_000L, true, true, false, handsFreeEnabled = true))
        silentFrames = 3
        spotterPred = emptyList()
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(
            "Hands-free must NEVER allow RESUME without wake word or active Live session",
            engine.onPcmChunk(pcm, pcm.size, 2_200L, true, true, false, handsFreeEnabled = true),
        )
        engine.reset()

        // 3. emergencyStopOnly (beltMoving=true, handsFreeEnabled=false, not post-wake, not activeLive) must NOT feed spotter
        val chunksBefore = spotter.receivedChunks.size
        silentFrames = 0
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.STOP, confidence = 0.999f, secondBestConfidence = 0.0f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 3_000L, false, false, false, handsFreeEnabled = false, beltMoving = true))
        silentFrames = 4
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 3_200L, false, false, false, handsFreeEnabled = false, beltMoving = true))
        assertEquals("emergencyStopOnly must never invoke quickControlSpotter", chunksBefore, spotter.receivedChunks.size)
    }

    @Test
    fun `partial-STT safety vetoes block negated, question, dismiss, media chatter, and explicit numeric commands`() {
        val vetoedPartials = listOf(
            "don't stop",
            "never pause the treadmill",
            "do I need to go faster",
            "should I slow down",
            "can I go faster",
            "hey treddy can I speed up",
            "may I pause",
            "is this too fast",
            "are we going faster",
            "what is my speed",
            "how fast am I going",
            "where is the emergency stop button",
            "stop listening",
            "never mind",
            "stop the music",
            "pause the video",
            "pause the podcast",
            "stop the tv",
            "pause netflix",
            "pause spotify",
            "skip the episode",
            "stop talking",
            "speed up by two",
            "faster to 6.5",
            "incline up three",
        )
        for (partial in vetoedPartials) {
            assertTrue("Partial '$partial' MUST veto quick-control spotter", System1UtteranceEngine.isQuickControlVetoedByPartial(partial))
        }

        val allowedPartials = listOf(
            "",
            "stop",
            "pause",
            "can you stop",
            "can you pause",
            "faster",
            "speed up",
            "slow down",
            "incline up",
            "skip interval",
        )
        for (partial in allowedPartials) {
            assertFalse("Partial '$partial' must NOT veto quick-control spotter", System1UtteranceEngine.isQuickControlVetoedByPartial(partial))
        }

        // End-to-end veto check in engine: high-confidence SPEED_UP with partial "speed up by two" must NOT fire +0.5
        val vadQueue = ArrayDeque<List<VadEvent>>()
        var silentFrames = 0
        val spotter = FakeSpotter(
            onChunk = { listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.99f, secondBestConfidence = 0.0f)) },
        )
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "speed up by two" }),
            router = null,
            vadSilentFramesProvider = { silentFrames },
            quickControlSpotter = spotter,
        )
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        val pcm = ByteArray(64)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
        silentFrames = 2
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(
            "Numeric partial must veto default +0.5 quick control so SlotParser handles explicit delta",
            engine.onPcmChunk(pcm, pcm.size, 1_500L, true, false, false, true),
        )
    }

    @Test
    fun `quick control enforces min speech 160ms, max speech window, and 240ms staleness replacement`() {
        val vadQueue = ArrayDeque<List<VadEvent>>()
        var silentFrames = 0
        var spotterPred: List<QuickControlPrediction> = emptyList()
        val spotter = FakeSpotter(onChunk = { spotterPred })
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "faster" }),
            router = null,
            vadSilentFramesProvider = { silentFrames },
            quickControlSpotter = spotter,
        )
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        val pcm = ByteArray(64)

        // Start at t=1_300 with high-conf SPEED_UP
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.98f, secondBestConfidence = 0.01f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))

        // Too short (159 ms < 160 ms) even with 2 silent frames -> rejected
        silentFrames = 2
        spotterPred = emptyList()
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_459L, true, false, false, true))

        // Prediction older than 240 ms (1_541 - 1_300 = 241 ms) -> rejected (stale)
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_541L, true, false, false, true))

        // Fresh same-label prediction (lower conf 0.93f replaces stale 0.98f > 240 ms) -> fires cleanly!
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.93f, secondBestConfidence = 0.02f))
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        val res = engine.onPcmChunk(pcm, pcm.size, 1_600L, true, false, false, true)
        assertNotNull(res)
        assertEquals(
            System1Decision.ExecuteLocal(System1Intent.SPEED_UP, System1ParsedSlot.SpeedDelta(0.5), 0.93f),
            res!!.decision,
        )
    }

    @Test
    fun `final STT re-veto blocks contradicted or numeric utterances and routes through normal System 1 path`() {
        val pcm = ByteArray(64)

        // 1. Blank partial at 64ms, final STT decodes "don't speed up" -> MUST NOT execute SPEED_UP!
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val spotter = FakeSpotter(
                onChunk = { listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.98f, secondBestConfidence = 0.01f)) },
            )
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "" }, finalProvider = { "don't speed up" }),
                router = null,
                vadSilentFramesProvider = { silentFrames },
                quickControlSpotter = spotter,
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 2
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            val res = engine.onPcmChunk(pcm, pcm.size, 1_500L, true, false, false, true)
            assertNotNull(res)
            assertEquals(System1Decision.EscalateToSystem2("negated_command"), res!!.decision)
            assertEquals("don't speed up", res.transcript)
        }

        // 2. Blank partial at 64ms, final STT decodes "speed up 2" -> MUST NOT fire +0.5; routes through normal router with +2.0!
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            val spotter = FakeSpotter(
                onChunk = { listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.98f, secondBestConfidence = 0.01f)) },
            )
            val fakeRouter = object : System1IntentClassifier {
                override val isAvailable: Boolean = true
                override val config: System1VocabConfig = System1VocabConfig(
                    vocab = mapOf("<PAD>" to 0, "<UNK>" to 1),
                    labels = System1Intent.ORDERED,
                )
                override fun classify(transcript: String, context: System1Context): System1Prediction =
                    System1Prediction(System1Intent.SPEED_UP, confidence = 0.96f, secondBestConfidence = 0.01f)
                override fun close() {}
            }
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "" }, finalProvider = { "speed up 2" }),
                router = fakeRouter,
                vadSilentFramesProvider = { silentFrames },
                quickControlSpotter = spotter,
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            silentFrames = 2
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            val res = engine.onPcmChunk(pcm, pcm.size, 1_500L, true, false, false, true)
            assertNotNull(res)
            assertEquals(
                "Final-STT re-veto must preserve explicit +2.0 slot via normal System 1 path",
                System1Decision.ExecuteLocal(System1Intent.SPEED_UP, System1ParsedSlot.SpeedDelta(2.0), 0.96f),
                res!!.decision,
            )
        }

        // 3. Blank partial at 64ms + SPEED_UP spotter prediction, final STT decodes "emergency stop" -> MUST execute STOP, never SPEED_UP!
        run {
            val vadQueue = ArrayDeque<List<VadEvent>>()
            var silentFrames = 0
            var stopTripped = 0
            var finalText = ""
            val spotter = FakeSpotter(
                onChunk = { listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.98f, secondBestConfidence = 0.01f)) },
            )
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = FakeStt(partialProvider = { "" }, finalProvider = { finalText }),
                router = null,
                onImmediateStopDetected = { stopTripped++ },
                vadSilentFramesProvider = { silentFrames },
                quickControlSpotter = spotter,
            )
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
            finalText = "emergency stop"
            silentFrames = 2
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            val res = engine.onPcmChunk(pcm, pcm.size, 1_500L, true, false, false, true)
            assertNotNull(res)
            assertEquals(
                "Emergency stop in final STT must override non-STOP quick-control prediction",
                System1Decision.ExecuteLocal(System1Intent.STOP, System1ParsedSlot.None, 1.0f),
                res!!.decision,
            )
            assertEquals("Emergency stop override must trip StopFence", 1, stopTripped)
        }
    }

    @Test
    fun `conflicting newer quick-control label marks utterance ambiguous even after stale low-conf overwrite`() {
        val vadQueue = ArrayDeque<List<VadEvent>>()
        var silentFrames = 0
        var spotterPred: List<QuickControlPrediction> = emptyList()
        val spotter = FakeSpotter(onChunk = { spotterPred })
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable: Boolean = true
            override val config: System1VocabConfig = System1VocabConfig(
                vocab = mapOf("<PAD>" to 0, "<UNK>" to 1),
                labels = System1Intent.ORDERED,
            )
            override fun classify(transcript: String, context: System1Context): System1Prediction =
                System1Prediction(System1Intent.SPEED_DOWN, confidence = 0.95f, secondBestConfidence = 0.01f)
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "" }, finalProvider = { "slow down" }),
            router = fakeRouter,
            vadSilentFramesProvider = { silentFrames },
            quickControlSpotter = spotter,
        )
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        val pcm = ByteArray(64)

        // 1. Hop 1 predicts SPEED_UP (0.99); Hop 2 (128 ms later) contradicts with SPEED_DOWN (0.98)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.99f, secondBestConfidence = 0.0f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))

        silentFrames = 2
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.SPEED_DOWN, confidence = 0.98f, secondBestConfidence = 0.01f))
        assertNull(
            "Contradicted quick-control utterance MUST abstain instead of executing older SPEED_UP",
            engine.onPcmChunk(pcm, pcm.size, 1_480L, true, false, false, true),
        )

        // Normal SPEECH_END resolves cleanly via STT + router to SPEED_DOWN
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        spotterPred = emptyList()
        val res = engine.onPcmChunk(pcm, pcm.size, 1_650L, true, false, false, true)
        assertNotNull(res)
        assertEquals(
            System1Decision.ExecuteLocal(System1Intent.SPEED_DOWN, System1ParsedSlot.SpeedDelta(-0.5), 0.95f),
            res!!.decision,
        )

        // 2. Stale low-conf overwrite cannot bypass same-utterance conflict:
        //    STOP @ 0.98 -> >240ms later STOP @ 0.40 -> next hop SPEED_UP @ 0.98 MUST still abstain!
        engine.beginPostWakeCapture(nowMs = 3_000L, preRollChunks = emptyList())
        silentFrames = 0
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.STOP, confidence = 0.98f, secondBestConfidence = 0.01f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 3_300L, true, false, false, true))

        // >240ms later: low-conf STOP @ 0.40 overwrites latestQuickSpotterPred (isStale=true)
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.STOP, confidence = 0.40f, secondBestConfidence = 0.20f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 3_600L, true, false, false, true))

        // Next hop: high-conf SPEED_UP @ 0.98 with 2 silent frames MUST STILL abstain!
        silentFrames = 2
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.98f, secondBestConfidence = 0.01f))
        assertNull(
            "SPEED_UP after earlier significant STOP (even after stale low-conf overwrite) MUST abstain",
            engine.onPcmChunk(pcm, pcm.size, 3_680L, true, false, false, true),
        )
    }

    @Test
    fun `activeLiveListening uses post_wake mode for STOP or PAUSE and defers non-safety controls to Live`() {
        val vadQueue = ArrayDeque<List<VadEvent>>()
        var silentFrames = 0
        var spotterPred: List<QuickControlPrediction> = emptyList()
        val spotter = FakeSpotter(onChunk = { spotterPred })
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "" }),
            router = null,
            vadSilentFramesProvider = { silentFrames },
            quickControlSpotter = spotter,
        )
        val pcm = ByteArray(64)

        // STOP in liveFastActive uses post_wake min_silence_frames=2 and post_wake threshold (0.88f)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.STOP, confidence = 0.89f, secondBestConfidence = 0.05f))
        assertNull(engine.onPcmChunk(pcm, pcm.size, 1_000L, true, false, true, false, activeLiveListening = true))
        silentFrames = 2
        spotterPred = emptyList()
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        val stopRes = engine.onPcmChunk(pcm, pcm.size, 1_200L, true, false, true, false, activeLiveListening = true)
        assertNotNull("liveFastActive STOP must use post_wake thresholds & 2-frame silence", stopRes)
        assertEquals(System1Intent.STOP, (stopRes!!.decision as System1Decision.ExecuteLocal).intent)

        // Non-safety quick controls (SPEED_UP / RESUME) must defer to the open Gemini Live session
        // so Treddy stays in her real voice and does not close the active conversation.
        val customConfig = QuickControlConfig(
            handsFree = QuickControlConfig.DEFAULT_HANDS_FREE_THRESHOLDS.copy(
                perClass = QuickControlConfig.DEFAULT_HANDS_FREE_THRESHOLDS.perClass + (QuickControlLabel.RESUME to 0.92f),
            ),
        )
        val resumeSpotter = FakeSpotter(config = customConfig, onChunk = { spotterPred })
        val resumeEngine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = FakeStt(partialProvider = { "" }),
            router = null,
            vadSilentFramesProvider = { silentFrames },
            quickControlSpotter = resumeSpotter,
        )
        silentFrames = 0
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.SPEED_UP, confidence = 0.99f, secondBestConfidence = 0.005f))
        assertNull(resumeEngine.onPcmChunk(pcm, pcm.size, 2_000L, true, false, true, false, activeLiveListening = true))
        silentFrames = 3
        spotterPred = emptyList()
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        val speedRes = resumeEngine.onPcmChunk(pcm, pcm.size, 2_200L, true, false, true, false, activeLiveListening = true)
        assertNull("liveFastActive must NOT preempt active Gemini Live on SPEED_UP", speedRes)

        silentFrames = 0
        resumeEngine.reset()
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        spotterPred = listOf(QuickControlPrediction(QuickControlLabel.RESUME, confidence = 0.95f, secondBestConfidence = 0.01f))
        assertNull(resumeEngine.onPcmChunk(pcm, pcm.size, 3_000L, true, true, true, false, activeLiveListening = true))
        silentFrames = 3
        spotterPred = emptyList()
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        val resumeRes = resumeEngine.onPcmChunk(pcm, pcm.size, 3_200L, true, true, true, false, activeLiveListening = true)
        assertNull("liveFastActive must NOT preempt active Gemini Live on RESUME", resumeRes)
    }
}
