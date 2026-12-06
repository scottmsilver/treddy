package com.precor.treadmill.voice.system1

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.voice.PreRollAudioBuffer
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.io.path.createTempDirectory
import kotlin.math.abs

class System1RouterTest {

    @Test
    fun tokenizerMatchesAll12CanonicalPythonTestVectorsBitForBit() {
        // Exact 12 tokenizer_test_vectors from #257 system1_vocab.json
        val vocab = mapOf(
            "<PAD>" to 0, "<UNK>" to 1, "the" to 2, "you" to 5, "to" to 7, "speed" to 12,
            "incline" to 14, "can" to 15, "stop" to 18, "is" to 19, "up" to 21, "point" to 25,
            "five" to 26, "mph" to 28, "my" to 38, "pause" to 39, "workout" to 40, "in" to 43,
            "set" to 44, "minute" to 47, "miles" to 57, "hour" to 62, "running" to 65, "three" to 68,
            "per" to 71, "bump" to 73, "what's" to 96, "hill" to 109, "climb" to 116, "i'm" to 117,
            "don't" to 155, "4.5" to 176, "twenty" to 240, "movie" to 289, "believing" to 446,
            "said" to 609, "6.2" to 799, "55" to 922, "3.25" to 1122, "word" to 1281, "late" to 1428,
        )
        val config = System1VocabConfig(vocab = vocab, labels = System1Intent.ORDERED)

        fun pad32(vararg ids: Long): LongArray = LongArray(32) { i -> if (i < ids.size) ids[i] else 0L }

        val vectors = listOf(
            Triple("Set speed to 4.5 mph!", listOf("set", "speed", "to", "4.5", "mph"), pad32(44, 12, 7, 176, 28)),
            Triple("What's my incline?", listOf("what's", "my", "incline"), pad32(96, 38, 14)),
            Triple("Don't stop believing...", listOf("don't", "stop", "believing"), pad32(155, 18, 446)),
            Triple("Can you bump the speed up to 6.2?", listOf("can", "you", "bump", "the", "speed", "up", "to", "6.2"), pad32(15, 5, 73, 2, 12, 21, 7, 799)),
            Triple("In climb three point five.", listOf("in", "climb", "three", "point", "five"), pad32(43, 116, 68, 25, 26)),
            Triple("I\u2019m running late, pause the movie!", listOf("i'm", "running", "late", "pause", "the", "movie"), pad32(117, 65, 1428, 39, 2, 289)),
            Triple("twenty-five minute hill workout", listOf("twenty", "five", "minute", "hill", "workout"), pad32(240, 26, 47, 109, 40)),
            Triple("   'STOP'  ", listOf("stop"), pad32(18)),
            Triple("", emptyList(), pad32()),
            Triple("dr. smith said 55% is 3.25 miles per hour", listOf("dr", "smith", "said", "55", "is", "3.25", "miles", "per", "hour"), pad32(1, 1, 609, 922, 19, 1122, 57, 71, 62)),
            Triple(List(40) { "word" }.joinToString(" "), List(40) { "word" }, LongArray(32) { 1281L }),
            Triple("xyzzy_unseen_token 4.5", listOf("xyzzy", "unseen", "token", "4.5"), pad32(1, 1, 1, 176)),
        )

        for ((text, expectedTokens, expectedIds) in vectors) {
            assertEquals("Tokens mismatch for: $text", expectedTokens, System1Tokenizer.tokenize(text))
            assertArrayEquals("Token IDs mismatch for: $text", expectedIds, System1Tokenizer.encode(text, config))
        }
    }

