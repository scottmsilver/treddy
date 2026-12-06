package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.SpeculativeWorkoutCache
import com.precor.treadmill.data.remote.SteadyStateWorkoutParser
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import com.precor.treadmill.voice.system1.StreamingSttEngine
import com.precor.treadmill.voice.system1.System1Decision
import com.precor.treadmill.voice.system1.System1UtteranceEngine
import com.precor.treadmill.voice.system1.VadEndpointTracker
import com.precor.treadmill.voice.system1.VadEvent
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.lang.reflect.Proxy
import java.util.concurrent.atomic.AtomicInteger

class Sys2LatencyOptimizationTest {

    @Test
    fun `steady state parser builds safe clamped 3-interval programs from digits and spoken words`() {
        val cases = listOf(
            "Give me a 30 minute walk at 3.5 miles per hour" to Triple(1800.0, 3.5, 0.0),
            "Start a 20 minute steady walk at 3 mph and 6 percent incline" to Triple(1200.0, 3.0, 6.0),
            "THIRTY MINUTE WALK AT THREE POINT FIVE MILES PER HOUR" to Triple(1800.0, 3.5, 0.0),
            "twenty minute jog at four point five mph incline three" to Triple(1200.0, 4.5, 3.0),
            "half an hour easy run at 5.5 mph at 1.5% incline" to Triple(1800.0, 5.5, 1.5),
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
        // Direct System 1 prefixes do NOT trigger immediate prewarm
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("speed five", speechElapsedMs = 400L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("stop now", speechElapsedMs = 400L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("make it faster", speechElapsedMs = 400L, postWakeWord = true))
        // Non-direct >= 2-word post-wake partials trigger prewarm immediately
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("build me", speechElapsedMs = 300L, postWakeWord = true))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("create a", speechElapsedMs = 300L, postWakeWord = true))
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("should i", speechElapsedMs = 300L, postWakeWord = true))
        // Hands-free mode NEVER prewarms
        assertFalse(System1UtteranceEngine.shouldTriggerPrewarm("build me a workout", speechElapsedMs = 2_000L, postWakeWord = false))
        // Longer >= 1.2s Q&A starting with "how"/"what" DOES prewarm
        assertTrue(System1UtteranceEngine.shouldTriggerPrewarm("how do i know if", speechElapsedMs = 1_300L, postWakeWord = true))

        // Fast text escalation gate
        assertTrue(System1UtteranceEngine.shouldUseFastTextEscalation("Build me a 20 minute hill climb", "classified_escalate"))
        assertTrue(System1UtteranceEngine.shouldUseFastTextEscalation("I want a beginner 30 minute walk", "classified_escalate"))
        assertFalse(System1UtteranceEngine.shouldUseFastTextEscalation("", "post_wake_silence_timeout"))
        assertFalse(System1UtteranceEngine.shouldUseFastTextEscalation("hello there", "post_wake_silence_timeout"))
        assertFalse(System1UtteranceEngine.shouldUseFastTextEscalation("hello there", "sys1_error"))
        assertFalse("Single word falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("faster", "low_confidence"))
        assertFalse("Clipped leading fragment falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("t a twenty minute hill workout", "classified_escalate"))
        assertFalse("Clipped 've k' fragment falls back to PCM", System1UtteranceEngine.shouldUseFastTextEscalation("ve k training run", "classified_escalate"))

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
        assertTrue("VoiceViewModel must log structured VOICE_LATENCY metrics", voiceVm.contains("LATENCY_TAG = \"VOICE_LATENCY\""))
        assertTrue("VoiceViewModel must guard single-use ephemeral tokens from speculative prewarm", voiceVm.contains("resolved.authMode == GeminiLiveAuthMode.EPHEMERAL_TOKEN"))

        val activity = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        assertTrue("MainActivity must collect sys1.prewarmEvents", activity.contains("sys1.prewarmEvents.collect"))
        assertTrue("MainActivity must pass escalatedText to activateAfterWakeWord", activity.contains("escalatedText = fastText"))
    }
}
