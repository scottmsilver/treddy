package com.precor.treadmill.ui.viewmodel

import android.util.Log
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.models.AppConfig
import com.precor.treadmill.data.remote.models.ExtractIntentRequest
import com.precor.treadmill.data.remote.models.StatusMessage
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.voice.*
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.*
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient

/**
 * Voice session state machine with always-on Gemini Live connection.
 *
 * The Gemini WebSocket stays connected in the background whenever the server
 * is reachable. Token is refreshed every 20 minutes. Mic is pre-warmed.
 * toggle() just flips the mic on/off — near-instant voice activation.
 */

enum class VoiceState { IDLE, CONNECTING, LISTENING, SPEAKING }

class VoiceViewModel(
    private val api: TreadmillApi,
    private val okHttpClient: OkHttpClient,
    private val prefs: ServerPreferences? = null,
    private val geminiDirectClient: GeminiDirectClient? = null,
) : ViewModel() {

    companion object {
        private const val TAG = "VoiceVM"
        private const val TOKEN_REFRESH_MS = 20 * 60 * 1000L  // 20 minutes
        private const val RECONNECT_DELAY_MS = 2000L
    }

    private val _voiceState = MutableStateFlow(VoiceState.IDLE)
    val voiceState: StateFlow<VoiceState> = _voiceState.asStateFlow()

    // Connection state
    private var config: AppConfig? = null
    private var resolvedConfig: ResolvedGeminiVoiceConfig? = null
    private var activeDirectExecutor: TreadmillToolExecutor? = null
    private var geminiClient: GeminiLiveClient? = null
    private var audioCapture: AudioCapture? = null   // persistent, pre-warmed
    private var audioPlayer: AudioPlayer? = null      // persistent
    private var tokenRefreshJob: Job? = null
    private var reconnectJob: Job? = null
    private var connectJob: Job? = null
    private var fallbackJob: Job? = null
    private var serverConnected = false

    private var pendingPrompt: String? = null
    private var lastSpeed: Int = 0
    private var lastIncline: Double = 0.0
    private var currentStateContext = ""
    /** True only when the user explicitly toggled voice on (not from state updates). */
    private var userActivated = false
    private val gate = VoiceActivationGate()
    private var activeSessionGeneration = 0L
    private val voiceInputEnabled: Boolean get() = gate.isEnabled()

    init {
        prefs?.let { store ->
            viewModelScope.launch {
                combine(store.geminiApiKey, store.geminiLiveModel, store.geminiChatModel) { k, l, c ->
                    Triple(k, l, c)
                }
                    .distinctUntilChanged()
                    .drop(1)
                    .collect {
                        if (serverConnected && voiceInputEnabled) {
                            Log.d(TAG, "Local Gemini settings changed — reconnecting voice session")
                            connectBackground()
                        }
                    }
            }
        }
    }

    /** Call this when treadmill status or program state changes to keep voice context current. */
    fun updateTreadmillState(status: StatusMessage?, program: ProgramMessage?) {
        if (status == null) return
        val speedTenths = if (status.emulate) status.emuSpeed else ((status.speed ?: 0.0) * 10).toInt()
        val incline = if (status.emulate) status.emuIncline.toDouble() else (status.incline ?: 0.0)

        val parts = mutableListOf<String>()
        parts.add("Speed: ${speedTenths / 10.0} mph")
        parts.add("Incline: $incline%")
        parts.add("Mode: ${if (status.emulate) "emulate" else "proxy"}")
        if (program?.running == true) {
            parts.add("Program: \"${program.program?.name ?: "unnamed"}\" running")
            program.program?.let { prog ->
                prog.intervals.getOrNull(program.currentInterval)?.let { iv ->
                    parts.add("Current interval: \"${iv.name}\"")
                }
            }
            if (program.paused) parts.add("PAUSED")
        }
        currentStateContext = parts.joinToString("\n")

        // Only push to Gemini when speed or incline actually changes
        if (speedTenths != lastSpeed || incline != lastIncline) {
            lastSpeed = speedTenths
            lastIncline = incline
            geminiClient?.updateStateContext(currentStateContext)
        }
    }

    /** Called when the active profile changes — invalidates cached config so the
     *  next Gemini connection picks up any profile-specific system prompt changes. */
    fun onProfileChanged() {
        Log.d(TAG, "Profile changed — invalidating cached config")
        config = null
    }

    // ── Always-on connection lifecycle ──────────────────────────────────

    /** Called when server WebSocket connects. Starts background Gemini connection. */
    fun ensureConnected() {
        serverConnected = true
        if (!voiceInputEnabled) return
        if (geminiClient?.isConnected == true) return
        connectBackground()
    }

    /** Called when server WebSocket disconnects. Tears down Gemini connection. */
    fun onServerDisconnected() {
        serverConnected = false
        tokenRefreshJob?.cancel()
        reconnectJob?.cancel()
        connectJob?.cancel()
        fallbackJob?.cancel()
        teardownConnection()
    }

    private fun connectBackground() {
        if (!voiceInputEnabled) return
        val generation = gate.beginSession()
        activeSessionGeneration = generation
        gate.runIfActive(generation) {
            if (userActivated) {
                stopMicCapture()
                audioPlayer?.flush()
                _voiceState.value = VoiceState.CONNECTING
            }
        }
        connectJob?.cancel()
        connectJob = viewModelScope.launch {
            // Gemini ephemeral tokens are single-use. Close any connection attempt
            // being superseded and fetch a fresh token for every new WebSocket.
            geminiClient?.disconnect()
            geminiClient = null
            config = try { api.getConfig() } catch (e: Exception) {
                Log.e(TAG, "Failed to fetch config for background connect", e)
                null
            }
            if (!gate.isActive(generation)) return@launch

            val localApiKey = runCatching { prefs?.geminiApiKey?.first().orEmpty() }.getOrDefault("")
            val localLiveModel = runCatching { prefs?.geminiLiveModel?.first().orEmpty() }.getOrDefault("")
            val localChatModel = runCatching { prefs?.geminiChatModel?.first().orEmpty() }.getOrDefault("")
            val smartass = runCatching { prefs?.smartassMode?.first() ?: false }.getOrDefault(false)

            val resolved = resolveGeminiVoiceConfig(
                serverConfig = config,
                localApiKey = localApiKey,
                localLiveModel = localLiveModel,
                localChatModel = localChatModel,
            )
            resolvedConfig = resolved
            if (resolved == null) {
                Log.w(TAG, "No Gemini credential from server or local settings — skipping background connect")
                gate.runIfActive(generation) {
                    if (userActivated) {
                        userActivated = false
                        pendingPrompt = null
                        _voiceState.value = VoiceState.IDLE
                    }
                }
                return@launch
            }

            // Create persistent AudioPlayer if needed
            if (audioPlayer == null) {
                audioPlayer = AudioPlayer(sampleRate = 24000)
            }

            // Warm up mic (pre-create AudioRecord + AEC) without starting recording
            if (audioCapture == null) {
                audioCapture = AudioCapture { /* callback set on toggle */ }
            }
            audioCapture?.warmUp()

            val player = audioPlayer!!

            val directClient = geminiDirectClient
            val canUseDirectRest = directClient != null &&
                com.precor.treadmill.data.preferences.isValidApiKeyFormat(localApiKey) &&
                !localApiKey.startsWith("auth_tokens/")
            val directExecutor = TreadmillToolExecutor(
                api = api,
                workoutGenerator = if (canUseDirectRest) {
                    { desc -> directClient!!.generateWorkout(localApiKey, resolved.chatModel, desc) }
                } else {
                    null
                },
            )
            activeDirectExecutor = directExecutor

            val client = GeminiLiveClient(
                apiKey = resolved.credential,
                model = resolved.liveModel,
                voice = resolved.voice,
                callbacks = backgroundCallbacks(player, generation),
                functionBridge = FunctionBridge(
                    api = api,
                    directExecutor = directExecutor,
                    preferDirect = resolved.offboarded,
                ) { start ->
                    gate.runIfActive(generation, start)
                },
                stateContext = currentStateContext,
                smartass = smartass,
                okHttpClient = okHttpClient,
                serverTools = resolved.tools,
                serverPrompt = resolved.systemPrompt,
                serverSmartass = resolved.smartassAddendum,
                authMode = resolved.authMode,
            )
            gate.runIfActive(generation) {
                geminiClient = client
                client.speechEndTimestampProvider = { audioCapture?.silenceStartMs ?: 0L }
                Log.d(TAG, "Opening background Gemini connection (model=${resolved.liveModel}, offboarded=${resolved.offboarded})")
                client.connect()
                if (resolved.authMode == GeminiLiveAuthMode.EPHEMERAL_TOKEN) {
                    startTokenRefresh()
                } else {
                    tokenRefreshJob?.cancel()
                    tokenRefreshJob = null
                }
            }
        }
    }

    /** Callbacks for the always-on background connection. */
    private fun backgroundCallbacks(
        player: AudioPlayer,
        generation: Long,
    ) = object : GeminiLiveCallbacks {
        override fun onStateChange(state: ClientState) {
            gate.runIfActive(generation) {
                when (state) {
                    ClientState.CONNECTED -> {
                        Log.d(TAG, "Background connection ready")
                        // If we were in CONNECTING state (user tapped before connection ready),
                        // transition to active voice
                        if (_voiceState.value == VoiceState.CONNECTING) {
                            _voiceState.value = VoiceState.LISTENING
                            val prompt = pendingPrompt
                            if (prompt != null) {
                                Log.d(TAG, "Sending pending prompt (mic deferred): $prompt")
                                geminiClient?.sendTextPrompt(prompt)
                                pendingPrompt = null
                            } else {
                                startMicCapture(generation)
                            }
                        }
                        // Otherwise, just sitting ready in background — don't change state
                    }
                    ClientState.DISCONNECTED, ClientState.ERROR -> {
                        Log.d(TAG, "Background connection lost: $state")
                        userActivated = false
                        if (_voiceState.value != VoiceState.IDLE) {
                            stopMicCapture()
                            player.flush()
                            _voiceState.value = VoiceState.IDLE
                        }
                        if (serverConnected) scheduleReconnect()
                    }
                    ClientState.CONNECTING -> {}
                }
            }
        }

        override fun onAudioChunk(pcmBase64: String) {
            gate.runIfActive(generation) {
                if (userActivated) player.enqueue(pcmBase64)
            }
        }

        override fun onSpeakingStart() {
            gate.runIfActive(generation) {
                if (userActivated) _voiceState.value = VoiceState.SPEAKING
            }
        }

        override fun onSpeakingEnd() {
            gate.runIfActive(generation) {
                if (!userActivated) return@runIfActive
                _voiceState.value = VoiceState.LISTENING
                // Start mic if not already running (deferred from text prompt)
                if (audioCapture?.let { !isMicActive() } == true) {
                    Log.d(TAG, "Starting deferred mic capture after speaking")
                    startMicCapture(generation)
                }
            }
        }

        override fun onInterrupted() {
            gate.runIfActive(generation) {
                Log.d(TAG, "onInterrupted — flushing player (barge-in)")
                player.flush()
                if (userActivated) _voiceState.value = VoiceState.LISTENING
            }
        }

        override fun onError(msg: String) {
            if (gate.isActive(generation)) Log.e(TAG, "Gemini error: $msg")
        }

        override fun onTextFallback(text: String, executedCalls: List<String>) {
            if (!gate.isActive(generation) || !userActivated) return
            Log.d(TAG, "Text fallback triggered: $text")
            Log.d(TAG, "Already executed by Live: $executedCalls")
            fallbackJob?.cancel()
            fallbackJob = viewModelScope.launch {
                if (!gate.isActive(generation)) return@launch
                try {
                    val resolved = resolvedConfig
                    val directClient = geminiDirectClient
                    val directExecutor = activeDirectExecutor
                    if (resolved?.offboarded == true && directClient != null && directExecutor != null) {
                        val localKey = runCatching { prefs?.geminiApiKey?.first().orEmpty() }.getOrDefault("")
                        if (!com.precor.treadmill.data.preferences.isValidApiKeyFormat(localKey) || localKey.startsWith("auth_tokens/")) {
                            return@launch
                        }
                        Log.d(TAG, "Extracting intent directly on Android...")
                        val extracted = directClient.extractIntent(
                            apiKey = localKey,
                            model = resolved.chatModel,
                            narration = text,
                            alreadyExecuted = executedCalls,
                        )
                        for (call in extracted) {
                            if (!gate.isActive(generation)) return@launch
                            val res = directExecutor.execute(call.name, call.args)
                            Log.d(TAG, "Direct fallback executed: ${call.name} -> $res")
                        }
                        return@launch
                    }
                    Log.d(TAG, "Extracting intent via server...")
                    val result = api.extractIntent(
                        ExtractIntentRequest(text, executedCalls)
                    )
                    if (!gate.isActive(generation)) return@launch
                    Log.d(TAG, "Fallback result: actions=${result.actions}, text=${result.text}")
                    if (result.actions.isNotEmpty()) {
                        Log.d(TAG, "Fallback executed: ${result.actions.map { "${it.name} -> ${it.result}" }}")
                    }
                } catch (e: Exception) {
                    if (e is kotlinx.coroutines.CancellationException) throw e
                    Log.e(TAG, "Intent extraction failed", e)
                }
            }
        }
    }

    private fun startTokenRefresh() {
        tokenRefreshJob?.cancel()
        tokenRefreshJob = viewModelScope.launch {
            while (true) {
                delay(TOKEN_REFRESH_MS)
                Log.d(TAG, "Token refresh: fetching new config")
                // connectBackground owns token acquisition so an unused token is
                // never cached or consumed by a superseded connection attempt.
                connectBackground()
            }
        }
    }

    private fun scheduleReconnect() {
        reconnectJob?.cancel()
        reconnectJob = viewModelScope.launch {
            delay(RECONNECT_DELAY_MS)
            Log.d(TAG, "Auto-reconnecting...")
            config = null  // Force fresh token
            connectBackground()
        }
    }

    // ── Voice toggle (just controls mic) ───────────────────────────────

    fun setVoiceInputEnabled(enabled: Boolean) {
        if (!gate.setEnabled(enabled)) return
        if (!enabled) {
            tokenRefreshJob?.cancel()
            reconnectJob?.cancel()
            connectJob?.cancel()
            fallbackJob?.cancel()
            userActivated = false
            pendingPrompt = null
            teardownConnection()
        } else if (serverConnected) {
            connectBackground()
        }
    }

    /** Send a text command to Gemini for testing (no mic needed). */
    fun sendTestCommand(text: String) {
        if (!voiceInputEnabled) return
        if (geminiClient?.isConnected == true) {
            Log.d(TAG, "Sending test command: $text")
            geminiClient?.sendTextPrompt(text)
        } else {
            Log.d(TAG, "Not connected, connecting first then sending: $text")
            pendingPrompt = text
            _voiceState.value = VoiceState.CONNECTING
            connectBackground()
        }
    }

    /**
     * Toggle voice session. If connection is hot, just flips the mic.
     * If connection isn't ready, shows CONNECTING and waits.
     */
    fun toggle(prompt: String? = null) {
        if (!voiceInputEnabled) return
        if (!gate.isActive(activeSessionGeneration)) connectBackground()
        val generation = activeSessionGeneration
        gate.runIfActive(generation) { toggleActive(prompt, generation) }
    }

    private fun toggleActive(prompt: String?, generation: Long) {
        when (_voiceState.value) {
            VoiceState.IDLE -> {
                userActivated = true
                if (geminiClient?.isConnected == true) {
                    // Hot path: connection ready, just start mic
                    if (prompt != null) {
                        pendingPrompt = prompt
                        geminiClient?.sendTextPrompt(prompt)
                        _voiceState.value = VoiceState.LISTENING
                        // Mic deferred until onSpeakingEnd
                    } else {
                        startMicCapture(generation)
                        _voiceState.value = VoiceState.LISTENING
                    }
                } else {
                    // Cold path: connection not ready, show connecting
                    pendingPrompt = prompt
                    _voiceState.value = VoiceState.CONNECTING
                    connectBackground()
                }
            }
            VoiceState.CONNECTING -> {
                userActivated = false
                stopMicCapture()
                pendingPrompt = null
                _voiceState.value = VoiceState.IDLE
            }
            VoiceState.LISTENING -> {
                userActivated = false
                stopMicCapture()
                _voiceState.value = VoiceState.IDLE
            }
            VoiceState.SPEAKING -> {
                // Tap during Gemini's response = deactivate, not barge-in
                // (mirrors LISTENING). Flushes pending audio so playback stops.
                // precor-9_3x-hmo.
                userActivated = false
                audioPlayer?.flush()
                stopMicCapture()
                _voiceState.value = VoiceState.IDLE
            }
        }
    }

    /** Prototype handoff from a detector that temporarily owns the microphone. */
    fun activateAfterWakeWord() {
        if (!voiceInputEnabled) return
        val generation = activeSessionGeneration
        gate.runIfActive(generation) {
            if (_voiceState.value != VoiceState.IDLE) return@runIfActive
            audioCapture?.release()
            audioCapture = AudioCapture { /* callback installed by startMicCapture */ }
            audioCapture?.warmUp()
            toggleActive(null, generation)
        }
    }

    fun interrupt() {
        gate.runIfActive(activeSessionGeneration) {
            Log.d(TAG, "interrupt() called — flushing player")
            audioPlayer?.flush()
            _voiceState.value = VoiceState.LISTENING
        }
    }

    // ── Mic capture ────────────────────────────────────────────────────

    @Volatile
    private var micActive = false

    private fun isMicActive() = micActive

    private fun startMicCapture(sessionGeneration: Long = activeSessionGeneration) {
        gate.runIfActive(sessionGeneration) {
            if (geminiClient == null) return@runIfActive
            Log.d(TAG, "Starting mic capture...")
            audioCapture?.updateCallback { pcmBase64 ->
                gate.runIfActive(sessionGeneration) {
                    geminiClient?.takeIf { it.isConnected }?.sendAudio(pcmBase64)
                }
            }
            // Save raw PCM for offline replay testing
            audioCapture?.recordingPath = "/sdcard/Download/voice_recording.pcm"
            val started = audioCapture?.start() ?: false
            if (started) {
                micActive = true
                Log.d(TAG, "Mic capture started successfully")
            } else {
                Log.e(TAG, "Failed to start mic capture — check RECORD_AUDIO permission")
                userActivated = false
                _voiceState.value = VoiceState.IDLE
            }
        }
    }

    private fun stopMicCapture() {
        audioCapture?.stop()  // keeps AudioRecord alive for reuse
        micActive = false
    }

    // ── Teardown ───────────────────────────────────────────────────────

    private fun teardownConnection() {
        Log.d(TAG, "teardownConnection()")
        stopMicCapture()
        geminiClient?.disconnect()
        geminiClient = null
        audioPlayer?.flush()
        userActivated = false   // precor-9_3x-hmo: teardown also means deactivated
        _voiceState.value = VoiceState.IDLE
    }

    override fun onCleared() {
        super.onCleared()
        tokenRefreshJob?.cancel()
        reconnectJob?.cancel()
        connectJob?.cancel()
        fallbackJob?.cancel()
        stopMicCapture()
        audioCapture?.release()
        geminiClient?.disconnect()
        audioPlayer?.release()
    }
}
