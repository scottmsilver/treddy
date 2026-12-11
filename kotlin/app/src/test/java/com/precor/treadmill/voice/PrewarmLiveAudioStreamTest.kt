package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.models.AppConfig
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.StatusMessage
import com.precor.treadmill.data.remote.models.ToolCallResponse
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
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
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonPrimitive
import okhttp3.OkHttpClient
import okhttp3.Protocol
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
import java.lang.reflect.Proxy
import java.util.Base64
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

class PrewarmLiveAudioStreamTest {

    private class FakeWebSocketHarness {
        val sentFrames = CopyOnWriteArrayList<String>()
        val closed = AtomicBoolean(false)
        val openCount = AtomicInteger(0)
        @Volatile
        var listener: WebSocketListener? = null
        @Volatile
        var openedLatch = CountDownLatch(1)

        val socket: WebSocket = object : WebSocket {
            override fun request(): Request = Request.Builder().url("https://example.test/gemini-live").build()
            override fun queueSize(): Long = 0L
            override fun send(text: String): Boolean {
                sentFrames.add(text)
                return true
            }
            override fun send(bytes: ByteString): Boolean = true
            override fun close(code: Int, reason: String?): Boolean {
                closed.set(true)
                return true
            }
            override fun cancel() {
                closed.set(true)
            }
        }

        val factory: (OkHttpClient, Request, WebSocketListener) -> WebSocket = { _, _, l ->
            listener = l
            openCount.incrementAndGet()
            openedLatch.countDown()
            socket
        }

        fun completeHandshake() {
            assertTrue("WebSocket factory must be invoked", openedLatch.await(3, TimeUnit.SECONDS))
            val l = listener!!
            l.onOpen(
                socket,
                Response.Builder()
                    .request(socket.request())
                    .protocol(Protocol.HTTP_1_1)
                    .code(101)
                    .message("Switching Protocols")
                    .build(),
            )
            l.onMessage(socket, """{"setupComplete":{}}""")
        }

        fun sendServerMessage(json: String) {
            listener!!.onMessage(socket, json)
        }

        fun audioFrames(): List<String> = sentFrames.filter { it.contains("\"mimeType\":\"audio/pcm;rate=16000\"") }

        fun textPromptFrames(): List<String> = sentFrames.filter {
            it.contains("\"realtimeInput\":{\"text\":") && !it.contains("[State update")
        }

        fun toolResponseFrames(): List<String> = sentFrames.filter { it.contains("\"toolResponse\"") }
    }

    private fun pcmChunk(seed: Int, samples: Int = 320): ByteArray {
        val bytes = ByteArray(samples * 2)
        for (i in 0 until samples) {
            val v = ((seed * 313 + i * 29) % 24000) - 12000
            bytes[i * 2] = (v and 0xFF).toByte()
            bytes[i * 2 + 1] = ((v shr 8) and 0xFF).toByte()
        }
        return bytes
    }

    private fun reusableOffboardConfig(): AppConfig = AppConfig(
        liveModel = "gemini-4-live",
        geminiVoice = "Kore",
        coachOffboarded = true,
    )