    @Test
    fun parsesSystem1VocabJsonWithTemperatureAndPerClassAsymmetricMargins() {
        val sampleJson = """
            {
              "labels": ["IGNORE","SET_SPEED","SPEED_UP","SPEED_DOWN","SET_INCLINE","INCLINE_UP","INCLINE_DOWN","PAUSE","RESUME","STOP","SKIP_INTERVAL","PREV_INTERVAL","EXTEND_INTERVAL","STATUS_QUERY","ESCALATE_SYS2"],
              "tokenizer": {"max_len": 32, "pad_id": 0, "unk_id": 1},
              "thresholds": {
                "temperature": 1.09,
                "hands_free_workout": {
                  "default_fallback": "IGNORE",
                  "min_margin": 0.12,
                  "safety_min_margin": 0.04,
                  "per_class": {"STOP": 0.45, "SET_SPEED": 0.67}
                },
                "post_wake_word": {
                  "default_fallback": "ESCALATE_SYS2",
                  "min_margin": 0.08,
                  "safety_min_margin": 0.03,
                  "per_class": {"STOP": 0.45, "SET_SPEED": 0.65}
                }
              },
              "vocab": {"<PAD>": 0, "<UNK>": 1, "stop": 18, "4.5": 176}
            }
        """.trimIndent()

        val cfg = System1VocabConfig.parseJson(sampleJson)
        assertEquals(32, cfg.maxLen)
        assertEquals(1.09f, cfg.temperature, 1e-5f)
        assertEquals(System1Intent.IGNORE, cfg.handsFreeThresholds.defaultFallback)
        assertEquals(0.45f, cfg.handsFreeThresholds.thresholdFor(System1Intent.STOP), 1e-5f)
        assertEquals(0.04f, cfg.handsFreeThresholds.marginFor(System1Intent.STOP), 1e-5f)
        assertEquals(0.12f, cfg.handsFreeThresholds.marginFor(System1Intent.SET_SPEED), 1e-5f)
        assertEquals(System1Intent.ESCALATE_SYS2, cfg.postWakeThresholds.defaultFallback)
        assertEquals(0.03f, cfg.postWakeThresholds.marginFor(System1Intent.PAUSE), 1e-5f)
        assertEquals(0.08f, cfg.postWakeThresholds.marginFor(System1Intent.SET_SPEED), 1e-5f)

        val probs = System1Router.softmax(floatArrayOf(2.0f, 1.0f, 0.0f), cfg.temperature)
        assertEquals(1.0f, probs.sum(), 1e-5f)
        assertTrue(probs[0] > probs[1] && probs[1] > probs[2])
    }

