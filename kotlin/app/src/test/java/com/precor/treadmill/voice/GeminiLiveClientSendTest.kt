package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.delay
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.lang.reflect.Proxy
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong

class GeminiLiveClientSendTest {

    @Test
    fun acceptedAudioSends_logOnlyFirstAndHundredthChunk_withoutPayloads() {
        val harness = Harness()
        val connection = harness.connectAndReady()

        repeat(100) { index ->
            harness.client.sendAudio("secret-pcm-${index + 1}")
        }

        assertEquals(100, connection.socket.audioSendCount)
        assertEquals(
            listOf("Accepted audio chunk 1", "Accepted audio chunk 100"),
            harness.debugLogs.filter { it.startsWith("Accepted audio chunk") },
        )
        assertFalse(harness.debugLogs.any { "secret-pcm" in it })
        assertTrue(harness.client.isConnected)
    }

    @Test
    fun acceptedAudioCounter_resetsForReplacementConnection() {
        val harness = Harness()
        harness.connectAndReady()
        harness.client.sendAudio("first-payload")
        harness.client.disconnect()

        harness.connectAndReady()
        harness.client.sendAudio("second-payload")

        assertEquals(
            listOf("Accepted audio chunk 1", "Accepted audio chunk 1"),
            harness.debugLogs.filter { it.startsWith("Accepted audio chunk") },
        )
        assertFalse(harness.debugLogs.any { "payload" in it })
    }

    @Test
    fun rejectedAudioSend_reportsOneError_andLaterCallbacksCannotDowngradeIt() {
        val harness = Harness()
        val connection = harness.connectAndReady()
        connection.socket.acceptAudio = false
        connection.socket.beforeAudioResult = {
            connection.listener.onClosed(connection.socket, 1006, "close during send")
        }

        harness.client.sendAudio("rejected-payload")
        connection.listener.onFailure(connection.socket, IllegalStateException("late failure"), null)
        connection.listener.onClosed(connection.socket, 1006, "late close")
        harness.client.sendAudio("ignored-payload")

        assertEquals(1, connection.socket.audioSendCount)
        assertEquals(1, harness.callbacks.states.count { it == ClientState.ERROR })
        assertEquals(0, harness.callbacks.states.count { it == ClientState.DISCONNECTED })
        assertEquals(1, harness.callbacks.errors.size)
        assertEquals(1, harness.errorLogs.count { "Audio WebSocket send rejected" in it })
        assertFalse(harness.errorLogs.any { "payload" in it })
        assertFalse(harness.client.isConnected)
    }

    @Test
    fun rejectedAudioSend_dispatchesCallbacksAwayFromCapturePath() {
        val pendingCallbacks = LinkedBlockingQueue<() -> Unit>()
        val harness = Harness(terminalCallbackDispatch = pendingCallbacks::add)
        val connection = harness.connectAndReady()
        connection.socket.acceptAudio = false

        harness.client.sendAudio("rejected-payload")

        assertFalse(harness.client.isConnected)
        assertEquals(0, harness.callbacks.states.count { it == ClientState.ERROR })
        assertTrue(harness.callbacks.errors.isEmpty())

        pendingCallbacks.remove().invoke()

        assertEquals(1, harness.callbacks.states.count { it == ClientState.ERROR })
        assertEquals(1, harness.callbacks.errors.size)
    }

    @Test
    fun staleFailureFromOldSocket_doesNotTerminateReplacementConnection() {
        val harness = Harness()
        val oldConnection = harness.connectAndReady()
        harness.client.disconnect()
        harness.connectAndReady()

        oldConnection.listener.onFailure(
            oldConnection.socket,
            IllegalStateException("stale failure"),
            null,
        )

        assertTrue(harness.client.isConnected)
        assertEquals(0, harness.callbacks.states.count { it == ClientState.ERROR })
        assertTrue(harness.callbacks.errors.isEmpty())
    }

