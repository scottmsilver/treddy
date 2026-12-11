package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.models.AppConfig
import com.precor.treadmill.data.remote.models.StatusMessage
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import com.precor.treadmill.voice.system1.System1UtteranceEngine
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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

            // Early toolCalls + early audio arrive before promotion
            harness.sendServerMessage(
                """{"toolCall":{"functionCalls":[{"id":"cancel-1","name":"set_speed","args":{"mph":8.0}},{"id":"cancel-2","name":"pause_program","args":{}}]}}""",
            )
            harness.sendServerMessage(
                """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"DROPPED_AUD_1"}}]}}}""",
            )
            Thread.sleep(150L)

            // Verify shared StopFence was NOT tripped by unpromoted pause_program
            assertEquals("Unpromoted prewarm slot must NEVER trip shared StopFence", initialStopGen, fence.current())
            assertTrue("No API calls before cancel", apiCalls.isEmpty())
            assertTrue("No audio playback before cancel", playedAudio.isEmpty())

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
}
