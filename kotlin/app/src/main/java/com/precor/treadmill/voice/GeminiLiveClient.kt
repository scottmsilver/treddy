@file:OptIn(ExperimentalCoroutinesApi::class)

package com.precor.treadmill.voice

import android.os.SystemClock
import android.util.Log
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import kotlinx.coroutines.*
import kotlinx.coroutines.channels.Channel
import kotlinx.serialization.json.*
import okhttp3.*
import java.util.concurrent.ForkJoinPool
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * WebSocket client for Gemini Live (BidiGenerateContentConstrained) API.
 * Port of GeminiLiveClient.ts.
 *
 * Manages the bidirectional streaming connection:
 * - Sends setup message with model config, tools, system prompt
 * - Streams mic audio as base64 PCM chunks
 * - Receives audio responses and tool calls
 * - Handles barge-in (interruption)
 */

enum class ClientState { DISCONNECTED, CONNECTING, CONNECTED, ERROR }

interface GeminiLiveCallbacks {
    fun onStateChange(state: ClientState)
    fun onAudioChunk(pcmBase64: String)
    fun onSpeakingStart()
    fun onSpeakingEnd()
    fun onInterrupted()
    fun onError(msg: String)
    fun onTextFallback(text: String, executedCalls: List<String>) {}
    fun onServerResponse() {}
    fun onToolCallStart() {}
    fun onToolCallEnd() {}
    fun onCloseMicRequested() {}
    fun onUserSpeechStart() {}
    fun onUserSpeechEnd() {}
    fun onUserTranscription(transcript: String) {}
    fun onAssistantTurnComplete(spokenText: String) {}
    fun onTurnCompleteWithoutSpeech() {}
}

/**
 * Returns true for Gemini 3+/4+ Live models that require the modern Live wire format
 * (`thinking_level`, `realtimeInput.audio`, `realtimeInput.text`), and false for legacy
 * Gemini 2.x native-audio models (`thinking_budget`, `mediaChunks`, `client_content`).
 */
internal fun usesModernLiveProtocol(model: String): Boolean =
    !model.trim().removePrefix("models/").startsWith("gemini-2.", ignoreCase = true)

/**
 * Returns true for Gemini 4+ Live models whose native adaptive thinking should be preserved
 * by omitting `thinking_config` (100% tool + math reliability without `minimal` tool drops).
 * Gemini 3.x Live keeps `thinking_level="minimal"`; legacy Gemini 2.x keeps `thinking_budget=0`.
 */
internal fun usesNativeAdaptiveThinking(model: String): Boolean =
    model.trim().removePrefix("models/").startsWith("gemini-4", ignoreCase = true)

/**
 * Returns true for Live models that support `proactivity.proactive_audio` in setup.
 * Explicitly excludes `gemini-3.1-*` (where the Live API rejects `proactivity`).
 */
internal fun supportsProactiveAudio(model: String): Boolean {
    val clean = model.trim().removePrefix("models/").lowercase()
    return clean.startsWith("gemini-4") ||
        clean.startsWith("gemini-3.8") ||
        clean.startsWith("gemini-2.5")
}

