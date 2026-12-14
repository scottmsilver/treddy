package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.SpeculativeWorkoutCache
import com.precor.treadmill.data.remote.SteadyStateWorkoutParser
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.models.AppConfig
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import com.precor.treadmill.voice.system1.ManagedSherpaStreamingStt
import com.precor.treadmill.voice.system1.SherpaStreamBackend
import com.precor.treadmill.voice.system1.StreamingSttEngine
import com.precor.treadmill.voice.system1.System1Context
import com.precor.treadmill.voice.system1.System1Decision
import com.precor.treadmill.voice.system1.System1Intent
import com.precor.treadmill.voice.system1.System1IntentClassifier
import com.precor.treadmill.voice.system1.System1Prediction
import com.precor.treadmill.voice.system1.System1UtteranceEngine
import com.precor.treadmill.voice.system1.System1VocabConfig
import com.precor.treadmill.voice.system1.VadEndpointTracker
import com.precor.treadmill.voice.system1.VadEvent
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonPrimitive
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.lang.reflect.Proxy
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

class Sys2LatencyOptimizationTest {

    @Test
    fun `steady state parser builds safe clamped 3-interval programs from digits and spoken words`() {
        val cases = listOf(
            "Give me a 30 minute walk at 3.5 miles per hour" to Triple(1800.0, 3.5, 0.0),
            "Start a 20 minute steady walk at 3 mph and 6 percent incline" to Triple(1200.0, 3.0, 6.0),
            "THIRTY MINUTE WALK AT THREE POINT FIVE MILES PER HOUR" to Triple(1800.0, 3.5, 0.0),
            "twenty minute jog at four point five mph incline three" to Triple(1200.0, 4.5, 3.0),
            "half an hour easy run at 5.5 mph at 1.5% incline" to Triple(1800.0, 5.5, 1.5),
            "20 minutes at 3 mph with 10%" to Triple(1200.0, 3.0, 10.0),
            "10 minute walk at .5 mph" to Triple(600.0, 0.5, 0.0),
            "10 minute walk at point five mph" to Triple(600.0, 0.5, 0.0),
            "1 hour 15 minutes walk at 3.5 mph" to Triple(4500.0, 3.5, 0.0),
            "an hour and 15 minutes easy jog at 4.5 mph" to Triple(4500.0, 4.5, 0.0),
        )
        for ((desc, expected) in cases) {
            val (expSec, expSpeed, expIncline) = expected
            val prog = SteadyStateWorkoutParser.tryBuild(desc)
            assertNotNull("Expected steady-state match for: $desc", prog)
            prog!!
            assertEquals("Expected 3 intervals for $desc", 3, prog.intervals.size)
            assertEquals("Warm-up", prog.intervals[0].name)
            assertEquals("Steady Main", prog.intervals[1].name)
            assertEquals("Cool-down", prog.intervals[2].name)
            assertEquals(expSec, prog.intervals.sumOf { it.duration }, 1e-6)
            assertEquals(expSpeed, prog.intervals[1].speed, 1e-6)
            assertEquals(expIncline, prog.intervals[1].incline, 1e-6)
            for (iv in prog.intervals) {
                assertTrue(iv.duration in 10.0..7200.0)
                assertTrue(iv.speed in 0.5..12.0)
                assertTrue(iv.incline in 0.0..15.0)
                assertEquals("Incline must snap to 0.5% steps", 0.0, (iv.incline * 2.0) % 1.0, 1e-6)
            }
        }
    }

    @Test
    fun `steady state parser rejects interval, hill, HIIT, tempo, pyramid, and out-of-range requests`() {
        val rejected = listOf(
            "Build me a 20 minute hill climb workout at 4 mph",
            "Create a 15 minute HIIT sprint interval session at 8 mph",
            "Make a 25 minute speed pyramid workout peaking around 8 mph",
            "Design a 30 minute 5K tempo run at 6 mph",
            "20 minutes at 8 mph, slow to 2 mph after one minute",
            "20 min at 4 mph then 10 min at 6 mph",
            "30 minute walk at 3 mph with 2% and 8%",
            "20 minute run from 4 to 7 mph",
            "20 minute jog starting at 4 mph",
            "20 minute walk at 3 mph with decline of -10%",
            "20 minute walk at 3 mph at -5%",
            "20 minute walk varying between 2 and 8 mph",
            "20 minute walk at 2-8 mph",
            "5 minute run at 6 mph for a 1 hour workout",
            "20 minute walk", // missing speed
            "walk at 3.5 mph", // missing duration
            "30 minute run at 18 mph", // unsafe speed
            "30 minute walk at 3 mph incline 22 percent", // unsafe incline
            "What cadence should I aim for at 6 mph?",
        )
        for (desc in rejected) {
            assertNull("Must reject non-steady or unsafe request: $desc", SteadyStateWorkoutParser.tryBuild(desc))
        }
    }

