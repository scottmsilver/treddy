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
                System1Decision.DismissSession("user_dismiss"),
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
        assertEquals(null, engine.onPcmChunk(byteArrayOf(20, 21), 2, 2_300L, true, false, false, true))
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertEquals(null, engine.onPcmChunk(byteArrayOf(22, 23), 2, 2_428L, true, false, false, true))
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val escalated = engine.onPcmChunk(byteArrayOf(24, 25), 2, 2_556L, true, false, false, true)
        assertTrue("Expected EscalateToSystem2, got $escalated", escalated?.decision is System1Decision.EscalateToSystem2)
        assertEquals("Full utterance must include 2 pre-roll + 3 speech chunks", 5, escalated!!.utterancePcmChunks.size)
        assertTrue("STT ran during active speech", sttAcceptCount > 0)

        // Post-wake silence timeout (3.5 s with zero speech) cleanly dismisses back to IDLE without opening Gemini Live
        engine.beginPostWakeCapture(nowMs = 5_000L, preRollChunks = preRoll)
        vadQueue.addLast(listOf(VadEvent.SILENCE))
        val timedOut = engine.onPcmChunk(byteArrayOf(30, 31), 2, 5_000L + System1UtteranceEngine.POST_WAKE_NO_SPEECH_TIMEOUT_MS, true, false, false, true)
        assertEquals(
            "Post-wake silence timeout must emit DismissSession without escalating to Gemini Live",
            System1Decision.DismissSession("post_wake_silence_timeout"),
            timedOut?.decision,
        )
        assertTrue("Silence timeout dismiss should carry empty utterance chunks", timedOut!!.utterancePcmChunks.isEmpty())
    }

    @Test
    fun preferencesUiCopyLicensesAndLifecycleGuardsStayClean() = runBlocking {
        // 1. ServerPreferences persists hands_free_workout_commands_v2 (default false)
        val dir = createTempDirectory("sys1_pref_test").toFile()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val ds = PreferenceDataStoreFactory.create(scope = scope, produceFile = { File(dir, "prefs.preferences_pb") })
            val prefs = ServerPreferences(ds)
            assertFalse("handsFreeWorkoutCommands must default to false", prefs.handsFreeWorkoutCommands.first())
            prefs.setHandsFreeWorkoutCommands(true)
            assertTrue(prefs.handsFreeWorkoutCommands.first())
            prefs.setHandsFreeWorkoutCommands(false)
            assertFalse(prefs.handsFreeWorkoutCommands.first())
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

        // 3. Permissive VAD, STT, & ONNX Runtime licenses exist (do NOT assert assets/system1/ absent so model merge stays green)
        assertTrue("Silero VAD ONNX must be bundled", File("src/main/assets/vad/silero_vad.onnx").isFile)
        assertTrue("Silero VAD MIT license must be bundled", File("src/main/assets/vad/SILERO-VAD-LICENSE").isFile)
        val sttLicense = File("src/main/assets/stt/SHERPA-ONNX-LICENSE").readText()
        assertTrue("Sherpa-ONNX license must include full Apache 2.0 text", "Apache License" in sttLicense && "Version 2.0" in sttLicense)
        assertTrue("Sherpa-ONNX license must include Microsoft ONNX Runtime MIT notice", "Microsoft Corporation" in sttLicense && "MIT License" in sttLicense)
        val manifest = File("src/main/AndroidManifest.xml").readText()
        assertTrue("AndroidManifest must declare TTS_SERVICE query for Android 11+", "android.intent.action.TTS_SERVICE" in manifest)

        // 4. PreRollAudioBuffer supports ~8.2 s capacity (64 chunks), PendingAudioBuffer 96 chunks, and drainSince()
        val preRoll = PreRollAudioBuffer()
        assertEquals(64, PreRollAudioBuffer.DEFAULT_MAX_CHUNKS)
        assertEquals(96, com.precor.treadmill.voice.PendingAudioBuffer.DEFAULT_MAX_CHUNKS)
        repeat(70) { i -> preRoll.push(byteArrayOf(i.toByte()), 1, timestampMs = 1000L + i * 128L) }
        assertEquals(PreRollAudioBuffer.DEFAULT_MAX_CHUNKS, preRoll.size())
        val trailingSince = preRoll.drainSince(1000L + 67 * 128L)
        assertEquals("drainSince must return strictly newer chunks (68, 69)", 2, trailingSince.size)
        assertEquals(68.toByte(), trailingSince[0][0])
        assertEquals(69.toByte(), trailingSince[1][0])
        assertEquals(0, preRoll.size())
        repeat(5) { i -> preRoll.push(byteArrayOf(i.toByte()), 1) }
        val recent3 = preRoll.drainRecent(3)
        assertEquals(3, recent3.size)
        assertEquals(2.toByte(), recent3[0][0])
        assertEquals(4.toByte(), recent3[2][0])
        assertEquals(0, preRoll.size())

        // 5. Worker-owned close in System1VoicePipeline and activeUtteranceId + onStop in LocalVoiceFeedback
        val pipeSrc = File("src/main/java/com/precor/treadmill/voice/system1/System1VoicePipeline.kt").readText()
        val closeMethod = pipeSrc.substringAfter("override fun close()")
        assertFalse("System1VoicePipeline.close() must not close native engines on caller thread", closeMethod.contains("vad.close()") || closeMethod.contains("stt.close()"))
        assertTrue("System1VoicePipeline must close VAD/STT/router in processLoop finally", pipeSrc.contains("} finally {") && pipeSrc.contains("vad.close()") && pipeSrc.contains("stt.close()"))
        val feedbackSrc = File("src/main/java/com/precor/treadmill/voice/system1/LocalVoiceFeedback.kt").readText()
        assertTrue("LocalVoiceFeedback must track activeUtteranceId and implement onStop", "activeUtteranceId" in feedbackSrc && "override fun onStop(" in feedbackSrc)
    }

    @Test
    fun decisionEngineGuardsNegatedCommandsDismissCollisionsAndNonFiniteConfidence() {
        val hfActive = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = false, hadRecentTreddyTurn = false)
        val postWake = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = true, hadRecentTreddyTurn = false)
        val stopPred = System1Prediction(System1Intent.STOP, confidence = 0.99f, secondBestConfidence = 0.005f)
        val speedDownPred = System1Prediction(System1Intent.SPEED_DOWN, confidence = 0.99f, secondBestConfidence = 0.005f)
        val setSpeedPred = System1Prediction(System1Intent.SET_SPEED, confidence = 0.99f, secondBestConfidence = 0.005f)

        // Negated belt commands (including curly apostrophe and "adjust") must NEVER actuate locally
        assertTrue(System1DecisionEngine.decide("do not stop the treadmill", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("don't stop", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("don\u2019t stop", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("do not speed up", speedDownPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("please do not adjust the speed to four", setSpeedPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("never pause", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("do not stop the treadmill", stopPred, postWake) is System1Decision.EscalateToSystem2)

        // Dismiss phrases require full-utterance match (wrappers OK) and never swallow safety commands
        assertEquals(System1Decision.DismissSession("user_dismiss"), System1DecisionEngine.decide("hey treddy please never mind", stopPred, postWake))
        assertEquals(System1Decision.DismissSession("user_dismiss"), System1DecisionEngine.decide("stop listening please", stopPred, postWake))
        val safetyStop = System1DecisionEngine.decide("never mind the incline, stop the treadmill", stopPred, postWake)
        assertTrue("Safety STOP must NEVER be swallowed by dismiss substring: $safetyStop", safetyStop is System1Decision.ExecuteLocal && safetyStop.intent == System1Intent.STOP)

        // Non-finite confidence/margin fails closed in hands-free and escalates in post-wake
        val nanPred = System1Prediction(System1Intent.STOP, confidence = Float.NaN, secondBestConfidence = 0f)
        assertTrue(System1DecisionEngine.decide("stop", nanPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("stop", nanPred, postWake) is System1Decision.EscalateToSystem2)
    }

    @Test
    fun slotParserHandlesLeadingDecimalsSignedNumbersAndToPointFiveSafely() {
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Speed(0.5)),
            System1SlotParser.parse(System1Intent.SET_SPEED, "set speed to .5"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Speed(0.5)),
            System1SlotParser.parse(System1Intent.SET_SPEED, "set speed to point five"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.SpeedDelta(0.5)),
            System1SlotParser.parse(System1Intent.SPEED_UP, "speed up point five"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Incline(0.5)),
            System1SlotParser.parse(System1Intent.SET_INCLINE, "incline .5"),
        )
        assertTrue(
            "Negative speed -2 must be refused as OutOfSafeRange, not parsed as +2",
            System1SlotParser.parse(System1Intent.SET_SPEED, "set speed to -2") is System1SlotResult.OutOfSafeRange,
        )
        assertTrue(
            "Negative incline -3 must be refused as OutOfSafeRange",
            System1SlotParser.parse(System1Intent.SET_INCLINE, "incline -3") is System1SlotResult.OutOfSafeRange,
        )
    }

    @Test
    fun utteranceEngineFeeds2048SampleChunkOncePerChunkAndTripsStopFenceImmediately() {
        var totalSttBytes = 0
        var immediateStopTrips = 0
        var currentStopGen = 7L

        val fakeStt = object : StreamingSttEngine {
            override val isAvailable: Boolean = true
            override fun beginUtterance() { totalSttBytes = 0 }
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String {
                totalSttBytes += length
                return "can we stop"
            }
            override fun finishUtterance(): String = "can we stop"
            override fun reset() {}
            override fun close() {}
        }

        val fakeStopRouter = object : System1IntentClassifier {
            override val isAvailable: Boolean = true
            override val config: System1VocabConfig = System1VocabConfig(
                vocab = emptyMap(),
                maxLen = 32,
                padId = 0,
                unkId = 1,
                temperature = 1.0f,
                labels = System1Intent.entries,
                handsFreeThresholds = System1VocabConfig.DEFAULT_HANDS_FREE_THRESHOLDS,
                postWakeThresholds = System1VocabConfig.DEFAULT_POST_WAKE_THRESHOLDS,
            )
            override fun classify(transcript: String, context: System1Context): System1Prediction =
                System1Prediction(System1Intent.STOP, confidence = 0.99f, secondBestConfidence = 0.005f)
            override fun close() {}
        }

        val vadQueue = ArrayDeque<List<VadEvent>>()
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirstOrNull() ?: listOf(VadEvent.SILENCE) },
            vadReset = {},
            stt = fakeStt,
            router = fakeStopRouter,
            stopGenerationProvider = { currentStopGen },
            onImmediateStopDetected = { immediateStopTrips++ },
        )

        // Simulate realistic AudioCapture 2048-sample (4096-byte) chunks producing 4 Silero VAD events each!
        val chunkBytes = ByteArray(4096) { 1 }
        val preRoll = listOf(ByteArray(4096) { 2 }, ByteArray(4096) { 3 })
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = preRoll)

        vadQueue.addLast(listOf(VadEvent.SPEECH_START, VadEvent.SPEECH_CONTINUE, VadEvent.SPEECH_CONTINUE, VadEvent.SPEECH_CONTINUE))
        assertEquals(null, engine.onPcmChunk(chunkBytes, chunkBytes.size, 1_300L, true, false, false, true))

        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE, VadEvent.SPEECH_CONTINUE, VadEvent.SPEECH_CONTINUE, VadEvent.SPEECH_CONTINUE))
        assertEquals(null, engine.onPcmChunk(chunkBytes, chunkBytes.size, 1_428L, true, false, false, true))

        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE, VadEvent.SPEECH_END, VadEvent.SILENCE, VadEvent.SILENCE))
        val res = engine.onPcmChunk(chunkBytes, chunkBytes.size, 1_556L, true, false, false, true)

        assertTrue("Expected STOP decision, got $res", res?.decision is System1Decision.ExecuteLocal && (res.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP)
        // Exact bytes fed to STT: 2 pre-roll onset pad chunks (8192) + 3 speech chunks (12288) = 20480 (NEVER 4x!)
        assertEquals("Each 2048-sample chunk must be fed to STT at most once", 5 * 4096, totalSttBytes)
        assertEquals("Utterance buffer must hold 2 pre-roll + 3 speech chunks without 4x duplication", 5, res!!.utterancePcmChunks.size)
        assertEquals("StopFence generation must be captured into result", 7L, res.stopGeneration)
        assertEquals("STOP must trip StopFence immediately on worker thread", 1, immediateStopTrips)

        // Hands-free mode must skip VAD/STT completely when router is unavailable
        var vadCallsWithoutRouter = 0
        val noRouterEngine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadCallsWithoutRouter++; listOf(VadEvent.SPEECH_START) },
            vadReset = {},
            stt = fakeStt,
            router = null,
        )
        assertEquals(null, noRouterEngine.onPcmChunk(chunkBytes, chunkBytes.size, 2_000L, true, false, false, true))
        assertEquals("Hands-free mode must not run VAD/STT when System 1 router is unavailable", 0, vadCallsWithoutRouter)
    }

    @Test
    fun utteranceIdTrackerMatchesBinderStringCopiesByValueNotReference() {
        val tracker = UtteranceIdTracker()
        val original = "sys1-42"
        val binderCopy = String(original.toCharArray())
        assertTrue("Distinct String instances must not share reference identity", original !== binderCopy)

        tracker.setActive(original)
        assertTrue("Binder String copy must match isCurrent()", tracker.isCurrent(binderCopy))
        assertFalse("Wrong ID must not clear active utterance", tracker.clearIfMatches("sys1-41"))
        assertTrue("Binder String copy must clear active utterance by value equality", tracker.clearIfMatches(binderCopy))
        assertFalse("Already-cleared ID must return false on duplicate callback", tracker.clearIfMatches(binderCopy))

        // QUEUE_FLUSH preemption: older utterance callback must not clear newer active utterance
        tracker.setActive("sys1-1")
        tracker.setActive("sys1-2")
        assertFalse(tracker.clearIfMatches(String("sys1-1".toCharArray())))
        assertTrue(tracker.isCurrent(String("sys1-2".toCharArray())))
        assertTrue(tracker.clearIfMatches(String("sys1-2".toCharArray())))
    }

    @Test
    fun slotParserAndDecisionEngineFixHolisticReviewP1Cases() {
        // P1 #5: "level five" -> 5.0%, bare "level" -> 0.0%, "from X to Y" -> Y, "to a half" -> 0.5
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Incline(5.0)),
            System1SlotParser.parse(System1Intent.SET_INCLINE, "set the incline to level five"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Incline(3.0)),
            System1SlotParser.parse(System1Intent.SET_INCLINE, "incline level 3"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Incline(0.0)),
            System1SlotParser.parse(System1Intent.SET_INCLINE, "make the incline level"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Incline(0.0)),
            System1SlotParser.parse(System1Intent.SET_INCLINE, "set incline from ten percent to flat"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Incline(0.0)),
            System1SlotParser.parse(System1Intent.SET_INCLINE, "set incline from ten percent to level"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Incline(5.0)),
            System1SlotParser.parse(System1Intent.SET_INCLINE, "set incline from ten percent to level five"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Speed(4.0)),
            System1SlotParser.parse(System1Intent.SET_SPEED, "set the speed from eight mph to four mph"),
        )
        assertEquals(
            System1SlotResult.Valid(System1ParsedSlot.Speed(0.5)),
            System1SlotParser.parse(System1Intent.SET_SPEED, "set speed to a half"),
        )

        // P1 #4/#5: Emergency stop overrides even IGNORE prediction, EXCEPT questions/negations;
        // advice questions never actuate while read-only STATUS_QUERY still succeeds!
        val hfActive = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = false, hadRecentTreddyTurn = false)
        val postWake = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = true, hadRecentTreddyTurn = false)
        val ignorePred = System1Prediction(System1Intent.IGNORE, confidence = 0.98f, secondBestConfidence = 0.01f)
        val speedUpPred = System1Prediction(System1Intent.SPEED_UP, confidence = 0.96f, secondBestConfidence = 0.02f)
        val statusPred = System1Prediction(System1Intent.STATUS_QUERY, confidence = 0.95f, secondBestConfidence = 0.01f)

        for (emg in listOf(
            "please stop this is an emergency",
            "please stop this is an emergency the button is broken",
            "emergency stop right now",
            "stop it's an emergency",
        )) {
            val hfDec = System1DecisionEngine.decide(emg, ignorePred, hfActive)
            assertTrue("HF emergency '$emg' must STOP: $hfDec", hfDec is System1Decision.ExecuteLocal && hfDec.intent == System1Intent.STOP)
            val pwDec = System1DecisionEngine.decide(emg, ignorePred, postWake)
            assertTrue("Wake emergency '$emg' must STOP: $pwDec", pwDec is System1Decision.ExecuteLocal && pwDec.intent == System1Intent.STOP)
        }

        // Interrogative & negated emergency-stop phrases must NEVER actuate STOP (even if model misclassifies as STOP!)
        val stopPred = System1Prediction(System1Intent.STOP, confidence = 0.96f, secondBestConfidence = 0.02f)
        assertTrue(System1DecisionEngine.decide("Where is the emergency stop button?", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("Where is the emergency stop?", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("Where is the emergency stop?", stopPred, postWake) is System1Decision.EscalateToSystem2)
        assertTrue(System1DecisionEngine.decide("Should I use the emergency stop?", stopPred, postWake) is System1Decision.EscalateToSystem2)
        assertTrue(System1DecisionEngine.decide("Should I use the emergency stop?", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("Don't emergency stop", stopPred, hfActive) is System1Decision.Ignore)
        assertTrue(System1DecisionEngine.decide("Don't emergency stop", stopPred, postWake) is System1Decision.EscalateToSystem2)

        // Read-only STATUS_QUERY ("is my current speed four", "what's my speed") must NOT be blocked by question guard
        assertTrue(System1DecisionEngine.decide("is my current speed four", statusPred, postWake) is System1Decision.SpeakStatus)
        assertTrue(System1DecisionEngine.decide("what's my speed", statusPred, postWake) is System1Decision.SpeakStatus)

        for (q in listOf("do I need to go faster", "should I slow down", "is this incline too steep", "do you think I should pause")) {
            assertTrue("HF question '$q' must Ignore", System1DecisionEngine.decide(q, speedUpPred, hfActive) is System1Decision.Ignore)
            assertTrue("Wake question '$q' must EscalateToSystem2", System1DecisionEngine.decide(q, speedUpPred, postWake) is System1Decision.EscalateToSystem2)
        }
    }

    @Test
    fun streamingPartialStopFastPathAndEarconBlankingWorkCleanly() {
        var partialReturn = "stop"
        var vadCalls = 0
        var stopTrips = 0

        val fakeStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = partialReturn
            override fun finishUtterance(): String = partialReturn
            override fun reset() {}
            override fun close() {}
        }
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable = true
            override val config = System1VocabConfig(vocab = emptyMap(), labels = System1Intent.ORDERED)
            override fun classify(transcript: String, context: System1Context) =
                System1Prediction(System1Intent.IGNORE, 0.99f, 0.005f)
            override fun close() {}
        }

        var nextVadEvent = VadEvent.SPEECH_START
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadCalls++; listOf(nextVadEvent) },
            vadReset = {},
            stt = fakeStt,
            router = fakeRouter,
            onImmediateStopDetected = { stopTrips++ },
        )

        // 1. P0 #1: Hands-free bare "stop" partial ("stop" -> "stop listening" / "stop the music")
        //    must NOT early-fire STOP mid-sentence; it waits for endpoint and obeys chatter guard!
        val pcm = ByteArray(4096) { 1 }
        assertEquals(null, engine.onPcmChunk(pcm, pcm.size, nowMs = 1_000L, workoutActive = true, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true))
        assertEquals("Bare partial 'stop' must not trip StopFence mid-sentence", 0, stopTrips)
        partialReturn = "stop the music"
        nextVadEvent = VadEvent.SPEECH_END
        val chatter = engine.onPcmChunk(pcm, pcm.size, nowMs = 1_256L, workoutActive = true, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true)
        assertTrue("'stop the music' must route to Ignore (not STOP): $chatter", chatter?.decision is System1Decision.Ignore)
        assertEquals(0, stopTrips)

        // 2. Unmistakable multi-word "stop the treadmill" DOES early-fire immediately (< 150 ms)!
        partialReturn = "stop the treadmill"
        nextVadEvent = VadEvent.SPEECH_START
        val fastStop = engine.onPcmChunk(pcm, pcm.size, nowMs = 2_000L, workoutActive = true, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true)
        assertTrue("Hands-free partial 'stop the treadmill' must fire STOP immediately: $fastStop", fastStop?.decision is System1Decision.ExecuteLocal && (fastStop.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP)
        assertEquals(1, stopTrips)

        // 3. Post-wake earcon blanking (260 ms) ignores VAD across both 128 ms chunk-end boundary and 70 ms chime tail
        //    for non-stop speech (and for idle/lobby "stop" when workoutActive=false).
        vadCalls = 0
        partialReturn = "stop"
        nextVadEvent = VadEvent.SPEECH_START
        engine.beginPostWakeCapture(nowMs = 5_000L, preRollChunks = emptyList())
        assertEquals(null, engine.onPcmChunk(pcm, pcm.size, nowMs = 5_128L, workoutActive = false, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true))
        assertEquals(null, engine.onPcmChunk(pcm, pcm.size, nowMs = 5_256L, workoutActive = false, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true))
        assertEquals("VAD must be blanked during 260 ms wake ack earcon + chunk-end window", 0, vadCalls)

        // 4. Post-wake bare "stop" while idle (workoutActive=false) does NOT early-fire so "stop listening" isn't hijacked
        assertEquals(null, engine.onPcmChunk(pcm, pcm.size, nowMs = 5_260L, workoutActive = false, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true))
        assertEquals("VAD runs after earcon blanking expires", 1, vadCalls)
        assertEquals("Bare 'stop' partial post-wake while idle must not prematurely trip StopFence", 1, stopTrips)

        // 5. Post-wake unambiguous "emergency stop" DOES early-fire immediately even while idle!
        partialReturn = "emergency stop"
        nextVadEvent = VadEvent.SPEECH_CONTINUE
        val pwFastStop = engine.onPcmChunk(pcm, pcm.size, nowMs = 5_388L, workoutActive = false, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = true)
        assertTrue("Post-wake 'emergency stop' partial must fire STOP immediately: $pwFastStop", pwFastStop?.decision is System1Decision.ExecuteLocal && (pwFastStop.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP)
        assertEquals(2, stopTrips)
    }

    @Test
    fun closeMicPhrasesDismissImmediatelyInSystem1() {
        val phrases = listOf(
            "close the mic",
            "close mic",
            "please close the mic",
            "hey treddy close the microphone",
            "turn off the mic",
            "turn off mic",
            "mute the mic",
            "mute mic",
            "mute",
            "deactivate the mic",
            "deactivate mic",
            "unactivate the mic",
            "stop listening",
            "we're done",
            "that's all",
        )
        val postWake = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = true, hadRecentTreddyTurn = true)
        val escalatePred = System1Prediction(System1Intent.ESCALATE_SYS2, 0.99f, 0.01f)
        for (phrase in phrases) {
            assertTrue("Expected isDismissPhrase('$phrase') == true", System1Tokenizer.isDismissPhrase(phrase))
            assertEquals(
                System1Decision.DismissSession("user_dismiss"),
                System1DecisionEngine.decide(phrase, escalatePred, postWake),
            )
        }
        // Must not false-match safety commands containing extra words
        assertFalse(System1Tokenizer.isDismissPhrase("close the mic and stop the treadmill"))
    }

    @Test
    fun emptyTranscriptDistinguishedFromSystem1Unavailable() {
        val postWake = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = true, hadRecentTreddyTurn = false)
        val handsFree = System1Context(isWorkoutActive = true, isPaused = false, postWakeWord = false, hadRecentTreddyTurn = false)

        assertEquals(
            System1Decision.EscalateToSystem2("empty_transcript"),
            System1DecisionEngine.decide("   ", prediction = null, context = postWake),
        )
        assertEquals(
            System1Decision.Ignore("empty_transcript"),
            System1DecisionEngine.decide("", prediction = null, context = handsFree),
        )
        // Non-empty transcript when router truly unavailable still reports system1_unavailable
        assertEquals(
            System1Decision.EscalateToSystem2("system1_unavailable"),
            System1DecisionEngine.decide("speed up", prediction = null, context = postWake),
        )
        assertEquals(
            System1Decision.Ignore("system1_unavailable_hands_free"),
            System1DecisionEngine.decide("speed up", prediction = null, context = handsFree),
        )
        assertFalse(
            "empty_transcript must fall back to PCM replay, not fast text",
            System1UtteranceEngine.shouldUseFastTextEscalation("", "empty_transcript"),
        )
    }

    @Test
    fun onsetPadFeedsFourChunksAndOneShotRecoveryRescuesEmptyOrClippedStt() {
        assertEquals(4, System1UtteranceEngine.ONSET_PAD_CHUNKS)
        var totalSttBytes = 0
        var streamingResult = ""
        var oneShotResult = "can we stop"
        var oneShotCalls = 0
        val vadQueue = ArrayDeque<List<VadEvent>>()

        val fakeStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() { totalSttBytes = 0 }
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String {
                totalSttBytes += length
                return streamingResult
            }
            override fun finishUtterance(): String = streamingResult
            override fun transcribeOneShot(chunks: List<ByteArray>, isCancelled: () -> Boolean): String {
                oneShotCalls++
                return oneShotResult
            }
            override fun reset() {}
            override fun close() {}
        }
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable = true
            override val config = System1VocabConfig(vocab = emptyMap(), labels = System1Intent.ORDERED)
            override fun classify(transcript: String, context: System1Context): System1Prediction =
                when {
                    "stop" in transcript.lowercase() -> System1Prediction(System1Intent.STOP, 0.90f, 0.05f)
                    else -> System1Prediction(System1Intent.ESCALATE_SYS2, 0.92f, 0.04f)
                }
            override fun close() {}
        }

        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = fakeStt,
            router = fakeRouter,
        )

        val pcm = ByteArray(4096) { 1 }
        val fourPreRoll = List(4) { idx -> ByteArray(4096) { (idx + 2).toByte() } }
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = fourPreRoll)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertEquals(null, engine.onPcmChunk(pcm, pcm.size, 1_300L, true, false, false, true))
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val recovered = engine.onPcmChunk(pcm, pcm.size, 1_428L, true, false, false, true)

        assertTrue("One-shot recovery should rescue empty streaming STT into STOP: $recovered",
            recovered?.decision is System1Decision.ExecuteLocal &&
                (recovered.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP)
        assertTrue("recoveredByOneShot must be flagged true", recovered!!.recoveredByOneShot)
        assertEquals("can we stop", recovered.transcript)
        assertEquals(1, oneShotCalls)
        assertEquals("4 onset pad chunks + 1 speech chunk = 5 chunks fed to STT", 5 * 4096, totalSttBytes)

        // Clipped short post-wake fragment ("ve") on >= 4 chunks also triggers one-shot recovery
        streamingResult = "ve"
        oneShotResult = "build me a 20 minute hill climb"
        engine.beginPostWakeCapture(nowMs = 5_000L, preRollChunks = fourPreRoll)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        engine.onPcmChunk(pcm, pcm.size, 5_300L, true, false, false, true)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val rescuedClipped = engine.onPcmChunk(pcm, pcm.size, 5_428L, true, false, false, true)!!
        assertTrue(rescuedClipped.recoveredByOneShot)
        assertEquals("build me a 20 minute hill climb", rescuedClipped.transcript)
        assertTrue(rescuedClipped.decision is System1Decision.EscalateToSystem2)
        assertEquals(2, oneShotCalls)

        // Valid short post-wake command ("stop") with >= 4 chunks MUST bypass one-shot STT AND fire immediately (0 ms delay!)
        streamingResult = "stop"
        engine.beginPostWakeCapture(nowMs = 8_000L, preRollChunks = fourPreRoll)
        val directShortStop = engine.onPcmChunk(pcm, pcm.size, 8_300L, true, false, false, true)!!
        assertFalse("Confident short 'stop' must NOT incur one-shot STT latency", directShortStop.recoveredByOneShot)
        assertTrue(directShortStop.decision is System1Decision.ExecuteLocal && (directShortStop.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP)
        assertEquals(0L, directShortStop.vadEndMs)
        assertEquals("One-shot STT must not be called for confident short 'stop'", 2, oneShotCalls)

        // Cooperative cancellation skips one-shot recovery promptly on reset/close
        var cancelled = true
        var cancelCheckPassed = false
        val cancelStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = ""
            override fun finishUtterance(): String = ""
            override fun transcribeOneShot(chunks: List<ByteArray>, isCancelled: () -> Boolean): String {
                cancelCheckPassed = isCancelled()
                return "should not adopt"
            }
            override fun reset() {}
            override fun close() {}
        }
        val cancelEngine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = cancelStt,
            router = fakeRouter,
            isOneShotCancelled = { cancelled },
        )
        cancelEngine.beginPostWakeCapture(nowMs = 10_000L, preRollChunks = fourPreRoll)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        cancelEngine.onPcmChunk(pcm, pcm.size, 10_300L, true, false, false, true)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val cancelledRes = cancelEngine.onPcmChunk(pcm, pcm.size, 10_428L, true, false, false, true)!!
        assertFalse("Cancelled one-shot must not run or adopt text", cancelledRes.recoveredByOneShot || cancelCheckPassed)
        assertEquals("", cancelledRes.transcript)
    }

    @Test
    fun sttRmsNormalizationBoostsQuietSpeechWithoutAmplifyingSilenceAndRecoversQuietOpeners() {
        // 1. Silence / hiss below 0.0018 RMS must NOT be amplified
        val hiss = FloatArray(1600) { i -> if (i % 2 == 0) 0.001f else -0.001f }
        val normHiss = normalizeSpeechSamplesForStt(hiss)
        assertTrue("Noise floor below 0.0018 must stay unamplified", normHiss === hiss)

        // 2. Quiet speech (active RMS ~0.01) boosts toward TARGET_STT_RMS (0.08) cleanly clamped within [-0.98, 0.98]
        val quiet = FloatArray(1600) { i -> if (i % 2 == 0) 0.01f else -0.01f }
        val normQuiet = normalizeSpeechSamplesForStt(quiet)
        val outRms = computeActiveSpeechRms(normQuiet)
        assertTrue("Expected normalized RMS near 0.08, got $outRms", outRms in 0.07f..0.09f)
        assertTrue("Peak must stay <= 0.98", normQuiet.all { kotlin.math.abs(it) <= 0.98f })

        // 3. Loud speech (>= 0.08 RMS) stays unchanged
        val loud = FloatArray(1600) { i -> if (i % 2 == 0) 0.12f else -0.12f }
        assertTrue("Loud speech must not be modified", normalizeSpeechSamplesForStt(loud) === loud)

        // 4. Quiet 1-2 word opener ("you" on RMS ~0.01 PCM16) triggers one-shot recovery when not already resolved locally
        val quietPcm = ByteArray(1024)
        for (i in 0 until 512) {
            val s = if (i % 2 == 0) 320 else -320 // ~0.01 RMS (< 0.03 threshold)
            quietPcm[i * 2] = (s and 0xFF).toByte()
            quietPcm[i * 2 + 1] = ((s shr 8) and 0xFF).toByte()
        }
        var oneShotCalls = 0
        val vadQueue = ArrayDeque<List<VadEvent>>()
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = "you"
            override fun finishUtterance(): String = "you"
            override fun transcribeOneShot(chunks: List<ByteArray>, isCancelled: () -> Boolean): String {
                oneShotCalls++
                return "you there"
            }
            override fun reset() {}
            override fun close() {}
        }
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable = true
            override val config = System1VocabConfig(vocab = emptyMap(), labels = System1Intent.ORDERED)
            override fun classify(transcript: String, context: System1Context) =
                System1Prediction(System1Intent.ESCALATE_SYS2, 0.90f, 0.05f)
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = fakeStt,
            router = fakeRouter,
        )
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = listOf(quietPcm))
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        engine.onPcmChunk(quietPcm, quietPcm.size, 1_300L, false, false, false, true)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val res = engine.onPcmChunk(quietPcm, quietPcm.size, 1_428L, false, false, false, true)!!
        assertEquals(1, oneShotCalls)
        assertTrue(res.recoveredByOneShot)
        assertEquals("you there", res.transcript)

        // 5. Negated 2-word command ("don't stop") at low RMS MUST NOT trigger quiet one-shot recovery
        var negatedOneShotCalls = 0
        val negVadQueue = ArrayDeque<List<VadEvent>>()
        val negStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = "don't stop"
            override fun finishUtterance(): String = "don't stop"
            override fun transcribeOneShot(chunks: List<ByteArray>, isCancelled: () -> Boolean): String {
                negatedOneShotCalls++
                return "stop the treadmill"
            }
            override fun reset() {}
            override fun close() {}
        }
        val negRouter = object : System1IntentClassifier {
            override val isAvailable = true
            override val config = System1VocabConfig(vocab = emptyMap(), labels = System1Intent.ORDERED)
            override fun classify(transcript: String, context: System1Context) =
                System1Prediction(System1Intent.STOP, 0.95f, 0.02f)
            override fun close() {}
        }
        val negEngine = System1UtteranceEngine(
            vadProcess = { _, _ -> negVadQueue.removeFirst() },
            vadReset = {},
            stt = negStt,
            router = negRouter,
        )
        negEngine.beginPostWakeCapture(nowMs = 2_000L, preRollChunks = listOf(quietPcm))
        negVadQueue.addLast(listOf(VadEvent.SPEECH_START))
        negEngine.onPcmChunk(quietPcm, quietPcm.size, 2_300L, true, false, false, true)
        negVadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val negRes = negEngine.onPcmChunk(quietPcm, quietPcm.size, 2_428L, true, false, false, true)!!
        assertEquals("Negated command must never invoke quiet one-shot recovery", 0, negatedOneShotCalls)
        assertFalse(negRes.recoveredByOneShot)
        assertEquals(System1Decision.EscalateToSystem2("negated_command"), negRes.decision)

        // 6. Hands-free (inPostWake == false) quiet 1-2 word transcript MUST NOT invoke quiet one-shot recovery
        var hfOneShotCalls = 0
        val hfVadQueue = ArrayDeque<List<VadEvent>>()
        val hfStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = "you"
            override fun finishUtterance(): String = "you"
            override fun transcribeOneShot(chunks: List<ByteArray>, isCancelled: () -> Boolean): String {
                hfOneShotCalls++
                return "you there"
            }
            override fun reset() {}
            override fun close() {}
        }
        val hfEngine = System1UtteranceEngine(
            vadProcess = { _, _ -> hfVadQueue.removeFirst() },
            vadReset = {},
            stt = hfStt,
            router = fakeRouter,
        )
        hfVadQueue.addLast(listOf(VadEvent.SPEECH_START))
        hfEngine.onPcmChunk(quietPcm, quietPcm.size, 3_000L, true, false, false, true)
        hfVadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val hfRes = hfEngine.onPcmChunk(quietPcm, quietPcm.size, 3_128L, true, false, false, true)!!
        assertEquals("Hands-free mode must not invoke quiet one-shot recovery", 0, hfOneShotCalls)
        assertFalse(hfRes.recoveredByOneShot)
    }

    @Test
    fun activeLiveListeningFastCommandsRouteSafetyControlsDismissAndDeferRestToLive() {
        var currentTranscript = ""
        var currentPrediction = System1Prediction(System1Intent.STOP, 0.88f, 0.05f)
        var fastModeObserved = false
        var stopTrips = 0
        val vadQueue = ArrayDeque<List<VadEvent>>()

        val fakeStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = ""
            override fun finishUtterance(): String = currentTranscript
            override fun reset() {}
            override fun close() {}
        }
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable = true
            override val config = System1VocabConfig(vocab = emptyMap(), labels = System1Intent.ORDERED)
            override fun classify(transcript: String, context: System1Context): System1Prediction = currentPrediction
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadProcessWithMode = { _, _, fastMode ->
                fastModeObserved = fastMode
                vadQueue.removeFirst()
            },
            vadReset = {},
            stt = fakeStt,
            router = fakeRouter,
            onImmediateStopDetected = { stopTrips++ },
        )

        val pcm = ByteArray(1024) { 1 }
        fun runLiveUtterance(transcript: String, pred: System1Prediction, now: Long): System1PipelineResult {
            currentTranscript = transcript
            currentPrediction = pred
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            engine.onPcmChunk(pcm, pcm.size, now, workoutActive = false, programPaused = true, hadRecentTreddyTurn = true, handsFreeEnabled = false, activeLiveListening = true)
            vadQueue.addLast(listOf(VadEvent.SPEECH_END))
            return engine.onPcmChunk(pcm, pcm.size, now + 128L, workoutActive = false, programPaused = true, hadRecentTreddyTurn = true, handsFreeEnabled = false, activeLiveListening = true)!!
        }

        // 1. STOP fires at postWakeThresholds (0.88) even while paused/workoutActive=false, using fast 320 ms VAD mode
        val stopRes = runLiveUtterance("can we stop", System1Prediction(System1Intent.STOP, 0.88f, 0.05f), 1_000L)
        assertTrue("Active Live must use fast 320 ms VAD endpointing", fastModeObserved)
        assertEquals(320L, stopRes.vadEndMs)
        assertTrue(stopRes.decision is System1Decision.ExecuteLocal && (stopRes.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP)
        assertEquals(1, stopTrips)

        // 2. Non-safety direct controls (SET_SPEED / SPEED_UP) defer cleanly to the open Gemini Live
        //    session so Treddy responds in her real voice and keeps the conversation open.
        val speedRes = runLiveUtterance("speed five", System1Prediction(System1Intent.SET_SPEED, 0.96f, 0.01f), 2_000L)
        assertEquals(System1Decision.Ignore("live_session_handles"), speedRes.decision)
        val fasterRes = runLiveUtterance("faster", System1Prediction(System1Intent.SPEED_UP, 0.98f, 0.01f), 2_500L)
        assertEquals(System1Decision.Ignore("live_session_handles"), fasterRes.decision)

        // 3. Low-confidence direct control also defers cleanly to Gemini Live
        val lowConfSpeed = runLiveUtterance("speed five", System1Prediction(System1Intent.SET_SPEED, 0.60f, 0.25f), 3_000L)
        assertEquals(System1Decision.Ignore("live_session_handles"), lowConfSpeed.decision)
        val narrowMarginSpeed = runLiveUtterance("speed five", System1Prediction(System1Intent.SET_SPEED, 0.72f, 0.65f), 3_500L)
        assertEquals(System1Decision.Ignore("live_session_handles"), narrowMarginSpeed.decision)

        // 4. Dismiss phrase returns live_user_dismiss
        val dismissRes = runLiveUtterance("never mind", System1Prediction(System1Intent.ESCALATE_SYS2, 0.95f, 0.01f), 4_000L)
        assertEquals(System1Decision.DismissSession("live_user_dismiss"), dismissRes.decision)

        // 5. Negated commands, advice questions, STATUS_QUERY, and ESCALATE_SYS2 all defer to Gemini Live
        assertEquals(
            System1Decision.Ignore("live_session_handles"),
            runLiveUtterance("don't stop", System1Prediction(System1Intent.STOP, 0.99f, 0.0f), 5_000L).decision,
        )
        assertEquals(
            System1Decision.Ignore("live_session_handles"),
            runLiveUtterance("should I go faster", System1Prediction(System1Intent.SPEED_UP, 0.99f, 0.0f), 6_000L).decision,
        )
        assertEquals(
            System1Decision.Ignore("live_session_handles"),
            runLiveUtterance("what's my speed", System1Prediction(System1Intent.STATUS_QUERY, 0.99f, 0.0f), 7_000L).decision,
        )
        assertEquals(
            System1Decision.Ignore("live_session_handles"),
            runLiveUtterance("build me a 30 minute hill climb", System1Prediction(System1Intent.ESCALATE_SYS2, 0.99f, 0.0f), 8_000L).decision,
        )
    }

    @Test
    fun resumeRequiresWakeWordAndEarconWindowExecutesInstantStopForMovingBeltAndEmergencyStop() {
        // (a) RESUME is strictly ignored in wake-word-free mode, allowed in post-wake mode
        val resumePred = System1Prediction(System1Intent.RESUME, confidence = 0.99f, secondBestConfidence = 0.01f)
        val hfResume = System1DecisionEngine.decide(
            transcript = "resume",
            prediction = resumePred,
            context = System1Context(isWorkoutActive = true, isPaused = true, postWakeWord = false, hadRecentTreddyTurn = false),
        )
        assertEquals(System1Decision.Ignore("resume_requires_wake_word"), hfResume)

        val pwResume = System1DecisionEngine.decide(
            transcript = "resume",
            prediction = resumePred,
            context = System1Context(isWorkoutActive = false, isPaused = true, postWakeWord = true, hadRecentTreddyTurn = false),
        )
        assertEquals(System1Decision.ExecuteLocal(System1Intent.RESUME, System1ParsedSlot.None, 0.99f), pwResume)

        // (b) Same-breath "Hey Treddy, stop" inside the 260 ms earcon window fires ExecuteLocal(STOP) immediately when workoutActive=true
        var stopTrips = 0
        var partialToEmit = "Hey Treddy, stop"
        val vadCalls = mutableListOf<Int>()
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = partialToEmit
            override fun finishUtterance(): String = partialToEmit
            override fun reset() {}
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ ->
                vadCalls.add(1)
                listOf(VadEvent.SILENCE)
            },
            vadReset = {},
            stt = fakeStt,
            router = null,
            onImmediateStopDetected = { stopTrips++ },
        )
        val pcm = ByteArray(4096) { 1 }
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = listOf(pcm))
        // Inside 260 ms earcon window (t = 1_128 < 1_260), workoutActive = true -> fires immediately with 0 VAD calls!
        val instantStop = engine.onPcmChunk(
            pcmBytes = pcm,
            length = pcm.size,
            nowMs = 1_128L,
            workoutActive = true,
            programPaused = false,
            hadRecentTreddyTurn = false,
            handsFreeEnabled = false,
        )
        assertTrue(
            "Same-breath 'Hey Treddy, stop' inside earcon window must execute STOP immediately: $instantStop",
            instantStop?.decision is System1Decision.ExecuteLocal &&
                (instantStop.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP,
        )
        assertEquals(0L, instantStop!!.vadEndMs)
        assertEquals(1, stopTrips)
        assertTrue("Earcon-window fast stop must not wait for VAD", vadCalls.isEmpty())

        // Idle (workoutActive = false): "Hey Treddy, stop" and "Hey Treddy, stop listening" must NOT fast-path STOP
        assertFalse(System1UtteranceEngine.isFastPathStopPartial("Hey Treddy, stop", postWakeWord = true, workoutActive = false))
        assertFalse(System1UtteranceEngine.isFastPathStopPartial("Hey Treddy, stop listening", postWakeWord = true, workoutActive = false))
        assertFalse(System1UtteranceEngine.isFastPathStopPartial("Hey Treddy, stop listening", postWakeWord = true, workoutActive = true))
        assertTrue(System1UtteranceEngine.isFastPathStopPartial("ddy stop now", postWakeWord = true, workoutActive = true))
        assertTrue(System1UtteranceEngine.isFastPathStopPartial("hey tready please stop right now", postWakeWord = true, workoutActive = true))

        // (c) "ddy emergency stop" / "emergency stop" fire immediately even when workoutActive = false
        assertTrue(System1UtteranceEngine.isFastPathStopPartial("ddy emergency stop", postWakeWord = true, workoutActive = false))
        assertTrue(System1UtteranceEngine.isFastPathStopPartial("emergency stop", postWakeWord = false, workoutActive = false))
        assertTrue(System1UtteranceEngine.isFastPathStopPartial("hey treddy halt", postWakeWord = false, workoutActive = false))

        partialToEmit = "ddy emergency stop"
        engine.beginPostWakeCapture(nowMs = 2_000L, preRollChunks = listOf(pcm))
        val earconEmergency = engine.onPcmChunk(
            pcmBytes = pcm,
            length = pcm.size,
            nowMs = 2_128L,
            workoutActive = false,
            programPaused = false,
            hadRecentTreddyTurn = false,
            handsFreeEnabled = false,
        )
        assertTrue(
            "'ddy emergency stop' inside earcon window must fire even when workoutActive=false: $earconEmergency",
            earconEmergency?.decision is System1Decision.ExecuteLocal &&
                (earconEmergency.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP,
        )
        assertEquals(2, stopTrips)

        // Questions and negated phrases must NEVER trigger fast-path STOP
        assertFalse(System1UtteranceEngine.isFastPathStopPartial("where is the emergency stop button", postWakeWord = true, workoutActive = true))
        assertFalse(System1UtteranceEngine.isFastPathStopPartial("don't stop", postWakeWord = true, workoutActive = true))
        assertFalse(System1UtteranceEngine.isFastPathStopPartial("do not stop the treadmill", postWakeWord = true, workoutActive = true))

        // (d) Short "stop" spoken inside 0..260 ms that only surfaces on finishUtterance() at 260 ms still fires STOP!
        var drainFinishCalls = 0
        val tailOnlyStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = ""
            override fun finishUtterance(): String {
                drainFinishCalls++
                return "stop"
            }
            override fun reset() {}
            override fun close() {}
        }
        val tailEngine = System1UtteranceEngine(
            vadProcess = { _, _ -> listOf(VadEvent.SILENCE) },
            vadReset = {},
            stt = tailOnlyStt,
            router = null,
            onImmediateStopDetected = { stopTrips++ },
        )
        tailEngine.beginPostWakeCapture(nowMs = 4_000L, preRollChunks = listOf(pcm))
        // Inside 0..260 ms window, acceptPcm16 returns "" -> returns null
        assertEquals(
            null,
            tailEngine.onPcmChunk(pcm, pcm.size, 4_128L, workoutActive = true, programPaused = false, hadRecentTreddyTurn = false, handsFreeEnabled = false),
        )
        // At t = 4_260 (earcon blank expires), engine drains finishUtterance() -> "stop" -> fires immediate STOP!
        val drainedStop = tailEngine.onPcmChunk(
            pcmBytes = pcm,
            length = pcm.size,
            nowMs = 4_260L,
            workoutActive = true,
            programPaused = false,
            hadRecentTreddyTurn = false,
            handsFreeEnabled = false,
        )
        assertEquals("Earcon expiry must drain streaming STT via finishUtterance()", 1, drainFinishCalls)
        assertTrue(
            "Tail-flushed 'stop' at 260 ms earcon boundary must fire immediate STOP: $drainedStop",
            drainedStop?.decision is System1Decision.ExecuteLocal &&
                (drainedStop.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP,
        )
        assertEquals(3, stopTrips)
    }

    @Test
    fun movingBeltEmergencyStopOnlyFiresOnExplicitEmergencyStopAndIgnoresAllOtherSpeechWhenHandsFreeOff() {
        var partialText = ""
        var finalText = ""
        var stopTrips = 0
        var oneShotCalls = 0
        val vadQueue = ArrayDeque<List<VadEvent>>()
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = partialText
            override fun finishUtterance(): String = finalText
            override fun transcribeOneShot(chunks: List<ByteArray>, isCancelled: () -> Boolean): String {
                oneShotCalls++
                return "Emergency stop"
            }
            override fun reset() {}
            override fun close() {}
        }
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable = true
            override val config = System1VocabConfig(vocab = emptyMap(), labels = System1Intent.ORDERED)
            override fun classify(transcript: String, context: System1Context) =
                System1Prediction(System1Intent.SET_SPEED, 0.99f, 0.01f)
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = fakeStt,
            router = fakeRouter,
            onImmediateStopDetected = { stopTrips++ },
        )
        val pcm = ByteArray(4096) { 1 }

        // 1. Partial "Emergency stop!" with handsFreeEnabled=false and beltMoving=true fires ExecuteLocal(STOP) immediately
        partialText = "Emergency stop!"
        finalText = "Emergency stop!"
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        val partialEmergency = engine.onPcmChunk(
            pcmBytes = pcm,
            length = pcm.size,
            nowMs = 1_000L,
            workoutActive = true,
            programPaused = false,
            hadRecentTreddyTurn = false,
            handsFreeEnabled = false,
            beltMoving = true,
        )
        assertTrue(
            "Partial 'Emergency stop!' must fire immediate STOP when beltMoving=true: $partialEmergency",
            partialEmergency?.decision is System1Decision.ExecuteLocal &&
                (partialEmergency.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP,
        )
        assertEquals(0L, partialEmergency!!.vadEndMs)
        assertEquals(1, stopTrips)

        // 2. Full utterance "please stop this is an emergency" (not matching contiguous partial) still fires STOP at SPEECH_END
        partialText = "please stop this is"
        finalText = "please stop this is an emergency"
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertEquals(
            null,
            engine.onPcmChunk(pcm, pcm.size, 2_000L, true, false, false, false, beltMoving = true),
        )
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val fullEmergency = engine.onPcmChunk(pcm, pcm.size, 2_128L, true, false, false, false, beltMoving = true)!!
        assertTrue(
            "Full utterance emergency stop phrase must execute STOP when beltMoving=true: $fullEmergency",
            fullEmergency.decision is System1Decision.ExecuteLocal &&
                (fullEmergency.decision as System1Decision.ExecuteLocal).intent == System1Intent.STOP,
        )
        assertEquals(2, stopTrips)

        // 3. Non-emergency speech ("Resume", "Keep going", "Set speed to 5", bare TV "Stop right there", "stop the treadmill") -> Ignore!
        for ((idx, utterance) in listOf(
            "Resume",
            "Keep going",
            "Set speed to 5",
            "Stop right there",
            "stop",
            "where is the emergency stop button",
            "don't emergency stop",
        ).withIndex()) {
            partialText = utterance
            finalText = utterance
            val t = 3_000L + idx * 1_000L
            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            val onStart = engine.onPcmChunk(pcm, pcm.size, t, true, false, false, false, beltMoving = true)
            assertEquals("Non-emergency '$utterance' must NOT fire partial STOP", null, onStart)
            vadQueue.addLast(listOf(VadEvent.SPEECH_END))
            val onEnd = engine.onPcmChunk(pcm, pcm.size, t + 128L, true, false, false, false, beltMoving = true)!!
            assertTrue(
                "Non-emergency '$utterance' must be ignored when handsFreeEnabled=false (got $onEnd)",
                onEnd.decision is System1Decision.Ignore,
            )
            assertEquals("wake_word_required", (onEnd.decision as System1Decision.Ignore).reason)
        }
        assertEquals("StopFence must never trip on non-emergency utterances", 2, stopTrips)

        // 4. Empty-transcript VAD noise bursts in emergencyStopOnly MUST NOT call transcribeOneShot
        partialText = ""
        finalText = ""
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertEquals(null, engine.onPcmChunk(pcm, pcm.size, 15_000L, true, false, false, false, beltMoving = true))
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val emptyNoise = engine.onPcmChunk(pcm, pcm.size, 15_128L, true, false, false, false, beltMoving = true)!!
        assertEquals(System1Decision.Ignore("wake_word_required"), emptyNoise.decision)
        assertEquals("emergencyStopOnly must NEVER run heavy one-shot STT recovery on noise spikes", 0, oneShotCalls)
        assertEquals(2, stopTrips)

        // 5. When beltMoving=false and handsFreeEnabled=false, engine stays completely inactive (returns null)
        partialText = "Emergency stop!"
        finalText = "Emergency stop!"
        val idleRes = engine.onPcmChunk(pcm, pcm.size, 20_000L, false, true, false, false, beltMoving = false)
        assertEquals(null, idleRes)
        assertEquals(2, stopTrips)
    }
}