class GeminiLiveClient(
    private val apiKey: String,
    private val model: String,
    private val voice: String,
    private val callbacks: GeminiLiveCallbacks,
    private val functionBridge: FunctionBridge,
    private var stateContext: String = "",
    private val smartass: Boolean = false,
    private val okHttpClient: OkHttpClient? = null,
    /** Server-provided tool declarations as raw JSON array (preferred over hardcoded) */
    private val serverTools: kotlinx.serialization.json.JsonArray? = null,
    /** Server-provided system prompt (preferred over hardcoded) */
    private val serverPrompt: String? = null,
    /** Server-provided smartass addendum */
    private val serverSmartass: String? = null,
    private val authMode: GeminiLiveAuthMode = GeminiLiveAuthMode.EPHEMERAL_TOKEN,
    private val webSocketFactory: (OkHttpClient, Request, WebSocketListener) -> WebSocket =
        { client, request, listener -> client.newWebSocket(request, listener) },
    private val debugLog: (String) -> Unit = { message -> Log.d(TAG, message) },
    private val infoLog: (String, String) -> Unit = { tag, message -> Log.i(tag, message) },
    private val errorLog: (String) -> Unit = { message -> Log.e(TAG, message) },
    private val elapsedRealtime: () -> Long = SystemClock::elapsedRealtime,
    private val terminalCallbackDispatch: ((() -> Unit) -> Unit) = { callback ->
        (okHttpClient?.dispatcher?.executorService ?: ForkJoinPool.commonPool()).execute(callback)
    },
    /** Shared stop fence bumped on UI Stop or voice stop_treadmill to invalidate queued/in-flight tools. */
    private val stopFence: StopFence = StopFence(),
    /** When true, starts sandboxed (prewarm slot) until [markPromotedAndConsumeDeferredStop] runs atomically. */
    startsSandboxed: Boolean = false,
    /** Optional additional callback on voice emergency stop_treadmill. */
    private val onEmergencyStop: () -> Unit = {},
    /**
     * Originating StopFence epoch carried from System 1 -> Live escalation.
     * Applies through the first turn so a Stop pressed during WS connect or first-turn inference
     * refuses pre-stop motion tool calls; cleared after the first turn completes.
     */
    initialStopEpoch: Long? = null,
) {
    companion object {
        private const val TAG = "GeminiLive"
        private const val TURN_COMPLETE_DELAY_MS = 200L
        internal const val UNPROMPTED_TOOL_REFUSAL =
            "Refused: no user voice or text request occurred in this turn; do not change treadmill or workout state unprompted."
        private val READ_ONLY_TOOLS = setOf("get_status", "get_workout", "get_workouts", "get_history")

        /**
         * Strict filter for AUDIO-only `outputTranscription` fallback rescue: avoids sending
         * coaching Q&A / advice replies (e.g. "An 8 minute mile is 7.5 mph", "Try setting the
         * incline to 3 percent") or past-tense/passive explanations (e.g. "The belt stopped
         * when I loaded...", "Your HIIT workout is now underway", "Your speed is now adjusted")
         * through `extractIntent`, matching only active declarative action narrations when
         * `gemini-4-live` drops a `toolCall` on a user-initiated turn.
         */
        private val ACTION_NARRATION_REGEX = Regex(
            "(?:" +
                "(?<!\\btry\\s)(?<!\\bconsider\\s)(?<!\\brecommend\\s)(?<!\\bsuggest\\s)(?<!\\bavoid\\s)" +
                "\\b(?:setting|changing|adjusting|switching|bumping|raising|lowering|increasing|" +
                "decreasing|dropping|dialing|putting|cranking|slowing|speeding|stopping|pausing|" +
                "resuming|skipping|extending|starting|loading|closing|muting)\\b" +
                "|\\bi(?:'ll|\\s+will)\\s+(?:set|change|adjust|switch|bump|raise|lower|increase|" +
                "decrease|drop|dial|put|crank|slow|speed|stop|pause|resume|skip|extend|start|load|" +
                "close|mute)\\b" +
                "|\\bi(?:'ve|\\s+have)\\s+(?:stopped|paused)\\s+(?:the\\s+)?(?:treadmill|belt|workout|program)\\b" +
                "|\\bgoing\\s+to\\s+sleep\\b" +
                ")",
            RegexOption.IGNORE_CASE,
        )

        internal fun looksLikeActionNarration(transcription: String): Boolean =
            transcription.isNotBlank() && ACTION_NARRATION_REGEX.containsMatchIn(transcription)
    }

    private val isV31: Boolean = usesModernLiveProtocol(model)
    private val json = Json { ignoreUnknownKeys = true }
    private var ws: WebSocket? = null
    private var ownedClient: OkHttpClient? = null  // only created if no injected client
    private var scope: CoroutineScope? = null
    private var toolCallChannel: Channel<PendingToolBatch>? = null
    private val activeToolBatchCount = AtomicInteger(0)
    private var state: ClientState = ClientState.DISCONNECTED
    private var setupDone = false
    private var connectionToken: ConnectionToken? = null
    @Volatile
    private var receivingAudio = false
    private var turnInProgress = false
    @Volatile
    private var awaitingPostToolTurn = false
    private val toolResponseEpoch = java.util.concurrent.atomic.AtomicLong(0L)
    @Volatile
    private var awaitingPostToolResponseEpoch: Long = 0L
    private var lastSyncedStateContext: String = ""
    private var userTurnAuthorized: Boolean = true
    private var serverVadSpeechActive: Boolean = false
    private var newUserInputDuringAssistantTurn: Boolean = false
    private var bargeInPendingNextTurn: Boolean = false
    private var prePromotionTurnCompleted: Boolean = false
    private var turnCompleteJob: Job? = null
    private val turnTextParts = mutableListOf<String>()
    private val turnInputTranscriptionParts = mutableListOf<String>()
    private val turnOutputTranscriptionParts = mutableListOf<String>()
    private val turnToolCalls = mutableListOf<String>()
    private val cancelledToolCallIds = java.util.Collections.synchronizedSet(HashSet<String>())
    private val promotionStateLock = Any()
    @Volatile
    private var promotedForTools: Boolean = !startsSandboxed
    private val deferredPrePromotionStopIds = HashSet<String>()
    @Volatile
    private var turnGenerateWorkoutFailed = false
    @Volatile
    private var turnCloseMicRequested = false
    @Volatile
    private var turnHadToolCall = false
    @Volatile
    private var isPostToolResponseTurn = false
    @Volatile
    private var firstTurnOriginStopEpoch: Long? = initialStopEpoch
    @Volatile
    private var turnStartStopEpoch: Long? = null

    // Timing instrumentation
    private var lastAudioSentMs = 0L
    @Volatile
    private var lastTurnSentMs = 0L
    @Volatile
    private var turnTimestampLockedToText = false
    private var firstResponseMs = 0L
    private var firstAudioChunkMs = 0L
    private var audioChunkCount = 0

    private class ConnectionToken {
        val terminal = AtomicBoolean(false)
        val acceptedAudioChunks = AtomicInteger(0)
        var audioSendInFlight = false
        var pendingTerminal: TerminalEvent? = null
    }

    private data class PendingToolCall(
        val name: String,
        val id: String?,
        val args: Map<String, JsonElement>,
    )

    private data class PendingToolBatch(
        val calls: List<PendingToolCall>,
        val context: String?,
        val fallbackText: String?,
        val stopEpoch: Long,
        val isEmergencyStop: Boolean = false,
        val deferredRefusedSiblings: List<PendingToolCall> = emptyList(),
        val turnAuthorizedByUser: Boolean = true,
    )

    private data class TerminalEvent(
        val state: ClientState,
        val logMessage: String? = null,
        val callbackMessage: String? = null,
    )

    /** Set by VoiceViewModel to read speech-end timestamp from AudioCapture. */
    var speechEndTimestampProvider: (() -> Long)? = null

    /** Optional live treadmill state supplier (e.g. VoiceViewModel.currentStateContext) for piggybacked sync. */
    @Volatile
    var stateContextProvider: (() -> String)? = null

    /** Optional local mic speech-active supplier (e.g. AudioCapture.isSpeaking) for turn-origin authorization. */
    @Volatile
    var localUserSpeakingProvider: (() -> Boolean)? = null

    /** Optional latency telemetry hook invoked on the first audio or tool response after a sent turn. */
    @Volatile
    var onFirstResponseLatency: ((sendToFirstMs: Long) -> Unit)? = null

    /** Records confirmed local user speech (e.g. from AudioCapture) to authorize the current/next user turn. */
    fun notifyUserSpeechObserved() {
        synchronized(this) {
            userTurnAuthorized = true
            prePromotionTurnCompleted = false
            if (turnInProgress || awaitingPostToolTurn || receivingAudio) {
                newUserInputDuringAssistantTurn = true
            }
        }
    }

    fun setFirstTurnOriginStopEpoch(epoch: Long?) {
        firstTurnOriginStopEpoch = epoch
    }

    /**
     * Consumes any pending deferred pre-promotion stop/pause IDs without flipping [promotedForTools]
     * yet (used right before replaying buffered callbacks so stale TextFallback is dropped while
     * close_mic/tools remain gated during replay).
     */
    internal fun consumeDeferredPrePromotionStopBeforeReplay(): Boolean = synchronized(promotionStateLock) {
        val hadStop = deferredPrePromotionStopIds.isNotEmpty()
        deferredPrePromotionStopIds.clear()
        hadStop
    }

    /**
     * Atomically marks this client as promoted for tool execution / StopFence tripping and
     * consumes any deferred pre-promotion `stop_treadmill` or `pause_program` recorded before flip.
     */
    internal fun markPromotedAndConsumeDeferredStop(): Boolean {
        val hadStop = synchronized(promotionStateLock) {
            promotedForTools = true
            val stop = deferredPrePromotionStopIds.isNotEmpty()
            deferredPrePromotionStopIds.clear()
            stop
        }
        synchronized(this) {
            if (prePromotionTurnCompleted &&
                !turnInProgress &&
                !awaitingPostToolTurn &&
                activeToolBatchCount.get() == 0 &&
                !serverVadSpeechActive &&
                !newUserInputDuringAssistantTurn
            ) {
                userTurnAuthorized = false
            }
            prePromotionTurnCompleted = false
        }
        return hadStop
    }

    val isConnected: Boolean
        get() = state == ClientState.CONNECTED && setupDone

    private fun setState(s: ClientState) {
        state = s
        callbacks.onStateChange(s)
    }

    /**
     * Updates the latest treadmill state snapshot in memory without pushing an unsolicited
     * standalone WebSocket turn (which Gemini Live treats as a new user message, causing
     * duplicate confirmations or unprompted tool calls).
     *
     * Fresh state is delivered piggybacked inside every `toolResponse` (`current_state`),
     * prepended to explicit `sendTextPrompt` turns when changed since last sync, and
     * queryable on demand via the read-only `get_status` / `get_workout` tools.
     */
    fun updateStateContext(ctx: String) {
        synchronized(this) {
            if (ctx == stateContext) return
            stateContext = ctx
        }
    }

    private fun snapshotCurrentStateAndMarkSynced(): String = synchronized(this) {
        val provided = stateContextProvider?.invoke()?.takeIf { it.isNotEmpty() }
        if (provided != null) {
            stateContext = provided
        }
        stateContext.also { lastSyncedStateContext = it }
    }

    private fun isAllowedWithoutFreshUserInput(call: PendingToolCall): Boolean = when (call.name) {
        "stop_treadmill", "pause_program", "pause", "close_mic" -> true
        in READ_ONLY_TOOLS -> true
        "set_speed" -> call.args["mph"]?.jsonPrimitive?.doubleOrNull == 0.0
        else -> false
    }

    private fun markTurnInProgress() {
        val started = synchronized(this) {
            if (turnInProgress) false else {
                turnInProgress = true
                bargeInPendingNextTurn = false
                serverVadSpeechActive = false
                newUserInputDuringAssistantTurn = false
                true
            }
        }
        if (started) debugLog("Turn activity started")
    }

    fun connect() {
        if (ws != null) return
        val token = ConnectionToken()
        connectionToken = token
        synchronized(this) {
            lastSyncedStateContext = ""
            userTurnAuthorized = true
            serverVadSpeechActive = false
            newUserInputDuringAssistantTurn = false
            bargeInPendingNextTurn = false
            prePromotionTurnCompleted = false
        }
        setState(ClientState.CONNECTING)

        // CRITICAL: limitedParallelism(1) ensures messages are processed
        // sequentially. Without this, audio chunks get enqueued out of order
        // because Dispatchers.IO is a thread pool.
        val connScope = CoroutineScope(Dispatchers.IO.limitedParallelism(1) + SupervisorJob())
        val toolQueue = Channel<PendingToolBatch>(Channel.UNLIMITED)
        scope = connScope
        toolCallChannel = toolQueue
        // Single-consumer FIFO tool worker: guarantees sequential tool execution across
        // back-to-back WS frames (e.g. generate_workout completes loadProgram() before
        // start_workout runs) without blocking incoming audio playback or emergency stop.
        connScope.launch {
            for (batch in toolQueue) {
                try {
                    executeToolBatch(batch)
                } catch (e: CancellationException) {
                    if (!currentCoroutineContext().isActive) throw e
                    errorLog("Tool batch cancelled unexpectedly: ${e.message}")
                } catch (e: Exception) {
                    errorLog("Unexpected error in tool batch: ${e.message}")
                }
            }
        }
        // WebSockets need infinite read timeout — derive from injected client
        // (shares connection pool + SSL config + pingInterval) or create a standalone one.
        val activeClient = (okHttpClient ?: OkHttpClient.Builder()
            .pingInterval(20, java.util.concurrent.TimeUnit.SECONDS)
            .build()
            .also { ownedClient = it })
            .newBuilder()
            .readTimeout(0, java.util.concurrent.TimeUnit.MILLISECONDS)
            .build()

        val url = buildGeminiLiveWebSocketUrl(apiKey, authMode)
        debugLog("Connecting to Gemini Live (model=$model, authMode=$authMode)")
        val request = Request.Builder().url(url).build()

        val wsListener = object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                if (!isCurrentConnection(webSocket, token)) return
                debugLog("WebSocket connected, sending setup...")
                sendSetup()
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                if (!isCurrentConnection(webSocket, token)) return
                val receivedStopEpoch = stopFence.current()
                val receivedToolResponseEpoch = toolResponseEpoch.get()
                debugLog("onMessage(text): ${text.take(300)}")
                scope?.launch {
                    if (isCurrentConnection(webSocket, token)) {
                        handleMessage(text, receivedStopEpoch, receivedToolResponseEpoch)
                    }
                }
            }

            override fun onMessage(webSocket: WebSocket, bytes: okio.ByteString) {
                if (!isCurrentConnection(webSocket, token)) return
                val receivedStopEpoch = stopFence.current()
                val receivedToolResponseEpoch = toolResponseEpoch.get()
                val text = bytes.utf8()
                debugLog("onMessage(binary, ${bytes.size} bytes): ${text.take(300)}")
                scope?.launch {
                    if (isCurrentConnection(webSocket, token)) {
                        handleMessage(text, receivedStopEpoch, receivedToolResponseEpoch)
                    }
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                finishConnection(
                    webSocket = webSocket,
                    token = token,
                    terminalState = ClientState.ERROR,
                    logMessage = "WebSocket error: ${redactSecrets(t.message)}",
                    callbackMessage = "WebSocket connection error",
                )
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                finishConnection(
                    webSocket = webSocket,
                    token = token,
                    terminalState = ClientState.DISCONNECTED,
                    logMessage = "WebSocket closed: $code $reason",
                )
            }
        }
        synchronized(this) {
            ws = webSocketFactory(activeClient, request, wsListener)
        }
    }

    fun disconnect() {
        val socket = ws
        val token = connectionToken
        if (socket == null || token == null) return
        socket.close(1000, "Client disconnect")
        finishConnection(socket, token, ClientState.DISCONNECTED)
    }

    private fun isCurrentConnection(webSocket: WebSocket, token: ConnectionToken): Boolean =
        synchronized(this) {
            ws === webSocket && connectionToken === token && !token.terminal.get()
        }

    private fun finishConnection(
        webSocket: WebSocket,
        token: ConnectionToken,
        terminalState: ClientState,
        logMessage: String? = null,
        callbackMessage: String? = null,
    ) {
        val requested = TerminalEvent(terminalState, logMessage, callbackMessage)
        val claimed = synchronized(this) {
            if (ws !== webSocket || connectionToken !== token) return
            if (token.terminal.get()) return
            if (token.audioSendInFlight) {
                token.pendingTerminal = preferTerminal(token.pendingTerminal, requested)
                return
            }
            claimTerminalLocked(webSocket, token, requested)
        }
        claimed?.let(::publishTerminal)
    }

    private fun preferTerminal(current: TerminalEvent?, requested: TerminalEvent): TerminalEvent =
        when {
            current == null -> requested
            current.state == ClientState.ERROR -> current
            requested.state == ClientState.ERROR -> requested
            else -> current
        }

    private fun claimTerminalLocked(
        webSocket: WebSocket,
        token: ConnectionToken,
        event: TerminalEvent,
    ): TerminalEvent? {
        if (ws !== webSocket || connectionToken !== token) return null
        if (!token.terminal.compareAndSet(false, true)) return null
        state = event.state
        cleanup()
        return event
    }

    private fun publishTerminal(event: TerminalEvent) {
        event.logMessage?.let { message ->
            if (event.state == ClientState.ERROR) errorLog(message) else debugLog(message)
        }
        event.callbackMessage?.let(callbacks::onError)
        callbacks.onStateChange(event.state)
    }

    private fun flushUserTranscription() {
        val joined = synchronized(turnInputTranscriptionParts) {
            if (turnInputTranscriptionParts.isEmpty()) return
            turnInputTranscriptionParts.joinToString("").trim().also {
                turnInputTranscriptionParts.clear()
            }
        }
        if (joined.isNotBlank()) {
            callbacks.onUserTranscription(joined)
        }
    }

    private fun cleanup() {
        // Clear pending input transcription without flushing so disconnect/profile-switch
        // teardown never repopulates cleared WorkoutSessionNotes.
        synchronized(turnInputTranscriptionParts) {
            turnInputTranscriptionParts.clear()
        }
        synchronized(this) {
            ws = null
            connectionToken = null
            setupDone = false
            receivingAudio = false
            turnInProgress = false
            awaitingPostToolTurn = false
            awaitingPostToolResponseEpoch = 0L
            lastSyncedStateContext = ""
            userTurnAuthorized = true
            serverVadSpeechActive = false
            newUserInputDuringAssistantTurn = false
            bargeInPendingNextTurn = false
            prePromotionTurnCompleted = false
            turnTextParts.clear()
            turnInputTranscriptionParts.clear()
            turnOutputTranscriptionParts.clear()
            turnToolCalls.clear()
            cancelledToolCallIds.clear()
            synchronized(promotionStateLock) {
                deferredPrePromotionStopIds.clear()
            }
            turnGenerateWorkoutFailed = false
            turnCloseMicRequested = false
            turnHadToolCall = false
            isPostToolResponseTurn = false
            turnStartStopEpoch = null
            lastTurnSentMs = 0L
            turnTimestampLockedToText = false
            turnCompleteJob?.cancel()
            turnCompleteJob = null
            toolCallChannel?.close()
            toolCallChannel = null
            scope?.cancel()
            scope = null
            // Only shutdown client we created ourselves, not the injected shared one
            try {
                ownedClient?.dispatcher?.executorService?.shutdownNow()
            } catch (_: Exception) {}
            ownedClient = null
        }
    }

    private fun FunctionDeclaration.toJsonObject(): JsonObject = buildJsonObject {
        put("name", name)
        put("description", description)
        putJsonObject("parameters") {
            put("type", parameters.type)
            putJsonObject("properties") {
                for ((key, param) in parameters.properties) {
                    putJsonObject(key) {
                        put("type", param.type)
                        param.description?.let { put("description", it) }
                        param.items?.let { put("items", it) }
                    }
                }
            }
            parameters.required?.let { req ->
                putJsonArray("required") { req.forEach { add(it) } }
            }
        }
    }

    private fun sendSetup() {
        val rawPrompt = serverPrompt ?: VOICE_SYSTEM_PROMPT
        val promptWithCloseMic = if ("close_mic" in rawPrompt) {
            rawPrompt
        } else {
            "$rawPrompt\n- close_mic: end the active voice session and close the microphone when the user says \"close the mic\", \"turn off the mic\", \"stop listening\", \"mute\", \"that's all\", \"go to sleep\", or \"we're done\"."
        }
        val promptWithGetWorkout = if ("get_workout" in promptWithCloseMic) {
            promptWithCloseMic
        } else {
            "$promptWithCloseMic\n- get_workout: inspect the currently running or loaded workout program (intervals, speeds, inclines, top speed, max incline, distance, climb, progress). Always use state context or get_workout — never guess."
        }
        val promptWithGetStatus = if ("get_status" in promptWithGetWorkout) {
            promptWithGetWorkout
        } else {
            "$promptWithGetWorkout\n- get_status: read live speed, incline, mode, running/paused program & interval, elapsed/remaining time, distance, climb, calories, heart rate, and session notes when asked about live status."
        }
        val prompt = if ("stay completely silent" in promptWithGetStatus) {
            promptWithGetStatus
        } else {
            "$promptWithGetStatus\n- If incoming audio is just treadmill belt/footstep noise, unintelligible mumbling, distant TV/podcast dialogue, or side conversation between other people not addressed to you as a treadmill coach, stay completely silent and do not reply."
        }
        val promptWithEnglishLock = if ("ALWAYS speak and respond strictly in English" in prompt) {
            prompt
        } else {
            "$prompt\n- LANGUAGE RULE — CRITICAL: The user ALWAYS speaks English. Always interpret short, muffled, or noisy audio as English, and ALWAYS speak and respond strictly in English."
        }
        val smartassText = serverSmartass ?: VOICE_SMARTASS_ADDENDUM
        val basePrompt = if (smartass) promptWithEnglishLock + smartassText else promptWithEnglishLock
        val setupState = snapshotCurrentStateAndMarkSynced()
        val systemText = if (setupState.isNotEmpty()) {
            "$basePrompt\n\nCurrent treadmill state:\n$setupState"
        } else {
            basePrompt
        }

        // Use server-provided tools (Pi mode) or Android's up-to-date TOOL_DECLARATIONS.
        // Always ensure Android's `close_mic`, `get_workout`, and `get_status` tools are merged in
        // even when legacy/Pi serverTools omits them.
        val rawToolDecls = if (serverTools != null && serverTools.isNotEmpty()) {
            // Server sends [{functionDeclarations: [...]}] — extract the inner array
            val first = serverTools[0] as? kotlinx.serialization.json.JsonObject
            first?.get("functionDeclarations") as? kotlinx.serialization.json.JsonArray
                ?: serverTools  // fallback: treat as flat array
        } else {
            buildJsonArray {
                for (decl in TOOL_DECLARATIONS) {
                    add(decl.toJsonObject())
                }
            }
        }
        val existingToolNames = rawToolDecls.mapNotNull { el ->
            (el as? kotlinx.serialization.json.JsonObject)?.get("name")?.jsonPrimitive?.contentOrNull
        }.toSet()
        val missingRequiredDecls = listOf("close_mic", "get_workout", "get_status").mapNotNull { reqName ->
            if (reqName in existingToolNames) null
            else TOOL_DECLARATIONS.firstOrNull { it.name == reqName }
        }
        val toolDecls = if (missingRequiredDecls.isEmpty()) {
            rawToolDecls
        } else {
            buildJsonArray {
                for (el in rawToolDecls) add(el)
                for (decl in missingRequiredDecls) add(decl.toJsonObject())
            }
        }

        val setup = buildJsonObject {
            putJsonObject("setup") {
                put("model", "models/${model.trim().removePrefix("models/")}")
                putJsonObject("system_instruction") {
                    putJsonArray("parts") {
                        addJsonObject { put("text", systemText) }
                    }
                }
                putJsonArray("tools") {
                    addJsonObject {
                        put("function_declarations", toolDecls)
                    }
                }
                putJsonObject("generation_config") {
                    putJsonObject("speech_config") {
                        putJsonObject("voice_config") {
                            putJsonObject("prebuilt_voice_config") {
                                put("voice_name", voice)
                            }
                        }
                        if (isV31) {
                            put("language_code", "en-US")
                        }
                    }
                    putJsonArray("response_modalities") { add("AUDIO") }
                    // Gemini 4+ Live uses native adaptive thinking (omit thinking_config for
                    // reliable tool calling + math); keep minimal/0 overrides for Gemini 3.x/2.x.
                    if (!usesNativeAdaptiveThinking(model)) {
                        putJsonObject("thinking_config") {
                            if (isV31) {
                                put("thinking_level", "minimal")
                            } else {
                                put("thinking_budget", 0)
                            }
                        }
                    }
                }
                if (supportsProactiveAudio(model)) {
                    putJsonObject("proactivity") {
                        put("proactive_audio", true)
                    }
                }
                if (isV31) {
                    putJsonObject("input_audio_transcription") {}
                    putJsonObject("output_audio_transcription") {}
                }
                putJsonObject("realtime_input_config") {
                    putJsonObject("automatic_activity_detection") {
                        put("start_of_speech_sensitivity", "START_SENSITIVITY_HIGH")
                        put("end_of_speech_sensitivity", "END_SENSITIVITY_HIGH")
                        put("prefix_padding_ms", 120)
                        put("silence_duration_ms", 320)
                    }
                }
            }
        }

        val setupStr = setup.toString()
        debugLog("Setup message (first 500): ${setupStr.take(500)}")
        ws?.send(setupStr)
    }

    internal suspend fun handleMessageForTest(
        raw: String,
        receivedStopEpoch: Long = 0L,
        receivedToolResponseEpoch: Long = toolResponseEpoch.get(),
    ) {
        handleMessage(raw, receivedStopEpoch, receivedToolResponseEpoch)
    }

    private suspend fun handleMessage(
        raw: String,
        receivedStopEpoch: Long,
        receivedToolResponseEpoch: Long,
    ) {
        val msg = try {
            json.parseToJsonElement(raw).jsonObject
        } catch (e: Exception) {
            Log.w(TAG, "Failed to parse message: ${raw.take(200)}", e)
            return
        }

        // Setup complete
        if ("setupComplete" in msg || "setup_complete" in msg) {
            debugLog("Setup complete, ready for audio")
            synchronized(this) {
                setupDone = true
            }
            setState(ClientState.CONNECTED)
            return
        }

        // Tool call cancellation
        if ("toolCallCancellation" in msg || "tool_call_cancellation" in msg) {
            val cancelObj = (msg["toolCallCancellation"] ?: msg["tool_call_cancellation"])?.jsonObject
            val cancelIds = cancelObj?.get("ids")?.jsonArray?.mapNotNull { it.jsonPrimitive.contentOrNull }.orEmpty()
            if (cancelIds.isNotEmpty()) {
                cancelledToolCallIds.addAll(cancelIds)
                synchronized(promotionStateLock) {
                    deferredPrePromotionStopIds.removeAll(cancelIds.toSet())
                }
            }
            synchronized(this) {
                if (activeToolBatchCount.get() == 0) {
                    turnInProgress = false
                    awaitingPostToolTurn = false
                    awaitingPostToolResponseEpoch = 0L
                }
            }
            return
        }

        // Server-side automatic voice activity detection (e.g. ACTIVITY_END -> immediate "Thinking" feedback)
        val voiceActivity = (msg["voiceActivity"] ?: msg["voice_activity"])?.jsonObject
        if (voiceActivity != null) {
            val activityType = (
                voiceActivity["voiceActivityType"]
                    ?: voiceActivity["voice_activity_type"]
                    ?: voiceActivity["type"]
                )?.jsonPrimitive?.contentOrNull
            if (activityType == "ACTIVITY_END") {
                debugLog("Server VAD: ACTIVITY_END")
                synchronized(this) {
                    serverVadSpeechActive = false
                    userTurnAuthorized = true
                }
                flushUserTranscription()
                callbacks.onUserSpeechEnd()
            } else if (activityType == "ACTIVITY_START") {
                synchronized(this) {
                    awaitingPostToolTurn = false
                    awaitingPostToolResponseEpoch = 0L
                    userTurnAuthorized = true
                    prePromotionTurnCompleted = false
                    serverVadSpeechActive = true
                    if (turnInProgress || receivingAudio) {
                        newUserInputDuringAssistantTurn = true
                    }
                }
                callbacks.onUserSpeechStart()
            }
        }

        // Server content (audio, turn complete, interrupted)
        val serverContent = (msg["serverContent"] ?: msg["server_content"])?.jsonObject
        if (serverContent != null) {
            val now = elapsedRealtime()
            val turnSentMs = if (lastTurnSentMs > 0L) lastTurnSentMs else lastAudioSentMs
            if (firstResponseMs == 0L && turnSentMs > 0L) {
                firstResponseMs = now
                val delta = (now - turnSentMs).coerceAtLeast(0L)
                infoLog("VoiceTiming", "GEMINI_FIRST_RESPONSE: ${delta}ms after last mic/text turn")
            }

            val speechState = (serverContent["speechState"] ?: serverContent["speech_state"])
                ?.jsonPrimitive?.contentOrNull
            if (speechState == "SPEECH") {
                if (turnStartStopEpoch == null) turnStartStopEpoch = receivedStopEpoch
                markTurnInProgress()
            }

            // Interrupted
            if (serverContent["interrupted"]?.jsonPrimitive?.booleanOrNull == true) {
                debugLog(">>> INTERRUPTED by server (barge-in detected)")
                synchronized(this) {
                    turnInProgress = false
                    awaitingPostToolTurn = false
                    awaitingPostToolResponseEpoch = 0L
                    userTurnAuthorized = true
                    bargeInPendingNextTurn = true
                    newUserInputDuringAssistantTurn = false
                }
                receivingAudio = false
                // Reset timing so next turn measures from fresh
                firstResponseMs = 0L
                firstAudioChunkMs = 0L
                audioChunkCount = 0
                turnTimestampLockedToText = false
                turnTextParts.clear()
                flushUserTranscription()
                turnOutputTranscriptionParts.clear()
                turnToolCalls.clear()
                turnGenerateWorkoutFailed = false
                turnCloseMicRequested = false
                turnHadToolCall = false
                isPostToolResponseTurn = false
                turnStartStopEpoch = null
                turnCompleteJob?.cancel()
                turnCompleteJob = null
                callbacks.onInterrupted()
                return
            }

            // Input audio transcription (user speech transcribed by Gemini Live, bounded)
            val inputTranscription = (serverContent["inputTranscription"] ?: serverContent["input_transcription"])?.jsonObject
            val inTransText = inputTranscription?.get("text")?.jsonPrimitive?.contentOrNull
            if (!inTransText.isNullOrEmpty()) {
                if (inTransText.isNotBlank()) {
                    synchronized(this) {
                        if (!turnInProgress && !awaitingPostToolTurn && !receivingAudio) {
                            userTurnAuthorized = true
                        }
                    }
                }
                synchronized(turnInputTranscriptionParts) {
                    if (turnInputTranscriptionParts.size < 256 &&
                        turnInputTranscriptionParts.sumOf { it.length } + inTransText.length <= 4096
                    ) {
                        turnInputTranscriptionParts.add(inTransText)
                    }
                }
            }

            // Output audio transcription (streamed alongside AUDIO-only responses on modern Live)
            val outputTranscription = (serverContent["outputTranscription"] ?: serverContent["output_transcription"])?.jsonObject
            val outTransText = outputTranscription?.get("text")?.jsonPrimitive?.contentOrNull
            if (!outTransText.isNullOrEmpty()) {
                if (turnStartStopEpoch == null) turnStartStopEpoch = receivedStopEpoch
                markTurnInProgress()
                turnOutputTranscriptionParts.add(outTransText)
            }

            // Turn complete
            if (serverContent["turnComplete"]?.jsonPrimitive?.booleanOrNull == true ||
                serverContent["turn_complete"]?.jsonPrimitive?.booleanOrNull == true
            ) {
                flushUserTranscription()
                val textJoined = turnTextParts.joinToString(" ").trim()
                val transcriptionJoined = turnOutputTranscriptionParts.joinToString("").trim()
                val (waitingForPostTool, arrivedAfterToolResponse) = synchronized(this) {
                    awaitingPostToolTurn to (awaitingPostToolTurn && receivedToolResponseEpoch >= awaitingPostToolResponseEpoch)
                }
                val postToolTurn = isPostToolResponseTurn && (!waitingForPostTool || arrivedAfterToolResponse)
                val hadToolCall = turnHadToolCall || turnToolCalls.isNotEmpty()
                val turnAudioChunks = audioChunkCount
                val closeMicRequestedInTurn = turnCloseMicRequested
                val isSilentIgnoredTurn = turnAudioChunks == 0 &&
                    activeToolBatchCount.get() == 0 &&
                    !closeMicRequestedInTurn &&
                    !hadToolCall &&
                    textJoined.isEmpty() &&
                    transcriptionJoined.isEmpty()
                if (!isSilentIgnoredTurn) {
                    callbacks.onServerResponse()
                }
                debugLog(
                    "Turn complete: toolCalls=$turnToolCalls, postTool=$postToolTurn, text=${textJoined.ifEmpty { "(none)" }}, " +
                        "outputTranscriptionLen=${transcriptionJoined.length}",
                )
                if (turnSentMs > 0L) {
                    infoLog("VoiceTiming", "TURN_COMPLETE: ${now - turnSentMs}ms after last mic/text turn, $audioChunkCount audio chunks received")
                }
                // Reset timing for next turn
                firstResponseMs = 0L
                firstAudioChunkMs = 0L
                audioChunkCount = 0
                turnTimestampLockedToText = false
                val originEpoch = firstTurnOriginStopEpoch
                val turnEpoch = turnStartStopEpoch
                val originStale = (originEpoch != null && stopFence.isStale(originEpoch)) ||
                    (turnEpoch != null && stopFence.isStale(turnEpoch))
                val wasAuthorizedTurn = synchronized(this) { userTurnAuthorized } ||
                    (localUserSpeakingProvider?.invoke() == true)
                // STRICTLY suppress onTextFallback on post-toolResponse confirmation turns and
                // unprompted turns without fresh user input so Gemini's confirmation or phantom
                // follow-up narration can never fire or double-fire treadmill tools.
                val fallbackNarration = when {
                    postToolTurn -> ""
                    !wasAuthorizedTurn -> ""
                    textJoined.isNotEmpty() -> textJoined
                    transcriptionJoined.isNotEmpty() &&
                        !hadToolCall &&
                        looksLikeActionNarration(transcriptionJoined) -> transcriptionJoined
                    else -> ""
                }
                if (fallbackNarration.isNotEmpty() && !turnGenerateWorkoutFailed && !originStale && !closeMicRequestedInTurn) {
                    callbacks.onTextFallback(fallbackNarration, turnToolCalls.toList())
                }
                val assistantSpokenText = transcriptionJoined.ifEmpty { textJoined }
                if ((turnAudioChunks > 0 || assistantSpokenText.isNotEmpty()) && !isSilentIgnoredTurn && !closeMicRequestedInTurn) {
                    callbacks.onAssistantTurnComplete(assistantSpokenText)
                }
                turnTextParts.clear()
                flushUserTranscription()
                turnOutputTranscriptionParts.clear()
                turnToolCalls.clear()
                turnGenerateWorkoutFailed = false
                turnCloseMicRequested = false
                turnHadToolCall = false
                if (!waitingForPostTool || arrivedAfterToolResponse) {
                    isPostToolResponseTurn = false
                }
                firstTurnOriginStopEpoch = null
                turnStartStopEpoch = null

                val clearAwaiting = (arrivedAfterToolResponse || (!waitingForPostTool && !hadToolCall)) &&
                    activeToolBatchCount.get() == 0
                val localSpeakingNow = localUserSpeakingProvider?.invoke() == true
                synchronized(this) {
                    turnInProgress = false
                    if (clearAwaiting) {
                        awaitingPostToolTurn = false
                        awaitingPostToolResponseEpoch = 0L
                    }
                    if (isSilentIgnoredTurn && bargeInPendingNextTurn) {
                        // Empty closeout turnComplete immediately following `interrupted: true`:
                        // consume the closeout marker and keep userTurnAuthorized = true for the barge-in turn.
                        bargeInPendingNextTurn = false
                    } else if (promotedForTools && activeToolBatchCount.get() == 0 && !awaitingPostToolTurn) {
                        if (!serverVadSpeechActive && !newUserInputDuringAssistantTurn && !localSpeakingNow) {
                            userTurnAuthorized = false
                        }
                        newUserInputDuringAssistantTurn = false
                        bargeInPendingNextTurn = false
                    } else if (!promotedForTools && !isSilentIgnoredTurn && activeToolBatchCount.get() == 0 && !awaitingPostToolTurn) {
                        prePromotionTurnCompleted = true
                    }
                }

                if (turnAudioChunks == 0 && activeToolBatchCount.get() == 0 && !closeMicRequestedInTurn) {
                    callbacks.onTurnCompleteWithoutSpeech()
                }

                // Small delay to let last audio chunks finish before signaling speaking end.
                // Clear receivingAudio immediately so a fast next-turn modelTurn (< 200 ms)
                // always triggers onSpeakingStart() cleanly. Only replace turnCompleteJob when
                // this turn actually emitted audio so a silent/duplicate turnComplete within
                // 200 ms never cancels the prior audible turn's pending onSpeakingEnd().
                val wasReceivingAudio = receivingAudio
                receivingAudio = false
                if (wasReceivingAudio) {
                    turnCompleteJob?.cancel()
                    turnCompleteJob = scope?.launch {
                        delay(TURN_COMPLETE_DELAY_MS)
                        if (!receivingAudio) {
                            callbacks.onSpeakingEnd()
                        }
                    }
                }
                return
            }

            // Model turn — audio and text parts
            val modelTurn = (serverContent["modelTurn"] ?: serverContent["model_turn"])?.jsonObject
            val parts = modelTurn?.get("parts")?.jsonArray
            if (parts != null) {
                if (turnStartStopEpoch == null) turnStartStopEpoch = receivedStopEpoch
                markTurnInProgress()
                callbacks.onServerResponse()
                for (part in parts) {
                    val partObj = part.jsonObject

                    // Collect text parts for fallback detection
                    val text = partObj["text"]?.jsonPrimitive?.contentOrNull
                    if (!text.isNullOrBlank()) {
                        debugLog("modelTurn text: $text")
                        turnTextParts.add(text)
                    }

                    // Audio inline data
                    val inlineData = (partObj["inlineData"] ?: partObj["inline_data"])?.jsonObject
                    val audioData = inlineData?.get("data")?.jsonPrimitive?.contentOrNull
                    if (audioData != null) {
                        audioChunkCount++
                        if (!receivingAudio) {
                            receivingAudio = true
                            firstAudioChunkMs = now
                            val speechEndMs = speechEndTimestampProvider?.invoke() ?: 0L
                            if (turnSentMs > 0L) {
                                val fromTurn = (now - turnSentMs).coerceAtLeast(0L)
                                val fromSpeechEnd = if (speechEndMs > 0L) now - speechEndMs else -1L
                                infoLog("VoiceTiming", "GEMINI_FIRST_AUDIO: ${fromTurn}ms after last mic/text turn, ${fromSpeechEnd}ms after speech ended (PERCEIVED LATENCY)")
                                onFirstResponseLatency?.invoke(fromTurn)
                            }
                            callbacks.onSpeakingStart()
                        }
                        turnCompleteJob?.cancel()
                        turnCompleteJob = null
                        callbacks.onAudioChunk(audioData)
                    }
                }
            }
        }

        // Tool call — serialize non-stop tool calls strictly FIFO via toolCallChannel so
        // back-to-back frames (e.g. generate_workout followed 17 ms later by start_workout)
        // never race, while emergency stop_treadmill bypasses the queue immediately.
        val toolCall = (msg["toolCall"] ?: msg["tool_call"])?.jsonObject
        val functionCalls = toolCall?.get("functionCalls")?.jsonArray
        if (functionCalls != null) {
            // Cancel any pending prior-turn onSpeakingEnd() and reset receivingAudio so
            // post-tool confirmation audio always fires a fresh onSpeakingStart().
            turnCompleteJob?.cancel()
            turnCompleteJob = null
            receivingAudio = false
            val parsedCalls = mutableListOf<PendingToolCall>()
            for (fc in functionCalls) {
                val fcObj = fc.jsonObject
                val name = fcObj["name"]?.jsonPrimitive?.content ?: continue
                val fcId = fcObj["id"]?.jsonPrimitive?.contentOrNull
                val args = fcObj["args"]?.jsonObject?.let { argsObj ->
                    argsObj.entries.associate { (k, v) -> k to v }
                } ?: emptyMap()
                parsedCalls.add(PendingToolCall(name = name, id = fcId, args = args))
            }
            turnHadToolCall = true
            flushUserTranscription()
            val localSpeaking = localUserSpeakingProvider?.invoke() == true
            val turnAuthorized = synchronized(this) {
                if (localSpeaking) userTurnAuthorized = true
                if (!turnInProgress) {
                    bargeInPendingNextTurn = false
                    serverVadSpeechActive = false
                    newUserInputDuringAssistantTurn = false
                }
                if (parsedCalls.any { it.name != "close_mic" }) {
                    awaitingPostToolTurn = true
                    awaitingPostToolResponseEpoch = Long.MAX_VALUE
                    turnInProgress = true
                }
                userTurnAuthorized
            }
            if (parsedCalls.all { it.name == "close_mic" }) {
                markTurnInProgress()
            }
            callbacks.onServerResponse()
            val now = elapsedRealtime()
            val turnSentMs = if (lastTurnSentMs > 0L) lastTurnSentMs else lastAudioSentMs
            if (firstResponseMs == 0L && turnSentMs > 0L) {
                firstResponseMs = now
                onFirstResponseLatency?.invoke((now - turnSentMs).coerceAtLeast(0L))
            }

            if (parsedCalls.isNotEmpty()) {
                val context = turnTextParts.takeIf { it.isNotEmpty() }?.joinToString(" ")
                val fallbackText = if (turnTextParts.isNotEmpty()) {
                    val joined = turnTextParts.joinToString(" ")
                    turnTextParts.clear()
                    if (isPostToolResponseTurn) null else joined
                } else {
                    null
                }
                val emergencyStops = parsedCalls.filter { it.name == "stop_treadmill" }
                val closeMicSiblings = parsedCalls.filter { it.name == "close_mic" }
                val nonStopQueuedCalls = parsedCalls.filter { it.name != "stop_treadmill" && it.name != "close_mic" }
                val queuedCalls = parsedCalls.filter { it.name != "stop_treadmill" }

                if (emergencyStops.isNotEmpty()) {
                    // Safety priority: trip shared stopFence immediately when promoted, clear pending
                    // narration fallback text, refuse all motion/non-stop sibling calls in this same
                    // frame right away (or defer refusals until promotion when sandboxed), and execute
                    // stop_treadmill immediately (followed by any same-frame close_mic).
                    val allowTrip = synchronized(promotionStateLock) {
                        if (promotedForTools) {
                            true
                        } else {
                            for (stopCall in emergencyStops) {
                                deferredPrePromotionStopIds.add(stopCall.id ?: "__anon_stop__")
                            }
                            false
                        }
                    }
                    val newEpoch = if (allowTrip) stopFence.trip() else stopFence.current()
                    if (allowTrip) {
                        onEmergencyStop()
                    }
                    turnTextParts.clear()
                    turnOutputTranscriptionParts.clear()
                    if (allowTrip) {
                        for (sibling in nonStopQueuedCalls) {
                            turnToolCalls.add(sibling.name)
                            debugLog("toolCall refused (same-frame stop_treadmill): ${sibling.name} id=${sibling.id}")
                            sendToolResponse(
                                sibling.name,
                                TreadmillToolExecutor.STALE_STOP_REFUSAL,
                                sibling.id,
                            )
                        }
                    }
                    val stopBatch = PendingToolBatch(
                        calls = emergencyStops + closeMicSiblings,
                        context = context,
                        fallbackText = null,
                        stopEpoch = newEpoch,
                        isEmergencyStop = true,
                        deferredRefusedSiblings = if (allowTrip) emptyList() else nonStopQueuedCalls,
                        turnAuthorizedByUser = turnAuthorized,
                    )
                    // Launch with NonCancellable so concurrent close_mic / disconnect / onPause
                    // scope cancellation can never drop or abort an emergency stop_treadmill,
                    // while staying dispatched off the OkHttp reader thread.
                    scope?.launch(NonCancellable) {
                        try {
                            executeToolBatch(stopBatch)
                        } catch (e: CancellationException) {
                            if (!currentCoroutineContext().isActive) throw e
                            errorLog("Emergency stop batch cancelled unexpectedly: ${e.message}")
                        } catch (e: Exception) {
                            errorLog("Unexpected error in emergency stop batch: ${e.message}")
                        }
                    }
                } else if (queuedCalls.isNotEmpty()) {
                    synchronized(promotionStateLock) {
                        if (!promotedForTools) {
                            for (c in queuedCalls) {
                                if (c.name == "pause_program" || c.name == "pause") {
                                    deferredPrePromotionStopIds.add(c.id ?: "__anon_pause__")
                                }
                            }
                        }
                    }
                    toolCallChannel?.trySend(
                        PendingToolBatch(
                            calls = queuedCalls,
                            context = context,
                            fallbackText = fallbackText,
                            stopEpoch = receivedStopEpoch,
                            turnAuthorizedByUser = turnAuthorized,
                        ),
                    )
                }
            }
        }
    }

    private suspend fun executeToolBatch(batch: PendingToolBatch) {
        if (activeToolBatchCount.incrementAndGet() == 1) {
            callbacks.onToolCallStart()
        }
        var anyRefusedAsStale = false
        var anyCancelledOrAborted = false
        try {
            if (batch.deferredRefusedSiblings.isNotEmpty()) {
                val promoted = functionBridge.awaitPromotionGate()
                if (!promoted) {
                    anyCancelledOrAborted = true
                    synchronized(promotionStateLock) {
                        for (c in batch.calls) {
                            deferredPrePromotionStopIds.remove(c.id ?: "__anon_stop__")
                        }
                    }
                    return
                }
                for (sibling in batch.deferredRefusedSiblings) {
                    val siblingCancelled = sibling.id != null && sibling.id in cancelledToolCallIds
                    if (siblingCancelled) {
                        cancelledToolCallIds.remove(sibling.id)
                        anyCancelledOrAborted = true
                        continue
                    }
                    turnToolCalls.add(sibling.name)
                    debugLog("toolCall refused (post-promotion same-frame stop_treadmill): ${sibling.name} id=${sibling.id}")
                    sendToolResponse(
                        sibling.name,
                        TreadmillToolExecutor.STALE_STOP_REFUSAL,
                        sibling.id,
                    )
                }
            }
            for (call in batch.calls) {
                val isCancelled: () -> Boolean = { call.id != null && call.id in cancelledToolCallIds }
                if (isCancelled()) {
                    call.id?.let(cancelledToolCallIds::remove)
                    anyCancelledOrAborted = true
                    if (call.name == "generate_workout") turnGenerateWorkoutFailed = true
                    debugLog("toolCall skipped (cancelled): ${call.name} id=${call.id}")
                    continue
                }
                if (call.name == "close_mic") {
                    if (!promotedForTools) {
                        val promoted = functionBridge.awaitPromotionGate()
                        if (!promoted) {
                            anyCancelledOrAborted = true
                            if (batch.calls.any { it.name == "generate_workout" }) {
                                turnGenerateWorkoutFailed = true
                            }
                            synchronized(promotionStateLock) {
                                for (c in batch.calls) {
                                    deferredPrePromotionStopIds.remove(
                                        c.id ?: if (c.name == "stop_treadmill") "__anon_stop__" else "__anon_pause__",
                                    )
                                }
                            }
                            break
                        }
                        if (isCancelled()) {
                            call.id?.let(cancelledToolCallIds::remove)
                            anyCancelledOrAborted = true
                            debugLog("toolCall close_mic skipped (cancelled while awaiting promotion): id=${call.id}")
                            continue
                        }
                    }
                    turnToolCalls.add(call.name)
                    // Always safe and non-moving: acknowledge and end the active voice session immediately.
                    turnCloseMicRequested = true
                    turnTextParts.clear()
                    turnOutputTranscriptionParts.clear()
                    debugLog("toolCall: close_mic() id=${call.id}")
                    sendToolResponse(call.name, "Microphone closed", call.id)
                    callbacks.onCloseMicRequested()
                    break
                }
                if (!promotedForTools) {
                    val promoted = functionBridge.awaitPromotionGate()
                    if (!promoted) {
                        anyCancelledOrAborted = true
                        if (batch.calls.any { it.name == "generate_workout" }) {
                            turnGenerateWorkoutFailed = true
                        }
                        synchronized(promotionStateLock) {
                            for (c in batch.calls) {
                                deferredPrePromotionStopIds.remove(
                                    c.id ?: if (c.name == "stop_treadmill") "__anon_stop__" else "__anon_pause__",
                                )
                            }
                        }
                        if (isCancelled()) {
                            call.id?.let(cancelledToolCallIds::remove)
                        } else {
                            sendToolResponse(call.name, FunctionBridge.SESSION_INACTIVE_RESPONSE, call.id)
                        }
                        break
                    }
                    if (isCancelled()) {
                        call.id?.let(cancelledToolCallIds::remove)
                        anyCancelledOrAborted = true
                        if (call.name == "generate_workout") turnGenerateWorkoutFailed = true
                        debugLog("toolCall skipped (cancelled while awaiting promotion): ${call.name} id=${call.id}")
                        continue
                    }
                }
                turnToolCalls.add(call.name)
                val originEpoch = firstTurnOriginStopEpoch
                val isStopOrPauseTool = call.name in FunctionBridge.STOP_TOOLS || call.name == "pause"
                val supersededByStop = !batch.isEmergencyStop && !isStopOrPauseTool && call.name !in READ_ONLY_TOOLS && (
                    stopFence.isStale(batch.stopEpoch) ||
                        (originEpoch != null && stopFence.isStale(originEpoch))
                    )
                if (supersededByStop) {
                    anyRefusedAsStale = true
                    debugLog("toolCall refused (superseded by stop): ${call.name} id=${call.id}")
                    sendToolResponse(
                        call.name,
                        TreadmillToolExecutor.STALE_STOP_REFUSAL,
                        call.id,
                    )
                    continue
                }
                val currentlyAuthorized = batch.turnAuthorizedByUser ||
                    synchronized(this) { userTurnAuthorized } ||
                    (localUserSpeakingProvider?.invoke() == true)
                if (!currentlyAuthorized && !isAllowedWithoutFreshUserInput(call)) {
                    anyRefusedAsStale = true
                    if (call.name == "generate_workout") turnGenerateWorkoutFailed = true
                    debugLog("toolCall refused (unprompted turn without user input): ${call.name} id=${call.id}")
                    sendToolResponse(call.name, UNPROMPTED_TOOL_REFUSAL, call.id)
                    continue
                }
                if (call.name == "start_workout" && turnGenerateWorkoutFailed) {
                    debugLog("toolCall refused (preceding generate_workout failed): ${call.name} id=${call.id}")
                    sendToolResponse(
                        call.name,
                        "Refused: preceding generate_workout failed; will not start workout in the same turn.",
                        call.id,
                    )
                    continue
                }
                if ((call.name == "pause_program" || call.name == "pause") && promotedForTools) {
                    stopFence.trip()
                }
                debugLog("toolCall: ${call.name}(${call.args}) id=${call.id}")
                val result = if (call.name == "stop_treadmill") {
                    // Never allow close_mic / disconnect / onPause scope cancellation to abort an
                    // in-flight emergency stop_treadmill request.
                    withContext(NonCancellable) {
                        functionBridge.execute(
                            call.name,
                            call.args,
                            batch.context,
                            isCallCancelled = isCancelled,
                            originStopEpoch = batch.stopEpoch,
                        )
                    }
                } else {
                    functionBridge.execute(
                        call.name,
                        call.args,
                        batch.context,
                        isCallCancelled = isCancelled,
                        originStopEpoch = batch.stopEpoch,
                    )
                }
                if (result.cancelled || isCancelled()) {
                    call.id?.let(cancelledToolCallIds::remove)
                    anyCancelledOrAborted = true
                    if (call.name == "generate_workout") turnGenerateWorkoutFailed = true
                    debugLog("toolCall cancelled during execution: ${call.name} id=${call.id}")
                    continue
                }
                if (call.name == "generate_workout") {
                    turnGenerateWorkoutFailed = result.promotionAborted || isGenerateWorkoutFailure(result.response)
                }
                if (result.response == TreadmillToolExecutor.STALE_STOP_REFUSAL) {
                    anyRefusedAsStale = true
                }
                if (result.promotionAborted) {
                    anyCancelledOrAborted = true
                }
                sendToolResponse(result.name, result.response, call.id)
                if (result.promotionAborted) {
                    break
                }
            }
        } finally {
            if (activeToolBatchCount.decrementAndGet() == 0) {
                synchronized(this) {
                    if (awaitingPostToolTurn && awaitingPostToolResponseEpoch == Long.MAX_VALUE) {
                        awaitingPostToolTurn = false
                        awaitingPostToolResponseEpoch = 0L
                        turnInProgress = false
                    }
                }
                callbacks.onToolCallEnd()
            }
        }
        val fallback = batch.fallbackText
        val originEpoch = firstTurnOriginStopEpoch
        val originStale = originEpoch != null && stopFence.isStale(originEpoch)
        if (fallback != null && batch.turnAuthorizedByUser && !anyRefusedAsStale && !anyCancelledOrAborted && !turnGenerateWorkoutFailed && !turnCloseMicRequested &&
            (batch.isEmergencyStop || (!stopFence.isStale(batch.stopEpoch) && !originStale))
        ) {
            debugLog("Fallback (post-toolCall): already_executed=$turnToolCalls")
            callbacks.onTextFallback(fallback, turnToolCalls.toList())
        }
    }

    private fun isGenerateWorkoutFailure(response: String): Boolean {
        val trimmed = response.trim()
        return trimmed.isEmpty() ||
            trimmed.startsWith("Error", ignoreCase = true) ||
            trimmed.startsWith("Failed", ignoreCase = true) ||
            trimmed.startsWith("Refused", ignoreCase = true) ||
            trimmed.startsWith("Missing", ignoreCase = true) ||
            trimmed.startsWith("Workout generator", ignoreCase = true) ||
            trimmed.startsWith("Unsupported", ignoreCase = true) ||
            trimmed.equals(FunctionBridge.SESSION_INACTIVE_RESPONSE, ignoreCase = true) ||
            trimmed.startsWith("Voice session", ignoreCase = true) ||
            trimmed.startsWith("Tool call cancelled", ignoreCase = true)
    }

    private fun sendToolResponse(name: String, response: String, id: String? = null) {
        if (ws == null) return
        // Mark the upcoming Gemini confirmation audio as a post-toolResponse turn so
        // outputTranscription onTextFallback cannot re-extract tools from Gemini's confirmation.
        // Piggyback fresh treadmill state directly in `current_state` instead of sending an
        // unsolicited follow-up WebSocket text turn.
        val currentState = if (name != "close_mic") {
            synchronized(this) {
                val ep = toolResponseEpoch.incrementAndGet()
                isPostToolResponseTurn = true
                turnHadToolCall = false
                awaitingPostToolTurn = true
                awaitingPostToolResponseEpoch = ep
            }
            snapshotCurrentStateAndMarkSynced()
        } else {
            isPostToolResponseTurn = true
            turnHadToolCall = false
            ""
        }
        val msg = buildJsonObject {
            putJsonObject("toolResponse") {
                putJsonArray("functionResponses") {
                    addJsonObject {
                        if (id != null) put("id", id)
                        put("name", name)
                        putJsonObject("response") {
                            put("result", response)
                            if (currentState.isNotEmpty()) {
                                put("current_state", currentState)
                            }
                        }
                    }
                }
            }
        }
        ws?.send(msg.toString())
    }

    /**
     * Send a text prompt into the live session as a user turn.
     *
     * When [endTurnSignal] is true on Gemini 3.1+/4+ Live (`isV31`), also sends
     * `realtimeInput.audioStreamEnd: true` right after the text frame so the server starts
     * responding immediately instead of waiting out its trailing VAD silence window (~80 ms saved)
     * while keeping follow-up turns open.
     */
    fun sendTextPrompt(text: String, endTurnSignal: Boolean = false) {
        if (ws == null || !setupDone) {
            Log.w(TAG, "sendTextPrompt skipped: ws=${ws != null}, setupDone=$setupDone")
            return
        }
        val wireText = synchronized(this) {
            val activeTurn = turnInProgress || awaitingPostToolTurn || receivingAudio
            awaitingPostToolTurn = false
            userTurnAuthorized = true
            prePromotionTurnCompleted = false
            if (activeTurn) {
                newUserInputDuringAssistantTurn = true
            }
            bargeInPendingNextTurn = false
            val latest = stateContextProvider?.invoke()?.takeIf { it.isNotEmpty() } ?: stateContext
            if (latest.isNotEmpty()) {
                stateContext = latest
            }
            if (latest.isNotEmpty() && latest != lastSyncedStateContext) {
                lastSyncedStateContext = latest
                "[Current treadmill state]\n$latest\n\nUser request: $text"
            } else {
                text
            }
        }
        val msg = if (isV31) {
            // 3.1/4: text goes through realtimeInput
            buildJsonObject {
                putJsonObject("realtimeInput") {
                    put("text", wireText)
                }
            }
        } else {
            // 2.5: text goes through client_content
            buildJsonObject {
                putJsonObject("client_content") {
                    putJsonArray("turns") {
                        addJsonObject {
                            put("role", "user")
                            putJsonArray("parts") {
                                addJsonObject { put("text", wireText) }
                            }
                        }
                    }
                    put("turn_complete", true)
                }
            }
        }
        val sentAt = elapsedRealtime()
        isPostToolResponseTurn = false
        turnHadToolCall = false
        if (turnStartStopEpoch == null) turnStartStopEpoch = stopFence.current()
        lastAudioSentMs = sentAt
        lastTurnSentMs = sentAt
        turnTimestampLockedToText = true
        firstResponseMs = 0L
        firstAudioChunkMs = 0L
        debugLog("Sending text prompt (len=${wireText.length}, endTurnSignal=$endTurnSignal)")
        ws?.send(msg.toString())
        if (endTurnSignal && isV31) {
            ws?.send("""{"realtimeInput":{"audioStreamEnd":true}}""")
        }
    }

    /** Send a PCM16 audio chunk (base64 encoded) to Gemini. */
    fun sendAudio(pcmBase64: String) {
        synchronized(this) {
            val token = connectionToken ?: return
            if (ws == null || !setupDone || token.terminal.get()) return
        }
        val msg = buildJsonObject {
            putJsonObject("realtimeInput") {
                if (isV31) {
                    // 3.1: mediaChunks deprecated, use audio directly
                    putJsonObject("audio") {
                        put("mimeType", "audio/pcm;rate=16000")
                        put("data", pcmBase64)
                    }
                } else {
                    // 2.5: uses mediaChunks array
                    putJsonArray("mediaChunks") {
                        addJsonObject {
                            put("mimeType", "audio/pcm;rate=16000")
                            put("data", pcmBase64)
                        }
                    }
                }
            }
        }
        var acceptedCount: Int? = null
        val terminalEvent = synchronized(this) {
            val socket = ws ?: return
            val token = connectionToken ?: return
            if (!setupDone || token.terminal.get()) return

            val now = elapsedRealtime()
            lastAudioSentMs = now
            // Never overwrite an active text-turn send timestamp with trailing silent mic chunks.
            if (!turnTimestampLockedToText) {
                lastTurnSentMs = now
            }
            token.audioSendInFlight = true
            val accepted = try {
                socket.send(msg.toString())
            } catch (_: Exception) {
                false
            } finally {
                token.audioSendInFlight = false
            }

            if (accepted) {
                acceptedCount = token.acceptedAudioChunks.incrementAndGet()
                val pending = token.pendingTerminal
                token.pendingTerminal = null
                pending?.let { claimTerminalLocked(socket, token, it) }
            } else {
                token.pendingTerminal = null
                claimTerminalLocked(
                    socket,
                    token,
                    TerminalEvent(
                        state = ClientState.ERROR,
                        logMessage = "Audio WebSocket send rejected",
                        callbackMessage = "WebSocket rejected audio send",
                    ),
                )
            }
        }

        acceptedCount?.let { count ->
            if (count == 1 || count % 100 == 0) debugLog("Accepted audio chunk $count")
        }
        terminalEvent?.let { event ->
            terminalCallbackDispatch { publishTerminal(event) }
        }
    }
}