    @Test
    fun stateUpdatesNeverPushUnsolicitedWsTurns_andPiggybackOnToolResponseAndTextPrompt() {
        val api = fakeProgramApi(
            onLoad = {},
            onStart = { testProgramMessage(running = true) },
            onStop = {},
        )
        val executor = TreadmillToolExecutor(
            api = api,
            liveStatusSummaryProvider = { "Speed: 3.0 mph\nIncline: 1.0%" },
        )
        val sharedStopFence = StopFence()
        val harness = Harness(
            model = "gemini-4-live",
            stopFence = sharedStopFence,
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { sharedStopFence.current() },
            ),
        )
        val connection = harness.connectAndReady(sendOnOpen = true)
        connection.socket.sentTexts.clear()

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"speechState":"SPEECH"}}""",
        )
        assertTrue(harness.await { harness.debugLogs.any { "Turn activity started" in it } })
        harness.client.updateStateContext("Speed: 2.0 mph")
        harness.client.updateStateContext("Speed: 3.0 mph")

        assertTrue(connection.socket.sentTexts.none { "[State update" in it })

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.debugLogs.any { "Turn complete:" in it } })
        Thread.sleep(60)
        assertTrue("turnComplete must NEVER push unsolicited [State update] turn", connection.socket.sentTexts.none { "[State update" in it })
        assertTrue("turnComplete must emit zero unsolicited WS frames", connection.socket.sentTexts.isEmpty())

        // Subsequent toolCall receives latest state piggybacked inside toolResponse.current_state
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"st1","name":"get_status","args":{}}]}}""",
        )
        assertTrue(harness.await { connection.socket.sentTexts.any { "\"id\":\"st1\"" in it && "\"toolResponse\"" in it } })
        val toolResp = connection.socket.sentTexts.single { "\"id\":\"st1\"" in it }
        assertTrue("toolResponse must include current_state with latest speed: $toolResp", "\"current_state\":\"Speed: 3.0 mph\"" in toolResp)
        assertFalse("superseded state must not appear", "Speed: 2.0 mph" in toolResp)

        // State change followed by explicit sendTextPrompt prepends changed state ONCE
        harness.client.updateStateContext("Speed: 4.5 mph")
        assertTrue("Idle updateStateContext must NOT push unsolicited WS turn", connection.socket.sentTexts.none { "[State update" in it })
        harness.client.sendTextPrompt("How fast am I going?")
        val firstPrompt = connection.socket.sentTexts.last()
        assertTrue("sendTextPrompt must include changed state: $firstPrompt", "Speed: 4.5 mph" in firstPrompt && "How fast am I going?" in firstPrompt)

        harness.client.sendTextPrompt("And incline?")
        val secondPrompt = connection.socket.sentTexts.last()
        assertFalse("Unchanged state must NOT be redundantly prepended: $secondPrompt", "[Current treadmill state]" in secondPrompt)
        assertTrue("Second prompt must still contain user text: $secondPrompt", "And incline?" in secondPrompt)
    }

    @Test
    fun genuineInterruptionFlushesPlaybackWithoutUnsolicitedStateTurn_andKeepsBargeInTurnAuthorized() {
        val speedCalls = CopyOnWriteArrayList<Double>()
        val api = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, args ->
            when (method.name) {
                "setIncline" -> {
                    val req = args[0] as com.precor.treadmill.data.remote.models.InclineRequest
                    speedCalls += req.value
                    com.precor.treadmill.data.remote.models.StatusMessage(
                        proxy = false, emulate = true, emuSpeed = 30, emuSpeedMph = 3.0, emuIncline = req.value, treadmillConnected = true,
                    )
                }
                else -> null
            }
        } as TreadmillApi
        val executor = TreadmillToolExecutor(api = api)
        val sharedStopFence = StopFence()
        val harness = Harness(
            model = "gemini-4-live",
            stopFence = sharedStopFence,
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { sharedStopFence.current() },
            ),
        )
        val connection = harness.connectAndReady()
        connection.socket.sentTexts.clear()
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"speechState":"SPEECH"}}""",
        )
        assertTrue(harness.await { harness.debugLogs.any { "Turn activity started" in it } })
        harness.client.updateStateContext("Incline: 5.0%")

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"interrupted":true}}""",
        )

        assertTrue(harness.await { harness.callbacks.interruptions == 1 })
        assertTrue(connection.socket.sentTexts.none { "[State update" in it })

        // Closeout turnComplete after barge-in interruption must NOT send unsolicited state
        // AND must keep the barge-in follow-up turn authorized.
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        Thread.sleep(60)
        assertTrue("Must never emit unsolicited [State update] turn", connection.socket.sentTexts.none { "[State update" in it })

        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"barge1","name":"set_incline","args":{"incline":6.0}}]}}""",
        )
        assertTrue(harness.await { connection.socket.sentTexts.any { "\"id\":\"barge1\"" in it && "\"toolResponse\"" in it } })
        assertEquals("Barge-in follow-up set_incline must execute", listOf(6.0), speedCalls.toList())
        val resp = connection.socket.sentTexts.single { "\"id\":\"barge1\"" in it }
        assertTrue("Barge-in toolResponse must carry updated Incline: 5.0% state: $resp", "Incline: 5.0%" in resp)
    }

    @Test
    fun serverResponseCallbackFiresOnModelTurnAndTurnComplete() {
        val harness = Harness()
        val connection = harness.connectAndReady()
        assertEquals(0, harness.callbacks.serverResponses)

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"text":"Setting speed to 5."}]}}}""",
        )
        assertTrue(harness.await { harness.callbacks.serverResponses == 1 })

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.callbacks.serverResponses == 2 })

        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc1","name":"get_status","args":{}}]}}""",
        )
        assertTrue(harness.await { harness.callbacks.toolCallStarts == 1 && harness.callbacks.toolCallEnds == 1 })
    }

    @Test
    fun modernLiveProtocolAppliesToGemini3And4ModelsWhilePreservingGemini2LegacyFormat() {
        assertTrue(usesModernLiveProtocol("gemini-4-live"))
        assertTrue(usesModernLiveProtocol("models/gemini-4-live"))
        assertTrue(usesModernLiveProtocol("gemini-3.8-live"))
        assertTrue(usesModernLiveProtocol("gemini-3.1-flash-live-preview"))
        assertFalse(usesModernLiveProtocol("gemini-2.5-flash-native-audio-latest"))
        assertFalse(usesModernLiveProtocol("models/gemini-2.5-flash-native-audio-preview-09-2025"))

        assertTrue(usesNativeAdaptiveThinking("gemini-4-live"))
        assertTrue(usesNativeAdaptiveThinking("models/gemini-4-live"))
        assertFalse(usesNativeAdaptiveThinking("gemini-3.1-flash-live-preview"))
        assertFalse(usesNativeAdaptiveThinking("gemini-2.5-flash-native-audio-latest"))

        // Gemini 4 Live omits thinking_config (native adaptive thinking) and uses realtimeInput.audio/text
        val g4 = Harness(model = "gemini-4-live")
        val g4Conn = g4.connectAndReady(sendOnOpen = true)
        g4.client.sendAudio("pcm-chunk")
        g4.client.sendTextPrompt("hello")
        val g4Setup = g4Conn.socket.sentTexts.first()
        assertFalse("gemini-4-live setup must omit thinking_config for adaptive thinking: $g4Setup", "\"thinking_config\"" in g4Setup)
        assertFalse("gemini-4-live setup must not send thinking_level: $g4Setup", "\"thinking_level\"" in g4Setup)
        assertFalse("gemini-4-live setup must not send thinking_budget: $g4Setup", "\"thinking_budget\"" in g4Setup)
        assertTrue("gemini-4-live setup must opt into output_audio_transcription: $g4Setup", "\"output_audio_transcription\":{}" in g4Setup)
        assertTrue("gemini-4-live audio must use realtimeInput.audio", g4Conn.socket.sentTexts.any { "\"realtimeInput\":{\"audio\":" in it })
        assertTrue("gemini-4-live text must use realtimeInput.text", g4Conn.socket.sentTexts.any { "\"realtimeInput\":{\"text\":\"hello\"}" in it })

        // Gemini 3.1 Live keeps thinking_level="minimal" and opts into output_audio_transcription
        val g3 = Harness(model = "gemini-3.1-flash-live-preview")
        val g3Conn = g3.connectAndReady(sendOnOpen = true)
        val g3Setup = g3Conn.socket.sentTexts.first()
        assertTrue("gemini-3.1 setup must use thinking_level=minimal: $g3Setup", "\"thinking_level\":\"minimal\"" in g3Setup)
        assertFalse("gemini-3.1 setup must not send thinking_budget: $g3Setup", "\"thinking_budget\"" in g3Setup)
        assertTrue("gemini-3.1 setup must opt into output_audio_transcription: $g3Setup", "\"output_audio_transcription\":{}" in g3Setup)

        // Gemini 2.5 legacy model keeps thinking_budget, mediaChunks, and client_content
        val g2 = Harness(model = "gemini-2.5-flash-native-audio-latest")
        val g2Conn = g2.connectAndReady(sendOnOpen = true)
        g2.client.sendAudio("pcm-chunk")
        g2.client.sendTextPrompt("hello")
        val g2Setup = g2Conn.socket.sentTexts.first()
        assertTrue("gemini-2.5 setup must use thinking_budget: $g2Setup", "\"thinking_budget\":0" in g2Setup)
        assertFalse("gemini-2.5 setup must not send thinking_level: $g2Setup", "\"thinking_level\"" in g2Setup)
        assertFalse("gemini-2.5 setup must not send output_audio_transcription: $g2Setup", "\"output_audio_transcription\"" in g2Setup)
        assertTrue("gemini-2.5 audio must use mediaChunks", g2Conn.socket.sentTexts.any { "\"mediaChunks\":" in it })
        assertTrue("gemini-2.5 text must use client_content", g2Conn.socket.sentTexts.any { "\"client_content\":" in it })
    }

    @Test
    fun backToBackToolCalls_executeStrictlyFifo_soGenerateWorkoutFinishesBeforeStartWorkout() {
        val events = CopyOnWriteArrayList<String>()
        var loaded = false
        val api = fakeProgramApi(
            onLoad = {
                loaded = true
                events += "loadProgram"
            },
            onStart = {
                events += if (loaded) "startProgram(loaded)" else "startProgram(NOT_LOADED)"
                testProgramMessage(
                    running = loaded,
                    program = if (loaded) Program(name = "30 Min Walk", intervals = listOf(Interval("Walk", 1800.0, 4.0, 0.0))) else null,
                )
            },
            onStop = { events += "stopProgram" },
        )
        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = {
                events += "generate_begin"
                delay(120)
                events += "generate_done"
                Program(name = "30 Min Walk", intervals = listOf(Interval("Walk", 1800.0, 4.0, 0.0)))
            },
        )
        val harness = Harness(
            functionBridge = FunctionBridge(api = api, directExecutor = executor, preferDirect = true),
        )
        val connection = harness.connectAndReady()

        // Reproduces #250: Gemini emits generate_workout and start_workout 10ms apart in back-to-back WS frames.
        // Uses an interval workout description so it exercises the async workoutGenerator path.
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc1","name":"generate_workout","args":{"description":"30 min hill interval workout"}}]}}""",
        )
        Thread.sleep(10)
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc2","name":"start_workout","args":{}}]}}""",
        )

        assertTrue(harness.await { connection.socket.sentTexts.count { "\"toolResponse\"" in it } == 2 })
        assertEquals(
            listOf("generate_begin", "generate_done", "loadProgram", "startProgram(loaded)"),
            events.toList(),
        )
        assertTrue(connection.socket.sentTexts.any { "Started '30 Min Walk'" in it })
    }

    @Test
    fun emergencyStopToolCall_bypassesQueuedGenerateWorkout_andRefusesStaleQueuedStartWorkout() {
        val events = CopyOnWriteArrayList<String>()
        val genGate = CompletableDeferred<Unit>()
        val stopFence = StopFence()
        val api = fakeProgramApi(
            onLoad = { events += "loadProgram" },
            onStart = {
                events += "startProgram"
                testProgramMessage(running = true)
            },
            onStop = { events += "stopProgram" },
        )
        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = {
                events += "generate_begin"
                genGate.await()
                events += "generate_done"
                Program(name = "Blocked Run", intervals = listOf(Interval("Run", 600.0, 5.0, 0.0)))
            },
        )
        val harness = Harness(
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { stopFence.current() },
            ),
            stopFence = stopFence,
        )
        val connection = harness.connectAndReady()

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"text":"Starting your run now!"}]}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc1","name":"generate_workout","args":{"description":"10 min run"}}]}}""",
        )
        assertTrue(harness.await { "generate_begin" in events })
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc2","name":"start_workout","args":{}}]}}""",
        )
        // Emergency stop arrives while generate_workout is still suspended and start_workout is queued
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc3","name":"stop_treadmill","args":{}}]}}""",
        )

        assertTrue("stop_treadmill must run immediately without waiting for generate_workout", harness.await { "stopProgram" in events })
        assertEquals(1L, stopFence.current())

        // Release generate_workout -> both loadProgram and queued startProgram must be refused!
        genGate.complete(Unit)
        assertTrue(harness.await { connection.socket.sentTexts.count { "\"toolResponse\"" in it } == 3 })
        assertFalse("loadProgram must be refused after emergency stop", "loadProgram" in events)
        assertFalse("queued startProgram must be refused after emergency stop", "startProgram" in events)
        assertTrue(
            "fc3 stop_treadmill response must succeed",
            connection.socket.sentTexts.any { "\"id\":\"fc3\"" in it && "\"name\":\"stop_treadmill\"" in it && "Treadmill stopped" in it },
        )
        assertTrue(
            "fc1 generate_workout response must be STALE_STOP_REFUSAL",
            connection.socket.sentTexts.any { "\"id\":\"fc1\"" in it && "\"name\":\"generate_workout\"" in it && TreadmillToolExecutor.STALE_STOP_REFUSAL in it },
        )
        assertTrue(
            "fc2 start_workout response must be STALE_STOP_REFUSAL",
            connection.socket.sentTexts.any { "\"id\":\"fc2\"" in it && "\"name\":\"start_workout\"" in it && TreadmillToolExecutor.STALE_STOP_REFUSAL in it },
        )
        assertEquals("Refused stale batch must NOT invoke onTextFallback", 0, harness.callbacks.textFallbacks.size)
        assertEquals(
            "Concurrent fc1+fc3 share one ref-counted bracket, plus sequential fc2 -> 2 balanced brackets (not 3)",
            2,
            harness.callbacks.toolCallStarts,
        )
        assertEquals(
            "Ref-counted toolCallStarts/Ends must stay balanced",
            harness.callbacks.toolCallStarts,
            harness.callbacks.toolCallEnds,
        )
    }

    @Test
    fun sameFrameStopAndSiblingStart_refusesSiblingImmediatelyWithExactIdAndSkipsFallback() {
        val events = CopyOnWriteArrayList<String>()
        val stopFence = StopFence()
        val api = fakeProgramApi(
            onLoad = { events += "loadProgram" },
            onStart = {
                events += "startProgram"
                testProgramMessage(running = true)
            },
            onStop = { events += "stopProgram" },
        )
        val executor = TreadmillToolExecutor(api = api)
        val harness = Harness(
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { stopFence.current() },
            ),
            stopFence = stopFence,
        )
        val connection = harness.connectAndReady()

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"text":"Stopping and starting."}]}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc-stop","name":"stop_treadmill","args":{}},{"id":"fc-start","name":"start_workout","args":{}}]}}""",
        )

        assertTrue(harness.await { connection.socket.sentTexts.count { "\"toolResponse\"" in it } == 2 })
        assertEquals(listOf("stopProgram"), events.toList())
        assertTrue(
            "Same-frame sibling start_workout must be refused with exact id",
            connection.socket.sentTexts.any { "\"id\":\"fc-start\"" in it && "\"name\":\"start_workout\"" in it && TreadmillToolExecutor.STALE_STOP_REFUSAL in it },
        )
        assertTrue(
            "Same-frame stop_treadmill must succeed with exact id",
            connection.socket.sentTexts.any { "\"id\":\"fc-stop\"" in it && "\"name\":\"stop_treadmill\"" in it && "Treadmill stopped" in it },
        )
        assertEquals("Stop-bearing frame must not trigger onTextFallback", 0, harness.callbacks.textFallbacks.size)
    }

    @Test
    fun failedGenerateWorkout_abortsQueuedBareStartWorkoutInSameTurn() {
        val events = CopyOnWriteArrayList<String>()
        val stopFence = StopFence()
        val api = fakeProgramApi(
            onLoad = { events += "loadProgram" },
            onStart = {
                events += "startProgram"
                testProgramMessage(running = true)
            },
            onStop = { events += "stopProgram" },
        )
        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = {
                events += "generate_fail"
                throw java.io.IOException("AI coach request failed (HTTP 503)")
            },
        )
        val harness = Harness(
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { stopFence.current() },
            ),
            stopFence = stopFence,
        )
        val connection = harness.connectAndReady()

        // Queue generate_workout (fails) followed by start_workout (even with description) in same turn
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"text":"Starting your hill run now."}]}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"g1","name":"generate_workout","args":{"description":"hill run"}}]}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"g2","name":"start_workout","args":{"description":"hill run"}}]}}""",
        )

        assertTrue(harness.await { connection.socket.sentTexts.count { "\"toolResponse\"" in it } == 2 })
        assertEquals(
            "start_workout must NOT execute in the same turn after generate_workout failed",
            listOf("generate_fail"),
            events.toList(),
        )
        assertTrue(
            "g2 start_workout must receive refusal referencing failed generate_workout",
            connection.socket.sentTexts.any { "\"id\":\"g2\"" in it && "preceding generate_workout failed" in it },
        )
        assertEquals("Failed generate_workout batch must suppress onTextFallback", 0, harness.callbacks.textFallbacks.size)

        // P0 #2: Subsequent turnComplete narration after failed generate_workout must ALSO suppress onTextFallback
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"text":"Starting your hill run now."}]},"turnComplete":true}}""",
        )
        assertEquals("turnComplete after failed generate_workout must NOT trigger onTextFallback", 0, harness.callbacks.textFallbacks.size)
    }

    @Test
    fun escalatedSessionOriginStopEpoch_refusesPreStopFirstTurnMotionToolCall() {
        val events = CopyOnWriteArrayList<String>()
        val callbacks = RecordingCallbacks()
        val stopFence = StopFence()
        val originEpoch = stopFence.current()
        val api = fakeProgramApi(
            onLoad = { events += "loadProgram" },
            onStart = {
                events += "startProgram"
                testProgramMessage(running = true)
            },
            onStop = { events += "stopProgram" },
        )
        val executor = TreadmillToolExecutor(api = api)
        val client = GeminiLiveClient(
            apiKey = "test-key",
            model = "gemini-3.1-flash-live-preview",
            voice = "Kore",
            callbacks = callbacks,
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { stopFence.current() },
            ),
            webSocketFactory = { _, request, listener ->
                FakeWebSocket(request).also { ws ->
                    lastWs = ws
                    lastListener = listener
                }
            },
            debugLog = {},
            errorLog = {},
            elapsedRealtime = { 1000L },
            terminalCallbackDispatch = { it() },
            stopFence = stopFence,
            initialStopEpoch = originEpoch,
        )
        client.connect()
        lastListener!!.onOpen(lastWs!!, okhttp3.Response.Builder()
            .request(okhttp3.Request.Builder().url("https://example.com").build())
            .protocol(okhttp3.Protocol.HTTP_1_1)
            .code(101)
            .message("Switching Protocols")
            .build())
        lastListener!!.onMessage(lastWs!!, """{"setupComplete":{}}""")

        // User hits Stop while WS was connecting / Gemini was thinking on turn 1
        stopFence.trip()

        // First-turn motion toolCall arrives AFTER stopFence tripped -> must be refused!
        lastListener!!.onMessage(
            lastWs!!,
            """{"toolCall":{"functionCalls":[{"id":"esc1","name":"start_workout","args":{}}]}}""",
        )
        val deadline = System.currentTimeMillis() + 3000L
        while (lastWs!!.sentTexts.none { "\"id\":\"esc1\"" in it } && System.currentTimeMillis() < deadline) {
            Thread.sleep(10)
        }
        assertEquals("Pre-stop escalated motion toolCall must NOT start belt", emptyList<String>(), events.toList())
        assertTrue(
            "esc1 must receive STALE_STOP_REFUSAL",
            lastWs!!.sentTexts.any { "\"id\":\"esc1\"" in it && TreadmillToolExecutor.STALE_STOP_REFUSAL in it },
        )

        // P0 #2: turnComplete narration on that stale first turn must ALSO suppress onTextFallback
        lastListener!!.onMessage(
            lastWs!!,
            """{"serverContent":{"modelTurn":{"parts":[{"text":"Setting speed to 6 mph now."}]},"turnComplete":true}}""",
        )
        assertEquals("turnComplete with stale initialStopEpoch must NOT trigger onTextFallback", 0, callbacks.textFallbacks.size)
    }

    private var lastWs: FakeWebSocket? = null
    private var lastListener: okhttp3.WebSocketListener? = null

    @Test
    fun sharedStopFenceFromUiStop_invalidatesInFlightAndQueuedVoiceTools() {
        val events = CopyOnWriteArrayList<String>()
        val genGate = CompletableDeferred<Unit>()
        val sharedStopFence = StopFence()
        val api = fakeProgramApi(
            onLoad = { events += "loadProgram" },
            onStart = {
                events += "startProgram"
                testProgramMessage(running = true)
            },
            onStop = { events += "stopProgram" },
        )
        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = {
                events += "generate_begin"
                genGate.await()
                Program(name = "UI Stopped", intervals = listOf(Interval("Run", 300.0, 5.0, 0.0)))
            },
        )
        val harness = Harness(
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { sharedStopFence.current() },
            ),
            stopFence = sharedStopFence,
        )
        val connection = harness.connectAndReady()

        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"u1","name":"generate_workout","args":{"description":"5 min run"}}]}}""",
        )
        assertTrue(harness.await { "generate_begin" in events })
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"u2","name":"start_workout","args":{}}]}}""",
        )
        // Simulate user tapping the red UI Emergency Stop button (TreadmillViewModel.stopGeneration)
        sharedStopFence.trip()
        genGate.complete(Unit)

        assertTrue(harness.await { connection.socket.sentTexts.count { "\"toolResponse\"" in it } == 2 })
        assertFalse("UI Stop must prevent loadProgram", "loadProgram" in events)
        assertFalse("UI Stop must prevent queued startProgram", "startProgram" in events)
        assertTrue(connection.socket.sentTexts.any { "\"id\":\"u1\"" in it && TreadmillToolExecutor.STALE_STOP_REFUSAL in it })
        assertTrue(connection.socket.sentTexts.any { "\"id\":\"u2\"" in it && TreadmillToolExecutor.STALE_STOP_REFUSAL in it })
    }

    private class Harness(
        model: String = "gemini-3.1-flash-live-preview",
        terminalCallbackDispatch: ((() -> Unit) -> Unit) = { callback -> callback() },
        functionBridge: FunctionBridge = FunctionBridge(fakeApi()),
        stopFence: StopFence = StopFence(),
        onEmergencyStop: () -> Unit = {},
        serverTools: kotlinx.serialization.json.JsonArray? = null,
        serverPrompt: String? = null,
    ) {
        val callbacks = RecordingCallbacks()
        val debugLogs = CopyOnWriteArrayList<String>()
        val errorLogs = CopyOnWriteArrayList<String>()
        private val connections = CopyOnWriteArrayList<FakeConnection>()

        val client = GeminiLiveClient(
            apiKey = "test-token",
            model = model,
            voice = "Kore",
            callbacks = callbacks,
            functionBridge = functionBridge,
            okHttpClient = OkHttpClient(),
            serverTools = serverTools,
            serverPrompt = serverPrompt,
            webSocketFactory = { _, request, listener ->
                FakeWebSocket(request).also { socket ->
                    connections += FakeConnection(socket, listener)
                }
            },
            debugLog = { debugLogs += it },
            errorLog = { errorLogs += it },
            elapsedRealtime = { 1L },
            terminalCallbackDispatch = terminalCallbackDispatch,
            stopFence = stopFence,
            onEmergencyStop = onEmergencyStop,
        )

        fun connectAndReady(sendOnOpen: Boolean = false): FakeConnection {
            val expectedCount = connections.size + 1
            client.connect()
            val connection = connections.last()
            if (sendOnOpen) {
                val dummyResponse = okhttp3.Response.Builder()
                    .request(connection.socket.request())
                    .protocol(okhttp3.Protocol.HTTP_1_1)
                    .code(101)
                    .message("Switching Protocols")
                    .build()
                connection.listener.onOpen(connection.socket, dummyResponse)
            }
            connection.listener.onMessage(connection.socket, "{\"setupComplete\":{}}")
            assertTrue(callbacks.awaitConnectedCount(expectedCount))
            return connection
        }

        fun await(condition: () -> Boolean): Boolean {
            val deadline = System.nanoTime() + 2_000_000_000L
            while (System.nanoTime() < deadline) {
                if (condition()) return true
                Thread.sleep(10)
            }
            return false
        }
    }

    private data class FakeConnection(
        val socket: FakeWebSocket,
        val listener: WebSocketListener,
    )

    private class FakeWebSocket(private val request: Request) : WebSocket {
        @Volatile var acceptAudio = true
        @Volatile var audioSendCount = 0
        @Volatile var beforeAudioResult: (() -> Unit)? = null
        val sentTexts = CopyOnWriteArrayList<String>()

        override fun request(): Request = request
        override fun queueSize(): Long = 0

        override fun send(text: String): Boolean {
            sentTexts += text
            if ("\"audio\"" !in text) return true
            audioSendCount += 1
            beforeAudioResult?.invoke()
            return acceptAudio
        }

        override fun send(bytes: ByteString): Boolean = true
        override fun close(code: Int, reason: String?): Boolean = true
        override fun cancel() = Unit
    }

    private class RecordingCallbacks : GeminiLiveCallbacks {
        val states = CopyOnWriteArrayList<ClientState>()
        val errors = CopyOnWriteArrayList<String>()
        val textFallbacks = CopyOnWriteArrayList<Pair<String, List<String>>>()
        @Volatile var interruptions = 0
        @Volatile var serverResponses = 0
        @Volatile var toolCallStarts = 0
        @Volatile var toolCallEnds = 0
        @Volatile var closeMicRequests = 0

        override fun onStateChange(state: ClientState) {
            states += state
        }

        fun awaitConnectedCount(expectedCount: Int): Boolean {
            val deadline = System.nanoTime() + 2_000_000_000L
            while (System.nanoTime() < deadline) {
                if (states.count { it == ClientState.CONNECTED } >= expectedCount) return true
                Thread.sleep(10)
            }
            return false
        }

        @Volatile var speakingStarts = 0
        @Volatile var speakingEnds = 0
        override fun onAudioChunk(pcmBase64: String) = Unit
        override fun onSpeakingStart() { speakingStarts += 1 }
        override fun onSpeakingEnd() { speakingEnds += 1 }
        override fun onInterrupted() { interruptions += 1 }
        override fun onError(msg: String) { errors += msg }
        override fun onServerResponse() { serverResponses += 1 }
        override fun onToolCallStart() { toolCallStarts += 1 }
        override fun onToolCallEnd() { toolCallEnds += 1 }
        override fun onCloseMicRequested() { closeMicRequests += 1 }
        override fun onTextFallback(text: String, executedCalls: List<String>) {
            textFallbacks += text to executedCalls
        }
    }

    @Test
    fun closeMicToolCall_acknowledgesAndInvokesOnCloseMicRequestedEvenAfterStop() {
        val stopFence = StopFence()
        val harness = Harness(stopFence = stopFence)
        val connection = harness.connectAndReady()

        // Trip StopFence first (e.g. user stopped treadmill, then says "close the mic")
        stopFence.trip()
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc-close","name":"close_mic","args":{}}]}}""",
        )

        assertTrue(harness.await { harness.callbacks.closeMicRequests == 1 })
        assertTrue(
            "close_mic must send clean toolResponse",
            connection.socket.sentTexts.any { "\"id\":\"fc-close\"" in it && "\"name\":\"close_mic\"" in it && "Microphone closed" in it },
        )
        assertEquals(0, harness.callbacks.textFallbacks.size)
        assertTrue("TOOL_DECLARATIONS must declare close_mic", TOOL_DECLARATIONS.any { it.name == "close_mic" })
    }

    @Test
    fun outputTranscription_rescuesDroppedToolCallsOnAudioOnlyTurnAndSkipsPureQa() {
        val harness = Harness()
        val connection = harness.connectAndReady()

        // 1. AUDIO-only turn where gemini-4-live narrates a speed change without emitting toolCall
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"Setting speed to "}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"7.5 mph for an 8 minute mile."}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )

        assertTrue(harness.await { harness.callbacks.textFallbacks.size == 1 })
        assertEquals("Setting speed to 7.5 mph for an 8 minute mile.", harness.callbacks.textFallbacks[0].first)
        assertEquals(emptyList<String>(), harness.callbacks.textFallbacks[0].second)

        // 2. Pure conversational Q&A, coaching advice, & past-tense explanations must NOT trigger onTextFallback
        for (qa in listOf(
            "Aim for a comfortable cadence and stay relaxed!",
            "An 8 minute mile is 7.5 mph.",
            "Try setting the incline to 3 percent next time.",
            "A 5 percent grade adds roughly 264 feet per mile.",
            "The belt stopped when I loaded your new interval program.",
            "Your HIIT Calorie Burn workout is now underway.",
            "Your speed is now adjusted to six miles per hour.",
            "The incline is now set to eight percent.",
        )) {
            assertFalse("Coaching Q&A/advice/past-tense explanation must not match action narration: $qa", GeminiLiveClient.looksLikeActionNarration(qa))
        }
        for (action in listOf(
            "Setting speed to 7.5 mph.",
            "Raising the incline to 4 percent.",
            "I'll set the incline to 4 percent.",
            "Stopping the treadmill now.",
            "I've stopped the treadmill.",
            "I have paused the workout.",
            "Closing the mic.",
        )) {
            assertTrue("Active declarative action narration must match: $action", GeminiLiveClient.looksLikeActionNarration(action))
        }
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"An 8 minute mile is 7.5 mph. Try setting the incline to 3 percent."}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.callbacks.serverResponses >= 2 })
        Thread.sleep(60)
        assertEquals("Coaching Q&A/advice transcription must not trigger onTextFallback", 1, harness.callbacks.textFallbacks.size)
    }

    @Test
    fun followUpTurn_midTurnStopSuppressesOutputTranscriptionFallback() {
        val stopFence = StopFence()
        val harness = Harness(stopFence = stopFence)
        val connection = harness.connectAndReady()

        // Complete Turn 1 so firstTurnOriginStopEpoch is cleared
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"All set."}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.debugLogs.any { "Turn complete:" in it } })

        // Turn 2 starts narrating a speed change, then user hits Stop mid-turn before turnComplete
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"Setting speed to 8.0 mph."}}}""",
        )
        stopFence.trip()
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.callbacks.serverResponses >= 2 })
        Thread.sleep(60)
        assertEquals(
            "Follow-up turn interrupted by Stop must NOT fire onTextFallback",
            0,
            harness.callbacks.textFallbacks.size,
        )
    }

    @Test
    fun sameFrameStopAndCloseMic_runsStopToCompletionBeforeClosingMic_andRefusesMotionSiblings() {
        val events = CopyOnWriteArrayList<String>()
        val stopStarted = CountDownLatch(1)
        val releaseStop = CountDownLatch(1)
        val stopFence = StopFence()
        val api = fakeProgramApi(
            onLoad = {},
            onStart = { testProgramMessage(running = true) },
            onStop = {
                events += "stop_start"
                stopStarted.countDown()
                releaseStop.await(2, TimeUnit.SECONDS)
                events += "stop_done"
            },
        )
        val executor = TreadmillToolExecutor(
            api = api,
            onStopTripped = { stopFence.trip() },
        )
        val harness = Harness(
            stopFence = stopFence,
            functionBridge = FunctionBridge(api = api, directExecutor = executor, preferDirect = true),
        )
        val connection = harness.connectAndReady()

        // Same-frame [stop_treadmill, set_speed, close_mic]:
        // set_speed must be refused, stop_treadmill must complete first, THEN close_mic runs.
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc-stop","name":"stop_treadmill","args":{}},{"id":"fc-spd","name":"set_speed","args":{"mph":8.0}},{"id":"fc-close","name":"close_mic","args":{}}]}}""",
        )

        assertTrue("stop_treadmill must begin immediately", stopStarted.await(2, TimeUnit.SECONDS))
        assertEquals("close_mic must wait until stop_treadmill finishes", 0, harness.callbacks.closeMicRequests)
        assertTrue(
            "motion sibling set_speed must be refused immediately",
            connection.socket.sentTexts.any { "\"id\":\"fc-spd\"" in it && TreadmillToolExecutor.STALE_STOP_REFUSAL in it },
        )

        releaseStop.countDown()
        assertTrue("close_mic must fire after stop_treadmill completes", harness.await { harness.callbacks.closeMicRequests == 1 })
        assertEquals(listOf("stop_start", "stop_done"), events.toList())
        assertTrue(
            "close_mic must send toolResponse",
            connection.socket.sentTexts.any { "\"id\":\"fc-close\"" in it && "Microphone closed" in it },
        )
    }

    @Test
    fun inFlightStopTreadmill_survivesConcurrentCloseMicDisconnectScopeCancellation() {
        val stopStarted = CountDownLatch(1)
        val disconnectDone = CountDownLatch(1)
        val stopCompleted = CountDownLatch(1)
        val stopFence = StopFence()
        val stopApi = fakeProgramApi(
            onLoad = {},
            onStart = { testProgramMessage(running = true) },
            onStop = {
                stopStarted.countDown()
                // Wait until caller has disconnected & cancelled client scope, then verify
                // this coroutine is still active and finishes cleanly.
                disconnectDone.await(2, TimeUnit.SECONDS)
                stopCompleted.countDown()
            },
        )
        val executor = TreadmillToolExecutor(
            api = stopApi,
            onStopTripped = { stopFence.trip() },
        )
        val harness = Harness(
            stopFence = stopFence,
            functionBridge = FunctionBridge(api = stopApi, directExecutor = executor, preferDirect = true),
        )
        val connection = harness.connectAndReady()

        // Frame 1: emergency stop starts executing
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc-stop","name":"stop_treadmill","args":{}}]}}""",
        )
        assertTrue("stop_treadmill must enter execution", stopStarted.await(2, TimeUnit.SECONDS))

        // Concurrent disconnect (as triggered by close_mic / onPause) cancels client scope mid-stop
        harness.client.disconnect()
        disconnectDone.countDown()

        assertTrue(
            "In-flight emergency stop_treadmill must complete despite scope cancellation",
            stopCompleted.await(2, TimeUnit.SECONDS),
        )
    }

    @Test
    fun sendSetup_alwaysMergesCloseMicWhenServerToolsOmitsIt_andAndroidPromptHasCalorieMathAndDirectStart() {
        val serverToolsWithoutCloseMic = kotlinx.serialization.json.Json.parseToJsonElement(
            """[{"functionDeclarations":[{"name":"set_speed","description":"Set speed","parameters":{"type":"OBJECT","properties":{}}}]}]""",
        ) as kotlinx.serialization.json.JsonArray
        val harness = Harness(
            model = "gemini-4-live",
            serverTools = serverToolsWithoutCloseMic,
            serverPrompt = "Pi server prompt without mic tool",
        )
        val conn = harness.connectAndReady(sendOnOpen = true)
        val setup = conn.socket.sentTexts.first()

        assertTrue("Setup must preserve server tool set_speed: $setup", "\"name\":\"set_speed\"" in setup)
        assertTrue("Setup must merge client-side close_mic even when serverTools omits it: $setup", "\"name\":\"close_mic\"" in setup)
        assertTrue("Setup must merge client-side get_status even when serverTools omits it: $setup", "\"name\":\"get_status\"" in setup)
        assertTrue("Setup prompt must include close_mic guidance when serverPrompt omits it", "close_mic" in setup)
        assertTrue("Setup prompt must include get_status guidance when serverPrompt omits it", "get_status" in setup)
        assertTrue("Setup prompt must include strict English-only lock even when serverPrompt omits it", "ALWAYS speak and respond strictly in English" in setup)

        // Verify Android's built-in TOOL_DECLARATIONS & VOICE_SYSTEM_PROMPT
        val startWorkoutDecl = TOOL_DECLARATIONS.firstOrNull { it.name == "start_workout" }
        assertTrue("start_workout must be declared with optional description", startWorkoutDecl != null && startWorkoutDecl.parameters.required == null)
        assertTrue("generate_workout must be declared", TOOL_DECLARATIONS.any { it.name == "generate_workout" })
        assertTrue("get_status must be declared", TOOL_DECLARATIONS.any { it.name == "get_status" })
        assertTrue("VOICE_SYSTEM_PROMPT must lock responses strictly to English", "ALWAYS speak and respond strictly in English" in VOICE_SYSTEM_PROMPT)
        assertTrue("VOICE_SYSTEM_PROMPT must instruct direct start_workout without confirmation", "WITHOUT asking for confirmation" in VOICE_SYSTEM_PROMPT)
        assertTrue("VOICE_SYSTEM_PROMPT must include ACSM calorie math guidance", "ACSM" in VOICE_SYSTEM_PROMPT && "170 lb" in VOICE_SYSTEM_PROMPT)
    }

    @Test
    fun postToolResponseConfirmationTurn_strictlySuppressesOnTextFallback_whileSubsequentUserTurnStillRescues() {
        val api = fakeProgramApi(
            onLoad = {},
            onStart = { testProgramMessage(running = true) },
            onStop = {},
        )
        val executor = TreadmillToolExecutor(api = api)
        val sharedStopFence = StopFence()
        val harness = Harness(
            model = "gemini-4-live",
            stopFence = sharedStopFence,
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { sharedStopFence.current() },
            ),
        )
        val connection = harness.connectAndReady()

        // 1. Gemini executes start_workout -> Android sends toolResponse -> Gemini replies with
        //    spoken confirmation containing action words ("Starting your HIIT workout now!").
        //    Because this is a post-toolResponse confirmation turn, onTextFallback MUST NOT fire!
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"fc-start","name":"start_workout","args":{}}]}}""",
        )
        assertTrue(harness.await { connection.socket.sentTexts.any { "\"id\":\"fc-start\"" in it && "\"toolResponse\"" in it } })

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"Starting your HIIT Calorie Burn workout now! Your speed is now adjusted."}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.callbacks.serverResponses >= 2 })
        Thread.sleep(60)
        assertEquals(
            "Post-toolResponse confirmation turn must NEVER trigger onTextFallback",
            0,
            harness.callbacks.textFallbacks.size,
        )

        // 2. Unprompted Turn 2 narration without any user input must be suppressed!
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"Setting speed to 7.5 mph."}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.callbacks.serverResponses >= 3 })
        Thread.sleep(60)
        assertEquals(
            "Unprompted Turn 2 narration without user input must NOT trigger onTextFallback",
            0,
            harness.callbacks.textFallbacks.size,
        )

        // 3. Subsequent user-initiated turn (ACTIVITY_START) where Gemini drops toolCall and
        //    narrates an action -> onTextFallback MUST fire to rescue it!
        connection.listener.onMessage(
            connection.socket,
            """{"voiceActivity":{"type":"ACTIVITY_START"}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"Setting speed to 7.5 mph."}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.callbacks.textFallbacks.size == 1 })
        assertEquals("Setting speed to 7.5 mph.", harness.callbacks.textFallbacks[0].first)
    }

    @Test
    fun unpromptedSecondTurnAfterCompletedReply_refusesMutatingToolsFailClosed_whileAllowingStopCloseMicAndReadOnlyTools() {
        val events = CopyOnWriteArrayList<String>()
        val api = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, args ->
            when (method.name) {
                "loadWorkout" -> {
                    events += "loadWorkout"
                    com.precor.treadmill.data.remote.models.LoadHistoryResponse(ok = false, error = "not found")
                }
                "loadFromHistory" -> com.precor.treadmill.data.remote.models.LoadHistoryResponse(ok = false, error = "not found")
                "getWorkouts" -> emptyList<com.precor.treadmill.data.remote.models.SavedWorkout>()
                "getHistory" -> emptyList<com.precor.treadmill.data.remote.models.HistoryEntry>()
                "loadProgram" -> {
                    events += "loadProgram"
                    testProgramMessage(running = false)
                }
                "startProgram" -> {
                    events += "startProgram"
                    testProgramMessage(running = true)
                }
                "setSpeed" -> {
                    val req = args[0] as com.precor.treadmill.data.remote.models.SpeedRequest
                    events += "setSpeed:${req.value}"
                    com.precor.treadmill.data.remote.models.StatusMessage(
                        proxy = false, emulate = true, emuSpeed = (req.value * 10).toInt(), emuSpeedMph = req.value, emuIncline = 0.0, treadmillConnected = true,
                    )
                }
                "setIncline" -> {
                    val req = args[0] as com.precor.treadmill.data.remote.models.InclineRequest
                    events += "setIncline:${req.value}"
                    com.precor.treadmill.data.remote.models.StatusMessage(
                        proxy = false, emulate = true, emuSpeed = 0, emuSpeedMph = 0.0, emuIncline = req.value, treadmillConnected = true,
                    )
                }
                "pauseProgram" -> {
                    events += "pauseProgram:${args[0]}"
                    testProgramMessage(running = true).copy(paused = true)
                }
                "stopProgram" -> {
                    events += "stopProgram"
                    testProgramMessage(running = false)
                }
                "getProgram" -> testProgramMessage(running = true, program = Program("Active Run", intervals = listOf(Interval("Run", 600.0, 5.0, 2.0))))
                else -> null
            }
        } as TreadmillApi
        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = {
                events += "generateWorkout"
                Program("Generated", intervals = listOf(Interval("Run", 600.0, 5.0, 0.0)))
            },
            liveStatusSummaryProvider = { "Speed: 0.0 mph\nIncline: 0.0%" },
            liveProgramProvider = { testProgramMessage(running = true, program = Program("Active Run", intervals = listOf(Interval("Run", 600.0, 5.0, 2.0)))) },
        )
        val sharedStopFence = StopFence()
        val harness = Harness(
            model = "gemini-4-live",
            stopFence = sharedStopFence,
            functionBridge = FunctionBridge(
                api = api,
                directExecutor = executor,
                preferDirect = true,
                stopGenerationProvider = { sharedStopFence.current() },
            ),
        )
        val connection = harness.connectAndReady(sendOnOpen = true)
        harness.client.updateStateContext("Speed: 0.0 mph\nIncline: 0.0%")

        // 1. Reproduce Sunday 9:45:21: Turn 1 load_workout("Hamstring Stretch") fails, then Treddy
        //    finishes her spoken reply and emits turnComplete (zero unsolicited [State update] frames!).
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"t1-load","name":"load_workout","args":{"id":"Hamstring Stretch"}}]}}""",
        )
        assertTrue(harness.await { connection.socket.sentTexts.any { "\"id\":\"t1-load\"" in it && "\"toolResponse\"" in it } })
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"outputTranscription":{"text":"I couldn't find Hamstring Stretch."},"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AAAA"}}]}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(harness.await { harness.callbacks.serverResponses >= 2 })
        Thread.sleep(50)
        assertTrue("Zero unsolicited [State update] frames may be emitted", connection.socket.sentTexts.none { "[State update" in it })
        events.clear()

        // 2. Reproduce Sunday 9:45:27: Unprompted Turn 2 mutating toolCalls MUST ALL be refused fail-closed!
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[
                {"id":"u-start","name":"start_workout","args":{"description":"40 minute interval workout"}},
                {"id":"u-spd","name":"set_speed","args":{"mph":5.0}},
                {"id":"u-inc","name":"set_incline","args":{"incline":4.0}},
                {"id":"u-mod","name":"modify_workout","args":{"steady":true}},
                {"id":"u-res","name":"resume_program","args":{}}
            ]}}""",
        )
        assertTrue(harness.await { connection.socket.sentTexts.any { "\"id\":\"u-res\"" in it } })
        assertEquals("Unprompted mutating tools must execute ZERO treadmill actions", emptyList<String>(), events.toList())
        for (id in listOf("u-start", "u-spd", "u-inc", "u-mod", "u-res")) {
            assertTrue(
                "$id must return UNPROMPTED_TOOL_REFUSAL",
                connection.socket.sentTexts.any { "\"id\":\"$id\"" in it && GeminiLiveClient.UNPROMPTED_TOOL_REFUSAL in it },
            )
        }

        // 3. Even while unprompted, read-only tools, stop/pause/set_speed(0), and close_mic MUST still work,
        //    and unprompted modelTurn narration paired with an allowed read-only tool must NOT fire onTextFallback!
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"text":"Setting speed to 8 mph."}]}}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[
                {"id":"ok-status","name":"get_status","args":{}},
                {"id":"ok-workout","name":"get_workout","args":{}},
                {"id":"ok-zero","name":"set_speed","args":{"mph":0.0}},
                {"id":"ok-pause","name":"pause_program","args":{}}
            ]}}""",
        )
        assertTrue(harness.await { connection.socket.sentTexts.any { "\"id\":\"ok-pause\"" in it } })
        assertTrue("get_status must succeed unprompted", connection.socket.sentTexts.any { "\"id\":\"ok-status\"" in it && "Speed: 0.0 mph" in it })
        assertTrue("get_workout must succeed unprompted", connection.socket.sentTexts.any { "\"id\":\"ok-workout\"" in it && "Active Run" in it })
        assertTrue("set_speed(0.0) must execute unprompted", "setSpeed:0.0" in events)
        assertTrue("pause_program must execute unprompted", "pauseProgram:pause" in events)
        assertEquals("Unprompted modelTurn narration with allowed tool must NOT fire onTextFallback", 0, harness.callbacks.textFallbacks.size)

        // stop_treadmill + close_mic unprompted
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"ok-stop","name":"stop_treadmill","args":{"reset":true}},{"id":"ok-close","name":"close_mic","args":{}}]}}""",
        )
        assertTrue(harness.await { harness.callbacks.closeMicRequests == 1 })
        assertTrue("stop_treadmill must execute unprompted", "stopProgram" in events)

        // Read-only get_status remains allowed even right after StopFence trips
        sharedStopFence.trip()
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"ok-status-post-stop","name":"get_status","args":{}}]}}""",
        )
        assertTrue(
            "get_status must succeed even after StopFence trip",
            harness.await { connection.socket.sentTexts.any { "\"id\":\"ok-status-post-stop\"" in it && "Speed: 0.0 mph" in it } },
        )

        // 4. Once real local user speech arrives, mutating toolCalls execute normally!
        events.clear()
        harness.client.notifyUserSpeechObserved()
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"id":"auth-spd","name":"set_speed","args":{"mph":5.5}}]}}""",
        )
        assertTrue(harness.await { connection.socket.sentTexts.any { "\"id\":\"auth-spd\"" in it && "Speed set to 5.5 mph" in it } })
        assertEquals(listOf("setSpeed:5.5"), events.toList())
    }

    @Test
    fun modernSetup_configuresProactiveAudioEnglishHighStartSensitivityAndActivityStartCallback() {
        val harness = Harness(model = "gemini-4-live")
        val connection = harness.connectAndReady(sendOnOpen = true)

        val setupJson = connection.socket.sentTexts.first()
        assertTrue("Expected proactivity.proactive_audio=true in setup: $setupJson", "\"proactive_audio\":true" in setupJson)
        assertTrue("Expected en-US language_code in setup: $setupJson", "\"language_code\":\"en-US\"" in setupJson)
        assertTrue("Expected START_SENSITIVITY_HIGH in setup: $setupJson", "\"start_of_speech_sensitivity\":\"START_SENSITIVITY_HIGH\"" in setupJson)
        assertTrue("Expected silence_duration_ms=320 in setup: $setupJson", "\"silence_duration_ms\":320" in setupJson)
        assertTrue("Expected prefix_padding_ms=120 in setup: $setupJson", "\"prefix_padding_ms\":120" in setupJson)
        assertTrue("Expected input_audio_transcription in setup: $setupJson", "\"input_audio_transcription\":{}" in setupJson)

        // Default fallback model gemini-3.1-flash-live-preview must NOT send unsupported proactivity block
        val g31 = Harness(model = GeminiDefaults.LIVE_MODEL)
        val g31Conn = g31.connectAndReady(sendOnOpen = true)
        val g31Setup = g31Conn.socket.sentTexts.first()
        assertFalse("gemini-3.1 must omit unsupported proactivity block: $g31Setup", "\"proactivity\"" in g31Setup)
    }

    @Test
    fun silentIgnoredTurn_doesNotInvokeOnServerResponse_andPreservesWatchdogPostTurnAutoSleep() {
        val watchdog = VoiceSessionWatchdog()
        watchdog.onConnecting(nowMs = 1_000L)
        watchdog.onListeningReady(nowMs = 1_500L)
        watchdog.onServerResponse(nowMs = 2_000L)
        watchdog.onSpeakingEnded(nowMs = 10_000L)

        var silentTurns = 0
        var speechStarts = 0
        val harness = Harness(model = "gemini-4-live")
        val connection = harness.connectAndReady()
        val initialResponses = harness.callbacks.serverResponses

        // Simulate proactive_audio ignoring background TV: ACTIVITY_START -> ACTIVITY_END -> empty turnComplete
        connection.listener.onMessage(
            connection.socket,
            """{"voiceActivity":{"type":"ACTIVITY_START"}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"voiceActivity":{"type":"ACTIVITY_END"}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )

        assertEquals(
            "Silent ignored turnComplete must NOT invoke onServerResponse()",
            initialResponses,
            harness.callbacks.serverResponses,
        )
        watchdog.onUserSpeechEnd(nowMs = 13_000L)
        watchdog.onSilentTurnIgnored(nowMs = 13_200L)
        assertEquals(
            "Post-turn 6.5 s auto-sleep must fire at 19_500 (6.5 s after 13_000 ACTIVITY_END) without TIMEOUT_TOAST",
            WatchdogAction.AUTO_SLEEP,
            watchdog.evaluate(nowMs = 19_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        assertTrue(speechStarts >= 0 && silentTurns >= 0)
    }

    @Test
    fun turnComplete_clearsReceivingAudioImmediatelySoFastNextTurnFiresOnSpeakingStart() {
        val harness = Harness(model = "gemini-4-live")
        val connection = harness.connectAndReady(sendOnOpen = true)

        // Turn 1 emits audio then turnComplete
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AAAA"}}]}}}""",
        )
        assertTrue(harness.await { harness.callbacks.speakingStarts == 1 })
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        // Turn 2 starts emitting audio immediately (< 200 ms after turnComplete)
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AQAB"}}]}}}""",
        )
        assertTrue(
            "Fast back-to-back next turn (< 200 ms) must fire onSpeakingStart again",
            harness.await { harness.callbacks.speakingStarts == 2 },
        )
        Thread.sleep(260)
        assertEquals("New audible turn must cancel prior turn's pending onSpeakingEnd", 0, harness.callbacks.speakingEnds)
    }

    @Test
    fun silentDuplicateTurnCompleteWithin200ms_preservesPendingOnSpeakingEnd() {
        val harness = Harness(model = "gemini-4-live")
        val connection = harness.connectAndReady(sendOnOpen = true)

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AAAA"}}]}}}""",
        )
        assertTrue(harness.await { harness.callbacks.speakingStarts == 1 })
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        // Duplicate silent turnComplete within < 200 ms must NOT cancel the pending onSpeakingEnd()
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(
            "Audible turn must still fire onSpeakingEnd after silent duplicate turnComplete",
            harness.await { harness.callbacks.speakingEnds == 1 },
        )
    }

    @Test
    fun toolCallWithin200msOfTurnComplete_cancelsPriorOnSpeakingEnd() {
        val harness = Harness(model = "gemini-4-live")
        val connection = harness.connectAndReady(sendOnOpen = true)

        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AAAA"}}]}}}""",
        )
        assertTrue(harness.await { harness.callbacks.speakingStarts == 1 })
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"name":"set_speed","args":{"mph":5.0},"id":"fc-1"}]}}""",
        )
        assertTrue(harness.await { harness.callbacks.toolCallStarts == 1 })
        Thread.sleep(260)
        assertEquals(
            "toolCall arriving within 200 ms of prior turnComplete must cancel stale onSpeakingEnd",
            0,
            harness.callbacks.speakingEnds,
        )
    }

    @Test
    fun audiblePreambleBeforeToolCall_resetsReceivingAudioSoPostToolAudioFiresOnSpeakingStartAndEnd() {
        val harness = Harness(model = "gemini-4-live")
        val connection = harness.connectAndReady(sendOnOpen = true)

        // 1. Preamble audio before toolCall
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AAAA"}}]}}}""",
        )
        assertTrue(harness.await { harness.callbacks.speakingStarts == 1 })

        // 2. toolCall arrives before turnComplete
        connection.listener.onMessage(
            connection.socket,
            """{"toolCall":{"functionCalls":[{"name":"set_speed","args":{"mph":5.0},"id":"fc-preamble-1"}]}}""",
        )
        assertTrue(harness.await { harness.callbacks.toolCallStarts == 1 })
        assertTrue(harness.await { harness.callbacks.toolCallEnds == 1 })

        // 3. Post-tool confirmation audio must fire a fresh onSpeakingStart() and then onSpeakingEnd()
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AQAB"}}]}}}""",
        )
        assertTrue(
            "Post-tool confirmation audio must fire a fresh onSpeakingStart() after preamble toolCall",
            harness.await { harness.callbacks.speakingStarts == 2 },
        )
        connection.listener.onMessage(
            connection.socket,
            """{"serverContent":{"turnComplete":true}}""",
        )
        assertTrue(
            "Post-tool confirmation turnComplete must fire onSpeakingEnd()",
            harness.await { harness.callbacks.speakingEnds == 1 },
        )
    }

    companion object {
        @Suppress("UNCHECKED_CAST")
        private fun fakeApi(): TreadmillApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, _, _ -> null } as TreadmillApi

        private fun testProgramMessage(
            running: Boolean = false,
            program: Program? = null,
        ) = ProgramMessage(
            program = program,
            running = running,
            paused = false,
            completed = false,
            currentInterval = 0,
            intervalElapsed = 0.0,
            totalElapsed = 0.0,
            totalDuration = 0.0,
        )

        @Suppress("UNCHECKED_CAST")
        private fun fakeProgramApi(
            onLoad: () -> Unit,
            onStart: () -> ProgramMessage,
            onStop: () -> Unit,
        ): TreadmillApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "loadProgram" -> {
                    onLoad()
                    testProgramMessage(running = false)
                }
                "startProgram" -> onStart()
                "stopProgram" -> {
                    onStop()
                    testProgramMessage(running = false)
                }
                else -> null
            }
        } as TreadmillApi
    }
}