    @Test
    fun `shouldTriggerPrewarm fires universally at 256ms post-wake and immediately on non-direct or how-am partials`() {
        assertEquals(256L, System1UtteranceEngine.DUAL_TRACK_PREWARM_SPEECH_MS)
        // < 256 ms blank / direct prefixes do NOT prewarm yet
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("", speechElapsedMs = 200L, postWakeWord = true, beltMoving = true))
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("", speechElapsedMs = 255L, postWakeWord = true, beltMoving = false))
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("how fast", speechElapsedMs = 150L, postWakeWord = true, beltMoving = true))
        // >= 256 ms fires universally regardless of beltMoving, blank STT, or direct prefix
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("", speechElapsedMs = 256L, postWakeWord = true, beltMoving = true))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("", speechElapsedMs = 256L, postWakeWord = true, beltMoving = false))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("how fast", speechElapsedMs = 256L, postWakeWord = true, beltMoving = true))
        // < 256 ms non-direct >= 2-word partials and "how am" prewarm immediately
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("how am", speechElapsedMs = 150L, postWakeWord = true, beltMoving = true))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("build me", speechElapsedMs = 150L, postWakeWord = true, beltMoving = false))
        // Hands-free mode NEVER prewarms
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("", speechElapsedMs = 2_000L, postWakeWord = false, beltMoving = true))
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("build me", speechElapsedMs = 2_000L, postWakeWord = false, beltMoving = false))
    }

    @Test
    fun `speculative workout cache classifies candidates, matches intents, enforces TTL and cancels on stop`() = runBlocking {
        assertTrue(SpeculativeWorkoutCache.isSpeculativeWorkoutCandidate("Build me a 20 minute hill climb workout"))
        assertTrue(SpeculativeWorkoutCache.isSpeculativeWorkoutCandidate("CREATE A FIFTEEN MINUTE HIT SPRINT INTERVAL SESSION"))
        assertFalse("Q&A must not trigger speculative workout gen", SpeculativeWorkoutCache.isSpeculativeWorkoutCandidate("What cadence should I aim for during a 5K?"))
        assertFalse("Steady-state handled locally must not waste REST call", SpeculativeWorkoutCache.isSpeculativeWorkoutCandidate("Give me a 30 minute walk at 3.5 mph"))

        assertTrue(
            SpeculativeWorkoutCache.intentsMatch(
                "CREATE A FIFTEEN MINUTE HIT SPRINT INTERVAL SESSION",
                "15 minute HIIT sprint interval session with recovery jogs",
            ),
        )
        assertFalse(
            "Duration mismatch must reject speculative reuse",
            SpeculativeWorkoutCache.intentsMatch(
                "Create a 15 minute HIIT sprint workout",
                "30 minute HIIT sprint workout",
            ),
        )
        assertFalse(
            "Topic mismatch must reject speculative reuse",
            SpeculativeWorkoutCache.intentsMatch(
                "Build me a 20 minute hill climb",
                "20 minute flat speed pyramid",
            ),
        )

        var nowMs = 1_000L
        val cache = SpeculativeWorkoutCache(ttlMs = 15_000L, clockMs = { nowMs })
        val gate = CompletableDeferred<Program>()
        val sampleProg = Program(name = "Hill Climb", intervals = listOf(Interval("Warm-up", 180.0, 3.0, 1.0), Interval("Climb", 600.0, 4.5, 6.0)))
        cache.launch(this, "Build me a 20 minute hill climb") { gate.await() }
        assertTrue(cache.hasPending)
        nowMs = 1_550L
        gate.complete(sampleProg)

        val hit = cache.tryAwait("20 minute hill climb workout")
        assertNotNull(hit)
        assertEquals("Hill Climb", hit!!.program.name)
        assertEquals(550L, hit.elapsedMs)
        // Single-use consumption
        assertNull(cache.tryAwait("20 minute hill climb workout"))

        // TTL expiry (> 15 s)
        cache.launch(this, "Create a 15 minute HIIT workout") { sampleProg }
        nowMs += 16_000L
        assertNull("Expired speculative workout must not be returned", cache.tryAwait("15 minute HIIT workout"))

        // Stale StopFence cancels cache immediately
        cache.launch(this, "Create a 15 minute HIIT workout") { sampleProg }
        assertNull(cache.tryAwait("15 minute HIIT workout", isStale = { true }))
        assertFalse(cache.hasPending)
    }

    @Test
    fun `tool executor resolves local steady-state first, then speculative hit, then cold REST`() = runBlocking {
        val loadedPrograms = mutableListOf<Program>()
        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, args ->
            when (method.name) {
                "loadProgram" -> {
                    loadedPrograms.add(args[0] as Program)
                    ProgramMessage(running = false)
                }
                "startProgram" -> ProgramMessage(running = true, program = loadedPrograms.lastOrNull())
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi

        val coldCalls = AtomicInteger(0)
        val sources = mutableListOf<String>()
        val cache = SpeculativeWorkoutCache(clockMs = { 5_000L })
        val specProg = Program(name = "Spec HIIT", intervals = listOf(Interval("Warm-up", 180.0, 3.5, 0.0), Interval("Sprint", 60.0, 9.0, 1.0)))
        val coldProg = Program(name = "Cold 5K", intervals = listOf(Interval("Warm-up", 300.0, 4.0, 0.0), Interval("Tempo", 1200.0, 6.5, 1.0)))

        val executor = TreadmillToolExecutor(
            api = fakeApi,
            workoutGenerator = {
                coldCalls.incrementAndGet()
                coldProg
            },
            speculativeWorkoutCache = cache,
            onWorkoutGenerated = { src, _ -> sources.add(src) },
            clockMs = { 5_000L },
        )

        // 1. Steady-state hits local (< 1 ms), zero REST calls
        val r1 = executor.executeTyped(
            "start_workout",
            mapOf("description" to JsonPrimitive("30 minute walk at 3.5 mph and 2 percent incline")),
        )
        assertTrue(r1.succeeded)
        assertEquals(0, coldCalls.get())
        assertEquals("local", sources.last())

        // 2. Creative workout hits in-flight speculative cache, zero cold REST calls
        cache.launch(this, "Create a 15 minute HIIT sprint interval session") { specProg }
        val r2 = executor.executeTyped(
            "start_workout",
            mapOf("description" to JsonPrimitive("15 minute HIIT sprint interval session")),
        )
        assertTrue(r2.succeeded)
        assertEquals(0, coldCalls.get())
        assertEquals("speculative_hit", sources.last())
        assertEquals("Spec HIIT", loadedPrograms.last().name)

        // 3. Uncached creative workout falls back cleanly to cold REST
        val r3 = executor.executeTyped(
            "generate_workout",
            mapOf("description" to JsonPrimitive("Design a 30 minute 5K tempo run")),
        )
        assertTrue(r3.succeeded)
        assertEquals(1, coldCalls.get())
        assertEquals("cold_rest", sources.last())
        assertEquals("Cold 5K", loadedPrograms.last().name)
    }

    @Test
    fun `dual Silero VAD uses 320ms post-wake trailing silence and preserves 576ms hands-free`() {
        assertEquals(10, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES)
        assertEquals(18, VadEndpointTracker.HANDS_FREE_SILENCE_END_FRAMES)

        val tracker = VadEndpointTracker()
        // Post-wake: 2 onset frames -> SPEECH_START, then 10 silent frames -> SPEECH_END
        assertEquals(VadEvent.SILENCE, tracker.onProbability(0.8f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        assertEquals(VadEvent.SPEECH_START, tracker.onProbability(0.8f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        repeat(9) {
            assertEquals(VadEvent.SPEECH_CONTINUE, tracker.onProbability(0.1f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        }
        assertEquals(VadEvent.SPEECH_END, tracker.onProbability(0.1f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))

        // Hands-free: still stays active at frame 10..17, endpoints only on frame 18 (576 ms)
        assertEquals(VadEvent.SILENCE, tracker.onProbability(0.8f, VadEndpointTracker.HANDS_FREE_SILENCE_END_FRAMES))
        assertEquals(VadEvent.SPEECH_START, tracker.onProbability(0.8f, VadEndpointTracker.HANDS_FREE_SILENCE_END_FRAMES))
        repeat(17) {
            assertEquals(VadEvent.SPEECH_CONTINUE, tracker.onProbability(0.1f, VadEndpointTracker.HANDS_FREE_SILENCE_END_FRAMES))
        }
        assertEquals(VadEvent.SPEECH_END, tracker.onProbability(0.1f, VadEndpointTracker.HANDS_FREE_SILENCE_END_FRAMES))
    }

    @Test
    fun `prewarm trigger and fast text escalation gate handle clean, direct, and clipped partials safely`() {
        // Direct System 1 prefixes do NOT trigger prewarm before DUAL_TRACK_PREWARM_SPEECH_MS (256 ms)
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("speed five", speechElapsedMs = 200L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("stop now", speechElapsedMs = 200L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("make it faster", speechElapsedMs = 200L, postWakeWord = true))
        // Universal dual-track prewarm fires at >= 256 ms even for direct prefixes
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("speed five", speechElapsedMs = 256L, postWakeWord = true))
        // Non-direct >= 2-word post-wake partials trigger prewarm immediately (< 256 ms)
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("build me", speechElapsedMs = 150L, postWakeWord = true))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("create a", speechElapsedMs = 150L, postWakeWord = true))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("should i", speechElapsedMs = 150L, postWakeWord = true))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("how am", speechElapsedMs = 150L, postWakeWord = true))
        // Hands-free mode NEVER prewarms
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("build me a workout", speechElapsedMs = 2_000L, postWakeWord = false))
        // Longer >= 256 ms Q&A starting with "how"/"what" DOES prewarm
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("how do i know if", speechElapsedMs = 1_300L, postWakeWord = true))

        // Fast text escalation gate
        assertTrue(System1UtteranceEngine.shouldUseFastTextEscalation("Build me a 20 minute hill climb", "classified_escalate"))
        assertTrue(System1UtteranceEngine.shouldUseFastTextEscalation("I want a beginner 30 minute walk", "classified_escalate"))
        assertTrue(System1UtteranceEngine.shouldUseFastTextEscalation("Create a 15 minute HIIT workout", "classified_escalate"))
        assertFalse(System1UtteranceEngine.shouldUseFastTextEscalation("", "post_wake_silence_timeout"))
        assertFalse(System1UtteranceEngine.shouldUseFastTextEscalation("hello there", "post_wake_silence_timeout"))
        assertFalse(System1UtteranceEngine.shouldUseFastTextEscalation("hello there", "sys1_error"))
        assertFalse("Dual-track mid-utterance escalation must never use fast-text", System1UtteranceEngine.shouldUseFastTextEscalation("give me a sixty minute walk", "dual_track_race"))
        assertFalse("midUtterance=true must never use fast-text", System1UtteranceEngine.shouldUseFastTextEscalation("give me a sixty minute walk", "classified_escalate", midUtterance = true))
        assertFalse("Single word falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("faster", "low_confidence"))
        assertFalse("Clipped leading fragment falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("t a twenty minute hill workout", "classified_escalate"))
        assertFalse("Clipped 've k' fragment falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("ve k training run", "classified_escalate"))
        assertFalse("Odd -teen digit duration falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("Build me a 13 minute hill climb", "classified_escalate"))
        assertFalse("Odd -teen word duration falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("Build me a seventeen min tempo run", "classified_escalate"))

        // End-to-end engine emits onPrewarmSystem2 ONCE per post-wake utterance and records vadEndMs=320
        var prewarmCount = 0
        var partialText = "build me"
        val vadQueue = ArrayDeque<List<VadEvent>>()
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable: Boolean = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = partialText
            override fun finishUtterance(): String = "build me a twenty minute hill climb"
            override fun reset() {}
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = fakeStt,
            router = null,
            onPrewarmSystem2 = { prewarmCount++ },
        )
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertNull(engine.onPcmChunk(ByteArray(32), 32, 1_300L, true, false, false, true))
        assertEquals(1, prewarmCount)
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        partialText = "build me a twenty minute"
        assertNull(engine.onPcmChunk(ByteArray(32), 32, 1_500L, true, false, false, true))
        assertEquals("Prewarm must fire at most once per utterance", 1, prewarmCount)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val res = engine.onPcmChunk(ByteArray(32), 32, 1_820L, true, false, false, true)
        assertNotNull(res)
        assertTrue(res!!.decision is System1Decision.EscalateToSystem2)
        assertEquals(320L, res.vadEndMs)
    }

    @Test
    fun `prewarm idle timeout, responseSchema, and VOICE_LATENCY telemetry wiring match spec`() {
        assertEquals(8_000L, VoiceViewModel.PREWARM_IDLE_TIMEOUT_MS)
        assertTrue(
            "Workout prompt must explicitly specify whole SECONDS",
            GeminiDirectClient.PROGRAM_GENERATION_SYSTEM_PROMPT.contains("SECONDS"),
        )
        assertNotNull(GeminiDirectClient.PROGRAM_RESPONSE_SCHEMA["properties"])

        val voiceVm = File("src/main/java/com/precor/treadmill/ui/viewmodel/VoiceViewModel.kt").readText()
        assertTrue("VoiceViewModel must expose prewarmSystem2()", voiceVm.contains("fun prewarmSystem2()"))
        assertTrue("VoiceViewModel must expose cancelPrewarm()", voiceVm.contains("fun cancelPrewarm()"))
        assertTrue("VoiceViewModel must expose seedPostWakePrewarmAudio()", voiceVm.contains("fun seedPostWakePrewarmAudio("))
        assertTrue("VoiceViewModel must expose submitPostWakePcm16()", voiceVm.contains("fun submitPostWakePcm16("))
        assertTrue("VoiceViewModel must log live_pcm and dual_track_live_pcm escalation modes", voiceVm.contains("escalateMode = \"live_pcm\"") && voiceVm.contains("escalateMode = \"dual_track_live_pcm\""))
        assertTrue("VoiceViewModel must expose midUtteranceTurnActive", voiceVm.contains("val midUtteranceTurnActive: StateFlow<Boolean>"))
        assertTrue("VoiceViewModel must gate prewarm FunctionBridge on promotionGeneration", voiceVm.contains("promotionGeneration.await()"))
        assertTrue("VoiceViewModel must log structured VOICE_LATENCY metrics", voiceVm.contains("LATENCY_TAG = \"VOICE_LATENCY\""))
        assertTrue("VoiceViewModel must guard single-use ephemeral tokens from speculative prewarm", voiceVm.contains("resolved.authMode == GeminiLiveAuthMode.EPHEMERAL_TOKEN"))

        val activity = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        assertTrue("MainActivity must collect sys1.prewarmEvents", activity.contains("sys1.prewarmEvents.collect"))
        assertTrue("MainActivity must seed prewarm utterance buffer from post-wake pre-roll", activity.contains("voiceViewModel.seedPostWakePrewarmAudio("))
        assertTrue("MainActivity must forward live post-wake PCM into VoiceViewModel", activity.contains("voiceViewModel.submitPostWakePcm16("))
        assertTrue("MainActivity must combine toolCallActive and midUtteranceTurnActive", activity.contains("voiceViewModel.midUtteranceTurnActive"))
        assertTrue("MainActivity must pass escalatedText to activateAfterWakeWord", activity.contains("escalatedText = fastText"))
        assertTrue("MainActivity must pass midUtterance to activateAfterWakeWord", activity.contains("midUtterance = result.midUtteranceEscalation"))
        assertTrue("MainActivity must pass truncatedByMaxLength to shouldUseFastTextEscalation", activity.contains("truncated = result.truncatedByMaxLength"))
        val prewarmCodeOnly = voiceVm.substringAfter("fun prewarmSystem2()")
            .substringBefore("fun cancelPrewarm()")
            .lines()
            .filterNot { it.trimStart().startsWith("//") }
            .joinToString("\n")
        assertFalse("prewarmSystem2 must never call api.getConfig() (single-use Pi token safety)", prewarmCodeOnly.contains("api.getConfig()"))
        assertTrue("CONNECTED fast-text path must drain post-escalation live audio instead of clearing it", voiceVm.contains("client.sendTextPrompt(escalated, endTurnSignal = true)\n                                    drainPendingAudioLocked(client)"))
    }

    @Test
    fun `managed sherpa stt reuses warm stream after clean finish and recreates fresh stream on mid-utterance abort`() {
        var nextId = 0
        val created = mutableListOf<Int>()
        val released = mutableListOf<Int>()
        val resetCalls = mutableListOf<Int>()
        val acceptedLens = mutableListOf<Pair<Int, Int>>()

        val backend = object : SherpaStreamBackend<Int> {
            override fun createStream(): Int = (++nextId).also { created.add(it) }
            override fun acceptWaveform(stream: Int, samples: FloatArray, sampleRate: Int) {
                acceptedLens.add(stream to samples.size)
            }
            override fun isReady(stream: Int): Boolean = false
            override fun decode(stream: Int) {}
            override fun getResultText(stream: Int): String = "speed five"
            override fun reset(stream: Int) { resetCalls.add(stream) }
            override fun releaseStream(stream: Int) { released.add(stream) }
            override fun releaseRecognizer() {}
        }

        val stt = ManagedSherpaStreamingStt(backend)
        assertEquals(listOf(1), created)

        // Normal completed utterance: drains 500 ms tail silence, resets stream #1, and subsequent reset() keeps stream #1 warm.
        stt.beginUtterance()
        stt.acceptPcm16(ByteArray(320), 320)
        assertEquals("speed five", stt.finishUtterance())
        assertEquals(ManagedSherpaStreamingStt.TAIL_SILENCE_SAMPLES, acceptedLens.last().second)
        stt.reset()
        assertEquals("Cleanly finished utterance must reuse warm stream #1", listOf(1), created)
        assertTrue("No stream should be released on clean reset", released.isEmpty())

        // Mid-utterance cancel / StopFence (no finishUtterance): reset() MUST release dirty stream #1 and create fresh stream #2 (warmed!).
        stt.beginUtterance()
        stt.acceptPcm16(ByteArray(320), 320)
        stt.reset()
        assertEquals("Mid-utterance abort must allocate fresh stream #2", listOf(1, 2), created)
        assertEquals("Dirty stream #1 must be released", listOf(1), released)
        assertTrue(
            "Recreated stream #2 must be warmed with WARMUP_SAMPLES before first speech",
            acceptedLens.any { it.first == 2 && it.second == ManagedSherpaStreamingStt.WARMUP_SAMPLES },
        )

        // Dirty beginUtterance() without reset() also recreates fresh stream #3.
        stt.acceptPcm16(ByteArray(320), 320)
        stt.beginUtterance()
        assertEquals(listOf(1, 2, 3), created)
        assertEquals(listOf(1, 2), released)
        stt.close()
        assertEquals(listOf(1, 2, 3), released)
    }

    @Test
    fun `speculative workout cache invalidates on StopFence trip, rejects speed or incline mismatch, and never falls back to cold REST when stale`() = runBlocking {
        assertFalse(
            "Explicit speed mismatch must reject speculative reuse",
            SpeculativeWorkoutCache.intentsMatch(
                "Build a 20 minute interval workout peaking at 8 mph",
                "20 minute interval workout peaking at 4 mph",
            ),
        )
        assertFalse(
            "Reversed speed sequence (10 -> 2 mph vs 2 -> 10 mph) must NOT match",
            SpeculativeWorkoutCache.intentsMatch(
                "20 minute interval workout from 10 mph down to 2 mph",
                "20 minute interval workout from 2 mph up to 10 mph",
            ),
        )
        assertFalse(
            "Explicit incline mismatch must reject speculative reuse",
            SpeculativeWorkoutCache.intentsMatch(
                "Build a 20 minute hill climb at 10% incline",
                "20 minute hill climb at 2% incline",
            ),
        )

        val fence = StopFence()
        val cache = SpeculativeWorkoutCache(stopFence = fence, clockMs = { 1_000L })
        val sampleProg = Program(name = "Hill Climb", intervals = listOf(Interval("Warm-up", 180.0, 3.0, 1.0), Interval("Climb", 600.0, 4.5, 6.0)))
        cache.launch(this, "Build me a 20 minute hill climb") { sampleProg }

        // Dashboard STOP trips StopFence directly without calling cancelAll()
        fence.trip()
        assertNull("StopFence trip must invalidate cached speculative workout", cache.tryAwait("20 minute hill climb workout"))

        // Stop tripping WHILE awaiting tryAwait() must refuse and NOT fall back to cold REST generator!
        val gate = CompletableDeferred<Program>()
        val coldCalls = AtomicInteger(0)
        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ -> error("API must not be called when stale: ${method.name}") } as TreadmillApi
        val staleFence = StopFence()
        val startEpoch = staleFence.current()
        val cache2 = SpeculativeWorkoutCache(stopFence = staleFence, clockMs = { 2_000L })
        cache2.launch(this, "Build me a 20 minute hill climb", stopEpoch = startEpoch) {
            staleFence.trip() // simulate STOP arriving while speculative REST is in flight
            gate.complete(sampleProg)
            sampleProg
        }
        val executor = TreadmillToolExecutor(
            api = fakeApi,
            workoutGenerator = {
                coldCalls.incrementAndGet()
                sampleProg
            },
            speculativeWorkoutCache = cache2,
            clockMs = { 2_000L },
        )
        val res = executor.executeTyped(
            "start_workout",
            mapOf("description" to JsonPrimitive("20 minute hill climb workout")),
            isStale = { staleFence.isStale(startEpoch) },
        )
        assertFalse(res.succeeded)
        assertEquals(TreadmillToolExecutor.STALE_STOP_REFUSAL, res.message)
        assertEquals("Cold REST generator must NOT run after Stop tripped during tryAwait", 0, coldCalls.get())
    }

    @Test
    fun `max-utterance 6s cutoff emits SPEECH_END_TRUNCATED and forces PCM fallback instead of fast-text`() {
        val tracker = VadEndpointTracker(maxUtteranceFrames = 5)
        assertEquals(VadEvent.SILENCE, tracker.onProbability(0.9f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        assertEquals(VadEvent.SPEECH_START, tracker.onProbability(0.9f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        assertEquals(VadEvent.SPEECH_CONTINUE, tracker.onProbability(0.9f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        assertEquals(VadEvent.SPEECH_CONTINUE, tracker.onProbability(0.9f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        assertEquals(VadEvent.SPEECH_END_TRUNCATED, tracker.onProbability(0.9f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))

        assertFalse(
            "Truncated 6s utterance must fall back to PCM replay",
            System1UtteranceEngine.shouldUseFastTextEscalation(
                transcript = "Build me a twenty minute hill climb workout with",
                reason = "classified_escalate",
                truncated = true,
            ),
        )

        val vadQueue = ArrayDeque<List<VadEvent>>()
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable: Boolean = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = "build me a long"
            override fun finishUtterance(): String = "build me a long multi part workout"
            override fun reset() {}
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = fakeStt,
            router = null,
        )
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertNull(engine.onPcmChunk(ByteArray(32), 32, 1_300L, true, false, false, true))
        vadQueue.addLast(listOf(VadEvent.SPEECH_END_TRUNCATED))
        val res = engine.onPcmChunk(ByteArray(32), 32, 7_300L, true, false, false, true)
        assertNotNull(res)
        assertTrue(res!!.truncatedByMaxLength)
        assertEquals(0L, res.vadEndMs)
        assertFalse(
            System1UtteranceEngine.shouldUseFastTextEscalation(
                res.transcript,
                (res.decision as System1Decision.EscalateToSystem2).reason,
                res.truncatedByMaxLength,
            ),
        )
    }

    @Test
    fun `gemini live send_to_first_ms stays anchored to sendTextPrompt even when silent mic chunks stream afterward`() {
        val fakeNow = AtomicLong(1_000L)
        val measuredLatency = AtomicLong(-1L)
        val latch = CountDownLatch(1)
        lateinit var capturedListener: WebSocketListener
        lateinit var fakeWs: WebSocket

        fakeWs = object : WebSocket {
            override fun request(): Request = Request.Builder().url("https://example.com").build()
            override fun queueSize(): Long = 0L
            override fun send(text: String): Boolean = true
            override fun send(bytes: ByteString): Boolean = true
            override fun close(code: Int, reason: String?): Boolean = true
            override fun cancel() {}
        }

        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

        val connectedLatch = CountDownLatch(1)
        val client = GeminiLiveClient(
            apiKey = "AIzaSyTestKey1234567890",
            model = "gemini-4-live",
            voice = "Kore",
            callbacks = object : GeminiLiveCallbacks {
                override fun onStateChange(state: ClientState) {
                    if (state == ClientState.CONNECTED) connectedLatch.countDown()
                }
                override fun onAudioChunk(pcmBase64: String) {}
                override fun onSpeakingStart() {}
                override fun onSpeakingEnd() {}
                override fun onInterrupted() {}
                override fun onError(msg: String) {}
            },
            functionBridge = FunctionBridge(api = fakeApi),
            authMode = GeminiLiveAuthMode.DIRECT_API_KEY,
            webSocketFactory = { _, _, listener ->
                capturedListener = listener
                fakeWs
            },
            debugLog = {},
            infoLog = { _, _ -> },
            errorLog = {},
            elapsedRealtime = { fakeNow.get() },
            terminalCallbackDispatch = { it() },
        )
        client.onFirstResponseLatency = { ms ->
            measuredLatency.set(ms)
            latch.countDown()
        }

        client.connect()
        capturedListener.onOpen(fakeWs, Response.Builder().request(fakeWs.request()).protocol(okhttp3.Protocol.HTTP_1_1).code(101).message("Switching").build())
        capturedListener.onMessage(fakeWs, """{"setupComplete":{}}""")
        assertTrue(connectedLatch.await(3, TimeUnit.SECONDS))

        // Send fast-text prompt at t=1000
        fakeNow.set(1_000L)
        client.sendTextPrompt("What cadence should I aim for?", endTurnSignal = true)

        // Stream 3 silent mic chunks at t=1200, 1400, 1600 BEFORE server responds
        fakeNow.set(1_200L)
        client.sendAudio("AAAA")
        fakeNow.set(1_400L)
        client.sendAudio("AAAA")
        fakeNow.set(1_600L)
        client.sendAudio("AAAA")

        // Server responds with first audio chunk at t=1900 -> delta MUST be 900ms, NOT 300ms!
        fakeNow.set(1_900L)
        capturedListener.onMessage(
            fakeWs,
            """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"BBBB"}}]}}}""",
        )
        assertTrue(latch.await(3, TimeUnit.SECONDS))
        assertEquals("send_to_first_ms must stay anchored to sendTextPrompt()", 900L, measuredLatency.get())
        client.disconnect()
    }

    @Test
    fun `max-utterance 6s cutoff blocks local non-stop motion commands while preserving emergency STOP`() {
        val fakeRouter = object : System1IntentClassifier {
            override val isAvailable: Boolean = true
            override val config: System1VocabConfig = System1VocabConfig(
                vocab = emptyMap(),
                labels = System1Intent.entries,
                maxLen = 32,
                handsFreeThresholds = System1VocabConfig.DEFAULT_HANDS_FREE_THRESHOLDS,
                postWakeThresholds = System1VocabConfig.DEFAULT_POST_WAKE_THRESHOLDS,
            )
            override fun classify(transcript: String, context: System1Context): System1Prediction =
                if (transcript.contains("stop")) {
                    System1Prediction(System1Intent.STOP, 0.99f, 0.01f)
                } else {
                    System1Prediction(System1Intent.SET_SPEED, 0.99f, 0.01f)
                }
            override fun close() {}
        }

        var transcript = "set speed to 8"
        val vadQueue = ArrayDeque<List<VadEvent>>()
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable: Boolean = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = transcript
            override fun finishUtterance(): String = transcript
            override fun reset() {}
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = fakeStt,
            router = fakeRouter,
        )

        // Post-wake 6s cutoff on SET_SPEED -> MUST escalate to System 2 (not actuate speed locally)
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        engine.onPcmChunk(ByteArray(32), 32, 1_300L, true, false, false, true)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END_TRUNCATED))
        val postWakeRes = engine.onPcmChunk(ByteArray(32), 32, 7_300L, true, false, false, true)
        assertNotNull(postWakeRes)
        assertTrue(postWakeRes!!.decision is System1Decision.EscalateToSystem2)
        assertEquals("max_utterance_truncated", (postWakeRes.decision as System1Decision.EscalateToSystem2).reason)

        // Hands-free 6s cutoff on SET_SPEED -> MUST ignore (never actuate partial motion)
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        engine.onPcmChunk(ByteArray(32), 32, 8_000L, true, false, false, true)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END_TRUNCATED))
        val handsFreeRes = engine.onPcmChunk(ByteArray(32), 32, 14_000L, true, false, false, true)
        assertNotNull(handsFreeRes)
        assertTrue(handsFreeRes!!.decision is System1Decision.Ignore)

        // Hands-free 6s cutoff on STOP -> MUST still execute STOP for safety
        transcript = "stop"
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        engine.onPcmChunk(ByteArray(32), 32, 15_000L, true, false, false, true)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END_TRUNCATED))
        val stopRes = engine.onPcmChunk(ByteArray(32), 32, 21_000L, true, false, false, true)
        assertNotNull(stopRes)
        assertTrue(stopRes!!.decision is System1Decision.ExecuteLocal)
        assertEquals(System1Intent.STOP, (stopRes.decision as System1Decision.ExecuteLocal).intent)
    }

    @Test
    fun `gemini live updateStateContext during handshake never sends unsolicited WS turn and piggybacks on next prompt`() {
        val sentFrames = mutableListOf<String>()
        lateinit var capturedListener: WebSocketListener
        val fakeWs = object : WebSocket {
            override fun request(): Request = Request.Builder().url("https://example.com").build()
            override fun queueSize(): Long = 0L
            override fun send(text: String): Boolean {
                synchronized(sentFrames) { sentFrames.add(text) }
                return true
            }
            override fun send(bytes: ByteString): Boolean = true
            override fun close(code: Int, reason: String?): Boolean = true
            override fun cancel() {}
        }
        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi
        val connectedLatch = CountDownLatch(1)
        val client = GeminiLiveClient(
            apiKey = "AIzaSyTestKey1234567890",
            model = "gemini-4-live",
            voice = "Kore",
            callbacks = object : GeminiLiveCallbacks {
                override fun onStateChange(state: ClientState) {
                    if (state == ClientState.CONNECTED) connectedLatch.countDown()
                }
                override fun onAudioChunk(pcmBase64: String) {}
                override fun onSpeakingStart() {}
                override fun onSpeakingEnd() {}
                override fun onInterrupted() {}
                override fun onError(msg: String) {}
            },
            functionBridge = FunctionBridge(api = fakeApi),
            stateContext = "Speed: 0.0 mph\nIncline: 0.0%",
            authMode = GeminiLiveAuthMode.DIRECT_API_KEY,
            webSocketFactory = { _, _, listener ->
                capturedListener = listener
                fakeWs
            },
            debugLog = {},
            infoLog = { _, _ -> },
            errorLog = {},
            elapsedRealtime = { 1_000L },
            terminalCallbackDispatch = { it() },
        )

        client.connect()
        capturedListener.onOpen(fakeWs, Response.Builder().request(fakeWs.request()).protocol(okhttp3.Protocol.HTTP_1_1).code(101).message("Switching").build())
        // Treadmill speed changes mid-handshake (after setup sent with 0.0 mph, before setupComplete)
        client.updateStateContext("Speed: 5.5 mph\nIncline: 2.0%")
        capturedListener.onMessage(fakeWs, """{"setupComplete":{}}""")
        assertTrue(connectedLatch.await(3, TimeUnit.SECONDS))

        // Zero unsolicited [State update] frames may be pushed on setupComplete or idle update
        client.updateStateContext("Speed: 5.5 mph\nIncline: 2.0%")
        assertEquals(
            "Handshake state change must NOT push unsolicited WS turn on setupComplete",
            0,
            synchronized(sentFrames) { sentFrames.count { it.contains("Speed: 5.5 mph") } },
        )

        // Next explicit sendTextPrompt MUST carry the changed handshake state once (not lost/deduplicated)
        client.sendTextPrompt("How fast am I going?")
        val promptFrames = synchronized(sentFrames) {
            sentFrames.filter { it.contains("Speed: 5.5 mph") }
        }
        assertEquals("Handshake state update must piggyback on the next user prompt", 1, promptFrames.size)
        assertTrue(promptFrames.single().contains("How fast am I going?"))
        client.disconnect()
    }

    @Test
    fun `voice state PROCESSING transitions, silent turn recovery, live fast-command gating, and VoiceGlyph invariants`() {
        var fakeClock = 1_000L
        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi
        val vm = VoiceViewModel(
            api = fakeApi,
            okHttpClient = okhttp3.OkHttpClient(),
            clockMs = { fakeClock },
        )
        vm.setVoiceInputEnabled(true)

        val callbacks = vm.activateLiveCallbacksForTest(initialState = VoiceState.LISTENING)
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)
        assertTrue("Active Live LISTENING must allow fast local commands", vm.isLiveListeningForFastCommands)

        // 1. Server VAD ACTIVITY_END -> immediate PROCESSING (speaker silent, fast commands stay eligible)
        fakeClock += 500L
        callbacks.onUserSpeechEnd()
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)
        assertTrue("PROCESSING without active tool call keeps fast local commands eligible", vm.isLiveListeningForFastCommands)

        // 2. Silent turnComplete (0 audio chunks) -> guaranteed exit back to LISTENING (zero wedging!)
        fakeClock += 400L
        callbacks.onTurnCompleteWithoutSpeech()
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        // 3. onToolCallStart -> PROCESSING + toolCallActive=true + fast commands disabled
        fakeClock += 300L
        callbacks.onToolCallStart()
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)
        assertTrue(vm.toolCallActive.value)
        assertFalse("Fast local commands must pause during active tool execution", vm.isLiveListeningForFastCommands)

        // 4. onToolCallEnd -> stays PROCESSING while awaiting spoken reply, toolCallActive=false
        fakeClock += 300L
        callbacks.onToolCallEnd()
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)
        assertFalse(vm.toolCallActive.value)
        assertTrue(vm.isLiveListeningForFastCommands)

        // 5. onSpeakingStart -> SPEAKING + fast commands strictly disabled
        callbacks.onSpeakingStart()
        assertEquals(VoiceState.SPEAKING, vm.voiceState.value)
        assertFalse("Fast local commands must NEVER run while Gemini is SPEAKING", vm.isLiveListeningForFastCommands)

        // 6. toggle() during PROCESSING cleanly ends the session back to IDLE
        val callbacks2 = vm.activateLiveCallbacksForTest(initialState = VoiceState.PROCESSING)
        assertEquals(VoiceState.PROCESSING, vm.voiceState.value)
        vm.toggle()
        assertEquals(VoiceState.IDLE, vm.voiceState.value)
        assertFalse(vm.isLiveListeningForFastCommands)
        // Late stale callback on old generation must not move IDLE back to PROCESSING
        callbacks2.onUserSpeechEnd()
        assertEquals(VoiceState.IDLE, vm.voiceState.value)

        // 7. GeminiLiveClient emits onUserSpeechEnd on ACTIVITY_END and onTurnCompleteWithoutSpeech on silent turnComplete
        var userSpeechEnds = 0
        var silentTurnCompletes = 0
        lateinit var capturedListener: WebSocketListener
        val fakeWs = object : WebSocket {
            override fun request(): Request = Request.Builder().url("https://example.com").build()
            override fun queueSize(): Long = 0L
            override fun send(text: String): Boolean = true
            override fun send(bytes: ByteString): Boolean = true
            override fun close(code: Int, reason: String?): Boolean = true
            override fun cancel() {}
        }
        val speechEndLatch = CountDownLatch(1)
        val silentTurnLatch = CountDownLatch(1)
        val client = GeminiLiveClient(
            apiKey = "AIzaSyTestKey1234567890",
            model = "gemini-4-live",
            voice = "Kore",
            callbacks = object : GeminiLiveCallbacks {
                override fun onStateChange(state: ClientState) {}
                override fun onAudioChunk(pcmBase64: String) {}
                override fun onSpeakingStart() {}
                override fun onSpeakingEnd() {}
                override fun onInterrupted() {}
                override fun onError(msg: String) {}
                override fun onUserSpeechEnd() {
                    userSpeechEnds++
                    speechEndLatch.countDown()
                }
                override fun onTurnCompleteWithoutSpeech() {
                    silentTurnCompletes++
                    silentTurnLatch.countDown()
                }
            },
            functionBridge = FunctionBridge(api = fakeApi),
            authMode = GeminiLiveAuthMode.DIRECT_API_KEY,
            webSocketFactory = { _, _, listener ->
                capturedListener = listener
                fakeWs
            },
            debugLog = {},
            infoLog = { _, _ -> },
            errorLog = {},
            elapsedRealtime = { 1_000L },
            terminalCallbackDispatch = { it() },
        )
        client.connect()
        capturedListener.onOpen(fakeWs, Response.Builder().request(fakeWs.request()).protocol(okhttp3.Protocol.HTTP_1_1).code(101).message("Switching").build())
        capturedListener.onMessage(fakeWs, """{"setupComplete":{}}""")
        capturedListener.onMessage(fakeWs, """{"voiceActivity":{"voiceActivityType":"ACTIVITY_END"}}""")
        capturedListener.onMessage(fakeWs, """{"serverContent":{"turnComplete":true}}""")
        assertTrue(speechEndLatch.await(3, TimeUnit.SECONDS))
        assertTrue(silentTurnLatch.await(3, TimeUnit.SECONDS))
        assertEquals(1, userSpeechEnds)
        assertEquals(1, silentTurnCompletes)
        client.disconnect()

        // 8. VoiceGlyph / UI invariants: 0.00 fps in IDLE, monochrome uniform tint across active states,
        //    zero Icons.Default.Mic, zero visible state text labels in BottomBar/NavRail
        val glyphSrc = File("src/main/java/com/precor/treadmill/ui/components/VoiceGlyph.kt").readText()
        assertTrue(
            "VoiceWaveformGlyph must return before rememberInfiniteTransition when IDLE",
            glyphSrc.indexOf("if (voiceState == VoiceState.IDLE)") in 1 until glyphSrc.indexOf("rememberInfiniteTransition("),
        )
        val idleC = androidx.compose.ui.graphics.Color(0x59E8E4DF)
        val activeC = androidx.compose.ui.graphics.Color(0xFFE8E4DF)
        assertEquals(idleC, com.precor.treadmill.ui.components.voiceStateTint(VoiceState.IDLE, idleColor = idleC, activeColor = activeC))
        for (activeState in listOf(VoiceState.CONNECTING, VoiceState.LISTENING, VoiceState.PROCESSING, VoiceState.SPEAKING)) {
            assertEquals(
                "All active states must share one uniform color without state-color jumping ($activeState)",
                activeC,
                com.precor.treadmill.ui.components.voiceStateTint(activeState, idleColor = idleC, activeColor = activeC),
            )
            assertEquals(
                "Default uniform white tint for $activeState",
                androidx.compose.ui.graphics.Color.White,
                com.precor.treadmill.ui.components.voiceStateTint(activeState),
            )
        }
        val bottomBarSrc = File("src/main/java/com/precor/treadmill/ui/screens/running/BottomBar.kt").readText()
        val navRailSrc = File("src/main/java/com/precor/treadmill/ui/components/NavRail.kt").readText()
        val voiceOverlaySrc = File("src/main/java/com/precor/treadmill/ui/components/VoiceOverlay.kt").readText()
        assertFalse("BottomBar must replace Icons.Default.Mic with VoiceWaveformGlyph", bottomBarSrc.contains("Icons.Default.Mic"))
        assertFalse("NavRail must replace Icons.Default.Mic with VoiceWaveformGlyph", navRailSrc.contains("Icons.Default.Mic"))
        assertTrue(bottomBarSrc.contains("VoiceWaveformGlyph("))
        assertTrue(navRailSrc.contains("VoiceWaveformGlyph("))
        val voiceButtonBody = bottomBarSrc.substringAfter("private fun VoiceButton(").substringBefore("\n/**")
        assertFalse("VoiceButton must not use LegibleGlassPanel box scrim", voiceButtonBody.contains("LegibleGlassPanel"))
        assertFalse("VoiceButton must not use RoundedCornerShape", voiceButtonBody.contains("RoundedCornerShape"))
        assertFalse("BottomBar VoiceButton must not draw an outline border", voiceButtonBody.contains(".border("))
        assertTrue("VoiceButton must render as standalone CircleShape orb", voiceButtonBody.contains("CircleShape"))
        for (forbidden in listOf("\"Listening\"", "\"Thinking\"", "\"Processing\"", "\"Speaking\"", "\"Connecting")) {
            assertFalse("BottomBar VoiceButton must not render visible state text $forbidden", voiceButtonBody.contains(forbidden))
            assertFalse("NavRail VoiceTabItem must not switch tab label to $forbidden", navRailSrc.contains(forbidden))
        }
        assertTrue("NavRail VoiceTabItem must keep fixed \"Voice\" label", navRailSrc.contains("text = \"Voice\""))
        assertFalse("VoiceOverlay must not use multi-color VoiceThinkingAmber palette", voiceOverlaySrc.contains("VoiceThinkingAmber"))

        // 9. Silent turn after deferred-mic text prompt MUST start deferred mic capture!
        var deferredMicStarts = 0
        val deferredCallbacks = vm.activateLiveCallbacksForTest(
            initialState = VoiceState.PROCESSING,
            micAlreadyActive = false,
            onDeferredMicStart = { deferredMicStarts++ },
        )
        deferredCallbacks.onTurnCompleteWithoutSpeech()
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)
        assertEquals("Silent turn must start deferred mic capture", 1, deferredMicStarts)

        // 10. P0 belt-safety gating on isLiveProgramPausedAtRest: requires live WS connected, emulate=true,
        //     emuSpeed==0, AND exact physical speed <= 0.05 (never truncating 0.09 mph to 0.0!).
        fun statusMsg(emulate: Boolean, emuSpeed: Int, speed: Double?) =
            com.precor.treadmill.data.remote.models.StatusMessage(
                proxy = !emulate,
                emulate = emulate,
                emuSpeed = emuSpeed,
                emuSpeedMph = emuSpeed / 10.0,
                emuIncline = 0.0,
                speed = speed,
                treadmillConnected = true,
            )
        val pausedProgram = ProgramMessage(running = true, paused = true, totalDuration = 600.0)
        // Disconnected -> false even when paused at 0
        vm.updateTreadmillState(
            status = statusMsg(emulate = true, emuSpeed = 0, speed = 0.0),
            program = pausedProgram,
        )
        assertFalse("Disconnected WS must NEVER shortcut STOP", vm.isLiveProgramPausedAtRest())

        // Connected + emulate + emuSpeed==0 + physicalSpeed==0.0 -> true
        vm.setServerConnectedForTest(true)
        vm.updateTreadmillState(
            status = statusMsg(emulate = true, emuSpeed = 0, speed = 0.0),
            program = pausedProgram,
        )
        assertTrue(vm.isLiveProgramPausedAtRest())

        // Physical speed 0.09 mph (would truncate to 0.0 in tenths!) -> MUST return false so STOP fires!
        vm.updateTreadmillState(
            status = statusMsg(emulate = true, emuSpeed = 0, speed = 0.09),
            program = pausedProgram,
        )
        assertFalse("Non-zero physical speed 0.09 mph must NEVER be truncated to rest", vm.isLiveProgramPausedAtRest())

        // Proxy mode (emulate=false) -> MUST return false so physical treadmill always gets STOP!
        vm.updateTreadmillState(
            status = statusMsg(emulate = false, emuSpeed = 0, speed = 0.0),
            program = pausedProgram,
        )
        assertFalse("Proxy mode must NEVER shortcut STOP", vm.isLiveProgramPausedAtRest())

        // 11. Verifier #386 source guards: STOP preemption, AudioPlayer echo guard, bare-wake PROCESSING guard, caches
        val activitySrc = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        assertTrue("MainActivity must never drop Live safety STOP/PAUSE", activitySrc.contains("val allowLiveSafetyStop = isSafetyStopOrPause && hasActiveLiveSession"))
        assertTrue("MainActivity must wait for !isGeminiAudioPlaying before echo tail", activitySrc.contains("while (voiceViewModel.isGeminiAudioPlaying)"))
        assertTrue("MainActivity wakeWordRearmJob must guard !localTtsSpeaking", activitySrc.contains("!localTtsSpeaking &&\n                                    voiceViewModel.voiceState.value == VoiceState.IDLE"))
        val voiceVmSrc = File("src/main/java/com/precor/treadmill/ui/viewmodel/VoiceViewModel.kt").readText()
        assertTrue(
            "Bare wake and mid-utterance handoffs must not falsely enter PROCESSING",
            voiceVmSrc.contains("val isCompletedUtteranceEscalation = !midUtterance && (effectiveCleanText != null || vadEndMs > 0L)"),
        )
        val mapSrc = File("src/main/java/com/precor/treadmill/ui/screens/running/RidgelineMap.kt").readText()
        assertTrue("RidgelineMap must cache SPEED_WAVE ribbon in SpeedWaveRibbonSlot", mapSrc.contains("private class SpeedWaveRibbonSlot"))
        assertTrue("SPEED_WAVE split must preserve rSp=0 when md==0", mapSrc.contains("val rSp = if (split < 0) rLast else split.coerceIn(0, rLast)"))
        assertTrue("HeadCalloutCache must key on floor seconds and interval index", mapSrc.contains("val sec = clamped.toInt()") && mapSrc.contains("ivIdxKey == idx"))
        assertTrue("VoiceGlyph must reuse remembered sparklePath", glyphSrc.contains("val sparklePath = remember { Path() }") && glyphSrc.contains("path.reset()"))
    }

    @Test
    fun `gemini live defers state updates across toolCall turnComplete and toolResponse until post-tool reply finishes and merges get_workout`() {
        val sentFrames = mutableListOf<String>()
        lateinit var capturedListener: WebSocketListener
        val fakeWs = object : WebSocket {
            override fun request(): Request = Request.Builder().url("https://example.com").build()
            override fun queueSize(): Long = 0L
            override fun send(text: String): Boolean {
                synchronized(sentFrames) { sentFrames.add(text) }
                return true
            }
            override fun send(bytes: ByteString): Boolean = true
            override fun close(code: Int, reason: String?): Boolean = true
            override fun cancel() {}
        }
        val toolStartedLatch = CountDownLatch(1)
        val allowToolFinishLatch = CountDownLatch(1)
        val toolResponseSentLatch = CountDownLatch(1)
        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "startProgram" -> {
                    toolStartedLatch.countDown()
                    allowToolFinishLatch.await(3, TimeUnit.SECONDS)
                    ProgramMessage(
                        running = true,
                        paused = false,
                        program = Program(name = "Hill Climb", intervals = listOf(Interval("Climb", 300.0, 5.0, 6.0))),
                    )
                }
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi

        val legacyServerTools = kotlinx.serialization.json.buildJsonArray {
            add(
                kotlinx.serialization.json.buildJsonObject {
                    put("name", JsonPrimitive("set_speed"))
                    put("description", JsonPrimitive("Set speed"))
                    put("parameters", kotlinx.serialization.json.buildJsonObject {
                        put("type", JsonPrimitive("OBJECT"))
                        put("properties", kotlinx.serialization.json.buildJsonObject {})
                    })
                },
            )
        }
        val connectedLatch = CountDownLatch(1)
        val client = GeminiLiveClient(
            apiKey = "AIzaSyTestKey1234567890",
            model = "gemini-4-live",
            voice = "Kore",
            callbacks = object : GeminiLiveCallbacks {
                override fun onStateChange(state: ClientState) {
                    if (state == ClientState.CONNECTED) connectedLatch.countDown()
                }
                override fun onAudioChunk(pcmBase64: String) {}
                override fun onSpeakingStart() {}
                override fun onSpeakingEnd() {}
                override fun onInterrupted() {}
                override fun onError(msg: String) {}
                override fun onToolCallEnd() { toolResponseSentLatch.countDown() }
            },
            functionBridge = FunctionBridge(
                api = fakeApi,
                directExecutor = TreadmillToolExecutor(api = fakeApi),
                preferDirect = true,
            ),
            stateContext = "Speed: 0.0 mph\nIncline: 0.0%",
            serverTools = legacyServerTools,
            serverPrompt = "Legacy prompt without extra tools",
            authMode = GeminiLiveAuthMode.DIRECT_API_KEY,
            webSocketFactory = { _, _, listener ->
                capturedListener = listener
                fakeWs
            },
            debugLog = {},
            infoLog = { _, _ -> },
            errorLog = {},
            elapsedRealtime = { 1_000L },
            terminalCallbackDispatch = { it() },
        )

        client.connect()
        capturedListener.onOpen(fakeWs, Response.Builder().request(fakeWs.request()).protocol(okhttp3.Protocol.HTTP_1_1).code(101).message("Switching").build())
        capturedListener.onMessage(fakeWs, """{"setupComplete":{}}""")
        assertTrue(connectedLatch.await(3, TimeUnit.SECONDS))

        // Setup must merge close_mic, get_workout, AND get_status even when legacy serverTools omitted them
        val setupFrame = synchronized(sentFrames) { sentFrames.first() }
        assertTrue("Setup must merge close_mic", setupFrame.contains("\"close_mic\""))
        assertTrue("Setup must merge get_workout", setupFrame.contains("\"get_workout\""))
        assertTrue("Setup must merge get_status", setupFrame.contains("\"get_status\""))

        // 1. Model emits toolCall + Turn 1 turnComplete (simulating the 14:52:46.150 timeline!)
        capturedListener.onMessage(fakeWs, """{"toolCall":{"functionCalls":[{"id":"c1","name":"start_workout","args":{}}]}}""")
        assertTrue(toolStartedLatch.await(3, TimeUnit.SECONDS))
        capturedListener.onMessage(fakeWs, """{"serverContent":{"turnComplete":true}}""")

        // 2. /ws running=true state update arrives DURING tool execution -> stored in memory, ZERO WS push!
        client.updateStateContext("Speed: 5.0 mph\nProgram: \"Hill Climb\" running")
        assertEquals(
            "State update during tool execution must NOT push unsolicited WS turn",
            0,
            synchronized(sentFrames) { sentFrames.count { it.contains("State update") } },
        )

        // 3. Tool finishes and sendToolResponse piggybacks latest current_state directly inside toolResponse!
        allowToolFinishLatch.countDown()
        assertTrue(toolResponseSentLatch.await(3, TimeUnit.SECONDS))
        val toolRespFrame = synchronized(sentFrames) { sentFrames.single { it.contains("\"toolResponse\"") } }
        assertTrue("toolResponse must piggyback current_state", toolRespFrame.contains("\"current_state\"") && toolRespFrame.contains("Hill Climb"))

        client.updateStateContext("Speed: 5.0 mph\nIncline: 6.0%\nProgram: \"Hill Climb\" running")
        assertEquals(
            "State update after toolResponse before post-tool reply completes must NOT push WS turn",
            0,
            synchronized(sentFrames) { sentFrames.count { it.contains("State update") } },
        )

        // 4. Post-tool confirmation audio arrives and Turn 2 turnComplete finishes -> STILL zero unsolicited WS turns!
        capturedListener.onMessage(fakeWs, """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm","data":"AAAA"}}]}}}""")
        capturedListener.onMessage(fakeWs, """{"serverContent":{"turnComplete":true}}""")
        Thread.sleep(100L)
        assertEquals(
            "Post-tool reply turnComplete must NEVER push unsolicited [State update] turn",
            0,
            synchronized(sentFrames) { sentFrames.count { it.contains("State update") } },
        )
        client.disconnect()

        // 5. VoiceViewModel.updateTreadmillState enriches currentStateContext with full workout schedule
        val vm = VoiceViewModel(api = fakeApi, okHttpClient = OkHttpClient(), clockMs = { 1_000L })
        val st = com.precor.treadmill.data.remote.models.StatusMessage(
            proxy = false, emulate = true, emuSpeed = 50, emuSpeedMph = 5.0, emuIncline = 6.0, treadmillConnected = true,
        )
        val progA = Program(
            name = "Peak Run",
            intervals = listOf(
                Interval("Warm-up", 300.0, 3.5, 1.0),
                Interval("Hill", 600.0, 7.5, 8.0),
            ),
        )
        vm.updateTreadmillState(
            status = st,
            program = ProgramMessage(program = progA, running = true, paused = false, currentInterval = 1, intervalElapsed = 60.0, totalElapsed = 360.0, totalDuration = 900.0),
        )
        assertTrue("currentStateContext must include Top speed", vm.currentStateContext.contains("Top speed: 7.5 mph in \"Hill\""))
        assertTrue("currentStateContext must include Max incline", vm.currentStateContext.contains("Max incline: 8.0% in \"Hill\""))
        assertTrue("currentStateContext must include interval schedule", vm.currentStateContext.contains("1/2 Warm-up 0:00-5:00"))

        // Mid-workout edit (same first & last intervals, middle interval changed) must update currentStateContext
        val progMidA = Program(
            name = "Mid Edit",
            intervals = listOf(
                Interval("Warm-up", 300.0, 3.0, 0.0),
                Interval("Mid", 300.0, 5.0, 2.0),
                Interval("Cool-down", 300.0, 2.5, 0.0),
            ),
        )
        val progMidB = Program(
            name = "Mid Edit",
            intervals = listOf(
                Interval("Warm-up", 300.0, 3.0, 0.0),
                Interval("Mid", 300.0, 8.0, 7.0),
                Interval("Cool-down", 300.0, 2.5, 0.0),
            ),
        )
        vm.updateTreadmillState(st, ProgramMessage(program = progMidA, running = true, currentInterval = 0))
        val sigField = VoiceViewModel::class.java.getDeclaredField("lastProgramSignature").apply { isAccessible = true }
        val sigA = sigField.get(vm)
        vm.updateTreadmillState(st, ProgramMessage(program = progMidB, running = true, currentInterval = 0))
        val sigB = sigField.get(vm)
        assertTrue("Middle-interval edit must change lastProgramSignature (was $sigA -> $sigB)", sigA != sigB)
        assertTrue("Updated middle interval must appear in currentStateContext", vm.currentStateContext.contains("Top speed: 8.0 mph in \"Mid\""))

        // LiveWorkoutContext.workoutActive must be false when paused at 0.0 mph and true when running & unpaused
        val stoppedStatus = com.precor.treadmill.data.remote.models.StatusMessage(
            proxy = false, emulate = true, emuSpeed = 0, emuSpeedMph = 0.0, emuIncline = 0.0, treadmillConnected = true,
        )
        vm.updateTreadmillState(
            status = stoppedStatus,
            program = ProgramMessage(program = progA, running = true, paused = true, currentInterval = 0),
            sessionActive = true,
        )
        assertFalse("Paused at 0.0 mph must NOT mark workoutActive=true", vm.liveWorkoutContext.value.workoutActive)
        assertFalse("Paused at 0.0 mph must NOT mark beltMoving=true", vm.liveWorkoutContext.value.beltMoving)
        assertTrue("programRunning must remain true while paused", vm.liveWorkoutContext.value.programRunning)
        assertTrue("programPaused must remain true while paused", vm.liveWorkoutContext.value.programPaused)

        vm.updateTreadmillState(
            status = stoppedStatus,
            program = ProgramMessage(program = progA, running = false, paused = false, currentInterval = 0),
            sessionActive = true,
        )
        assertFalse("Idle at 0.0 mph with sessionActive=true must NOT mark workoutActive=true", vm.liveWorkoutContext.value.workoutActive)
        assertFalse("Idle at 0.0 mph must NOT mark beltMoving=true", vm.liveWorkoutContext.value.beltMoving)

        vm.updateTreadmillState(
            status = st,
            program = ProgramMessage(program = progA, running = true, paused = false, currentInterval = 0),
            sessionActive = true,
        )
        assertTrue("Running and unpaused workout must mark workoutActive=true", vm.liveWorkoutContext.value.workoutActive)
        assertTrue("Running unpaused at 5.0 mph must mark beltMoving=true", vm.liveWorkoutContext.value.beltMoving)

        // Deceleration / physical belt still moving while paused or emuSpeed==0 must keep beltMoving=true for Emergency Stop
        val decelStatus = com.precor.treadmill.data.remote.models.StatusMessage(
            proxy = false, emulate = true, emuSpeed = 0, emuSpeedMph = 0.0, speed = 1.5, emuIncline = 0.0, treadmillConnected = true,
        )
        vm.updateTreadmillState(
            status = decelStatus,
            program = ProgramMessage(program = progA, running = true, paused = true, currentInterval = 0),
            sessionActive = true,
        )
        assertFalse("Paused workout must keep workoutActive=false", vm.liveWorkoutContext.value.workoutActive)
        assertTrue("Physically moving belt during pause/deceleration must keep beltMoving=true", vm.liveWorkoutContext.value.beltMoving)
    }

    @Test
    fun `single turnComplete post-tool reply, toolCallCancellation, and interrupted clear awaitingPostToolTurn and stale pending state`() = runBlocking {
        val sentFrames = mutableListOf<String>()
        val fakeWs = object : WebSocket {
            override fun request(): Request = Request.Builder().url("https://example.test/ws").build()
            override fun queueSize(): Long = 0L
            override fun send(text: String): Boolean {
                synchronized(sentFrames) { sentFrames.add(text) }
                return true
            }
            override fun send(bytes: ByteString): Boolean = true
            override fun close(code: Int, reason: String?): Boolean = true
            override fun cancel() {}
        }

        lateinit var capturedListener: WebSocketListener
        val toolResponseDone = CountDownLatch(1)
        val fakeApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "setSpeed" -> com.precor.treadmill.data.remote.models.StatusMessage(
                    proxy = false, emulate = true, emuSpeed = 50, emuSpeedMph = 5.0, emuIncline = 0.0, treadmillConnected = true,
                )
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi

        val connectedLatch = CountDownLatch(1)
        val interruptedLatch = CountDownLatch(1)
        var partCAudioLatch: CountDownLatch? = null
        val client = GeminiLiveClient(
            apiKey = "AIzaSyTestKey1234567890",
            model = "gemini-4-live",
            voice = "Kore",
            callbacks = object : GeminiLiveCallbacks {
                override fun onStateChange(state: ClientState) {
                    if (state == ClientState.CONNECTED) connectedLatch.countDown()
                }
                override fun onAudioChunk(pcmBase64: String) { partCAudioLatch?.countDown() }
                override fun onSpeakingStart() {}
                override fun onSpeakingEnd() {}
                override fun onInterrupted() { interruptedLatch.countDown() }
                override fun onError(msg: String) {}
                override fun onToolCallEnd() { toolResponseDone.countDown() }
            },
            functionBridge = FunctionBridge(
                api = fakeApi,
                directExecutor = TreadmillToolExecutor(api = fakeApi),
                preferDirect = true,
            ),
            stateContext = "Speed: 0.0 mph",
            authMode = GeminiLiveAuthMode.DIRECT_API_KEY,
            webSocketFactory = { _, _, listener ->
                capturedListener = listener
                fakeWs
            },
            debugLog = {},
            infoLog = { _, _ -> },
            errorLog = {},
            elapsedRealtime = { 1_000L },
            terminalCallbackDispatch = { it() },
        )

        client.connect()
        capturedListener.onOpen(fakeWs, Response.Builder().request(fakeWs.request()).protocol(okhttp3.Protocol.HTTP_1_1).code(101).message("Switching").build())
        capturedListener.onMessage(fakeWs, """{"setupComplete":{}}""")
        assertTrue(connectedLatch.await(3, TimeUnit.SECONDS))

        // (a) Single-turnComplete Gemini Live sequence: toolCall -> toolResponse -> audio -> ONE turnComplete
        capturedListener.onMessage(fakeWs, """{"toolCall":{"functionCalls":[{"id":"c1","name":"set_speed","args":{"mph":5.0}}]}}""")
        assertTrue(toolResponseDone.await(3, TimeUnit.SECONDS))
        client.updateStateContext("Speed: 5.0 mph")
        assertEquals(0, synchronized(sentFrames) { sentFrames.count { it.contains("State update") } })

        // Single turnComplete arrives after confirmation audio -> ZERO unsolicited state frames,
        // and turn authorization resets so unprompted follow-up set_speed is refused!
        capturedListener.onMessage(fakeWs, """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm","data":"AAAA"}}]}}}""")
        capturedListener.onMessage(fakeWs, """{"serverContent":{"turnComplete":true}}""")
        Thread.sleep(80L)
        assertEquals(0, synchronized(sentFrames) { sentFrames.count { it.contains("State update") } })

        capturedListener.onMessage(fakeWs, """{"toolCall":{"functionCalls":[{"id":"c-unprompted","name":"set_speed","args":{"mph":6.0}}]}}""")
        val unpromptedDeadline = System.currentTimeMillis() + 3_000L
        while (System.currentTimeMillis() < unpromptedDeadline &&
            synchronized(sentFrames) { sentFrames.none { it.contains("\"c-unprompted\"") } }
        ) {
            Thread.sleep(20L)
        }
        assertTrue(
            "Unprompted Turn 2 set_speed must be refused fail-closed",
            synchronized(sentFrames) {
                sentFrames.any { it.contains("\"c-unprompted\"") && it.contains(GeminiLiveClient.UNPROMPTED_TOOL_REFUSAL) }
            },
        )

        // (b) User speaks (ACTIVITY_START) -> Turn 2 set_speed(6.0) executes with latest state in toolResponse,
        // and toolCallCancellation clears awaitingPostToolTurn cleanly without emitting unsolicited state frames.
        client.updateStateContext("Speed: 5.5 mph")
        capturedListener.onMessage(fakeWs, """{"voiceActivity":{"type":"ACTIVITY_START"}}""")
        capturedListener.onMessage(fakeWs, """{"toolCall":{"functionCalls":[{"id":"c2","name":"set_speed","args":{"mph":6.0}}]}}""")
        val c2Deadline = System.currentTimeMillis() + 3_000L
        while (System.currentTimeMillis() < c2Deadline &&
            synchronized(sentFrames) { sentFrames.none { it.contains("\"c2\"") } }
        ) {
            Thread.sleep(20L)
        }
        assertTrue(
            "Authorized Turn 2 toolResponse must carry updated Speed: 5.5 mph",
            synchronized(sentFrames) { sentFrames.any { it.contains("\"c2\"") && it.contains("Speed: 5.5 mph") } },
        )
        client.updateStateContext("Speed: 6.0 mph")
        capturedListener.onMessage(fakeWs, """{"toolCallCancellation":{"ids":["c2"]}}""")
        Thread.sleep(80L)
        assertEquals("toolCallCancellation must never push unsolicited state turn", 0, synchronized(sentFrames) { sentFrames.count { it.contains("State update") } })

        // (c) interrupted == true clears turnInProgress/awaitingPostToolTurn without pushing unsolicited state frames
        val audioStarted = CountDownLatch(1)
        partCAudioLatch = audioStarted
        capturedListener.onMessage(fakeWs, """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm","data":"AAAA"}}]}}}""")
        assertTrue("modelTurn must mark turnInProgress before updateStateContext", audioStarted.await(3, TimeUnit.SECONDS))
        client.updateStateContext("Speed: 7.0 mph")

        capturedListener.onMessage(fakeWs, """{"serverContent":{"interrupted":true}}""")
        assertTrue("onInterrupted must fire deterministically", interruptedLatch.await(3, TimeUnit.SECONDS))
        client.updateStateContext("Speed: 0.0 mph")
        capturedListener.onMessage(fakeWs, """{"serverContent":{"turnComplete":true}}""")
        Thread.sleep(80L)
        val allStateUpdates = synchronized(sentFrames) { sentFrames.filter { it.contains("State update") } }
        assertEquals("Zero unsolicited [State update] frames may ever be sent", 0, allStateUpdates.size)
        // Next explicit prompt carries the newest Speed: 0.0 mph (never the superseded Speed: 7.0 mph)
        client.sendTextPrompt("What is my speed?")
        val finalPrompt = synchronized(sentFrames) { sentFrames.last() }
        assertTrue("Latest state must be carried on next prompt: $finalPrompt", finalPrompt.contains("Speed: 0.0 mph"))
        assertFalse("Superseded Speed: 7.0 mph must never be sent: $finalPrompt", finalPrompt.contains("Speed: 7.0 mph"))
        client.disconnect()
    }
}