    private fun awaitCondition(timeoutMs: Long = 3_000L, predicate: () -> Boolean) {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            if (predicate()) return
            Thread.sleep(15L)
        }
        assertTrue("Condition not met within ${timeoutMs}ms", predicate())
    }

    @Test
    fun `live-stream prewarm promotion streams filtered PCM FIFO with zero duplicate send and logs live_pcm`() {
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val fakeClock = AtomicLong(1_000L)
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val playedAudio = CopyOnWriteArrayList<String>()
            val latencyLogs = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { fakeClock.get() },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestPrewarmLiveKey123456"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = { playedAudio.add(it) }
                onVoiceLatencyLoggedForTest = { latencyLogs.add(it) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            // 1. Enter post-wake listening & seed trailing pre-roll + 2 chunks before WS connects
            assertTrue(vm.enterPostWakeListening())
            assertEquals(VoiceState.LISTENING, vm.voiceState.value)
            val c1 = pcmChunk(1)
            val c2 = pcmChunk(2)
            val c3 = pcmChunk(3)
            val c4 = pcmChunk(4)
            vm.seedPostWakePrewarmAudio(listOf(c1))
            vm.submitPostWakePcm16(c2)
            assertEquals(2, vm.prewarmUtteranceBufferSizeForTest())

            // 2. Start speculative prewarm -> WS reaches CONNECTED -> flushes c1, c2 FIFO immediately
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 2 }
            assertEquals(0, vm.prewarmUtteranceBufferSizeForTest())

            // 3. Live post-wake chunks stream in real time while still in post-wake listening
            vm.submitPostWakePcm16(c3)
            vm.submitPostWakePcm16(c4)
            awaitCondition { harness.audioFrames().size == 4 }

            // Verify exact single-pass filter parity & FIFO order against an independent VoiceAudioFilter
            val refFilter = VoiceAudioFilter()
            val expectedEncoded = listOf(c1, c2, c3, c4).map {
                Base64.getEncoder().encodeToString(refFilter.filterCopy(it))
            }
            val actualAudioFrames = harness.audioFrames()
            assertEquals(4, actualAudioFrames.size)
            for (i in expectedEncoded.indices) {
                assertTrue(
                    "Audio frame $i must match single-pass filtered chunk in FIFO order",
                    actualAudioFrames[i].contains(expectedEncoded[i]),
                )
            }

            // 4. Promote via activateAfterWakeWord: must skip sendTextPrompt AND skip drainPreRollBase64
            val drainCalls = AtomicInteger(0)
            fakeClock.set(2_000L)
            vm.activateAfterWakeWord(
                drainPreRollBase64 = {
                    drainCalls.incrementAndGet()
                    listOf("SHOULD_NEVER_BE_SENT")
                },
                escalatedText = "Build me a 20 minute hill climb workout",
                vadEndMs = 320L,
            )

            assertEquals("Must reuse prewarmed WS without opening a second socket", 1, harness.openCount.get())
            assertEquals("drainPreRollBase64 must NOT be called when live PCM already streamed", 0, drainCalls.get())
            assertEquals("Must NOT send duplicate sendTextPrompt", 0, harness.textPromptFrames().size)
            assertEquals("Must NOT re-send utteranceChunks (still exactly 4 PCM chunks)", 4, harness.audioFrames().size)
            assertEquals(VoiceState.PROCESSING, vm.voiceState.value)

            // 5. Server responds after promotion -> VOICE_LATENCY logs escalate_mode=live_pcm + ws_prewarm_hit=true
            fakeClock.set(2_180L)
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"LIVE_REPLY_1"}}]}}}""",
            )
            awaitCondition { latencyLogs.isNotEmpty() }
            val firstLog = latencyLogs.first()
            assertTrue("Must log escalate_mode=live_pcm ($firstLog)", firstLog.contains("escalate_mode=live_pcm"))
            assertTrue("Must log ws_prewarm_hit=true ($firstLog)", firstLog.contains("ws_prewarm_hit=true"))

            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `pre-promotion audio and early toolCall stay strictly sandboxed then replay FIFO and execute on promotion`() {
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val fakeClock = AtomicLong(1_000L)
            val setSpeedCalls = CopyOnWriteArrayList<Double>()
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, args ->
                when (method.name) {
                    "setSpeed" -> {
                        val req = args[0] as com.precor.treadmill.data.remote.models.SpeedRequest
                        setSpeedCalls.add(req.value)
                        StatusMessage(
                            proxy = false, emulate = true, emuSpeed = (req.value * 10).toInt(),
                            emuSpeedMph = req.value, emuIncline = 0.0, treadmillConnected = true,
                        )
                    }
                    else -> error("Unexpected API call: ${method.name}")
                }
            } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val playedAudio = CopyOnWriteArrayList<String>()
            val latencyLogs = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { fakeClock.get() },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestPrewarmSandbox123456"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = { playedAudio.add(it) }
                onVoiceLatencyLoggedForTest = { latencyLogs.add(it) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(10)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 1 }

            // Gemini fires an early toolCall (which enters executeToolBatch and suspends on promotionGeneration)
            // followed by pre-promotion audio chunks BEFORE promotion!
            fakeClock.set(1_250L)
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"early-1","name":"set_speed","args":{"mph":5.5}}]}}""",
            )
            Thread.sleep(80L)
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"PRE_AUD_1"}}]}}}""",
            )
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"PRE_AUD_2"}}]}}}""",
            )

            // Wait briefly to prove strict pre-promotion sandboxing (zero side effects before promotion!)
            Thread.sleep(200L)
            assertTrue("Early toolCall MUST remain suspended before promotion", setSpeedCalls.isEmpty())
            assertTrue("No toolResponse may be sent before promotion", harness.toolResponseFrames().isEmpty())
            assertTrue("Pre-promotion audio MUST NOT play before promotion", playedAudio.isEmpty())
            assertEquals("Post-wake UI state MUST NOT mutate before promotion", VoiceState.LISTENING, vm.voiceState.value)
            assertFalse("toolCallActive MUST NOT mutate before promotion", vm.toolCallActive.value)

            // Promote! Early toolCall must now execute cleanly AND buffered audio must replay FIFO!
            fakeClock.set(1_400L)
            vm.activateAfterWakeWord(
                drainPreRollBase64 = { error("drainPreRollBase64 must not run on live_pcm hit") },
                escalatedText = "set speed to five point five",
                vadEndMs = 320L,
            )

            awaitCondition { setSpeedCalls.size == 1 && harness.toolResponseFrames().size == 1 }
            assertEquals(listOf(5.5), setSpeedCalls.toList())
            assertEquals(listOf("PRE_AUD_1", "PRE_AUD_2"), playedAudio.toList())
            assertEquals(VoiceState.SPEAKING, vm.voiceState.value)
            assertTrue(
                "Pre-promotion first response latency must still log live_pcm on promotion",
                latencyLogs.any { it.contains("escalate_mode=live_pcm") && it.contains("ws_prewarm_hit=true") },
            )

            // Post-promotion audio continues strictly in FIFO order after replayed pre-promotion chunks
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"POST_AUD_3"}}]}}}""",
            )
            awaitCondition { playedAudio.size == 3 }
            assertEquals(listOf("PRE_AUD_1", "PRE_AUD_2", "POST_AUD_3"), playedAudio.toList())

            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `cancelPrewarm discards buffered audio, aborts suspended toolCalls with zero side effects, and disconnects WS`() {
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val fakeClock = AtomicLong(1_000L)
            val apiCalls = CopyOnWriteArrayList<String>()
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ ->
                apiCalls.add(method.name)
                StatusMessage(proxy = false, emulate = true, emuSpeed = 0, emuSpeedMph = 0.0, emuIncline = 0.0, treadmillConnected = true)
            } as TreadmillApi

            val fence = StopFence()
            val initialStopGen = fence.current()
            val harness = FakeWebSocketHarness()
            val playedAudio = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                stopFence = fence,
                clockMs = { fakeClock.get() },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestPrewarmCancel1234567"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = { playedAudio.add(it) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(20), pcmChunk(21)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 2 }

            // Standalone pause_program FIRST to directly exercise canTripStopFence=false before promotion,
            // plus close_mic and same-frame stop+motion sibling (all must produce ZERO pre-promotion wire frames).
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"cancel-pause","name":"pause_program","args":{}}]}}""",
            )
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"cancel-close","name":"close_mic","args":{}}]}}""",
            )
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"cancel-stop","name":"stop_treadmill","args":{}},{"id":"cancel-sib","name":"set_speed","args":{"mph":8.0}}]}}""",
            )
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"DROPPED_AUD_1"}}]}}}""",
            )
            Thread.sleep(150L)

            // Verify shared StopFence was NOT tripped and ZERO wire toolResponses leaked before promotion
            assertEquals("Unpromoted prewarm slot must NEVER trip shared StopFence", initialStopGen, fence.current())
            assertTrue("No API calls before cancel", apiCalls.isEmpty())
            assertTrue("No audio playback before cancel", playedAudio.isEmpty())
            assertTrue("No wire toolResponse frames may leak before promotion", harness.toolResponseFrames().isEmpty())

            // Cancel prewarm (simulating System 1 local command / dismiss / timeout)
            vm.exitPostWakeListening()
            assertEquals(VoiceState.IDLE, vm.voiceState.value)
            assertEquals(0, vm.prewarmUtteranceBufferSizeForTest())
            assertTrue("cancelPrewarm must disconnect the prewarmed WebSocket", harness.closed.get())

            // Wait to verify suspended toolCalls aborted cleanly with ZERO side effects
            Thread.sleep(200L)
            assertTrue("Aborted prewarm toolCalls must NEVER execute API calls", apiCalls.isEmpty())
            assertTrue("Discarded pre-promotion audio must NEVER play", playedAudio.isEmpty())
            assertEquals("StopFence must remain untouched after cancel", initialStopGen, fence.current())

            // Also verify 2.5s (overridden to 120ms for fast test) promotion timeout aborts unpromoted toolCall cleanly
            val timeoutHarness = FakeWebSocketHarness()
            vm.webSocketFactoryForTest = timeoutHarness.factory
            vm.prewarmToolPromotionTimeoutMsForTest = 120L
            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(30)))
            vm.prewarmSystem2()
            timeoutHarness.completeHandshake()
            awaitCondition { timeoutHarness.audioFrames().size == 1 }
            timeoutHarness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"timeout-1","name":"set_speed","args":{"mph":9.0}}]}}""",
            )
            awaitCondition(timeoutMs = 2_000L) {
                timeoutHarness.toolResponseFrames().any { it.contains("Voice session is no longer active") }
            }
            assertTrue("Timed-out unpromoted toolCall must NEVER execute API calls", apiCalls.isEmpty())
            vm.cancelPrewarm()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `prewarmUtteranceBuffer stays bounded at 120 chunks and resets on enter exit and cancel`() {
        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

        val vm = VoiceViewModel(api = fakeApi, okHttpClient = OkHttpClient(), clockMs = { 1_000L })
        vm.setVoiceInputEnabled(true)
        assertEquals(120, VoiceViewModel.PREWARM_UTTERANCE_MAX_CHUNKS)

        assertTrue(vm.enterPostWakeListening())
        repeat(150) { idx ->
            vm.submitPostWakePcm16(pcmChunk(idx, samples = 32))
        }
        assertEquals(
            "prewarmUtteranceBuffer must cap at PREWARM_UTTERANCE_MAX_CHUNKS (120)",
            VoiceViewModel.PREWARM_UTTERANCE_MAX_CHUNKS,
            vm.prewarmUtteranceBufferSizeForTest(),
        )

        vm.cancelPrewarm()
        assertEquals("cancelPrewarm must clear prewarmUtteranceBuffer", 0, vm.prewarmUtteranceBufferSizeForTest())

        vm.submitPostWakePcm16(pcmChunk(1, samples = 32))
        assertEquals(1, vm.prewarmUtteranceBufferSizeForTest())
        assertTrue(vm.exitPostWakeListening())
        assertEquals("exitPostWakeListening must clear prewarmUtteranceBuffer", 0, vm.prewarmUtteranceBufferSizeForTest())
    }

    @Test
    fun `cold-connect odd -teen duration guard forces PCM replay instead of fast text escalation`() {
        // Direct unit coverage on System1UtteranceEngine.shouldUseFastTextEscalation
        val oddTeenTranscripts = listOf(
            "Build me a 13 minute hill climb",
            "Create a 14 minutes tempo run",
            "Start a 16-minute interval workout",
            "Give me a 17 min walk at 3.5 mph",
            "Make an 18 mins fat burn jog",
            "Design a 19 minute incline pyramid",
            "Build me a thirteen minute hill climb",
            "Create a fourteen minutes tempo run",
            "Start a sixteen-minute interval workout",
            "Give me a seventeen min walk",
            "Make an eighteen mins jog",
            "Design a nineteen minute pyramid",
        )
        for (t in oddTeenTranscripts) {
            assertFalse(
                "Odd -teen duration '$t' must force PCM replay (return false)",
                System1UtteranceEngine.shouldUseFastTextEscalation(t, "classified_escalate"),
            )
        }

        val allowedTranscripts = listOf(
            "Create a 15 minute HIIT sprint workout",
            "Create a fifteen minute HIIT sprint workout",
            "Build me a 20 minute hill climb",
            "Start a 30 minute walk at 3.5 mph",
            "What cadence should I aim for at 170 spm",
        )
        for (t in allowedTranscripts) {
            assertTrue(
                "Non-odd duration '$t' should stay eligible for fast-text escalation",
                System1UtteranceEngine.shouldUseFastTextEscalation(t, "classified_escalate"),
            )
        }

        // End-to-end VoiceViewModel cold connect (promoted == null): odd -teen text MUST fall back to PCM replay
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val fakeClock = AtomicLong(1_000L)
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { fakeClock.get() },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestColdConnectKey123456"
                micStarterForTest = { true }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            assertTrue(vm.enterPostWakeListening())
            // No prewarmSystem2() -> promoted == null (cold connect fallback)
            vm.activateAfterWakeWord(
                drainPreRollBase64 = { listOf("COLD_PCM_1", "COLD_PCM_2") },
                escalatedText = "Build me a 17 minute hill climb",
                vadEndMs = 320L,
            )
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 2 }

            assertEquals("Cold connect with odd -teen duration must NOT send text prompt", 0, harness.textPromptFrames().size)
            assertEquals("Cold connect with odd -teen duration must replay PCM chunks", 2, harness.audioFrames().size)
            assertTrue(harness.audioFrames()[0].contains("COLD_PCM_1"))
            assertTrue(harness.audioFrames()[1].contains("COLD_PCM_2"))

            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `option C short atomic System 1 commands resolve locally without mid-utterance promotion and cancel prewarm cleanly`() {
        // Direct guard checks on atomic local phrases (including polite modal lead-ins, status, dismiss, negation)
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("pause", speechElapsedMs = 950L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("speed 5", speechElapsedMs = 1_100L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("set speed to four point five", speechElapsedMs = 1_300L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("please set speed to 5", speechElapsedMs = 1_300L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("how fast am I going", speechElapsedMs = 1_300L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("can you stop listening to me", speechElapsedMs = 1_350L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("don't stop", speechElapsedMs = 950L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("emergency stop", speechElapsedMs = 2_000L, postWakeWord = true))
        assertFalse(System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("stop listening", speechElapsedMs = 2_000L, postWakeWord = true))
        assertFalse("Hands-free mode must never promote mid-utterance", System1UtteranceEngine.shouldPromoteDualTrackMidUtterance("give me a sixty minute steady walk", speechElapsedMs = 2_000L, postWakeWord = false))

        // End-to-end dual-track race: "set speed to four point five" prewarms at 256 ms, does NOT promote
        // mid-utterance at 1,100 ms, finishes locally on SPEECH_END, and cancels the sandboxed WS with zero side effects.
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val apiCalls = CopyOnWriteArrayList<String>()
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ ->
                apiCalls.add(method.name)
                StatusMessage(proxy = false, emulate = true, emuSpeed = 45, emuSpeedMph = 4.5, emuIncline = 0.0, treadmillConnected = true)
            } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val playedAudio = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { 1_000L },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestOptionCLocalWin12345"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = { playedAudio.add(it) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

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
                    System1Prediction(System1Intent.SET_SPEED, 0.99f, 0.01f)
                override fun close() {}
            }

            var partial = "set speed"
            val vadQueue = ArrayDeque<List<VadEvent>>()
            val fakeStt = object : StreamingSttEngine {
                override val isAvailable: Boolean = true
                override fun beginUtterance() {}
                override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = partial
                override fun finishUtterance(): String = "set speed to four point five"
                override fun reset() {}
                override fun close() {}
            }
            val prewarmCount = AtomicInteger(0)
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = fakeStt,
                router = fakeRouter,
                onPrewarmSystem2 = {
                    prewarmCount.incrementAndGet()
                    vm.prewarmSystem2()
                },
            )

            assertTrue(vm.enterPostWakeListening())
            val c1 = pcmChunk(41)
            val c2 = pcmChunk(42)
            vm.seedPostWakePrewarmAudio(listOf(c1))
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = listOf(c1))

            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(c1, c1.size, 1_300L, true, false, false, true))
            assertEquals("Prewarm must not fire at 0ms elapsed on direct prefix", 0, prewarmCount.get())

            // At +260ms active speech: universal dual-track prewarm triggers!
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            partial = "set speed to four"
            assertNull(engine.onPcmChunk(c2, c2.size, 1_560L, true, false, false, true))
            assertEquals("Universal dual-track prewarm must fire at >= 256ms", 1, prewarmCount.get())
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().isNotEmpty() }

            // Even if Gemini speculatively emits an early toolCall + audio before SPEECH_END, it stays sandboxed
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"spec-1","name":"set_incline","args":{"incline":9.0}}]}}""",
            )
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"SPEC_DROPPED"}}]}}}""",
            )

            // At +1,100ms elapsed with 6 tokens ("set speed to four point five"): still < 7 direct tokens and < 1,550ms -> NO mid-utterance bailout!
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            partial = "set speed to four point five"
            assertNull(engine.onPcmChunk(c2, c2.size, 2_400L, true, false, false, true))

            // SPEECH_END resolves SET_SPEED locally and cancels sandboxed prewarm with zero side effects
            vadQueue.addLast(listOf(VadEvent.SPEECH_END))
            val res = engine.onPcmChunk(c2, c2.size, 2_720L, true, false, false, true)
            assertNotNull(res)
            assertFalse(res!!.midUtteranceEscalation)
            assertTrue(res.decision is System1Decision.ExecuteLocal)
            assertEquals(System1Intent.SET_SPEED, (res.decision as System1Decision.ExecuteLocal).intent)

            vm.exitPostWakeListening()
            Thread.sleep(150L)
            assertTrue("Speculative prewarm WS must disconnect cleanly", harness.closed.get())
            assertTrue("Speculative prewarm toolCall must NEVER execute", apiCalls.isEmpty())
            assertTrue("Speculative prewarm audio must NEVER play", playedAudio.isEmpty())
            assertEquals(VoiceState.IDLE, vm.voiceState.value)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `option C long and blank-STT utterances promote mid-utterance as dual_track_live_pcm and stay LISTENING until onUserSpeechEnd`() {
        // Policy checks for long non-direct, "how am I", and 0-token noisy-belt speech
        assertTrue(
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "give me a sixty minute steady walk at 3.5 mph and 10 percent incline",
                speechElapsedMs = 900L,
                postWakeWord = true,
            ),
        )
        assertTrue(
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "can you build me a hill workout",
                speechElapsedMs = 900L,
                postWakeWord = true,
            ),
        )
        assertFalse(
            "Polite filler words must not inflate non-direct token count past 5",
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "could you please build me",
                speechElapsedMs = 900L,
                postWakeWord = true,
            ),
        )
        assertTrue(
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "how am I doing on calories",
                speechElapsedMs = 900L,
                postWakeWord = true,
            ),
        )
        assertFalse(
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "",
                speechElapsedMs = 1_249L,
                postWakeWord = true,
            ),
        )
        assertTrue(
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "",
                speechElapsedMs = 1_250L,
                postWakeWord = true,
            ),
        )

        // End-to-end engine + VoiceViewModel test:
        // 1. Prewarm at 256 ms on blank STT
        // 2. Promote mid-utterance at 1,250 ms (midUtteranceEscalation=true, finishUtterance NOT called!)
        // 3. VoiceViewModel promotes as dual_track_live_pcm, stays LISTENING (NOT PROCESSING),
        //    transitions LISTENING -> PROCESSING on onUserSpeechEnd, and anchors total_eos_to_first_ms to EOS!
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val fakeClock = AtomicLong(1_000L)
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val playedAudio = CopyOnWriteArrayList<String>()
            val latencyLogs = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { fakeClock.get() },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestOptionCMidPromo12345"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = { playedAudio.add(it) }
                onVoiceLatencyLoggedForTest = { latencyLogs.add(it) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            val finishCalls = AtomicInteger(0)
            val resetCalls = AtomicInteger(0)
            val vadQueue = ArrayDeque<List<VadEvent>>()
            val fakeStt = object : StreamingSttEngine {
                override val isAvailable: Boolean = true
                override fun beginUtterance() {}
                override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = ""
                override fun finishUtterance(): String {
                    finishCalls.incrementAndGet()
                    return ""
                }
                override fun reset() { resetCalls.incrementAndGet() }
                override fun close() {}
            }
            val prewarmCount = AtomicInteger(0)
            val engine = System1UtteranceEngine(
                vadProcess = { _, _ -> vadQueue.removeFirst() },
                vadReset = {},
                stt = fakeStt,
                router = null,
                onPrewarmSystem2 = {
                    prewarmCount.incrementAndGet()
                    vm.prewarmSystem2()
                },
                vadSilentFramesProvider = { 0 },
            )

            assertTrue(vm.enterPostWakeListening())
            val c1 = pcmChunk(51)
            val c2 = pcmChunk(52)
            vm.seedPostWakePrewarmAudio(listOf(c1))
            engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = listOf(c1))

            vadQueue.addLast(listOf(VadEvent.SPEECH_START))
            assertNull(engine.onPcmChunk(c1, c1.size, 1_300L, true, false, false, true, beltMoving = true))
            assertEquals(0, prewarmCount.get())

            // +256 ms -> universal prewarm fires and streams live PCM
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            vm.submitPostWakePcm16(c2)
            assertNull(engine.onPcmChunk(c2, c2.size, 1_556L, true, false, false, true, beltMoving = true))
            assertEquals(1, prewarmCount.get())
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 2 }

            // +1,250 ms active blank-STT speech -> mid-utterance promotion!
            val finishCallsBeforePromo = finishCalls.get()
            val resetCallsBeforePromo = resetCalls.get()
            vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
            val promoRes = engine.onPcmChunk(c2, c2.size, 2_550L, true, false, false, true, beltMoving = true)
            assertNotNull(promoRes)
            assertTrue("Must set midUtteranceEscalation=true", promoRes!!.midUtteranceEscalation)
            assertTrue(promoRes.decision is System1Decision.EscalateToSystem2)
            assertEquals("dual_track_race", (promoRes.decision as System1Decision.EscalateToSystem2).reason)
            assertEquals(0L, promoRes.vadEndMs)
            assertEquals("Mid-utterance bailout must skip finishUtterance() 500ms tail decode", finishCallsBeforePromo, finishCalls.get())
            assertEquals("Mid-utterance bailout must call reset() to recreate clean STT stream", resetCallsBeforePromo + 1, resetCalls.get())

            // Promote in VoiceViewModel at t=2_550: must stay LISTENING (user is still speaking!), zero text prompt
            fakeClock.set(2_550L)
            vm.activateAfterWakeWord(
                drainPreRollBase64 = { error("Must not replay pre-roll on live PCM prewarm hit") },
                escalatedText = "partial mid sentence should be ignored",
                vadEndMs = promoRes.vadEndMs,
                midUtterance = promoRes.midUtteranceEscalation,
            )
            assertEquals("Mid-utterance promotion must stay LISTENING while user keeps talking", VoiceState.LISTENING, vm.voiceState.value)
            assertEquals("Must not send sendTextPrompt on mid-utterance promotion", 0, harness.textPromptFrames().size)
            assertTrue("midUtteranceTurnActive must be true during Turn 1 speech", vm.midUtteranceTurnActive.value)
            assertFalse("Fast local commands must be suppressed during Turn 1 speech", vm.isLiveListeningForFastCommands)

            // User finishes speaking 1.5s later at t=4_050 -> Server VAD ACTIVITY_END triggers onUserSpeechEnd
            fakeClock.set(4_050L)
            harness.sendServerMessage("""{"voiceActivity":{"voiceActivityType":"ACTIVITY_END"}}""")
            awaitCondition { vm.voiceState.value == VoiceState.PROCESSING }
            assertFalse("onUserSpeechEnd must clear midUtteranceTurnActive", vm.midUtteranceTurnActive.value)
            assertTrue("Fast local commands must re-enable after onUserSpeechEnd", vm.isLiveListeningForFastCommands)

            // Gemini replies 220ms after EOS at t=4_270 -> total_eos_to_first_ms MUST be 220ms (NOT 1,720ms!)
            fakeClock.set(4_270L)
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"DUAL_TRACK_REPLY"}}]}}}""",
            )
            awaitCondition { latencyLogs.isNotEmpty() }
            val logLine = latencyLogs.first()
            assertTrue("Must log escalate_mode=dual_track_live_pcm ($logLine)", logLine.contains("escalate_mode=dual_track_live_pcm"))
            assertTrue("Must log ws_prewarm_hit=true ($logLine)", logLine.contains("ws_prewarm_hit=true"))
            assertTrue("total_eos_to_first_ms must anchor to onUserSpeechEnd EOS=220ms ($logLine)", logLine.contains("total_eos_to_first_ms=220"))

            vm.dismissVoiceSession()

            // Cold-connect fallback with midUtterance=true: stays LISTENING (NOT PROCESSING) on CONNECTED
            val coldHarness = FakeWebSocketHarness()
            vm.webSocketFactoryForTest = coldHarness.factory
            assertTrue(vm.enterPostWakeListening())
            vm.activateAfterWakeWord(
                drainPreRollBase64 = { listOf("COLD_MID_1", "COLD_MID_2") },
                escalatedText = "partial mid utterance",
                vadEndMs = 0L,
                midUtterance = true,
            )
            coldHarness.completeHandshake()
            awaitCondition { coldHarness.audioFrames().size == 2 }
            assertEquals("Cold-connect midUtterance=true must stay LISTENING after flushing PCM", VoiceState.LISTENING, vm.voiceState.value)
            assertEquals("Cold-connect midUtterance=true must NOT send fast-text prompt", 0, coldHarness.textPromptFrames().size)
            assertTrue(vm.midUtteranceTurnActive.value)
            assertFalse(vm.isLiveListeningForFastCommands)
            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `option C trailing-silence guard prevents mid-utterance bailout when user is within 224ms of SPEECH_END`() {
        // Verify VadEndpointTracker.currentSilentFrames increments cleanly on trailing silence
        val tracker = VadEndpointTracker()
        assertEquals(0, tracker.currentSilentFrames)
        assertEquals(VadEvent.SILENCE, tracker.onProbability(0.9f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        assertEquals(VadEvent.SPEECH_START, tracker.onProbability(0.9f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
        assertEquals(0, tracker.currentSilentFrames)
        repeat(3) { idx ->
            assertEquals(VadEvent.SPEECH_CONTINUE, tracker.onProbability(0.1f, VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES))
            assertEquals(idx + 1, tracker.currentSilentFrames)
        }

        // Guard returns false once vadSilentFrames >= 3 (96 ms) even for long non-direct partials
        assertTrue(
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "give me a sixty minute steady walk",
                speechElapsedMs = 1_400L,
                postWakeWord = true,
                vadSilentFrames = 2,
            ),
        )
        assertFalse(
            "vadSilentFrames >= 3 must defer to SPEECH_END instead of bailing mid-utterance",
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "give me a sixty minute steady walk",
                speechElapsedMs = 1_400L,
                postWakeWord = true,
                vadSilentFrames = 3,
            ),
        )

        // Engine-level verification: with vadSilentFramesProvider returning 3, onPcmChunk does NOT promote mid-utterance
        var silentFrames = 0
        val vadQueue = ArrayDeque<List<VadEvent>>()
        val fakeStt = object : StreamingSttEngine {
            override val isAvailable: Boolean = true
            override fun beginUtterance() {}
            override fun acceptPcm16(pcmBytes: ByteArray, length: Int): String = "give me a sixty minute steady walk"
            override fun finishUtterance(): String = "give me a sixty minute steady walk"
            override fun reset() {}
            override fun close() {}
        }
        val engine = System1UtteranceEngine(
            vadProcess = { _, _ -> vadQueue.removeFirst() },
            vadReset = {},
            stt = fakeStt,
            router = null,
            vadSilentFramesProvider = { silentFrames },
        )
        engine.beginPostWakeCapture(nowMs = 1_000L, preRollChunks = emptyList())
        vadQueue.addLast(listOf(VadEvent.SPEECH_START))
        assertNull(engine.onPcmChunk(ByteArray(32), 32, 1_300L, true, false, false, true))

        // At +1,400ms with silentFrames == 3, user has already stopped talking -> must NOT fire dual_track_race!
        silentFrames = 3
        vadQueue.addLast(listOf(VadEvent.SPEECH_CONTINUE))
        assertNull(engine.onPcmChunk(ByteArray(32), 32, 2_700L, true, false, false, true))

        // SPEECH_END completes normally (midUtteranceEscalation == false, vadEndMs == 320)
        vadQueue.addLast(listOf(VadEvent.SPEECH_END))
        val res = engine.onPcmChunk(ByteArray(32), 32, 2_924L, true, false, false, true)
        assertNotNull(res)
        assertFalse(res!!.midUtteranceEscalation)
        assertEquals(320L, res.vadEndMs)
    }

    @Test
    fun `option C midUtteranceTurnInFlight suppresses live fast commands during Turn 1 and re-enables on EOS, speaking end, or silent turn`() {
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { 1_000L },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestMidTurnGuard1234567"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = {}
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            // 1. Re-enable on onUserSpeechEnd
            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(61)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 1 }
            vm.activateAfterWakeWord(midUtterance = true)
            assertTrue(vm.midUtteranceTurnActive.value)
            assertFalse(vm.isLiveListeningForFastCommands)

            harness.sendServerMessage("""{"voiceActivity":{"voiceActivityType":"ACTIVITY_END"}}""")
            awaitCondition { !vm.midUtteranceTurnActive.value }
            assertEquals(VoiceState.PROCESSING, vm.voiceState.value)
            assertTrue(vm.isLiveListeningForFastCommands)
            vm.dismissVoiceSession()

            // 2. Re-enable on onSpeakingEnd (and clear on onSpeakingStart)
            val harness2 = FakeWebSocketHarness()
            vm.webSocketFactoryForTest = harness2.factory
            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(62)))
            vm.prewarmSystem2()
            harness2.completeHandshake()
            awaitCondition { harness2.audioFrames().size == 1 }
            vm.activateAfterWakeWord(midUtterance = true)
            assertTrue(vm.midUtteranceTurnActive.value)
            assertFalse(vm.isLiveListeningForFastCommands)

            harness2.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"SPEAK_1"}}]}}}""",
            )
            awaitCondition { vm.voiceState.value == VoiceState.SPEAKING }
            assertFalse("onSpeakingStart must clear midUtteranceTurnActive", vm.midUtteranceTurnActive.value)
            assertFalse("SPEAKING must still keep isLiveListeningForFastCommands=false", vm.isLiveListeningForFastCommands)

            harness2.sendServerMessage("""{"serverContent":{"turnComplete":true}}""")
            awaitCondition { vm.voiceState.value == VoiceState.LISTENING }
            assertFalse(vm.midUtteranceTurnActive.value)
            assertTrue("onSpeakingEnd must re-enable isLiveListeningForFastCommands", vm.isLiveListeningForFastCommands)
            vm.dismissVoiceSession()

            // 3. Re-enable on onTurnCompleteWithoutSpeech (silent ignored turn while still LISTENING)
            val harness3 = FakeWebSocketHarness()
            vm.webSocketFactoryForTest = harness3.factory
            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(63)))
            vm.prewarmSystem2()
            harness3.completeHandshake()
            awaitCondition { harness3.audioFrames().size == 1 }
            vm.activateAfterWakeWord(midUtterance = true)
            assertTrue(vm.midUtteranceTurnActive.value)
            assertFalse(vm.isLiveListeningForFastCommands)

            harness3.sendServerMessage("""{"serverContent":{"turnComplete":true}}""")
            awaitCondition { !vm.midUtteranceTurnActive.value }
            assertEquals(VoiceState.LISTENING, vm.voiceState.value)
            assertTrue("onTurnCompleteWithoutSpeech must re-enable isLiveListeningForFastCommands", vm.isLiveListeningForFastCommands)
            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `toolCallCancellation suppresses suspended pre-promotion motion call with zero execution and zero toolResponse`() {
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val apiCalls = CopyOnWriteArrayList<String>()
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ ->
                apiCalls.add(method.name)
                StatusMessage(proxy = false, emulate = true, emuSpeed = 60, emuSpeedMph = 6.0, emuIncline = 0.0, treadmillConnected = true)
            } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { 1_000L },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestCancelToolId1234567"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = {}
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(71)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 1 }

            // Early motion call suspends in awaitPromotion; Gemini then cancels it BEFORE promotion
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"cancel-me-1","name":"set_speed","args":{"mph":6.0}}]}}""",
            )
            Thread.sleep(80L)
            harness.sendServerMessage("""{"toolCallCancellation":{"ids":["cancel-me-1"]}}""")
            Thread.sleep(60L)

            // Promote! Cancelled call MUST NOT execute and MUST NOT emit a toolResponse frame!
            vm.activateAfterWakeWord(vadEndMs = 320L)
            Thread.sleep(200L)
            assertTrue("Cancelled pre-promotion motion call must NEVER execute", apiCalls.isEmpty())
            assertTrue("Cancelled pre-promotion motion call must NEVER emit toolResponse", harness.toolResponseFrames().isEmpty())

            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `StopFence during awaitPromotion blocks both direct and remote motion calls, cross-frame stop wins, and stale TextFallback drops`() = runBlocking {
        // 1. FunctionBridge remote (preferDirect=false) & direct (preferDirect=true) re-check StopFence after awaitPromotion
        val fence = StopFence()
        val remoteInvoked = AtomicInteger(0)
        val directInvoked = AtomicInteger(0)
        val fakeApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "execMotionToolCall", "execToolCall", "execStopToolCall" -> {
                    remoteInvoked.incrementAndGet()
                    error("Remote API must not be invoked when StopFence tripped during awaitPromotion")
                }
                "setSpeed" -> {
                    directInvoked.incrementAndGet()
                    error("Direct API must not be invoked when StopFence tripped during awaitPromotion")
                }
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi

        val remoteGate = CompletableDeferred<Boolean>()
        val remoteBridge = FunctionBridge(
            api = fakeApi,
            directExecutor = null,
            preferDirect = false,
            stopGenerationProvider = { fence.current() },
            awaitPromotion = { remoteGate.await() },
        )
        val remoteDeferred = async(Dispatchers.Default) {
            remoteBridge.execute("set_speed", mapOf("mph" to JsonPrimitive(6.0)))
        }
        Thread.sleep(50L)
        fence.trip()
        remoteGate.complete(true)
        val remoteRes = remoteDeferred.await()
        assertEquals(TreadmillToolExecutor.STALE_STOP_REFUSAL, remoteRes.response)
        assertEquals("Remote /api/tool motion call must be refused after StopFence trip during awaitPromotion", 0, remoteInvoked.get())

        val directGate = CompletableDeferred<Boolean>()
        val directBridge = FunctionBridge(
            api = fakeApi,
            directExecutor = TreadmillToolExecutor(api = fakeApi),
            preferDirect = true,
            stopGenerationProvider = { fence.current() },
            awaitPromotion = { directGate.await() },
        )
        val directDeferred = async(Dispatchers.Default) {
            directBridge.execute("set_speed", mapOf("mph" to JsonPrimitive(6.0)))
        }
        Thread.sleep(50L)
        fence.trip()
        directGate.complete(true)
        val directRes = directDeferred.await()
        assertEquals(TreadmillToolExecutor.STALE_STOP_REFUSAL, directRes.response)
        assertEquals("Direct motion call must be refused after StopFence trip during awaitPromotion", 0, directInvoked.get())

        // 2. Cross-frame pre-promotion set_speed (frame 1) + stop_treadmill (frame 2) + stale buffered TextFallback:
        //    On promotion, deferred pre-promotion stop trips StopFence FIRST so set_speed is refused as stale,
        //    stop_treadmill executes cleanly, and stale buffered TextFallback is dropped!
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val executedApi = CopyOnWriteArrayList<String>()
            val vmApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ ->
                executedApi.add(method.name)
                when (method.name) {
                    "stopProgram" -> ProgramMessage(running = false, paused = false)
                    "getProgram" -> ProgramMessage(running = true, paused = false)
                    "pauseProgram" -> ProgramMessage(running = true, paused = true)
                    else -> StatusMessage(proxy = false, emulate = true, emuSpeed = 0, emuSpeedMph = 0.0, emuIncline = 0.0, treadmillConnected = true)
                }
            } as TreadmillApi

            val vmFence = StopFence()
            val initialEpoch = vmFence.current()
            val harness = FakeWebSocketHarness()
            val replayedFallbacks = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = vmApi,
                okHttpClient = OkHttpClient(),
                stopFence = vmFence,
                clockMs = { 1_000L },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestCrossFrameStop12345"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = {}
                onTextFallbackForTest = { text, _ -> replayedFallbacks.add(text) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(75)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 1 }

            // Frame 1: pre-promotion set_speed(8.0) suspends; also emit a pre-stop action narration TextFallback
            harness.sendServerMessage(
                """{"serverContent":{"outputTranscription":{"text":"Setting speed to 8 miles per hour"},"turnComplete":true}}""",
            )
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"motion-1","name":"set_speed","args":{"mph":8.0}}]}}""",
            )
            Thread.sleep(60L)
            // Frame 2: pre-promotion stop_treadmill arrives while sandboxed (must NOT trip StopFence yet)
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"stop-2","name":"stop_treadmill","args":{}}]}}""",
            )
            Thread.sleep(80L)
            assertEquals("Pre-promotion stop must NOT trip shared StopFence before promotion", initialEpoch, vmFence.current())
            assertTrue(executedApi.isEmpty())

            // Promote! Deferred stop trips StopFence BEFORE replay & promotionGeneration completion!
            vm.activateAfterWakeWord(vadEndMs = 320L)
            awaitCondition {
                executedApi.contains("stopProgram") &&
                    harness.toolResponseFrames().any { it.contains("stop-2") } &&
                    harness.toolResponseFrames().any { it.contains("motion-1") }
            }
            Thread.sleep(100L)

            assertTrue("stop_treadmill must actually execute api.stopProgram()", executedApi.contains("stopProgram"))
            assertTrue(
                "stop_treadmill response must confirm execution without refusal",
                harness.toolResponseFrames().any {
                    it.contains("stop-2") && it.contains("Treadmill stopped") && !it.contains(TreadmillToolExecutor.STALE_STOP_REFUSAL)
                },
            )
            assertFalse("Earlier motion call set_speed must NEVER execute after cross-frame stop", executedApi.contains("setSpeed"))
            assertTrue("Stale pre-stop TextFallback must be dropped on replay", replayedFallbacks.isEmpty())
            assertTrue(
                "set_speed must receive stale-stop refusal",
                harness.toolResponseFrames().any { it.contains("motion-1") && it.contains(TreadmillToolExecutor.STALE_STOP_REFUSAL) },
            )
            vm.dismissVoiceSession()

            // 3. Deferred pre-promotion pause_program MUST execute cleanly on promotion (NOT self-refuse as stale)
            //    while still refusing an earlier frame-1 set_speed and dropping stale pre-stop TextFallback!
            executedApi.clear()
            replayedFallbacks.clear()
            val pauseEpochBefore = vmFence.current()
            val pauseHarness = FakeWebSocketHarness()
            vm.webSocketFactoryForTest = pauseHarness.factory
            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(76)))
            vm.prewarmSystem2()
            pauseHarness.completeHandshake()
            awaitCondition { pauseHarness.audioFrames().size == 1 }

            pauseHarness.sendServerMessage(
                """{"serverContent":{"outputTranscription":{"text":"Setting speed to 7 miles per hour"},"turnComplete":true}}""",
            )
            pauseHarness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"motion-p1","name":"set_speed","args":{"mph":7.0}}]}}""",
            )
            Thread.sleep(60L)
            pauseHarness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"pause-p2","name":"pause_program","args":{}}]}}""",
            )
            Thread.sleep(80L)
            assertEquals("Pre-promotion pause_program must NOT trip StopFence before promotion", pauseEpochBefore, vmFence.current())
            assertTrue(executedApi.isEmpty())

            vm.activateAfterWakeWord(vadEndMs = 320L)
            awaitCondition {
                executedApi.contains("pauseProgram") &&
                    pauseHarness.toolResponseFrames().any { it.contains("pause-p2") } &&
                    pauseHarness.toolResponseFrames().any { it.contains("motion-p1") }
            }
            Thread.sleep(100L)

            assertTrue("Deferred pre-promotion pause_program must execute api.pauseProgram()", executedApi.contains("pauseProgram"))
            assertTrue(
                "Deferred pre-promotion pause_program must succeed without stale-stop refusal",
                pauseHarness.toolResponseFrames().any {
                    it.contains("pause-p2") && it.contains("Program paused") && !it.contains(TreadmillToolExecutor.STALE_STOP_REFUSAL)
                },
            )
            assertFalse("Earlier motion call set_speed must NEVER execute before deferred pause_program", executedApi.contains("setSpeed"))
            assertTrue(
                "Earlier motion call set_speed must receive stale-stop refusal",
                pauseHarness.toolResponseFrames().any { it.contains("motion-p1") && it.contains(TreadmillToolExecutor.STALE_STOP_REFUSAL) },
            )
            assertTrue("Stale pre-pause TextFallback must be dropped on replay", replayedFallbacks.isEmpty())
            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `timed-out early generate_workout blocks subsequent start_workout in both same-frame and next-frame batches`() {
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val apiCalls = CopyOnWriteArrayList<String>()
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ ->
                apiCalls.add(method.name)
                StatusMessage(proxy = false, emulate = true, emuSpeed = 0, emuSpeedMph = 0.0, emuIncline = 0.0, treadmillConnected = true)
            } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { 1_000L },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestGenWorkoutTimeout12"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = {}
                prewarmToolPromotionTimeoutMsForTest = 100L
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(81)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 1 }

            // Frame 1: generate_workout + start_workout in same batch; let generate_workout time out (100 ms)
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"gen-1","name":"generate_workout","args":{"description":"20 min hill"}},{"id":"start-1","name":"start_workout","args":{}}]}}""",
            )
            awaitCondition(timeoutMs = 2_000L) {
                harness.toolResponseFrames().any { it.contains("gen-1") && it.contains("Voice session is no longer active") }
            }
            // Now promote AND send a second-frame start_workout -> MUST be refused because preceding generate_workout failed!
            vm.activateAfterWakeWord(vadEndMs = 320L)
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"start-2","name":"start_workout","args":{}}]}}""",
            )
            awaitCondition(timeoutMs = 2_000L) {
                harness.toolResponseFrames().any { it.contains("start-2") && it.contains("Refused: preceding generate_workout failed") }
            }
            assertFalse("startProgram must NEVER run after timed-out generate_workout", apiCalls.contains("startProgram"))
            assertFalse("Same-batch start-1 must have been aborted without running", harness.toolResponseFrames().any { it.contains("start-1") })
            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `cancelled generate_workout blocks subsequent start_workout and suppresses post-toolCall TextFallback`() {
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val apiCalls = CopyOnWriteArrayList<String>()
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ ->
                apiCalls.add(method.name)
                when (method.name) {
                    "startProgram", "getProgram" -> ProgramMessage(running = false, paused = false)
                    else -> StatusMessage(proxy = false, emulate = true, emuSpeed = 0, emuSpeedMph = 0.0, emuIncline = 0.0, treadmillConnected = true)
                }
            } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val fallbacks = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { 1_000L },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestCancelGenWorkout123"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = {}
                onTextFallbackForTest = { text, _ -> fallbacks.add(text) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(82)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 1 }

            // Model emits action narration text + generate_workout while sandboxed, then cancels generate_workout before promotion!
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"text":"Setting speed to 6 miles per hour and starting your workout"}]}}}""",
            )
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"gen-cancel-1","name":"generate_workout","args":{"description":"20 min hill"}}]}}""",
            )
            Thread.sleep(60L)
            harness.sendServerMessage("""{"toolCallCancellation":{"ids":["gen-cancel-1"]}}""")
            Thread.sleep(60L)

            // Promote and send a follow-up start_workout in the same turn -> MUST be refused, and fallback MUST be suppressed!
            vm.activateAfterWakeWord(vadEndMs = 320L)
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"start-after-cancel","name":"start_workout","args":{}}]}}""",
            )
            awaitCondition(timeoutMs = 2_000L) {
                harness.toolResponseFrames().any { it.contains("start-after-cancel") && it.contains("Refused: preceding generate_workout failed") }
            }
            Thread.sleep(100L)

            assertFalse("Cancelled generate_workout must NEVER emit toolResponse", harness.toolResponseFrames().any { it.contains("gen-cancel-1") })
            assertFalse("startProgram must NEVER execute after cancelled generate_workout", apiCalls.contains("startProgram"))
            assertTrue("Cancelled tool batch must suppress post-toolCall onTextFallback", fallbacks.isEmpty())
            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `option C silent turn resets watchdog, polite wrapper counts stripped tokens, overflow preserves SpeakingStart, and promotion boundary drops zero chunks`() {
        // 1. Polite wrapper token count uses stripped.size so "could you set speed to four point five" (8 total, 6 stripped) stays local at 900 ms
        assertFalse(
            "Polite-wrapped 6-token direct command must NOT promote prematurely at 900 ms",
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "could you set speed to four point five",
                speechElapsedMs = 900L,
                postWakeWord = true,
            ),
        )
        assertTrue(
            "7+ stripped direct tokens at >= 900 ms promotes",
            System1UtteranceEngine.shouldPromoteDualTrackMidUtterance(
                partial = "could you set speed to four point five please now",
                speechElapsedMs = 900L,
                postWakeWord = true,
            ),
        )

        // 2. Option C silent turn while LISTENING resets watchdog sawSpeechInTurn (zero false 10s TIMEOUT_TOAST!)
        //    AND live chunk submitted after claimWakeActivationLocked (before handoff) is NEVER dropped!
        //    AND 512-event pre-promotion overflow evicts oldest AudioChunk while preserving SpeakingStart!
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        try {
            val fakeClock = AtomicLong(1_000L)
            val fakeApi = Proxy.newProxyInstance(
                TreadmillApi::class.java.classLoader,
                arrayOf(TreadmillApi::class.java),
            ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

            val harness = FakeWebSocketHarness()
            val playedAudio = CopyOnWriteArrayList<String>()
            val vm = VoiceViewModel(
                api = fakeApi,
                okHttpClient = OkHttpClient(),
                clockMs = { fakeClock.get() },
                scopeOverride = scope,
            ).apply {
                disableWatchdogForTest = true // poll coroutine off, evaluateWatchdogForTest checks real VoiceSessionWatchdog directly!
                webSocketFactoryForTest = harness.factory
                localApiKeyOverrideForTest = "AIzaSyTestWatchdogAndOverflow1"
                micStarterForTest = { true }
                onEnqueuedAudioChunkForTest = { playedAudio.add(it) }
                setCachedReusableConfigForTest(reusableOffboardConfig())
                setVoiceInputEnabled(true)
            }

            // (a) Option C silent turn with real watchdog evaluation
            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(91)))
            vm.prewarmSystem2()
            harness.completeHandshake()
            awaitCondition { harness.audioFrames().size == 1 }
            fakeClock.set(2_000L)
            vm.activateAfterWakeWord(midUtterance = true)
            assertEquals(VoiceState.LISTENING, vm.voiceState.value)

            // Silent turnComplete arrives while still LISTENING -> clears sawSpeechInTurn via onSilentTurnIgnored!
            fakeClock.set(2_500L)
            harness.sendServerMessage("""{"serverContent":{"turnComplete":true}}""")
            awaitCondition { !vm.midUtteranceTurnActive.value }
            // Poll 1 at +2.0s (4_500L): must be NONE (no premature warning or timeout toast)
            val actionAt2s = vm.evaluateWatchdogForTest(nowMs = 4_500L)
            assertEquals("Silent mid-utterance turn must stay NONE at +2.0s", WatchdogAction.NONE, actionAt2s)
            // Poll 2 at +10.5s (13_000L): must NEVER trigger TIMEOUT_TOAST!
            val actionAt10s = vm.evaluateWatchdogForTest(nowMs = 13_000L)
            assertTrue(
                "Silent mid-utterance turn must NEVER trigger TIMEOUT_TOAST at +10.5s (was $actionAt10s)",
                actionAt10s != WatchdogAction.TIMEOUT_TOAST,
            )
            vm.dismissVoiceSession()

            // (b) Live chunk submitted between claimWakeActivationLocked and handoff is preserved (zero drop!)
            assertTrue(vm.enterPostWakeListening())
            assertTrue(vm.claimWakeActivationLocked(initialStopGeneration = null, midUtterance = true))
            vm.submitPostWakePcm16(pcmChunk(92))
            assertEquals(
                "Chunk arriving between claimWakeActivationLocked and handoff must NOT be dropped",
                1,
                vm.prewarmUtteranceBufferSizeForTest(),
            )
            vm.dismissVoiceSession()

            // (c) 512-event pre-promotion overflow preserves SpeakingStart (evicts oldest AudioChunk first)
            val overflowHarness = FakeWebSocketHarness()
            vm.webSocketFactoryForTest = overflowHarness.factory
            playedAudio.clear()
            assertTrue(vm.enterPostWakeListening())
            vm.seedPostWakePrewarmAudio(listOf(pcmChunk(93)))
            vm.prewarmSystem2()
            overflowHarness.completeHandshake()
            awaitCondition { overflowHarness.audioFrames().size == 1 }

            // Send 520 audio chunks before promotion (first triggers onSpeakingStart + AudioChunk("OVF_0"))
            for (i in 0 until 520) {
                overflowHarness.sendServerMessage(
                    """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"OVF_$i"}}]}}}""",
                )
            }
            // Wait deterministically until the 512-event ring buffer has filled & overflowed BEFORE promotion
            awaitCondition(timeoutMs = 3_000L) {
                vm.prewarmBufferedCallbackCountForTest() == VoiceViewModel.PREWARM_CALLBACK_MAX_EVENTS
            }
            assertEquals(
                "Pre-promotion buffer must be capped at PREWARM_CALLBACK_MAX_EVENTS",
                VoiceViewModel.PREWARM_CALLBACK_MAX_EVENTS,
                vm.prewarmBufferedCallbackCountForTest(),
            )
            assertTrue("Must remain strictly sandboxed before promotion", playedAudio.isEmpty())
            vm.activateAfterWakeWord(vadEndMs = 320L)
            assertEquals(
                "SpeakingStart must survive 512-event overflow so promoted UI enters SPEAKING",
                VoiceState.SPEAKING,
                vm.voiceState.value,
            )
            assertTrue("Most recent audio chunk OVF_519 must be replayed", playedAudio.contains("OVF_519"))
            vm.dismissVoiceSession()
        } finally {
            scope.cancel()
        }
    }
}