    @Test
    fun slotParserHandlesDecimalsFractionsHomophonesDurationsAndStrictSafetyBounds() {
        // Spoken decimals & STT homophones
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Speed(4.5)), System1SlotParser.parse(System1Intent.SET_SPEED, "set speed to four point five"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Speed(4.5)), System1SlotParser.parse(System1Intent.SET_SPEED, "for point five mph"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Speed(3.0)), System1SlotParser.parse(System1Intent.SET_SPEED, "tree mph"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Speed(2.5)), System1SlotParser.parse(System1Intent.SET_SPEED, "to point five"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Speed(3.5)), System1SlotParser.parse(System1Intent.SET_SPEED, "three and a half"))

        // Incline homophones, snapping to 0.5%, flat, and relative deltas
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Incline(3.0)), System1SlotParser.parse(System1Intent.SET_INCLINE, "in climb three"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Incline(4.5)), System1SlotParser.parse(System1Intent.SET_INCLINE, "incline 4.3"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.Incline(0.0)), System1SlotParser.parse(System1Intent.SET_INCLINE, "make it flat"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.InclineDelta(-1.0)), System1SlotParser.parse(System1Intent.INCLINE_DOWN, "flatter"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.SpeedDelta(0.5)), System1SlotParser.parse(System1Intent.SPEED_UP, "bump it up"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.SpeedDelta(-1.0)), System1SlotParser.parse(System1Intent.SPEED_DOWN, "slow down by 1"))

        // Durations
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.ExtendSeconds(120)), System1SlotParser.parse(System1Intent.EXTEND_INTERVAL, "add two minutes"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.ExtendSeconds(30)), System1SlotParser.parse(System1Intent.EXTEND_INTERVAL, "extend thirty seconds"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.ExtendSeconds(90)), System1SlotParser.parse(System1Intent.EXTEND_INTERVAL, "add a minute and a half"))
        assertEquals(System1SlotResult.Valid(System1ParsedSlot.ExtendSeconds(-120)), System1SlotParser.parse(System1Intent.EXTEND_INTERVAL, "cut two minutes"))

        // Strict safety bounds — refuse out of range rather than silently clamping
        assertTrue(System1SlotParser.parse(System1Intent.SET_SPEED, "set speed to 15 mph") is System1SlotResult.OutOfSafeRange)
        assertTrue(System1SlotParser.parse(System1Intent.SET_SPEED, "set speed to minus 2") is System1SlotResult.OutOfSafeRange)
        assertTrue(System1SlotParser.parse(System1Intent.SET_INCLINE, "incline 20 percent") is System1SlotResult.OutOfSafeRange)
        assertEquals(System1SlotResult.MissingRequiredSlot, System1SlotParser.parse(System1Intent.SET_SPEED, "change the speed please"))
    }

    @Test
    fun decisionEngineEnforcesFailClosedWorkoutModeAndFailOpenPostWakeModeWithDismissPhrases() {
        val activeHandsFree = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = false, hadRecentTreddyTurn = false)
        val idleHandsFree = System1Context(isWorkoutActive = false, isPaused = false, postWakeWord = false, hadRecentTreddyTurn = false)
        val postWake = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = true, hadRecentTreddyTurn = false)

        // 1. Hands-free mode is strictly inactive in Lobby/idle
        assertTrue(
            System1DecisionEngine.decide("stop", System1Prediction(System1Intent.STOP, 0.99f, 0.001f), idleHandsFree)
                is System1Decision.Ignore,
        )

        // 2. Hands-free active workout: STOP high-recall passes (0.48 >= 0.45, margin 0.06 >= 0.04)
        val hfStop = System1DecisionEngine.decide("stop", System1Prediction(System1Intent.STOP, 0.48f, 0.42f), activeHandsFree)
        assertTrue("Expected ExecuteLocal(STOP), got $hfStop", hfStop is System1Decision.ExecuteLocal && hfStop.intent == System1Intent.STOP)

        // 3. Hands-free active workout: low-margin SET_SPEED fails closed to Ignore (margin 0.07 < 0.12)
        assertTrue(
            System1DecisionEngine.decide("speed 5", System1Prediction(System1Intent.SET_SPEED, 0.72f, 0.65f), activeHandsFree)
                is System1Decision.Ignore,
        )
        // Hands-free missing slot fails closed to Ignore
        assertTrue(
            System1DecisionEngine.decide("speed", System1Prediction(System1Intent.SET_SPEED, 0.95f, 0.01f), activeHandsFree)
                is System1Decision.Ignore,
        )
        // Hands-free null router fails closed to Ignore
        assertTrue(
            System1DecisionEngine.decide("speed 5", null, activeHandsFree) is System1Decision.Ignore,
        )

        // 4. Post-wake dismiss phrases immediately dismiss session without waking Gemini
        for (phrase in listOf("Can you stop listening to me?", "never mind", "go to sleep", "forget it")) {
            assertEquals(
                "Dismiss phrase '$phrase' must return DismissSession",
                System1Decision.DismissSession,
                System1DecisionEngine.decide(phrase, System1Prediction(System1Intent.ESCALATE_SYS2, 0.95f, 0.01f), postWake),
            )
        }

        // 5. Post-wake high-confidence direct command executes locally (< 250ms, no Gemini)
        val pwSpeed = System1DecisionEngine.decide(
            "set speed to four point five",
            System1Prediction(System1Intent.SET_SPEED, 0.91f, 0.03f),
            postWake,
        )
        assertTrue(pwSpeed is System1Decision.ExecuteLocal && pwSpeed.slot == System1ParsedSlot.Speed(4.5))

        // 6. Post-wake out-of-range speed refuses locally instead of escalating unsafe belt value
        assertTrue(
            System1DecisionEngine.decide("set speed to 25", System1Prediction(System1Intent.SET_SPEED, 0.95f, 0.01f), postWake)
                is System1Decision.RefuseUnsafe,
        )

        // 7. Post-wake low confidence / missing slot / ESCALATE_SYS2 / null router all fail open to System 2
        assertTrue(System1DecisionEngine.decide("set speed to 5", System1Prediction(System1Intent.SET_SPEED, 0.55f, 0.30f), postWake) is System1Decision.EscalateToSystem2)
        assertTrue(System1DecisionEngine.decide("change speed", System1Prediction(System1Intent.SET_SPEED, 0.92f, 0.02f), postWake) is System1Decision.EscalateToSystem2)
        assertTrue(System1DecisionEngine.decide("build me a 25 minute hill workout", System1Prediction(System1Intent.ESCALATE_SYS2, 0.90f, 0.02f), postWake) is System1Decision.EscalateToSystem2)
        assertTrue(System1DecisionEngine.decide("build me a workout", null, postWake) is System1Decision.EscalateToSystem2)
    }

    @Test
    fun sileroVadFramerAndUtteranceEngineGateSttOnSpeechAndPreserveFullUtteranceForEscalation() {
        // Verify SileroVadFramePipeline produces exact 576-sample windows with 64-sample overlap
        val seenWindows = mutableListOf<FloatArray>()
        val framer = SileroVadFramePipeline { win ->
            assertEquals(SileroVadFramePipeline.INPUT_SAMPLES, win.size)
            seenWindows += win.copyOf()
            0.1f
        }
        val samples2048 = ShortArray(2048) { (it % 1000).toShort() }
        val pcm2048 = ByteArray(4096).also { out ->
            val bb = ByteBuffer.wrap(out).order(ByteOrder.LITTLE_ENDIAN)
            for (s in samples2048) bb.putShort(s)
        }
        val probs = framer.processPcm16(pcm2048)
        assertEquals("2048 samples = 4 x 512-sample Silero VAD frames", 4, probs.size)
        for (i in 0 until 64) assertEquals(0f, seenWindows[0][i], 1e-6f)
        for (i in 0 until 64) {
            assertEquals(seenWindows[0][512 + i], seenWindows[1][i], 1e-6f)
        }

        // End-to-end System1UtteranceEngine: STT runs ONLY during VAD speech, escalates with FULL PCM
        var vadQueue = ArrayDeque<List<VadEvent>>()
        var sttAcceptCount = 0
        var sttText = "build me a 20 minute hill workout"
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String {
                sttAcceptCount++
                return sttText
            }
            override fun finishUtterance(): String = sttText
            override fun reset() {}
            override fun close() {}
        }
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable = true
            override val config = System1VocabConfig(vocab = emptyMap(), labels = System1Intent.ORDERED)
            override fun classify(transcript: String, context: System1Context) =
                System1Prediction(System1Intent.ESCALATE_SYS2, 0.94f, 0.02f)
            override fun close() {}
        }

        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirstOrNull() ?: listOf(VadEvent.SILENCE) },
            vadReset = {},
            stt = fakeStt,
            router = fakeRouter,
        )

        // Hands-free silence: STT must do ZERO work!
        val chunk = ByteArray(16) { 1 }
        repeat(5) {
            vadQueue.addLast(listOf(VadEvent.SILENCE))
            val r = engine.onPcmChunk(chunk, chunk.size, nowMs = 1000L + it * 128L, workoutActive = true, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true)
            assertEquals(null, r)
        }
        assertEquals("STT must never run during VAD silence", 0, sttAcceptCount)

        // Post-wake escalation preserves pre-roll + speech chunks for System 2
        val preRoll = listOf(byteArrayOf(10, 11), byteArrayOf(12, 13))
        engine.beginPostWakeCapture(nowMs = 2_000L, preRollChunks = preRoll)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertEquals(null, engine.onPcmChunk(byteArrayOf(20, 21), 2, 2_128L, true, false, false, true))
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertEquals(null, engine.onPcmChunk(byteArrayOf(22, 23), 2, 2_256L, true, false, false, true))
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val escalated = engine.onPcmChunk(byteArrayOf(24, 25), 2, 2_384L, true, false, false, true)
        assertTrue("Expected EscalateToSystem2, got $escalated", escalated?.decision is System1Decision.EscalateToSystem2)
        assertEquals("Full utterance must include 2 pre-roll + 3 speech chunks", 5, escalated!!.utterancePcmChunks.size)
        assertTrue("STT ran during active speech", sttAcceptCount > 0)

        // Post-wake silence timeout cleanly escalates to System 2
        engine.beginPostWakeCapture(nowMs = 5_000L, preRollChunks = preRoll)
        vadQueue.addLast(listOf(VadEvent.SILENCE))
        val timedOut = engine.onPcmChunk(byteArrayOf(30, 31), 2, 5_000L + System1UtteranceEngine.POST_WAKE_NO_SPEECH_TIMEOUT_MS, true, false, false, true)
        assertTrue("Post-wake silence timeout must escalate cleanly to System 2", timedOut?.decision is System1Decision.EscalateToSystem2)
    }

    @Test
    fun preferencesUiCopyLicensesAndLifecycleGuardsStayClean() = runBlocking {
        // 1. ServerPreferences persists hands_free_workout_commands (default true)
        val dir = createTempDirectory("sys1_pref_test").toFile()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val ds = PreferenceDataStoreFactory.create(scope = scope, produceFile = { File(dir, "prefs.preferences_pb") })
            val prefs = ServerPreferences(ds)
            assertTrue("handsFreeWorkoutCommands must default to true", prefs.handsFreeWorkoutCommands.first())
            prefs.setHandsFreeWorkoutCommands(false)
            assertFalse(prefs.handsFreeWorkoutCommands.first())
            prefs.setHandsFreeWorkoutCommands(true)
            assertTrue(prefs.handsFreeWorkoutCommands.first())
        } finally {
            scope.cancel()
            dir.deleteRecursively()
        }

        // 2. SettingsSheet exposes clean human-centered toggle with ZERO internal model/codename leaks
        val settings = File("src/main/java/com/precor/treadmill/ui/components/SettingsSheet.kt").readText()
        assertTrue("SettingsSheet must expose Hands-Free Workout Commands toggle", settings.contains("Hands-Free Workout Commands"))
        val lowerSettings = settings.lowercase()
        for (forbidden in listOf("system1", "system 1", "silero", "sherpa", "zipformer", "onnx", "openwakeword")) {
            assertFalse("SettingsSheet must not leak internal term '$forbidden'", lowerSettings.contains(forbidden))
        }

        // 3. Permissive VAD & STT licenses exist and zero files overlap @sys1-trainer's assets/system1/
        assertTrue("Silero VAD ONNX must be bundled", File("src/main/assets/vad/silero_vad.onnx").isFile)
        assertTrue("Silero VAD MIT license must be bundled", File("src/main/assets/vad/SILERO-VAD-LICENSE").isFile)
        assertTrue("Sherpa-ONNX Apache-2.0 license must be bundled", File("src/main/assets/stt/SHERPA-ONNX-LICENSE").isFile)
        assertFalse("feat/system1-android-router must NOT own assets/system1/", File("src/main/assets/system1").exists())

        // 4. PreRollAudioBuffer supports ~5 s capacity (40 chunks) and drainRecent()
        val preRoll = PreRollAudioBuffer()
        repeat(45) { i -> preRoll.push(byteArrayOf(i.toByte()), 1) }
        assertEquals(PreRollAudioBuffer.DEFAULT_MAX_CHUNKS, preRoll.size())
        val recent3 = preRoll.drainRecent(3)
        assertEquals(3, recent3.size)
        assertEquals(42.toByte(), recent3[0][0])
        assertEquals(44.toByte(), recent3[2][0])
        assertEquals(0, preRoll.size())

        // 5. Worker-owned close in System1VoicePipeline and clean Activity teardown
        val pipeSrc = File("src/main/java/com/precor/treadmill/voice/system1/System1VoicePipeline.kt").readText()
        val closeMethod = pipeSrc.substringAfter("override fun close()")
        assertFalse("System1VoicePipeline.close() must not close native engines on caller thread", closeMethod.contains("vad.close()") || closeMethod.contains("stt.close()"))
        assertTrue("System1VoicePipeline must close VAD/STT/router in processLoop finally", pipeSrc.contains("} finally {") && pipeSrc.contains("vad.close()") && pipeSrc.contains("stt.close()"))
    }

    @Test
    fun decisionEngineGuardsNegatedCommandsAndNonFiniteConfidence() {
        val hfActive = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = false, hadRecentTreddyTurn = false)
        val postWake = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = true, hadRecentTreddyTurn = false)
        val stopPred = System1Prediction(System1Intent.STOP, confidence = 0.99f, secondBestConfidence = 0.005f)
        val speedDownPred = System1Prediction(System1Intent.SPEED_DOWN, confidence = 0.99f, secondBestConfidence = 0.005f)

        // Negated belt commands must NEVER actuate locally even with 0.99 model confidence
        assertTrue(System1DecisionEngine.decide("do not stop the treadmill", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("don't stop", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("do not speed up", speedDownPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("never pause", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("do not stop the treadmill", stopPred, postWake) is System1Decision.EscalateToSystem2)

        // Non-finite confidence/margin fails closed in hands-free and escalates in post-wake
        val nanPred = System1Prediction(System1Intent.STOP, confidence = Float.NaN, secondBestConfidence = 0f)
        assertTrue(System1DecisionEngine.decide("stop", nanPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("stop", nanPred, postWake) is System1Decision.EscalateToSystem2)
    }
}
