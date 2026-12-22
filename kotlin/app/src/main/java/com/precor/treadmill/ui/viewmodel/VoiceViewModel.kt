package com.precor.treadmill.ui.viewmodel

import android.content.res.AssetManager
import android.os.SystemClock
import android.util.Log
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.FlightRecorder
import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.PauseCommandGate
import com.precor.treadmill.data.remote.SpeculativeWorkoutCache
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.WorkoutSessionNotes
import com.precor.treadmill.data.remote.models.AppConfig
import com.precor.treadmill.data.remote.models.ExtractIntentRequest
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.StatusMessage
import com.precor.treadmill.voice.*
import com.precor.treadmill.voice.system1.System1Intent
import com.precor.treadmill.voice.system1.System1ParsedSlot
import com.precor.treadmill.voice.system1.System1SlotParser
import com.precor.treadmill.voice.system1.System1UtteranceEngine
import kotlinx.serialization.json.JsonPrimitive
import kotlin.math.abs
import kotlin.math.roundToInt
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.*
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.util.Base64
import java.util.concurrent.atomic.AtomicLong

/**
 * Voice session state machine with on-demand Gemini Live WebSocket lifecycle.
 *
 * Opens a fresh Gemini Live connection when a voice session actually starts
 * (wake word, mic tap, or VOICE_TEST) — never holding a silent idle background
 * WebSocket that can turn into a zombie connection. While the ~600 ms handshake
 * + setupComplete runs, AudioCapture buffers PCM chunks in [PendingAudioBuffer]
 * and flushes them in FIFO order on CONNECTED so zero speech is clipped. When
 * returning to IDLE, the WebSocket is closed cleanly and [VoiceSessionWatchdog]
 * guarantees the mic state machine can never wedge in CONNECTING, LISTENING,
 * slow tool execution, or stalled SPEAKING.
 */

enum class VoiceState { IDLE, CONNECTING, LISTENING, PROCESSING, SPEAKING }

data class LiveWorkoutContext(
    val workoutActive: Boolean = false,
    val beltMoving: Boolean = false,
    val programPaused: Boolean = false,
    val programRunning: Boolean = false,
    val hasUpcomingStructuredStages: Boolean = false,
    val speedMph: Double = 0.0,
    val inclinePct: Double = 0.0,
    val remainingSeconds: Double = 0.0,
    val emulate: Boolean = false,
    val emuSpeed: Int = 0,
    val physicalSpeedMph: Double = 0.0,
)

class VoiceViewModel(
    private val api: TreadmillApi,
    private val okHttpClient: OkHttpClient,
    private val prefs: ServerPreferences? = null,
    private val geminiDirectClient: GeminiDirectClient? = null,
    private val stopFence: StopFence = StopFence(),
    private val clockMs: () -> Long = { SystemClock.elapsedRealtime() },
    private val scopeOverride: CoroutineScope? = null,
    private val timelineState: ActiveRunTimelineState = ActiveRunTimelineState(),
    private val workoutSessionNotes: WorkoutSessionNotes = WorkoutSessionNotes(),
    private val pauseCommandGate: PauseCommandGate? = null,
    private val flightRecorder: FlightRecorder? = null,
) : ViewModel() {

    private val vmScope: CoroutineScope
        get() = scopeOverride ?: viewModelScope

    companion object {
        private const val TAG = "VoiceVM"
        private const val LATENCY_TAG = "VOICE_LATENCY"
        private const val TOKEN_REFRESH_MS = 20 * 60 * 1000L  // 20 minutes
        private const val WATCHDOG_POLL_MS = 250L
        /** Hard idle ceiling for a speculative prewarmed Gemini Live WS that is never promoted. */
        internal const val PREWARM_IDLE_TIMEOUT_MS = 8_000L
        /** Bounded prewarm utterance buffer (~120 x 128 ms = ~15.4 s @ 16 kHz mono). */
        internal const val PREWARM_UTTERANCE_MAX_CHUNKS = 120
        /** Bounded pre-promotion callback FIFO buffer so sandboxed prewarm memory stays capped. */
        internal const val PREWARM_CALLBACK_MAX_EVENTS = 512
        /** Max time a pre-promotion toolCall suspends awaiting promotion before aborting cleanly. */
        internal const val PREWARM_TOOL_PROMOTION_TIMEOUT_MS = 2_500L
    }

    private val _voiceState = MutableStateFlow(VoiceState.IDLE)
    val voiceState: StateFlow<VoiceState> = _voiceState.asStateFlow()

    private val _toast = MutableSharedFlow<String>(extraBufferCapacity = 4)
    val toast: SharedFlow<String> = _toast.asSharedFlow()

    private val _workoutStarted = MutableSharedFlow<Unit>(extraBufferCapacity = 4)
    val workoutStarted: SharedFlow<Unit> = _workoutStarted.asSharedFlow()

    private val _liveWorkoutContext = MutableStateFlow(LiveWorkoutContext())
    val liveWorkoutContext: StateFlow<LiveWorkoutContext> = _liveWorkoutContext.asStateFlow()

    @Volatile
    private var lastTreddyTurnMs: Long = 0L
    @Volatile
    private var pendingInitialStopEpoch: Long? = null

    private val localSystem1Executor by lazy {
        TreadmillToolExecutor(
            api = api,
            onWorkoutStarted = { _workoutStarted.tryEmit(Unit) },
            onStopTripped = { stopFence.trip() },
            onOwnerStop = { stopFence.noteOwnerStop() },
            isProgramRunningUnpaused = { val c = _liveWorkoutContext.value; c.programRunning && !c.programPaused },
            isProgramPausedAtRest = ::isLiveProgramPausedAtRest,
            liveProgramProvider = { latestProgramMessage },
            timelineState = timelineState,
            workoutSessionNotes = workoutSessionNotes,
            liveSpeedInclineProvider = { val c = _liveWorkoutContext.value; c.speedMph to c.inclinePct },
            onProgramModified = { projected -> latestProgramMessage = projected },
            pauseCommandGate = pauseCommandGate,
            flightRecorder = flightRecorder,
            liveStatusSummaryProvider = { currentStateContext.takeIf { it.isNotBlank() } },
        )
    }

    internal fun isLiveProgramPausedAtRest(): Boolean {
        val c = _liveWorkoutContext.value
        return serverConnected &&
            c.programRunning && c.programPaused &&
            c.emulate && c.emuSpeed == 0 &&
            c.physicalSpeedMph <= 0.05
    }

    // Connection state
    private var config: AppConfig? = null
    @Volatile
    private var cachedReusableConfig: AppConfig? = null
    private val configCacheEpoch = AtomicLong(0L)
    private var resolvedConfig: ResolvedGeminiVoiceConfig? = null
    private var activeDirectExecutor: TreadmillToolExecutor? = null
    @Volatile
    private var geminiClient: GeminiLiveClient? = null
    private val audioLock = Any()
    @Volatile
    private var audioCapture: AudioCapture? = null   // persistent, shared single AudioRecord
    @Volatile
    private var speechVadAssets: AssetManager? = null
    private val liveSpeechVad = java.util.concurrent.atomic.AtomicReference<com.precor.treadmill.voice.system1.SileroVadDetector?>(null)
    private var liveSpeechVadLoadJob: Job? = null
    @Volatile
    private var cleared = false
    private var audioPlayer: AudioPlayer? = null      // persistent
    private var tokenRefreshJob: Job? = null
    private var reconnectJob: Job? = null
    private var connectJob: Job? = null
    private var configPrefetchJob: Job? = null
    private var fallbackJob: Job? = null
    private var watchdogJob: Job? = null
    @Volatile
    private var serverConnected = false
    @Volatile
    private var keepRunningMicForNextConnect = false
    @Volatile
    private var wakeTriggeredConnecting = false
    @Volatile
    private var wakeEscalatedWithUtterance = false
    @Volatile
    private var wakeWordTapActive = false
    @Volatile
    private var liveFastCommandTapActive = false
    @Volatile
    private var liveFastCommandTapCallback: ((ByteArray, Int) -> Unit)? = null
    @Volatile
    private var isToolCallActive = false
    private val _toolCallActive = MutableStateFlow(false)
    val toolCallActive: StateFlow<Boolean> = _toolCallActive.asStateFlow()
    @Volatile
    private var lastSessionPlayedTts = false
    @Volatile
    private var localBargeInMutedTurn = false
    private val speakingTurnEpoch = AtomicLong(0L)
    private val backgroundMediaDetector = BackgroundMediaDetector()
    @Volatile
    private var activeSessionBackgroundMedia = false
    @Volatile
    private var lastAssistantTurnAskedQuestion = false
    private var postReplyAutoCloseJob: Job? = null

    internal fun currentSpeakingTurnEpochForTest(): Long = speakingTurnEpoch.get()

    internal fun recordIdleSpeechSampleForTest(nowMs: Long, speechProb: Float, postFilterRms: Int) {
        backgroundMediaDetector.recordIdleSample(nowMs, speechProb, postFilterRms)
    }

    internal fun setActiveSessionBackgroundMediaForTest(active: Boolean) {
        activeSessionBackgroundMedia = active
    }

    internal fun isActiveSessionBackgroundMediaForTest(): Boolean = activeSessionBackgroundMedia

    internal fun didAssistantAskDirectQuestion(spokenText: String): Boolean {
        val trimmed = spokenText.trimEnd { ch ->
            ch.isWhitespace() ||
                ch == '"' || ch == '\'' || ch == '”' || ch == '’' || ch == ')' || ch == ']' ||
                Character.getType(ch) == Character.OTHER_SYMBOL.toInt()
        }
        return trimmed.endsWith("?")
    }

    private val pendingAudioBuffer = PendingAudioBuffer()
    private val watchdog = VoiceSessionWatchdog()
    private val speculativeWorkoutCache = SpeculativeWorkoutCache(
        stopFence = stopFence,
        clockMs = clockMs,
    )

    // Speculative WS prewarm slot (strictly sandboxed before promotion: buffers pre-promotion
    // callbacks and suspends early tool calls on promotionGeneration; streams filtered post-wake
    // PCM in real time once CONNECTED; hard 8 s idle auto-close).
    private class SwitchableLiveCallbacks(
        @Volatile var delegate: GeminiLiveCallbacks,
    ) : GeminiLiveCallbacks {
        override fun onStateChange(state: ClientState) = delegate.onStateChange(state)
        override fun onAudioChunk(pcmBase64: String) = delegate.onAudioChunk(pcmBase64)
        override fun onSpeakingStart() = delegate.onSpeakingStart()
        override fun onSpeakingEnd() = delegate.onSpeakingEnd()
        override fun onInterrupted() = delegate.onInterrupted()
        override fun onError(msg: String) = delegate.onError(msg)
        override fun onTextFallback(text: String, executedCalls: List<String>) = delegate.onTextFallback(text, executedCalls)
        override fun onServerResponse() = delegate.onServerResponse()
        override fun onToolCallStart() = delegate.onToolCallStart()
        override fun onToolCallEnd() = delegate.onToolCallEnd()
        override fun onCloseMicRequested() = delegate.onCloseMicRequested()
        override fun onUserSpeechStart() = delegate.onUserSpeechStart()
        override fun onUserSpeechEnd() = delegate.onUserSpeechEnd()
        override fun onUserTranscription(transcript: String) = delegate.onUserTranscription(transcript)
        override fun onAssistantTurnComplete(spokenText: String) = delegate.onAssistantTurnComplete(spokenText)
        override fun onTurnCompleteWithoutSpeech() = delegate.onTurnCompleteWithoutSpeech()
    }

    private sealed interface BufferedPrewarmEvent {
        data class StateChange(val state: ClientState) : BufferedPrewarmEvent
        object SpeakingStart : BufferedPrewarmEvent
        data class AudioChunk(val pcmBase64: String) : BufferedPrewarmEvent
        object SpeakingEnd : BufferedPrewarmEvent
        object Interrupted : BufferedPrewarmEvent
        object ServerResponse : BufferedPrewarmEvent
        object ToolCallStart : BufferedPrewarmEvent
        object ToolCallEnd : BufferedPrewarmEvent
        object CloseMicRequested : BufferedPrewarmEvent
        object UserSpeechStart : BufferedPrewarmEvent
        object UserSpeechEnd : BufferedPrewarmEvent
        data class UserTranscription(val transcript: String) : BufferedPrewarmEvent
        data class AssistantTurnComplete(val spokenText: String) : BufferedPrewarmEvent
        object TurnCompleteWithoutSpeech : BufferedPrewarmEvent
        data class TextFallback(
            val text: String,
            val executedCalls: List<String>,
            val receivedStopEpoch: Long,
        ) : BufferedPrewarmEvent
    }

    private class PrewarmSlot(
        val client: GeminiLiveClient,
        val callbacks: SwitchableLiveCallbacks,
        val resolved: ResolvedGeminiVoiceConfig,
        val directExecutor: TreadmillToolExecutor,
        val player: AudioPlayer,
        val startedAtMs: Long,
        val initialStateContext: String,
        val promotionGeneration: CompletableDeferred<Long> = CompletableDeferred(),
        val bufferedCallbacks: ArrayDeque<BufferedPrewarmEvent> = ArrayDeque(),
        @Volatile var bridgeGeneration: Long = 0L,
        @Volatile var readyAtMs: Long = 0L,
        @Volatile var state: ClientState = ClientState.CONNECTING,
        @Volatile var failed: Boolean = false,
        @Volatile var cancelled: Boolean = false,
        @Volatile var promoted: Boolean = false,
        @Volatile var replaying: Boolean = false,
        @Volatile var streamedLiveAudio: Boolean = false,
        @Volatile var firstResponseSendToFirstMs: Long = -1L,
        @Volatile var promotedDelegate: GeminiLiveCallbacks? = null,
    )

    private val prewarmLock = Any()
    private val prewarmSendLock = Any()
    private val prewarmUtteranceBuffer = PendingAudioBuffer(maxChunks = PREWARM_UTTERANCE_MAX_CHUNKS)
    private val prewarmAudioFilter = VoiceAudioFilter()
    @Volatile
    private var promotingLivePcmPrewarm = false
    @Volatile
    private var prewarmSlot: PrewarmSlot? = null
    private var prewarmConnectJob: Job? = null
    private var prewarmIdleJob: Job? = null

    // Per-turn VOICE_LATENCY structured telemetry state (numeric deltas & enum labels only; zero PII/secrets)
    private data class TurnLatencyTrace(
        val vadEndMs: Long,
        val wsPrewarmHit: Boolean,
        val escalateMode: String,
        @Volatile var escalatedAtMs: Long,
        @Volatile var wsSetupMs: Long = 0L,
        @Volatile var sendToFirstMs: Long = -1L,
        @Volatile var workoutGenMs: Long = 0L,
        @Volatile var workoutGenSource: String = "none",
        @Volatile var loggedFirst: Boolean = false,
    )

    @Volatile
    private var activeLatencyTrace: TurnLatencyTrace? = null

    private var pendingPrompt: String? = null
    private var pendingEscalatedText: String? = null
    private var lastSpeed: Int = -1
    private var lastIncline: Double = -1.0
    private var lastInterval: Int = -1
    private var lastProgramRunning: Boolean? = null
    private var lastProgramPaused: Boolean? = null
    private var lastProgramSignature: String? = null
    private var lastWeightKey: String? = null
    @Volatile
    private var latestProgramMessage: ProgramMessage? = null
    @Volatile
    internal var currentStateContext: String = ""
        private set
    /** True only when the user explicitly activated voice (wake, tap, or VOICE_TEST). */
    @Volatile
    private var userActivated = false
    /** True while System 1 is evaluating a post-wake utterance locally with instant LISTENING orb UI. */
    @Volatile
    private var postWakeListening = false
    val isPostWakeListening: Boolean get() = postWakeListening
    /** True while a mid-utterance dual-track Turn 1 is still being spoken by the user. */
    @Volatile
    private var midUtteranceTurnInFlight = false
    private val _midUtteranceTurnActive = MutableStateFlow(false)
    val midUtteranceTurnActive: StateFlow<Boolean> = _midUtteranceTurnActive.asStateFlow()

    /**
     * True while an active Gemini Live session has a silent speaker (LISTENING or PROCESSING,
     * not in local post-wake window, not executing a tool call, and not mid-Turn-1 speech)
     * so fast local System 1 safety & direct treadmill commands can preempt Gemini in < 250 ms.
     */
    val isLiveListeningForFastCommands: Boolean
        get() = (_voiceState.value == VoiceState.LISTENING || _voiceState.value == VoiceState.PROCESSING) &&
            userActivated && !postWakeListening && !isToolCallActive && !midUtteranceTurnInFlight

    /** True while Gemini's [AudioPlayer] is actively playing or still has queued speech bytes. */
    val isGeminiAudioPlaying: Boolean
        get() = audioPlayer?.isAudioPlaying == true
    private val gate = VoiceActivationGate()
    private var activeSessionGeneration = 0L
    private val voiceInputEnabled: Boolean get() = gate.isEnabled()

    init {
        prefs?.let { store ->
            viewModelScope.launch {
                store.serverUrl
                    .distinctUntilChanged()
                    .drop(1)
                    .collect {
                        Log.d(TAG, "Server URL changed — invalidating cached voice config")
                        invalidateConfigCache()
                    }
            }
            viewModelScope.launch {
                combine(store.geminiApiKey, store.geminiLiveModel, store.geminiChatModel) { k, l, c ->
                    Triple(k, l, c)
                }
                    .distinctUntilChanged()
                    .drop(1)
                    .collect {
                        cancelPrewarm()
                        if (serverConnected && voiceInputEnabled && userActivated) {
                            Log.d(TAG, "Local Gemini settings changed during active session — reconnecting")
                            connectBackground()
                        }
                    }
            }
        }
    }

    /** Provides application assets so active Gemini Live sessions can use neural Silero VAD gating (loaded off Main). */
    fun attachSpeechVadAssets(assets: AssetManager) {
        speechVadAssets = assets
        ensureLiveSpeechVadLoaded()
    }

    private fun ensureLiveSpeechVadLoaded() {
        val assets = speechVadAssets ?: return
        if (cleared || liveSpeechVad.get() != null || liveSpeechVadLoadJob?.isActive == true) return
        liveSpeechVadLoadJob = viewModelScope.launch(kotlinx.coroutines.Dispatchers.Default) {
            val loaded = runCatching {
                com.precor.treadmill.voice.system1.SileroVadDetector.tryCreate(assets)
            }.getOrNull() ?: return@launch
            val installed = synchronized(audioLock) {
                if (cleared || !liveSpeechVad.compareAndSet(null, loaded)) {
                    false
                } else {
                    audioCapture?.let(::attachLoadedVadLocked)
                    true
                }
            }
            if (!installed) {
                loaded.close()
            }
        }
    }

    private fun createAudioCaptureLocked(): AudioCapture {
        val capture = AudioCapture()
        capture.assistantSpeakingProvider = {
            _voiceState.value == VoiceState.SPEAKING || audioPlayer?.isActivelyOutputtingAudio == true
        }
        capture.speakingTurnEpochProvider = { speakingTurnEpoch.get() }
        capture.msSinceSpeakerStartProvider = {
            val startMs = audioPlayer?.currentPlaybackStartElapsedMs ?: 0L
            if (startMs > 0L) {
                (runCatching { SystemClock.elapsedRealtime() }.getOrElse { clockMs() } - startMs).coerceAtLeast(0L)
            } else {
                Long.MAX_VALUE
            }
        }
        capture.backgroundMediaActiveProvider = { activeSessionBackgroundMedia }
        capture.onLocalDuckChanged = ::onLocalPlaybackDuckChanged
        capture.onLocalBargeIn = ::onLocalUserBargeIn
        capture.onUserSpeechObserved = {
            if (userActivated) {
                geminiClient?.notifyUserSpeechObserved()
            }
        }
        capture.onIdleSpeechSample = { nowMs, prob, rms ->
            if (!userActivated && !postWakeListening && _voiceState.value == VoiceState.IDLE) {
                backgroundMediaDetector.recordIdleSample(nowMs, prob, rms)
            }
        }
        attachLoadedVadLocked(capture)
        if (liveSpeechVad.get() == null && speechVadAssets != null) {
            ensureLiveSpeechVadLoaded()
        }
        return capture
    }

    private fun attachLoadedVadLocked(capture: AudioCapture) {
        val vad = liveSpeechVad.get() ?: return
        capture.speechProbabilityProvider = { bytes, len -> vad.maxSpeechProbability(bytes, len) }
        capture.speechProbabilityReset = { vad.reset() }
        capture.onReleaseHook = {
            liveSpeechVad.compareAndSet(vad, null)
            vad.close()
        }
    }

    /** Call this when treadmill status, program, session telemetry, or profile changes. */
    fun updateTreadmillState(
        status: StatusMessage?,
        program: ProgramMessage?,
        sessionActive: Boolean = false,
        sessionElapsed: Double = 0.0,
        sessionDistance: Double = 0.0,
        sessionVertFeet: Double = 0.0,
        sessionCalories: Double = 0.0,
        heartRate: Int = 0,
        userWeightLbs: Double? = null,
        vestWeightLbs: Double = 0.0,
    ) {
        if (status == null) return
        val physicalSpeedMph = status.speed ?: 0.0
        val speedTenths = if (status.emulate) status.emuSpeed else (physicalSpeedMph * 10.0).roundToInt()
        val speedMph = if (status.emulate) status.emuSpeed / 10.0 else physicalSpeedMph
        val incline = if (status.emulate) status.emuIncline.toDouble() else (status.incline ?: 0.0)
        val programRunning = program?.running == true
        val programPaused = program?.paused == true
        val currentInterval = program?.currentInterval ?: -1
        val remainingSec = if (program != null && program.totalDuration > 0.0) {
            (program.totalDuration - program.totalElapsed).coerceAtLeast(0.0)
        } else {
            0.0
        }
        val activeProg = program?.program?.takeIf { it.intervals.isNotEmpty() }
        val hasUpcomingStructuredStages = programRunning &&
            activeProg != null &&
            activeProg.manual != true &&
            program.currentInterval in 0 until (activeProg.intervals.size - 1)
        _liveWorkoutContext.value = LiveWorkoutContext(
            workoutActive = !programPaused && (speedMph > 0.05 || programRunning),
            beltMoving = speedMph > 0.05 || physicalSpeedMph > 0.05,
            programPaused = programPaused,
            programRunning = programRunning,
            hasUpcomingStructuredStages = hasUpcomingStructuredStages,
            speedMph = speedMph,
            inclinePct = incline,
            remainingSeconds = remainingSec,
            emulate = status.emulate,
            emuSpeed = status.emuSpeed,
            physicalSpeedMph = physicalSpeedMph,
        )

        latestProgramMessage = program
        val parts = mutableListOf<String>()
        parts.add("Speed: $speedMph mph")
        parts.add("Incline: $incline%")
        parts.add("Mode: ${if (status.emulate) "emulate" else "proxy"}")
        if (programRunning) {
            parts.add("Program: \"${program?.program?.name ?: "unnamed"}\" running")
            program?.program?.let { prog ->
                prog.intervals.getOrNull(program.currentInterval)?.let { iv ->
                    parts.add("Current interval: \"${iv.name}\"")
                }
            }
            if (program?.totalDuration != null && program.totalDuration > 0.0) {
                parts.add(
                    "Program remaining: ${formatStateDuration(remainingSec)} " +
                        "(elapsed ${formatStateDuration(program.totalElapsed)} of ${formatStateDuration(program.totalDuration)})",
                )
            }
            if (programPaused) parts.add("PAUSED")
        } else if (activeProg != null) {
            val loadedDur = program.totalDuration.takeIf { it > 0.0 }
                ?: activeProg.intervals.sumOf { it.duration }
            parts.add("Loaded program: \"${activeProg.name}\" (stopped, ${formatStateDuration(loadedDur)})")
        }
        if (activeProg != null) {
            parts.add(
                "Workout schedule:\n" + com.precor.treadmill.data.remote.formatProgramOverview(
                    program = activeProg,
                    running = programRunning,
                    paused = programPaused,
                    currentInterval = program.currentInterval,
                    intervalElapsed = program.intervalElapsed,
                    totalElapsed = program.totalElapsed,
                    maxInlineIntervals = 20,
                ),
            )
        }
        if (sessionActive || sessionElapsed > 0.0 || sessionCalories > 0.0 || sessionDistance > 0.0) {
            parts.add("Session elapsed: ${formatStateDuration(sessionElapsed)}")
            parts.add("Session distance: ${"%.2f".format(sessionDistance)} mi")
            parts.add("Session elevation: ${sessionVertFeet.roundToInt()} ft")
            parts.add("Session calories: ${sessionCalories.roundToInt()} kcal")
        }
        if (heartRate > 0) {
            parts.add("Heart rate: $heartRate bpm")
        }
        val notesBlock = workoutSessionNotes.formattedContextBlock()
        if (notesBlock.isNotBlank()) {
            parts.add(notesBlock)
        }
        val weightLine = if (userWeightLbs != null && userWeightLbs > 0.0) {
            if (vestWeightLbs > 0.0) {
                val totalLbs = (userWeightLbs + vestWeightLbs).roundToInt()
                "User weight: ${userWeightLbs.roundToInt()} lbs (+ ${vestWeightLbs.roundToInt()} lb vest = $totalLbs lbs total)"
            } else {
                "User weight: ${userWeightLbs.roundToInt()} lbs"
            }
        } else {
            "User weight: unset (use ~170 lbs estimate)"
        }
        parts.add(weightLine)
        currentStateContext = parts.joinToString("\n")

        val programSignature = activeProg?.let { p ->
            val sb = StringBuilder()
            sb.append(p.name).append('|').append(p.intervals.size)
            for (iv in p.intervals) {
                val dur = iv.duration.takeIf { it.isFinite() }?.roundToInt() ?: 0
                val spd = ((iv.speed.takeIf { it.isFinite() } ?: 0.0) * 10.0).roundToInt()
                val inc = ((iv.incline.takeIf { it.isFinite() } ?: 0.0) * 10.0).roundToInt()
                sb.append('|').append(iv.name).append(':').append(dur).append(':').append(spd).append(':').append(inc)
            }
            sb.toString()
        }

        // Push mid-session updates ONLY on discrete state changes (speed, incline, interval,
        // running/paused, loaded/replaced program, or profile weight) — never spam WS every second
        // on ticking counters. Fresh calories/elapsed/distance/HR are always included in setup and
        // flushed right before every turn escalation / sendTextPrompt.
        val discreteChanged = speedTenths != lastSpeed ||
            incline != lastIncline ||
            currentInterval != lastInterval ||
            programRunning != lastProgramRunning ||
            programPaused != lastProgramPaused ||
            programSignature != lastProgramSignature ||
            weightLine != lastWeightKey
        if (discreteChanged) {
            lastSpeed = speedTenths
            lastIncline = incline
            lastInterval = currentInterval
            lastProgramRunning = programRunning
            lastProgramPaused = programPaused
            lastProgramSignature = programSignature
            lastWeightKey = weightLine
            geminiClient?.updateStateContext(currentStateContext)
        }
    }

    private fun formatStateDuration(seconds: Double): String {
        val total = seconds.roundToInt().coerceAtLeast(0)
        val hrs = total / 3600
        val mins = (total % 3600) / 60
        val secs = total % 60
        return if (hrs > 0) {
            "%d:%02d:%02d".format(hrs, mins, secs)
        } else {
            "%d:%02d".format(mins, secs)
        }
    }

    /** True if Treddy spoke or handled a voice turn within the last 20 seconds. */
    fun hadRecentTreddyTurn(nowMs: Long = clockMs()): Boolean =
        lastTreddyTurnMs > 0L && (nowMs - lastTreddyTurnMs) in 0L..20_000L

    /**
     * Immediately transitions the UI orb to [VoiceState.LISTENING] when "Hey Treddy" starts
     * System 1's local post-wake capture window (without opening a Gemini Live WebSocket yet).
     *
     * Emits [_voiceState] strictly outside [gate]'s monitor so Main.immediate collectors cannot deadlock.
     */
    fun enterPostWakeListening(): Boolean {
        if (!voiceInputEnabled) return false
        if (!gate.isActive(activeSessionGeneration)) {
            activeSessionGeneration = gate.beginSession()
        }
        val generation = activeSessionGeneration
        var entered = false
        gate.runIfActive(generation) {
            if (!userActivated && _voiceState.value == VoiceState.IDLE) {
                synchronized(prewarmLock) {
                    promotingLivePcmPrewarm = false
                    prewarmUtteranceBuffer.clear()
                    prewarmAudioFilter.reset()
                }
                midUtteranceTurnInFlight = false
                activeSessionBackgroundMedia = backgroundMediaDetector.isBackgroundMediaPlaying(clockMs())
                lastAssistantTurnAskedQuestion = false
                postWakeListening = true
                entered = true
            }
        }
        if (entered) {
            _midUtteranceTurnActive.value = false
        }
        if (entered && gate.isActive(generation) && postWakeListening && !userActivated) {
            _voiceState.value = VoiceState.LISTENING
            return true
        }
        if (entered) {
            postWakeListening = false
        }
        return false
    }

    /**
     * Leaves System 1's local post-wake [VoiceState.LISTENING] visual state (e.g. after a local
     * command completes, noise is ignored, or the session is dismissed) and returns to [VoiceState.IDLE].
     *
     * Emits [_voiceState] strictly outside [gate]'s monitor and is a safe no-op once a Gemini Live
     * session has taken over (`userActivated == true`).
     */
    fun exitPostWakeListening(): Boolean {
        var exited = false
        gate.runIfActive(activeSessionGeneration) {
            if (postWakeListening && !userActivated) {
                postWakeListening = false
                midUtteranceTurnInFlight = false
                exited = true
            }
        }
        if (!exited && postWakeListening && !userActivated) {
            postWakeListening = false
            midUtteranceTurnInFlight = false
            exited = true
        }
        if (exited) {
            _midUtteranceTurnActive.value = false
        }
        if (exited && !userActivated && !postWakeListening && _voiceState.value == VoiceState.LISTENING) {
            _voiceState.value = VoiceState.IDLE
        }
        if (exited) {
            cancelPrewarm()
        } else if (!userActivated) {
            synchronized(prewarmLock) {
                promotingLivePcmPrewarm = false
                prewarmUtteranceBuffer.clear()
                prewarmAudioFilter.reset()
            }
        }
        return exited
    }

    /**
     * Seeds [prewarmUtteranceBuffer] with raw post-wake trailing pre-roll chunks (filtered once
     * via the dedicated [prewarmAudioFilter]). If a [PrewarmSlot] is already CONNECTED, flushes
     * FIFO immediately into its [GeminiLiveClient].
     */
    fun seedPostWakePrewarmAudio(preRollChunks: List<ByteArray>) {
        if (!voiceInputEnabled || !postWakeListening || userActivated) return
        if (preRollChunks.isEmpty()) return
        val readySlot: PrewarmSlot? = synchronized(prewarmLock) {
            if (!postWakeListening || userActivated) return
            for (chunk in preRollChunks) {
                if (chunk.isEmpty()) continue
                val filtered = prewarmAudioFilter.filterCopy(chunk)
                if (filtered.isNotEmpty()) {
                    prewarmUtteranceBuffer.enqueue(Base64.getEncoder().encodeToString(filtered))
                }
            }
            val slot = prewarmSlot
            if (slot != null && !slot.cancelled && !slot.failed && !slot.promoted &&
                (slot.state == ClientState.CONNECTED || slot.client.isConnected)
            ) {
                if (prewarmUtteranceBuffer.size() > 0) {
                    slot.streamedLiveAudio = true
                }
                slot
            } else {
                null
            }
        }
        readySlot?.let { flushPrewarmAudioBuffer(it) }
    }

    /**
     * Feeds a raw 128 ms 16 kHz mono PCM16 chunk captured during post-wake listening into the
     * bounded [prewarmUtteranceBuffer] (filtered once via dedicated [prewarmAudioFilter]).
     * Once a [PrewarmSlot] is CONNECTED, flushes FIFO and streams live audio in real time.
     */
    fun submitPostWakePcm16(pcmBytes: ByteArray, length: Int = pcmBytes.size) {
        if (!voiceInputEnabled) return
        if (!postWakeListening && !promotingLivePcmPrewarm) return
        if (userActivated && !promotingLivePcmPrewarm) return
        val len = minOf(length, pcmBytes.size)
        if (len <= 0) return
        val readySlot: PrewarmSlot? = synchronized(prewarmLock) {
            if (!postWakeListening && !promotingLivePcmPrewarm) return
            if (userActivated && !promotingLivePcmPrewarm) return
            val filtered = prewarmAudioFilter.filterCopy(pcmBytes, len)
            if (filtered.isEmpty()) return
            prewarmUtteranceBuffer.enqueue(Base64.getEncoder().encodeToString(filtered))
            val slot = prewarmSlot
            if (slot != null && !slot.cancelled && !slot.failed && !slot.promoted &&
                (slot.state == ClientState.CONNECTED || slot.client.isConnected)
            ) {
                slot.streamedLiveAudio = true
                slot
            } else {
                null
            }
        }
        readySlot?.let { flushPrewarmAudioBuffer(it) }
    }

    private fun flushPrewarmAudioBuffer(slot: PrewarmSlot, allowPromoted: Boolean = false): Int {
        return synchronized(prewarmSendLock) {
            var sent = 0
            while (true) {
                val batch: List<String> = synchronized(prewarmLock) {
                    if (slot.cancelled || slot.failed) return@synchronized emptyList()
                    if (!allowPromoted && (slot.promoted || prewarmSlot !== slot)) return@synchronized emptyList()
                    if (slot.state != ClientState.CONNECTED && !slot.client.isConnected) return@synchronized emptyList()
                    val drained = prewarmUtteranceBuffer.drainAll()
                    if (drained.isNotEmpty()) {
                        slot.streamedLiveAudio = true
                    }
                    drained
                }
                if (batch.isEmpty()) break
                for (chunk in batch) {
                    if (slot.cancelled || slot.failed || !slot.client.isConnected) return@synchronized sent
                    slot.client.sendAudio(chunk)
                    sent++
                }
            }
            sent
        }
    }

    private fun enqueuePrewarmEventLocked(slot: PrewarmSlot, event: BufferedPrewarmEvent) {
        if (slot.cancelled || slot.failed) return
        // Coalesce repeated ServerResponse heartbeats (one per modelTurn chunk) so they
        // never fill the bounded FIFO queue or crowd out SpeakingStart / AudioChunk events.
        if (event === BufferedPrewarmEvent.ServerResponse &&
            slot.bufferedCallbacks.any { it === BufferedPrewarmEvent.ServerResponse }
        ) {
            return
        }
        if (slot.bufferedCallbacks.size >= PREWARM_CALLBACK_MAX_EVENTS) {
            // Preserve state/lifecycle markers (e.g. SpeakingStart, ToolCallStart, StateChange)
            // by evicting the oldest AudioChunk first before falling back to queue head.
            val audioIdx = slot.bufferedCallbacks.indexOfFirst { it is BufferedPrewarmEvent.AudioChunk }
            if (audioIdx >= 0) {
                slot.bufferedCallbacks.removeAt(audioIdx)
            } else {
                slot.bufferedCallbacks.removeFirst()
            }
        }
        slot.bufferedCallbacks.addLast(event)
    }

    private fun routePrewarmCallback(
        slot: PrewarmSlot,
        event: BufferedPrewarmEvent,
        directInvoke: (GeminiLiveCallbacks) -> Unit,
    ) {
        val target: GeminiLiveCallbacks? = synchronized(prewarmLock) {
            when {
                slot.cancelled -> null
                slot.promoted && !slot.replaying -> slot.promotedDelegate
                else -> {
                    enqueuePrewarmEventLocked(slot, event)
                    null
                }
            }
        }
        target?.let(directInvoke)
    }

    private fun replayBufferedPrewarmCallbacks(
        slot: PrewarmSlot,
        liveCallbacks: GeminiLiveCallbacks,
        generation: Long,
    ) {
        while (true) {
            val batch: List<BufferedPrewarmEvent> = synchronized(prewarmLock) {
                if (slot.cancelled) {
                    slot.bufferedCallbacks.clear()
                    slot.replaying = false
                    return
                }
                if (slot.bufferedCallbacks.isEmpty()) {
                    slot.replaying = false
                    slot.callbacks.delegate = liveCallbacks
                    return
                }
                slot.bufferedCallbacks.toList().also { slot.bufferedCallbacks.clear() }
            }
            for (event in batch) {
                when (event) {
                    is BufferedPrewarmEvent.StateChange -> liveCallbacks.onStateChange(event.state)
                    BufferedPrewarmEvent.SpeakingStart -> liveCallbacks.onSpeakingStart()
                    is BufferedPrewarmEvent.AudioChunk -> liveCallbacks.onAudioChunk(event.pcmBase64)
                    BufferedPrewarmEvent.SpeakingEnd -> liveCallbacks.onSpeakingEnd()
                    BufferedPrewarmEvent.Interrupted -> liveCallbacks.onInterrupted()
                    BufferedPrewarmEvent.ServerResponse -> liveCallbacks.onServerResponse()
                    BufferedPrewarmEvent.ToolCallStart -> liveCallbacks.onToolCallStart()
                    BufferedPrewarmEvent.ToolCallEnd -> liveCallbacks.onToolCallEnd()
                    BufferedPrewarmEvent.CloseMicRequested -> liveCallbacks.onCloseMicRequested()
                    BufferedPrewarmEvent.UserSpeechStart -> liveCallbacks.onUserSpeechStart()
                    BufferedPrewarmEvent.UserSpeechEnd -> liveCallbacks.onUserSpeechEnd()
                    is BufferedPrewarmEvent.UserTranscription -> liveCallbacks.onUserTranscription(event.transcript)
                    is BufferedPrewarmEvent.AssistantTurnComplete -> liveCallbacks.onAssistantTurnComplete(event.spokenText)
                    BufferedPrewarmEvent.TurnCompleteWithoutSpeech -> liveCallbacks.onTurnCompleteWithoutSpeech()
                    is BufferedPrewarmEvent.TextFallback -> {
                        if (!stopFence.isStale(event.receivedStopEpoch)) {
                            triggerTextFallback(
                                generation = generation,
                                text = event.text,
                                executedCalls = event.executedCalls,
                                originStopEpoch = event.receivedStopEpoch,
                            )
                        }
                    }
                }
            }
        }
    }

    /**
     * Speculatively opens a Gemini Live WebSocket in the background while the user is still
     * speaking a likely System 2 utterance during post-wake capture.
     *
     * Strict sandboxing: streams filtered post-wake PCM once CONNECTED, buffers all pre-promotion
     * callbacks in a bounded FIFO queue (zero audio playback or live UI mutation before promotion),
     * suspends early tool calls on `promotionGeneration` (aborted with zero side effects on
     * [cancelPrewarm] or 2.5 s timeout), enforces a hard [PREWARM_IDLE_TIMEOUT_MS] (8 s) idle
     * auto-close, and skips single-use ephemeral tokens.
     */
    private suspend fun <T> readPrefOrDefault(default: T, block: suspend () -> T): T =
        try {
            block()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            default
        }

    fun prewarmSystem2() {
        if (!voiceInputEnabled || !postWakeListening || userActivated) return
        // Only prewarm from an already-cached reusable static config (e.g. Esp32Tap offboarded).
        // Never call api.getConfig() here — Pi servers mint and discard a single-use ephemeral
        // token on every GET /api/config.
        val cfg = cachedReusableConfig?.takeIf(::isReusableVoiceConfig) ?: return
        synchronized(prewarmLock) {
            if (prewarmSlot != null || prewarmConnectJob?.isActive == true) return
            prewarmConnectJob = vmScope.launch {
                val myJob = currentCoroutineContext()[Job]
                if (!isActive || !voiceInputEnabled || !postWakeListening || userActivated) return@launch

                val localApiKey = localApiKeyOverrideForTest
                    ?: readPrefOrDefault("") { prefs?.geminiApiKey?.first().orEmpty() }
                val localLiveModel = readPrefOrDefault("") { prefs?.geminiLiveModel?.first().orEmpty() }
                val localChatModel = readPrefOrDefault("") { prefs?.geminiChatModel?.first().orEmpty() }
                val smartass = readPrefOrDefault(false) { prefs?.smartassMode?.first() ?: false }

                val resolved = resolveGeminiVoiceConfig(
                    serverConfig = cfg,
                    localApiKey = localApiKey,
                    localLiveModel = localLiveModel,
                    localChatModel = localChatModel,
                ) ?: return@launch

                // Never consume a single-use server ephemeral token speculatively.
                if (resolved.authMode == GeminiLiveAuthMode.EPHEMERAL_TOKEN) return@launch
                if (!isActive || !voiceInputEnabled || !postWakeListening || userActivated) return@launch

                if (audioPlayer == null) {
                    audioPlayer = audioPlayerForTest ?: AudioPlayer(sampleRate = 24000)
                }
                val player = audioPlayer!!
                val directExecutor = buildDirectExecutor(localApiKey, resolved)
                val snapshotStateContext = currentStateContext

                lateinit var slotRef: PrewarmSlot
                val switchable = SwitchableLiveCallbacks(object : GeminiLiveCallbacks {
                    override fun onStateChange(state: ClientState) {
                        var readyElapsed: Long? = null
                        var shouldFlushPrewarmAudio = false
                        var abortPromotionDeferred = false
                        val forwardTo: GeminiLiveCallbacks? = synchronized(prewarmLock) {
                            when {
                                slotRef.cancelled -> null
                                slotRef.promoted && !slotRef.replaying -> slotRef.promotedDelegate
                                slotRef.promoted && slotRef.replaying -> {
                                    enqueuePrewarmEventLocked(slotRef, BufferedPrewarmEvent.StateChange(state))
                                    null
                                }
                                else -> {
                                    slotRef.state = state
                                    when (state) {
                                        ClientState.CONNECTED -> {
                                            val readyAt = clockMs()
                                            slotRef.readyAtMs = readyAt
                                            readyElapsed = readyAt - slotRef.startedAtMs
                                            if (prewarmSlot === slotRef && postWakeListening && !userActivated) {
                                                if (prewarmUtteranceBuffer.size() > 0) {
                                                    slotRef.streamedLiveAudio = true
                                                }
                                                shouldFlushPrewarmAudio = true
                                            }
                                        }
                                        ClientState.ERROR, ClientState.DISCONNECTED -> {
                                            slotRef.failed = true
                                            slotRef.bufferedCallbacks.clear()
                                            abortPromotionDeferred = true
                                            if (prewarmSlot === slotRef) prewarmSlot = null
                                        }
                                        ClientState.CONNECTING -> Unit
                                    }
                                    null
                                }
                            }
                        }
                        if (abortPromotionDeferred) {
                            slotRef.promotionGeneration.complete(0L)
                        }
                        readyElapsed?.let { elapsed ->
                            runCatching { Log.d(TAG, "Speculative System 2 WS prewarm ready in ${elapsed}ms") }
                        }
                        if (shouldFlushPrewarmAudio) {
                            flushPrewarmAudioBuffer(slotRef)
                        }
                        forwardTo?.onStateChange(state)
                    }

                    override fun onAudioChunk(pcmBase64: String) =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.AudioChunk(pcmBase64)) { it.onAudioChunk(pcmBase64) }

                    override fun onSpeakingStart() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.SpeakingStart) { it.onSpeakingStart() }

                    override fun onSpeakingEnd() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.SpeakingEnd) { it.onSpeakingEnd() }

                    override fun onInterrupted() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.Interrupted) { it.onInterrupted() }

                    override fun onServerResponse() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.ServerResponse) { it.onServerResponse() }

                    override fun onToolCallStart() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.ToolCallStart) { it.onToolCallStart() }

                    override fun onToolCallEnd() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.ToolCallEnd) { it.onToolCallEnd() }

                    override fun onCloseMicRequested() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.CloseMicRequested) { it.onCloseMicRequested() }

                    override fun onUserSpeechStart() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.UserSpeechStart) { it.onUserSpeechStart() }

                    override fun onUserSpeechEnd() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.UserSpeechEnd) { it.onUserSpeechEnd() }
                    override fun onUserTranscription(transcript: String) =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.UserTranscription(transcript)) { it.onUserTranscription(transcript) }

                    override fun onAssistantTurnComplete(spokenText: String) =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.AssistantTurnComplete(spokenText)) { it.onAssistantTurnComplete(spokenText) }

                    override fun onTurnCompleteWithoutSpeech() =
                        routePrewarmCallback(slotRef, BufferedPrewarmEvent.TurnCompleteWithoutSpeech) { it.onTurnCompleteWithoutSpeech() }

                    override fun onTextFallback(text: String, executedCalls: List<String>) {
                        val receivedStopEpoch = stopFence.current()
                        routePrewarmCallback(
                            slotRef,
                            BufferedPrewarmEvent.TextFallback(text, executedCalls, receivedStopEpoch),
                        ) {
                            it.onTextFallback(text, executedCalls)
                        }
                    }

                    override fun onError(msg: String) {
                        val target = synchronized(prewarmLock) {
                            if (slotRef.promoted && !slotRef.replaying && !slotRef.cancelled) slotRef.promotedDelegate else null
                        }
                        target?.onError(msg)
                    }
                })

                val wsFactory = webSocketFactoryForTest
                val client = GeminiLiveClient(
                    apiKey = resolved.credential,
                    model = resolved.liveModel,
                    voice = resolved.voice,
                    callbacks = switchable,
                    functionBridge = FunctionBridge(
                        api = api,
                        directExecutor = directExecutor,
                        preferDirect = resolved.offboarded,
                        stopGenerationProvider = { stopFence.current() },
                        awaitPromotion = {
                            val promotedGen = withTimeoutOrNull(prewarmToolPromotionTimeoutMsForTest) {
                                slotRef.promotionGeneration.await()
                            } ?: 0L
                            promotedGen != 0L && gate.isActive(promotedGen)
                        },
                    ) { start ->
                        val gen = slotRef.bridgeGeneration
                        if (gen != 0L) gate.runIfActive(gen, start) else false
                    },
                    stateContext = snapshotStateContext,
                    smartass = smartass,
                    okHttpClient = okHttpClient,
                    serverTools = resolved.tools,
                    serverPrompt = resolved.systemPrompt,
                    serverSmartass = resolved.smartassAddendum,
                    authMode = resolved.authMode,
                    webSocketFactory = wsFactory ?: { c, req, l -> c.newWebSocket(req, l) },
                    debugLog = if (wsFactory != null) ({}) else ({ m -> Log.d("GeminiLive", m) }),
                    infoLog = if (wsFactory != null) ({ _, _ -> }) else ({ t, m -> Log.i(t, m) }),
                    errorLog = if (wsFactory != null) ({}) else ({ m -> Log.e("GeminiLive", m) }),
                    elapsedRealtime = clockMs,
                    terminalCallbackDispatch = if (wsFactory != null) ({ it() }) else ({ cb ->
                        okHttpClient.dispatcher.executorService.execute(cb)
                    }),
                    stopFence = stopFence,
                    startsSandboxed = true,
                )
                slotRef = PrewarmSlot(
                    client = client,
                    callbacks = switchable,
                    resolved = resolved,
                    directExecutor = directExecutor,
                    player = player,
                    startedAtMs = clockMs(),
                    initialStateContext = snapshotStateContext,
                )
                client.onFirstResponseLatency = { ms ->
                    if (slotRef.firstResponseSendToFirstMs < 0L) {
                        slotRef.firstResponseSendToFirstMs = ms
                    }
                }
                client.stateContextProvider = { currentStateContext }
                client.localUserSpeakingProvider = { audioCapture?.isSpeaking == true }
                val installed = synchronized(prewarmLock) {
                    if (!isActive ||
                        prewarmConnectJob !== myJob ||
                        !voiceInputEnabled ||
                        !postWakeListening ||
                        userActivated ||
                        prewarmSlot != null
                    ) {
                        false
                    } else {
                        prewarmSlot = slotRef
                        true
                    }
                }
                if (!installed) {
                    slotRef.cancelled = true
                    slotRef.promotionGeneration.complete(0L)
                    client.disconnect()
                    return@launch
                }
                client.connect()
                if (slotRef.cancelled) {
                    client.disconnect()
                    return@launch
                }
                val idleJob = vmScope.launch {
                    delay(PREWARM_IDLE_TIMEOUT_MS)
                    val expired = synchronized(prewarmLock) {
                        if (prewarmSlot === slotRef) {
                            prewarmSlot = null
                            slotRef.cancelled = true
                            slotRef.bufferedCallbacks.clear()
                            prewarmUtteranceBuffer.clear()
                            prewarmAudioFilter.reset()
                            slotRef
                        } else {
                            null
                        }
                    }
                    if (expired != null) {
                        runCatching { Log.d(TAG, "Closing unused prewarmed System 2 WS after ${PREWARM_IDLE_TIMEOUT_MS}ms idle") }
                        expired.promotionGeneration.complete(0L)
                        expired.client.disconnect()
                    }
                }
                val oldIdle = synchronized(prewarmLock) {
                    if (prewarmSlot === slotRef) {
                        prewarmIdleJob.also { prewarmIdleJob = idleJob }
                    } else {
                        idleJob
                    }
                }
                oldIdle?.cancel()
            }
        }
    }

    /** Immediately closes any unpromoted prewarmed WS, discards buffered audio/callbacks, and aborts suspended tools. */
    fun cancelPrewarm() {
        val (connectToCancel, idleToCancel, stale) = synchronized(prewarmLock) {
            promotingLivePcmPrewarm = false
            prewarmUtteranceBuffer.clear()
            prewarmAudioFilter.reset()
            val cJob = prewarmConnectJob.also { prewarmConnectJob = null }
            val iJob = prewarmIdleJob.also { prewarmIdleJob = null }
            val slot = prewarmSlot.also { prewarmSlot = null }
            if (slot != null) {
                slot.cancelled = true
                slot.bufferedCallbacks.clear()
            }
            Triple(cJob, iJob, slot)
        }
        connectToCancel?.cancel()
        idleToCancel?.cancel()
        stale?.promotionGeneration?.complete(0L)
        stale?.client?.disconnect()
        speculativeWorkoutCache.cancelAll()
    }

    private fun takePrewarmSlot(): PrewarmSlot? {
        val (connectToCancel, idleToCancel, slot) = synchronized(prewarmLock) {
            val cJob = prewarmConnectJob.also { prewarmConnectJob = null }
            val iJob = prewarmIdleJob.also { prewarmIdleJob = null }
            val current = prewarmSlot.also { prewarmSlot = null }
            Triple(cJob, iJob, current)
        }
        connectToCancel?.cancel()
        idleToCancel?.cancel()
        return slot?.takeUnless { it.failed || it.cancelled }
    }

    private fun buildDirectExecutor(
        localApiKey: String,
        resolved: ResolvedGeminiVoiceConfig,
    ): TreadmillToolExecutor {
        val directClient = geminiDirectClient
        val canUseDirectRest = directClient != null &&
            com.precor.treadmill.data.preferences.isValidApiKeyFormat(localApiKey) &&
            !localApiKey.startsWith("auth_tokens/")
        return TreadmillToolExecutor(
            api = api,
            workoutGenerator = if (canUseDirectRest) {
                { desc -> directClient!!.generateWorkout(localApiKey, resolved.chatModel, desc) }
            } else {
                null
            },
            speculativeWorkoutCache = speculativeWorkoutCache,
            onWorkoutStarted = { _workoutStarted.tryEmit(Unit) },
            onStopTripped = {
                speculativeWorkoutCache.cancelAll()
                stopFence.trip()
            },
            onOwnerStop = { stopFence.noteOwnerStop() },
            onCloseMic = { dismissVoiceSession() },
            onWorkoutGenerated = { source, elapsedMs ->
                activeLatencyTrace?.let { trace ->
                    trace.workoutGenSource = source
                    trace.workoutGenMs = elapsedMs
                    logVoiceLatency(trace, event = "workout_ready")
                }
            },
            isProgramRunningUnpaused = { val c = _liveWorkoutContext.value; c.programRunning && !c.programPaused },
            isProgramPausedAtRest = ::isLiveProgramPausedAtRest,
            liveProgramProvider = { latestProgramMessage },
            clockMs = clockMs,
            timelineState = timelineState,
            workoutSessionNotes = workoutSessionNotes,
            liveSpeedInclineProvider = { val c = _liveWorkoutContext.value; c.speedMph to c.inclinePct },
            onProgramModified = { projected -> latestProgramMessage = projected },
            pauseCommandGate = pauseCommandGate,
            flightRecorder = flightRecorder,
            liveStatusSummaryProvider = { currentStateContext.takeIf { it.isNotBlank() } },
        )
    }

    private fun recordFirstResponseLatency(sendToFirstMs: Long) {
        val trace = activeLatencyTrace ?: return
        if (trace.loggedFirst) return
        trace.loggedFirst = true
        trace.sendToFirstMs = sendToFirstMs
        logVoiceLatency(trace, event = "first_response")
    }

    private fun logVoiceLatency(trace: TurnLatencyTrace, event: String) {
        val totalEosMs = trace.vadEndMs + (clockMs() - trace.escalatedAtMs).coerceAtLeast(0L)
        val line = "event=$event vad_end_ms=${trace.vadEndMs} ws_prewarm_hit=${trace.wsPrewarmHit} " +
            "ws_setup_ms=${trace.wsSetupMs} escalate_mode=${trace.escalateMode} " +
            "send_to_first_ms=${trace.sendToFirstMs} workout_gen_ms=${trace.workoutGenMs} " +
            "workout_gen_source=${trace.workoutGenSource} total_eos_to_first_ms=$totalEosMs"
        onVoiceLatencyLoggedForTest?.invoke(line)
        runCatching { Log.i(LATENCY_TAG, line) }
    }

    /** Immediately dismisses an active Gemini voice session or local post-wake listening window. */
    fun dismissVoiceSession() {
        cancelPrewarm()
        if (exitPostWakeListening()) return
        var endedGen: Long? = null
        gate.runIfActive(activeSessionGeneration) {
            if (_voiceState.value != VoiceState.IDLE) {
                endedGen = endSessionLocked()
            }
        }
        endedGen?.let(::finishSessionEndedOutsideGate)
    }

    data class LocalCommandOutcome(
        val message: String,
        val succeeded: Boolean,
    )

    /**
     * Executes a high-confidence System 1 direct treadmill command locally via [TreadmillToolExecutor]
     * + shared [stopFence] and returns a crisp confirmation string (e.g. "4.5", "Incline 3", "Paused").
     */
    suspend fun executeLocalSystem1Command(
        intent: System1Intent,
        slot: System1ParsedSlot,
        expectedStopGeneration: Long = stopFence.current(),
    ): String = executeLocalSystem1CommandWithOutcome(intent, slot, expectedStopGeneration).message

    /**
     * Executes a high-confidence System 1 direct treadmill command locally and reports whether the
     * command actually succeeded so callers never play a success chime on a failed STOP or refused range.
     */
    suspend fun executeLocalSystem1CommandWithOutcome(
        intent: System1Intent,
        slot: System1ParsedSlot,
        expectedStopGeneration: Long = stopFence.current(),
    ): LocalCommandOutcome {
        if (!voiceInputEnabled) return LocalCommandOutcome("", succeeded = false)
        cancelPrewarm()
        val ctx = _liveWorkoutContext.value
        if (intent == System1Intent.STOP) {
            exitPostWakeListening()
            stopFence.trip()
            val res = withContext(NonCancellable) {
                localSystem1Executor.executeTyped("stop_treadmill", emptyMap())
            }
            if (res.succeeded) {
                lastTreddyTurnMs = clockMs()
                return LocalCommandOutcome("Stopped", succeeded = true)
            }
            return LocalCommandOutcome("Stop failed", succeeded = false)
        }

        if (stopFence.isStale(expectedStopGeneration)) return LocalCommandOutcome("", succeeded = false)
        val isStale: () -> Boolean = { stopFence.isStale(expectedStopGeneration) }
        val (toolName, args, confirmation) = when (intent) {
            System1Intent.SET_SPEED -> {
                val target = (slot as? System1ParsedSlot.Speed)?.mph ?: return LocalCommandOutcome("", succeeded = false)
                Triple("set_speed", mapOf("mph" to JsonPrimitive(target)), formatSpokenNumber(target))
            }
            System1Intent.SPEED_UP, System1Intent.SPEED_DOWN -> {
                val delta = (slot as? System1ParsedSlot.SpeedDelta)?.deltaMph ?: return LocalCommandOutcome("", succeeded = false)
                val rawTarget = ctx.speedMph + delta
                if (rawTarget < System1SlotParser.MIN_SPEED_MPH - 1e-6 || rawTarget > System1SlotParser.MAX_SPEED_MPH + 1e-6) {
                    return LocalCommandOutcome("Out of safe range", succeeded = false)
                }
                val target = (rawTarget * 10.0).roundToInt() / 10.0
                Triple("set_speed", mapOf("mph" to JsonPrimitive(target)), formatSpokenNumber(target))
            }
            System1Intent.SET_INCLINE -> {
                val target = (slot as? System1ParsedSlot.Incline)?.percent ?: return LocalCommandOutcome("", succeeded = false)
                Triple("set_incline", mapOf("incline" to JsonPrimitive(target)), "Incline ${formatSpokenNumber(target)}")
            }
            System1Intent.INCLINE_UP, System1Intent.INCLINE_DOWN -> {
                val delta = (slot as? System1ParsedSlot.InclineDelta)?.deltaPercent ?: return LocalCommandOutcome("", succeeded = false)
                val rawTarget = ctx.inclinePct + delta
                if (rawTarget < System1SlotParser.MIN_INCLINE_PCT - 1e-6 || rawTarget > System1SlotParser.MAX_INCLINE_PCT + 1e-6) {
                    return LocalCommandOutcome("Out of safe range", succeeded = false)
                }
                val target = (rawTarget * 2.0).roundToInt() / 2.0
                Triple("set_incline", mapOf("incline" to JsonPrimitive(target)), "Incline ${formatSpokenNumber(target)}")
            }
            System1Intent.PAUSE -> Triple("pause_program", emptyMap(), "Paused")
            System1Intent.RESUME -> Triple("resume_program", emptyMap(), "Resumed")
            System1Intent.SKIP_INTERVAL -> Triple("skip_interval", emptyMap(), "Next interval")
            System1Intent.PREV_INTERVAL -> Triple("prev_interval", emptyMap(), "Previous interval")
            System1Intent.EXTEND_INTERVAL -> {
                val secs = (slot as? System1ParsedSlot.ExtendSeconds)?.seconds ?: return LocalCommandOutcome("", succeeded = false)
                val label = if (abs(secs) >= 60 && secs % 60 == 0) {
                    val m = abs(secs) / 60
                    val unit = if (m == 1) "minute" else "minutes"
                    if (secs > 0) "Plus $m $unit" else "Minus $m $unit"
                } else {
                    if (secs > 0) "Plus $secs seconds" else "Minus ${abs(secs)} seconds"
                }
                Triple("extend_interval", mapOf("seconds" to JsonPrimitive(secs)), label)
            }
            else -> return LocalCommandOutcome("", succeeded = false)
        }

        val outcome = localSystem1Executor.executeTyped(toolName, args, isStale)
        return if (!outcome.succeeded) {
            Log.w(TAG, "Local System 1 command $toolName refused/failed: ${outcome.message}")
            val failureMsg = if (intent == System1Intent.PAUSE) "Pause failed" else ""
            LocalCommandOutcome(failureMsg, succeeded = false)
        } else {
            lastTreddyTurnMs = clockMs()
            LocalCommandOutcome(confirmation, succeeded = true)
        }
    }

    /** Builds a concise local spoken status summary without opening Gemini. */
    fun buildLocalStatusReply(): String {
        val ctx = _liveWorkoutContext.value
        lastTreddyTurnMs = clockMs()
        val speedStr = formatSpokenNumber(ctx.speedMph)
        val incStr = formatSpokenNumber(ctx.inclinePct)
        return if (ctx.programRunning && ctx.remainingSeconds > 0.0) {
            val mins = (ctx.remainingSeconds / 60.0).toInt()
            val secs = (ctx.remainingSeconds % 60.0).toInt()
            val timePart = if (mins > 0) "$mins minutes left" else "$secs seconds left"
            "Speed $speedStr, incline $incStr, $timePart"
        } else {
            "Speed $speedStr, incline $incStr"
        }
    }

    private fun formatSpokenNumber(value: Double): String {
        val roundedInt = value.roundToInt()
        return if (abs(value - roundedInt) < 0.05) roundedInt.toString() else "%.1f".format(value)
    }

    private fun invalidateConfigCache() {
        cancelPrewarm()
        configCacheEpoch.incrementAndGet()
        config = null
        cachedReusableConfig = null
        configPrefetchJob?.cancel()
        configPrefetchJob = null
    }

    /** Called when the active profile changes — invalidates cached config so the
     *  next Gemini connection picks up any profile-specific system prompt changes. */
    fun onProfileChanged() {
        Log.d(TAG, "Profile changed — invalidating cached config")
        invalidateConfigCache()
        if (serverConnected) prefetchStaticConfig()
    }

    // ── On-demand connection lifecycle ──────────────────────────────────

    /** Called when server WebSocket connects. Prefetches reusable static config without opening an idle Gemini WS. */
    fun ensureConnected() {
        serverConnected = true
        prefetchStaticConfig()
    }

    private fun prefetchStaticConfig() {
        if (cachedReusableConfig != null) return
        if (configPrefetchJob?.isActive == true) return
        val epoch = configCacheEpoch.get()
        configPrefetchJob = vmScope.launch {
            val fetched = try { api.getConfig() } catch (e: Exception) {
                Log.d(TAG, "Prefetch /api/config skipped: ${e.message}")
                null
            }
            if (serverConnected && configCacheEpoch.get() == epoch && isReusableVoiceConfig(fetched)) {
                cachedReusableConfig = fetched
                Log.d(TAG, "Cached reusable static voice config for instant on-demand wake")
            }
        }
    }

    /** Called when server WebSocket disconnects. Tears down any active Gemini connection and clears stale telemetry. */
    fun onServerDisconnected() {
        serverConnected = false
        cancelPrewarm()
        _liveWorkoutContext.value = LiveWorkoutContext()
        lastSpeed = -1
        lastIncline = -1.0
        lastInterval = -1
        lastProgramRunning = null
        lastProgramPaused = null
        lastProgramSignature = null
        lastWeightKey = null
        latestProgramMessage = null
        currentStateContext = ""
        invalidateConfigCache()
        keepRunningMicForNextConnect = false
        wakeTriggeredConnecting = false
        tokenRefreshJob?.cancel()
        reconnectJob?.cancel()
        connectJob?.cancel()
        fallbackJob?.cancel()
        watchdogJob?.cancel()
        activeSessionGeneration = gate.beginSession()
        teardownConnection()
    }

    private fun connectBackground() {
        if (!voiceInputEnabled) return
        val generation = gate.beginSession()
        activeSessionGeneration = generation
        val keepRunningMic = keepRunningMicForNextConnect
        keepRunningMicForNextConnect = false
        var resetActiveCapture = false
        var shouldEmitConnecting = false
        gate.runIfActive(generation) {
            if (userActivated) {
                lastSessionPlayedTts = false
                localBargeInMutedTurn = false
                speakingTurnEpoch.incrementAndGet()
                if (!keepRunningMic) {
                    resetActiveCapture = true
                    micActive = false
                }
                audioPlayer?.flush()
                shouldEmitConnecting = true
                watchdog.onConnecting(clockMs())
                startWatchdog(generation)
            }
        }
        // Emit CONNECTING strictly outside gate's monitor so Main.immediate collectors
        // (MainActivity -> stopWakeWordCapture -> audioLock -> dispatchLock) cannot AB/BA deadlock.
        if (shouldEmitConnecting && gate.isActive(generation) && userActivated) {
            _voiceState.value = VoiceState.CONNECTING
        }
        // Stop any previous capture thread OUTSIDE gate's monitor to prevent lock inversion
        // (skipped when handing off the already-running shared AudioCapture from wake-word tap).
        if (resetActiveCapture) {
            if (userActivated) {
                stopMicCapture()
            }
        }
        connectJob?.cancel()
        val fetchEpoch = configCacheEpoch.get()
        connectJob = vmScope.launch {
            // Gemini ephemeral tokens are single-use. Close any connection attempt
            // being superseded and fetch a fresh token unless the server provides
            // a reusable static config with no single-use token (e.g. Esp32Tap offboard).
            geminiClient?.disconnect()
            geminiClient = null
            val reusable = cachedReusableConfig?.takeIf(::isReusableVoiceConfig)
            config = reusable ?: try { api.getConfig() } catch (e: Exception) {
                Log.e(TAG, "Failed to fetch config for voice connect", e)
                null
            }.also { fetched ->
                if (serverConnected && configCacheEpoch.get() == fetchEpoch && isReusableVoiceConfig(fetched)) {
                    cachedReusableConfig = fetched
                }
            }
            if (!gate.isActive(generation)) return@launch

            val localApiKey = localApiKeyOverrideForTest
                ?: runCatching { prefs?.geminiApiKey?.first().orEmpty() }.getOrDefault("")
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
                Log.w(TAG, "No Gemini credential from server or local settings — ending voice session")
                var endedGen: Long? = null
                var showUnavailableToast = false
                gate.runIfActive(generation) {
                    showUnavailableToast = userActivated
                    endedGen = endSessionLocked()
                }
                endedGen?.let(::finishSessionEndedOutsideGate)
                if (showUnavailableToast) {
                    _toast.tryEmit("Voice unavailable — check AI Coach API key")
                }
                return@launch
            }

            // Create persistent AudioPlayer if needed
            if (audioPlayer == null) {
                audioPlayer = audioPlayerForTest ?: AudioPlayer(sampleRate = 24000)
            }

            // Warm up shared mic (pre-create AudioRecord + AEC) if not already created
            if (micStarterForTest == null) {
                synchronized(audioLock) {
                    if (audioCapture == null) {
                        audioCapture = createAudioCaptureLocked()
                    }
                    audioCapture?.warmUp()
                }
            }

            val player = audioPlayer!!

            val directExecutor = buildDirectExecutor(localApiKey, resolved)
            activeDirectExecutor = directExecutor

            val originStopEpoch = pendingInitialStopEpoch
            pendingInitialStopEpoch = null
            val wsFactory = webSocketFactoryForTest
            val client = GeminiLiveClient(
                apiKey = resolved.credential,
                model = resolved.liveModel,
                voice = resolved.voice,
                callbacks = backgroundCallbacks(player, generation),
                functionBridge = FunctionBridge(
                    api = api,
                    directExecutor = directExecutor,
                    preferDirect = resolved.offboarded,
                    stopGenerationProvider = { stopFence.current() },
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
                webSocketFactory = wsFactory ?: { c, req, l -> c.newWebSocket(req, l) },
                debugLog = if (wsFactory != null) ({}) else ({ m -> Log.d("GeminiLive", m) }),
                infoLog = if (wsFactory != null) ({ _, _ -> }) else ({ t, m -> Log.i(t, m) }),
                errorLog = if (wsFactory != null) ({}) else ({ m -> Log.e("GeminiLive", m) }),
                elapsedRealtime = clockMs,
                terminalCallbackDispatch = if (wsFactory != null) ({ it() }) else ({ cb ->
                    okHttpClient.dispatcher.executorService.execute(cb)
                }),
                stopFence = stopFence,
                initialStopEpoch = originStopEpoch,
            )
            client.onFirstResponseLatency = ::recordFirstResponseLatency
            gate.runIfActive(generation) {
                if (!userActivated) return@runIfActive
                geminiClient = client
                client.speechEndTimestampProvider = { audioCapture?.silenceStartMs ?: 0L }
                client.stateContextProvider = { currentStateContext }
                client.localUserSpeakingProvider = { audioCapture?.isSpeaking == true }
                runCatching { Log.d(TAG, "Opening on-demand Gemini Live connection (model=${resolved.liveModel}, offboarded=${resolved.offboarded})") }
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
            var endedGen: Long? = null
            var showLostToast = false
            var shouldStartMic = false
            var nextState: VoiceState? = null
            gate.runIfActive(generation) {
                when (state) {
                    ClientState.CONNECTED -> {
                        runCatching { Log.d(TAG, "Gemini Live connection ready") }
                        if (!userActivated) {
                            endedGen = endSessionLocked()
                            return@runIfActive
                        }
                        if (_voiceState.value == VoiceState.CONNECTING || wakeTriggeredConnecting) {
                            wakeTriggeredConnecting = false
                            val hadWakeUtterance = wakeEscalatedWithUtterance
                            wakeEscalatedWithUtterance = false
                            val now = clockMs()
                            activeLatencyTrace?.let { trace ->
                                if (trace.wsSetupMs == 0L && !trace.wsPrewarmHit) {
                                    trace.wsSetupMs = (now - trace.escalatedAtMs).coerceAtLeast(0L)
                                }
                            }
                            if (currentStateContext.isNotEmpty()) {
                                geminiClient?.updateStateContext(currentStateContext)
                            }
                            val prompt = pendingPrompt
                            val escalated = pendingEscalatedText
                            if (prompt != null) {
                                runCatching { Log.d(TAG, "Sending pending prompt (mic deferred): $prompt") }
                                nextState = VoiceState.PROCESSING
                                geminiClient?.sendTextPrompt(prompt, endTurnSignal = true)
                                pendingPrompt = null
                                watchdog.onPromptSent(now)
                            } else if (escalated != null) {
                                runCatching { Log.d(TAG, "Sending escalated text turn on connected WS (len=${escalated.length})") }
                                pendingEscalatedText = null
                                nextState = VoiceState.PROCESSING
                                // Send the escalated text turn FIRST, then immediately flush any
                                // post-escalation live mic audio (e.g. "no, stop!" barge-in spoken
                                // during WS handshake) so live speech is never dropped.
                                geminiClient?.let { client ->
                                    client.sendTextPrompt(escalated, endTurnSignal = true)
                                    drainPendingAudioLocked(client)
                                }
                                if (!isMicActive()) {
                                    shouldStartMic = true
                                }
                                watchdog.onPromptSent(now)
                            } else {
                                val flushedChunks = geminiClient?.let(::drainPendingAudioLocked) ?: 0
                                if (!isMicActive()) {
                                    shouldStartMic = true
                                }
                                if (hadWakeUtterance && flushedChunks > 0) {
                                    nextState = VoiceState.PROCESSING
                                    watchdog.onPromptSent(now)
                                } else {
                                    nextState = VoiceState.LISTENING
                                    watchdog.onListeningReady(now)
                                    if (midUtteranceTurnInFlight) {
                                        watchdog.onUserSpeechStart(now)
                                    }
                                }
                            }
                            startWatchdog(generation)
                        }
                    }
                    ClientState.DISCONNECTED, ClientState.ERROR -> {
                        runCatching { Log.d(TAG, "Gemini Live connection closed: $state") }
                        showLostToast = userActivated && state == ClientState.ERROR
                        endedGen = endSessionLocked()
                    }
                    ClientState.CONNECTING -> {}
                }
            }
            nextState?.let { next ->
                if (gate.isActive(generation) && userActivated) {
                    _voiceState.value = next
                }
            }
            endedGen?.let(::finishSessionEndedOutsideGate)
            if (shouldStartMic) startMicCapture(generation)
            if (showLostToast) {
                _toast.tryEmit("Voice connection lost — try again")
            }
        }

        override fun onServerResponse() {
            gate.runIfActive(generation) {
                if (userActivated) {
                    watchdog.onServerResponse(clockMs())
                }
            }
        }

        override fun onToolCallStart() {
            var emitProcessing = false
            gate.runIfActive(generation) {
                if (userActivated) {
                    postReplyAutoCloseJob?.cancel()
                    postReplyAutoCloseJob = null
                    player.setDucked(false)
                    speakingTurnEpoch.incrementAndGet()
                    midUtteranceTurnInFlight = false
                    isToolCallActive = true
                    emitProcessing = true
                    watchdog.onToolCallStart(clockMs())
                }
            }
            if (emitProcessing && gate.isActive(generation) && userActivated) {
                _midUtteranceTurnActive.value = false
                _toolCallActive.value = true
                _voiceState.value = VoiceState.PROCESSING
            }
        }

        override fun onToolCallEnd() {
            var emitToolEnd = false
            gate.runIfActive(generation) {
                if (userActivated) {
                    isToolCallActive = false
                    emitToolEnd = true
                    watchdog.onToolCallEnd(clockMs())
                }
            }
            if (emitToolEnd) {
                _toolCallActive.value = false
            }
        }

        override fun onUserSpeechStart() {
            gate.runIfActive(generation) {
                if (userActivated) {
                    postReplyAutoCloseJob?.cancel()
                    postReplyAutoCloseJob = null
                    if (_voiceState.value == VoiceState.LISTENING) {
                        watchdog.onUserSpeechStart(clockMs())
                    }
                }
            }
        }

        override fun onUserSpeechEnd() {
            var emitProcessing = false
            var clearMidTurn = false
            gate.runIfActive(generation) {
                if (userActivated) {
                    val now = clockMs()
                    if (midUtteranceTurnInFlight) {
                        midUtteranceTurnInFlight = false
                        clearMidTurn = true
                    }
                    activeLatencyTrace?.let { trace ->
                        if (trace.escalateMode == "dual_track_live_pcm" && !trace.loggedFirst) {
                            trace.escalatedAtMs = now
                        }
                    }
                    if (_voiceState.value == VoiceState.LISTENING) {
                        emitProcessing = true
                        watchdog.onUserSpeechEnd(now)
                    }
                }
            }
            if (clearMidTurn) {
                _midUtteranceTurnActive.value = false
            }
            if (emitProcessing && gate.isActive(generation) && userActivated) {
                _voiceState.value = VoiceState.PROCESSING
            }
        }

        override fun onUserTranscription(transcript: String) {
            workoutSessionNotes.recordUserNote(transcript)
        }

        override fun onAssistantTurnComplete(spokenText: String) {
            gate.runIfActive(generation) {
                if (userActivated) {
                    lastAssistantTurnAskedQuestion = didAssistantAskDirectQuestion(spokenText)
                }
            }
        }

        override fun onTurnCompleteWithoutSpeech() {
            var shouldStartMic = false
            var emitListening = false
            var clearMidTurn = false
            var endedGen: Long? = null
            gate.runIfActive(generation) {
                if (userActivated) {
                    val wasMidUtterance = midUtteranceTurnInFlight
                    if (wasMidUtterance) {
                        midUtteranceTurnInFlight = false
                        clearMidTurn = true
                    }
                    if (!isToolCallActive) {
                        if (!wasMidUtterance && lastSessionPlayedTts &&
                            _voiceState.value != VoiceState.SPEAKING &&
                            !player.isActivelyOutputtingAudio
                        ) {
                            // Unaddressed background speech occurred in the open post-reply window:
                            // treat as active background media and close the mic immediately.
                            activeSessionBackgroundMedia = true
                            runCatching { Log.i(TAG, "Unaddressed background speech after reply — auto-closing mic") }
                            endedGen = endSessionLocked()
                        } else if (_voiceState.value == VoiceState.PROCESSING) {
                            emitListening = true
                            watchdog.onSilentTurnIgnored(clockMs())
                            if (!isMicActive()) {
                                runCatching { Log.d(TAG, "Starting deferred mic capture after silent turn") }
                                shouldStartMic = true
                            }
                            startWatchdog(generation)
                        } else if (wasMidUtterance && _voiceState.value == VoiceState.LISTENING) {
                            // Mid-utterance Option C promotion stayed LISTENING with sawSpeechInTurn=true:
                            // reset watchdog turn speech flag so a silent ignored turn never fires a 10s TIMEOUT_TOAST.
                            watchdog.onSilentTurnIgnored(clockMs())
                            startWatchdog(generation)
                        }
                    }
                }
            }
            if (endedGen != null) {
                endedGen?.let(::finishSessionEndedOutsideGate)
                return
            }
            if (clearMidTurn) {
                _midUtteranceTurnActive.value = false
            }
            if (emitListening && gate.isActive(generation) && userActivated) {
                _voiceState.value = VoiceState.LISTENING
            }
            if (shouldStartMic) {
                deferredMicStarterForTest?.invoke() ?: startMicCapture(generation)
            }
        }

        override fun onCloseMicRequested() {
            runCatching { Log.i(TAG, "close_mic requested — ending active voice session cleanly") }
            var endedGen: Long? = null
            gate.runIfActive(generation) {
                if (_voiceState.value != VoiceState.IDLE || userActivated) {
                    endedGen = endSessionLocked()
                }
            }
            endedGen?.let(::finishSessionEndedOutsideGate)
        }

        override fun onAudioChunk(pcmBase64: String) {
            gate.runIfActive(generation) {
                if (userActivated && !localBargeInMutedTurn) {
                    lastSessionPlayedTts = true
                    watchdog.onSpeakingActivity(clockMs())
                    onEnqueuedAudioChunkForTest?.invoke(pcmBase64) ?: player.enqueue(pcmBase64)
                }
            }
        }

        override fun onSpeakingStart() {
            var emitSpeaking = false
            gate.runIfActive(generation) {
                if (userActivated) {
                    postReplyAutoCloseJob?.cancel()
                    postReplyAutoCloseJob = null
                    player.setDucked(false)
                    speakingTurnEpoch.incrementAndGet()
                    localBargeInMutedTurn = false
                    midUtteranceTurnInFlight = false
                    lastSessionPlayedTts = true
                    watchdog.onSpeakingActivity(clockMs())
                    emitSpeaking = true
                }
            }
            if (emitSpeaking && gate.isActive(generation) && userActivated) {
                _midUtteranceTurnActive.value = false
                _voiceState.value = VoiceState.SPEAKING
            }
        }

        override fun onSpeakingEnd() {
            var shouldStartMic = false
            var emitListening = false
            var endedGen: Long? = null
            var scheduledAutoClose = false
            gate.runIfActive(generation) {
                if (!userActivated) return@runIfActive
                player.setDucked(false)
                val wasMutedByLocalBargeIn = localBargeInMutedTurn
                localBargeInMutedTurn = false
                val endTurnEpoch = speakingTurnEpoch.incrementAndGet()
                midUtteranceTurnInFlight = false
                val now = clockMs()
                lastTreddyTurnMs = now
                val inActiveProcessingOrTool = isToolCallActive || _voiceState.value == VoiceState.PROCESSING
                if (!inActiveProcessingOrTool && (!wasMutedByLocalBargeIn || _voiceState.value == VoiceState.SPEAKING)) {
                    if (activeSessionBackgroundMedia && lastSessionPlayedTts && !lastAssistantTurnAskedQuestion) {
                        // Background video/podcast detected and Treddy did not ask a direct question:
                        // detach outbound mic immediately so console media cannot inject a follow-up,
                        // and close cleanly once speaker audio finishes draining (zero clipped tail).
                        audioCapture?.updateCallback(null)
                        micActive = false
                        if (!player.isActivelyOutputtingAudio) {
                            runCatching { Log.i(TAG, "Background media active — closing mic immediately after reply") }
                            endedGen = endSessionLocked()
                        } else {
                            runCatching { Log.i(TAG, "Background media active — closing mic as soon as reply audio finishes") }
                            scheduledAutoClose = true
                            postReplyAutoCloseJob?.cancel()
                            postReplyAutoCloseJob = vmScope.launch {
                                var waitedMs = 0L
                                while (player.isActivelyOutputtingAudio && waitedMs < 60_000L) {
                                    delay(40)
                                    waitedMs += 40
                                }
                                var deferredEndedGen: Long? = null
                                gate.runIfActive(generation) {
                                    if (userActivated &&
                                        speakingTurnEpoch.get() == endTurnEpoch &&
                                        !isToolCallActive &&
                                        _voiceState.value != VoiceState.PROCESSING
                                    ) {
                                        deferredEndedGen = endSessionLocked()
                                    }
                                }
                                deferredEndedGen?.let(::finishSessionEndedOutsideGate)
                            }
                        }
                    } else {
                        val silenceBudgetMs = if (activeSessionBackgroundMedia && lastAssistantTurnAskedQuestion) {
                            VoiceSessionWatchdog.BACKGROUND_MEDIA_QUESTION_SILENCE_TIMEOUT_MS
                        } else {
                            VoiceSessionWatchdog.POST_TURN_IDLE_SILENCE_TIMEOUT_MS
                        }
                        lastAssistantTurnAskedQuestion = false
                        emitListening = true
                        watchdog.onSpeakingEnded(now, postTurnSilenceTimeoutMs = silenceBudgetMs)
                        startWatchdog(generation)
                    }
                }
                // Start mic if not already running (deferred from text prompt), unless auto-closing.
                if (endedGen == null && !scheduledAutoClose && audioCapture?.let { !isMicActive() } == true) {
                    runCatching { Log.d(TAG, "Starting deferred mic capture after speaking") }
                    shouldStartMic = true
                }
            }
            if (endedGen != null) {
                endedGen?.let(::finishSessionEndedOutsideGate)
                return
            }
            if (scheduledAutoClose) {
                return
            }
            if (emitListening && gate.isActive(generation) && userActivated) {
                _midUtteranceTurnActive.value = false
                _voiceState.value = VoiceState.LISTENING
            }
            if (shouldStartMic) startMicCapture(generation)
        }

        override fun onInterrupted() {
            var emitListening = false
            gate.runIfActive(generation) {
                runCatching { Log.d(TAG, "onInterrupted — flushing player (barge-in)") }
                postReplyAutoCloseJob?.cancel()
                postReplyAutoCloseJob = null
                player.setDucked(false)
                val wasMutedByLocalBargeIn = localBargeInMutedTurn
                localBargeInMutedTurn = false
                speakingTurnEpoch.incrementAndGet()
                midUtteranceTurnInFlight = false
                player.flush()
                val preserveProcessing = isToolCallActive || (wasMutedByLocalBargeIn && _voiceState.value == VoiceState.PROCESSING)
                if (userActivated && !preserveProcessing) {
                    emitListening = true
                    watchdog.onListeningReady(clockMs())
                    startWatchdog(generation)
                }
            }
            if (emitListening && gate.isActive(generation) && userActivated) {
                _midUtteranceTurnActive.value = false
                _voiceState.value = VoiceState.LISTENING
            }
        }

        override fun onError(msg: String) {
            if (gate.isActive(generation)) runCatching { Log.e(TAG, "Gemini error: $msg") }
        }

        override fun onTextFallback(text: String, executedCalls: List<String>) {
            triggerTextFallback(
                generation = generation,
                text = text,
                executedCalls = executedCalls,
                originStopEpoch = stopFence.current(),
            )
        }
    }

    private fun triggerTextFallback(
        generation: Long,
        text: String,
        executedCalls: List<String>,
        originStopEpoch: Long,
    ) {
        if (!gate.isActive(generation) || !userActivated) return
        if (stopFence.isStale(originStopEpoch)) return
        onTextFallbackForTest?.let { hook ->
            hook(text, executedCalls)
            return
        }
        val fallbackStopGen = originStopEpoch
        runCatching {
            Log.d(TAG, "Text fallback triggered: $text")
            Log.d(TAG, "Already executed by Live: $executedCalls")
        }
        fallbackJob?.cancel()
        fallbackJob = vmScope.launch {
            if (!gate.isActive(generation) || stopFence.isStale(fallbackStopGen)) return@launch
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
                    var generateWorkoutFailed = false
                    for (call in extracted) {
                        if (!gate.isActive(generation)) return@launch
                        if (call.name != "stop_treadmill" && call.name != "close_mic" && stopFence.isStale(fallbackStopGen)) {
                            Log.w(TAG, "Refusing stale fallback tool ${call.name} after Stop")
                            continue
                        }
                        if (call.name == "start_workout" && generateWorkoutFailed) {
                            Log.w(TAG, "Refusing fallback start_workout after generate_workout failure")
                            continue
                        }
                        val res = directExecutor.execute(call.name, call.args) {
                            stopFence.isStale(fallbackStopGen)
                        }
                        if (call.name == "generate_workout") {
                            val trimmed = res.trim()
                            generateWorkoutFailed = trimmed.isEmpty() ||
                                trimmed.startsWith("Error", ignoreCase = true) ||
                                trimmed.startsWith("Failed", ignoreCase = true) ||
                                trimmed.startsWith("Refused", ignoreCase = true) ||
                                trimmed.startsWith("Missing", ignoreCase = true) ||
                                trimmed.startsWith("Workout generator", ignoreCase = true) ||
                                trimmed.startsWith("Unsupported", ignoreCase = true)
                        }
                        Log.d(TAG, "Direct fallback executed: ${call.name} -> $res")
                    }
                    return@launch
                }
                if (stopFence.isStale(fallbackStopGen)) return@launch
                Log.d(TAG, "Extracting intent via server...")
                val result = api.extractIntent(
                    ExtractIntentRequest(text, executedCalls)
                )
                if (!gate.isActive(generation)) return@launch
                Log.d(TAG, "Fallback result: actions=${result.actions}, text=${result.text}")
                if (result.actions.isNotEmpty()) {
                    Log.d(TAG, "Fallback executed: ${result.actions.map { "${it.name} -> ${it.result}" }}")
                    if (result.actions.any { it.name == "close_mic" }) {
                        dismissVoiceSession()
                    }
                }
            } catch (e: Exception) {
                if (e is kotlinx.coroutines.CancellationException) throw e
                Log.e(TAG, "Intent extraction failed", e)
            }
        }
    }

    private fun drainPendingAudioLocked(client: GeminiLiveClient): Int {
        val buffered = pendingAudioBuffer.drainAll()
        if (buffered.isEmpty()) return 0
        runCatching { Log.d(TAG, "Flushing ${buffered.size} buffered PCM chunks to Gemini Live") }
        var sent = 0
        for (chunk in buffered) {
            if (!client.isConnected) break
            client.sendAudio(chunk)
            sent++
        }
        return sent
    }

    private fun startWatchdog(generation: Long) {
        if (disableWatchdogForTest) return
        watchdogJob?.cancel()
        watchdogJob = vmScope.launch {
            while (gate.isActive(generation) && userActivated) {
                delay(WATCHDOG_POLL_MS)
                var triggeredAction = WatchdogAction.NONE
                var endedGen: Long? = null
                gate.runIfActive(generation) {
                    if (!userActivated) return@runIfActive
                    val state = _voiceState.value
                    if (state == VoiceState.IDLE) return@runIfActive
                    val capture = audioCapture
                    triggeredAction = watchdog.evaluate(
                        nowMs = clockMs(),
                        isConnecting = state == VoiceState.CONNECTING,
                        isSpeakingOut = state == VoiceState.SPEAKING || isGeminiAudioPlaying,
                        micSpeaking = capture?.isSpeaking ?: false,
                        micLastSpeechMs = capture?.lastSpeechMs ?: 0L,
                        micSilenceStartMs = capture?.silenceStartMs ?: 0L,
                    )
                    if (triggeredAction != WatchdogAction.NONE) {
                        Log.w(TAG, "Voice watchdog triggered: $triggeredAction (state=$state)")
                        endedGen = endSessionLocked()
                    }
                }
                endedGen?.let(::finishSessionEndedOutsideGate)
                if (triggeredAction == WatchdogAction.TIMEOUT_TOAST) {
                    _toast.tryEmit("Voice timed out — try again")
                    return@launch
                } else if (triggeredAction == WatchdogAction.AUTO_SLEEP) {
                    return@launch
                }
            }
        }
    }

    private fun startTokenRefresh() {
        tokenRefreshJob?.cancel()
        tokenRefreshJob = vmScope.launch {
            while (true) {
                delay(TOKEN_REFRESH_MS)
                if (!userActivated) return@launch
                Log.d(TAG, "Token refresh during active voice session: fetching new config")
                // connectBackground owns token acquisition so an unused token is
                // never cached or consumed by a superseded connection attempt.
                connectBackground()
            }
        }
    }

    // ── Voice toggle (on-demand session lifecycle) ─────────────────────

    fun setVoiceInputEnabled(enabled: Boolean) {
        if (!gate.setEnabled(enabled)) return
        if (!enabled) {
            cancelPrewarm()
            tokenRefreshJob?.cancel()
            reconnectJob?.cancel()
            connectJob?.cancel()
            fallbackJob?.cancel()
            watchdogJob?.cancel()
            postWakeListening = false
            userActivated = false
            pendingPrompt = null
            teardownConnection()
        }
    }

    /** Send a text command to Gemini for testing (no mic needed; connects on demand). */
    fun sendTestCommand(text: String) {
        if (!voiceInputEnabled) return
        if (!gate.isActive(activeSessionGeneration)) {
            activeSessionGeneration = gate.beginSession()
        }
        val generation = activeSessionGeneration
        var needConnect = false
        var nextState: VoiceState? = null
        gate.runIfActive(generation) {
            postWakeListening = false
            activeSessionBackgroundMedia = backgroundMediaDetector.isBackgroundMediaPlaying(clockMs())
            lastAssistantTurnAskedQuestion = false
            userActivated = true
            if (geminiClient?.isConnected == true) {
                runCatching { Log.d(TAG, "Sending test command: $text") }
                nextState = VoiceState.PROCESSING
                if (currentStateContext.isNotEmpty()) {
                    geminiClient?.updateStateContext(currentStateContext)
                }
                geminiClient?.sendTextPrompt(text)
                watchdog.onPromptSent(clockMs())
                startWatchdog(generation)
            } else {
                runCatching { Log.d(TAG, "Not connected, connecting on demand then sending: $text") }
                pendingPrompt = text
                pendingAudioBuffer.clear()
                nextState = VoiceState.CONNECTING
                needConnect = true
            }
        }
        nextState?.let { next ->
            if (gate.isActive(generation) && userActivated) {
                _voiceState.value = next
            }
        }
        if (needConnect) connectBackground()
    }

    private enum class ToggleFollowUp { NONE, EXIT_POST_WAKE, STOP_MIC, CONNECT_AND_START_MIC, CONNECT_PROMPT_ONLY, START_HOT_MIC, EMIT_PROCESSING }

    /**
     * Toggle voice session. Connects a fresh Gemini Live WebSocket on demand
     * and buffers mic audio until setupComplete; closes cleanly on stop.
     */
    fun toggle(prompt: String? = null) {
        if (!voiceInputEnabled) return
        if (!gate.isActive(activeSessionGeneration)) {
            activeSessionGeneration = gate.beginSession()
        }
        val generation = activeSessionGeneration
        var followUp = ToggleFollowUp.NONE
        gate.runIfActive(generation) {
            followUp = toggleActive(prompt, generation)
        }
        executeToggleFollowUp(followUp, generation)
    }

    private fun toggleActive(prompt: String?, generation: Long): ToggleFollowUp {
        return when (_voiceState.value) {
            VoiceState.IDLE -> {
                postWakeListening = false
                activeSessionBackgroundMedia = backgroundMediaDetector.isBackgroundMediaPlaying(clockMs())
                lastAssistantTurnAskedQuestion = false
                userActivated = true
                pendingPrompt = prompt
                pendingAudioBuffer.clear()
                if (geminiClient?.isConnected == true) {
                    val now = clockMs()
                    if (currentStateContext.isNotEmpty()) {
                        geminiClient?.updateStateContext(currentStateContext)
                    }
                    if (prompt != null) {
                        geminiClient?.sendTextPrompt(prompt)
                        pendingPrompt = null
                        watchdog.onPromptSent(now)
                        startWatchdog(generation)
                        ToggleFollowUp.EMIT_PROCESSING
                    } else {
                        watchdog.onListeningReady(now)
                        startWatchdog(generation)
                        ToggleFollowUp.START_HOT_MIC
                    }
                } else {
                    if (prompt == null) ToggleFollowUp.CONNECT_AND_START_MIC
                    else ToggleFollowUp.CONNECT_PROMPT_ONLY
                }
            }
            VoiceState.LISTENING -> {
                if (postWakeListening && !userActivated) {
                    // Tapping the orb during System 1's local post-wake window cancels immediately.
                    postWakeListening = false
                    ToggleFollowUp.EXIT_POST_WAKE
                } else {
                    endSessionLocked()
                    ToggleFollowUp.STOP_MIC
                }
            }
            VoiceState.CONNECTING,
            VoiceState.PROCESSING,
            VoiceState.SPEAKING -> {
                // Tap during CONNECTING / PROCESSING / SPEAKING deactivates cleanly
                // and closes the WebSocket so no zombie session idles in the background.
                endSessionLocked()
                ToggleFollowUp.STOP_MIC
            }
        }
    }

    private fun executeToggleFollowUp(followUp: ToggleFollowUp, generation: Long) {
        when (followUp) {
            ToggleFollowUp.NONE -> {}
            ToggleFollowUp.EMIT_PROCESSING -> {
                if (gate.isActive(generation) && userActivated) {
                    _voiceState.value = VoiceState.PROCESSING
                }
            }
            ToggleFollowUp.EXIT_POST_WAKE -> {
                cancelPrewarm()
                if (!userActivated && !postWakeListening && _voiceState.value == VoiceState.LISTENING) {
                    _voiceState.value = VoiceState.IDLE
                }
            }
            ToggleFollowUp.STOP_MIC -> finishSessionEndedOutsideGate(activeSessionGeneration)
            ToggleFollowUp.START_HOT_MIC -> {
                if (gate.isActive(generation) && userActivated) {
                    _voiceState.value = VoiceState.LISTENING
                }
                startMicCapture(generation)
            }
            ToggleFollowUp.CONNECT_PROMPT_ONLY -> connectBackground()
            ToggleFollowUp.CONNECT_AND_START_MIC -> {
                connectBackground()
                startMicCapture(activeSessionGeneration)
            }
        }
    }

    /** Returns true if the most recently ended voice session played TTS audio through AudioPlayer. */
    fun consumeLastSessionPlayedTts(): Boolean = lastSessionPlayedTts

    /**
     * Attaches the native ONNX wake-word raw PCM tap to the single shared [AudioCapture]
     * (VOICE_COMMUNICATION + AcousticEchoCanceler) while [VoiceState.IDLE].
     */
    fun attachWakeWordTap(
        onDeadAudioCapture: (() -> Unit)? = null,
        onRawPcm: (ByteArray, Int) -> Unit,
    ): Boolean {
        if (!voiceInputEnabled || userActivated || _voiceState.value != VoiceState.IDLE) return false
        return synchronized(audioLock) {
            if (!voiceInputEnabled || userActivated || _voiceState.value != VoiceState.IDLE) {
                return@synchronized false
            }
            if (audioCapture == null) {
                audioCapture = createAudioCaptureLocked()
            }
            val capture = audioCapture ?: return@synchronized false
            capture.onCaptureError = {
                wakeWordTapActive = false
                micActive = false
                onDeadAudioCapture?.invoke()
            }
            capture.updateCallback(null)
            capture.setRawPcmCallback(onRawPcm)
            val started = capture.isCapturing || capture.start()
            wakeWordTapActive = started
            started
        }
    }

    /**
     * Detaches the wake-word raw PCM tap from the shared [AudioCapture]. When [VoiceState.IDLE],
     * stops (or fully releases when [releaseIfIdle] is true, e.g. onPause / OFF / voice disabled)
     * so zero microphone handle stays open in the background.
     */
    fun detachWakeWordTap(releaseIfIdle: Boolean = false) {
        synchronized(audioLock) {
            if (!liveFastCommandTapActive) {
                audioCapture?.setRawPcmCallback(null)
            }
            wakeWordTapActive = false
            if (!userActivated && _voiceState.value == VoiceState.IDLE) {
                if (releaseIfIdle) {
                    audioCapture?.release()
                    audioCapture = null
                    micActive = false
                } else {
                    audioCapture?.updateCallback(null)
                    audioCapture?.stop()
                    micActive = false
                }
            }
        }
    }

    /**
     * Attaches a parallel raw PCM tap for fast local System 1 safety & control commands while
     * Gemini Live is actively listening/processing (speaker silent), without interrupting
     * Gemini's ongoing [AudioCapture] base64 audio stream.
     */
    fun attachLiveFastCommandTap(onRawPcm: (ByteArray, Int) -> Unit): Boolean {
        if (!voiceInputEnabled || !isLiveListeningForFastCommands) return false
        return synchronized(audioLock) {
            if (!voiceInputEnabled || !isLiveListeningForFastCommands) return@synchronized false
            val capture = audioCapture ?: return@synchronized false
            if (!capture.isCapturing) return@synchronized false
            liveFastCommandTapCallback = onRawPcm
            liveFastCommandTapActive = true
            capture.setRawPcmCallback(onRawPcm)
            true
        }
    }

    /** Detaches the active-Live fast-command raw PCM tap without stopping Gemini mic capture. */
    fun detachLiveFastCommandTap() {
        synchronized(audioLock) {
            if (liveFastCommandTapActive || liveFastCommandTapCallback != null) {
                liveFastCommandTapActive = false
                liveFastCommandTapCallback = null
                if (!wakeWordTapActive) {
                    audioCapture?.setRawPcmCallback(null)
                }
            }
        }
    }

    /**
     * Zero-handoff wake-word activation on the single shared [AudioCapture].
     *
     * Never stops or reopens [android.media.AudioRecord]: atomically detaches the wake-word tap,
     * drains same-breath trailing pre-roll via [drainPreRollBase64] into [PendingAudioBuffer]
     * between consecutive audio chunks (zero lost or duplicated 128 ms chunks), resets speech
     * tracking, opens the fresh on-demand Gemini Live WebSocket using cached static config,
     * and attaches the Gemini audio sink on the live stream.
     */
    /**
     * Atomically hands off from IDLE or local post-wake LISTENING into an active Gemini Live
     * wake session inside [gate]. Extracted so JVM tests can verify the exact handoff invariant.
     */
    internal fun claimWakeActivationLocked(initialStopGeneration: Long?, midUtterance: Boolean = false): Boolean {
        if (userActivated) return false
        if (_voiceState.value != VoiceState.IDLE && !postWakeListening) return false
        // Keep submitPostWakePcm16 accepting chunks across the microsecond window between
        // clearing postWakeListening and detaching onRawPcmChunk in handoffRawTapToGemini,
        // so zero 128 ms frames can drop during live-PCM prewarm promotion.
        val wasPostWake = postWakeListening
        if (wasPostWake) {
            synchronized(prewarmLock) {
                promotingLivePcmPrewarm = true
            }
        } else {
            activeSessionBackgroundMedia = backgroundMediaDetector.isBackgroundMediaPlaying(clockMs())
        }
        lastAssistantTurnAskedQuestion = false
        postWakeListening = false
        midUtteranceTurnInFlight = midUtterance
        userActivated = true
        lastSessionPlayedTts = false
        localBargeInMutedTurn = false
        speakingTurnEpoch.incrementAndGet()
        wakeTriggeredConnecting = true
        pendingInitialStopEpoch = initialStopGeneration
        pendingPrompt = null
        pendingAudioBuffer.clear()
        keepRunningMicForNextConnect = true
        return true
    }

    fun activateAfterWakeWord(drainPreRollBase64: () -> List<String> = { emptyList() }, initialStopGeneration: Long? = null, escalatedText: String? = null, vadEndMs: Long = 0L, midUtterance: Boolean = false) {
        if (!escalatedText.isNullOrBlank()) {
            workoutSessionNotes.recordUserNote(escalatedText)
        }
        if (!voiceInputEnabled) return
        val rawCleanText = if (midUtterance) null else escalatedText?.trim()?.takeIf { it.isNotEmpty() }
        if (!gate.isActive(activeSessionGeneration)) {
            activeSessionGeneration = gate.beginSession()
        }
        val generation = activeSessionGeneration
        var shouldActivate = false
        gate.runIfActive(generation) {
            shouldActivate = claimWakeActivationLocked(initialStopGeneration, midUtterance = midUtterance)
        }
        if (!shouldActivate) return
        // Emit midUtteranceTurnActive strictly outside gate's monitor to prevent Main.immediate AB/BA deadlock.
        _midUtteranceTurnActive.value = midUtterance

        val escalatedAtMs = clockMs()
        val promoted = takePrewarmSlot()
        // Cold-connect odd -teen duration guard: when falling back to cold connect (promoted == null),
        // force PCM replay instead of local STT fast-text if transcript has ambiguous odd -teen duration.
        // Mid-utterance dual-track escalations always keep cleanText == null (never fast-text or speculative gen).
        val cleanText = if (midUtterance) {
            null
        } else if (promoted == null && rawCleanText != null &&
            System1UtteranceEngine.hasAmbiguousOddTeenDuration(rawCleanText)
        ) {
            null
        } else {
            rawCleanText
        }

        // Launch parallel speculative workout generation ONLY when offboarded direct workout
        // generation is active (never waste a direct Gemini REST call when talking to a Pi server
        // that executes /api/tool server-side). Local steady-state requests bypass REST in < 1 ms.
        val canSpeculateDirect = (promoted?.resolved?.offboarded == true) ||
            (cachedReusableConfig?.takeIf(::isReusableVoiceConfig)?.coachOffboarded == true)
        if (canSpeculateDirect && cleanText != null && SpeculativeWorkoutCache.isSpeculativeWorkoutCandidate(cleanText)) {
            val directClient = geminiDirectClient
            val prefStore = prefs
            if (directClient != null && prefStore != null) {
                val launchStopEpoch = initialStopGeneration ?: stopFence.current()
                speculativeWorkoutCache.launch(
                    scope = vmScope,
                    transcript = cleanText,
                    stopEpoch = launchStopEpoch,
                ) { desc ->
                    val localKey = prefStore.geminiApiKey.first().trim()
                    if (!com.precor.treadmill.data.preferences.isValidApiKeyFormat(localKey) ||
                        localKey.startsWith("auth_tokens/")
                    ) {
                        throw IllegalStateException("Local direct Gemini key unavailable for speculative pre-gen")
                    }
                    val chatModel = prefStore.geminiChatModel.first().trim().ifEmpty { GeminiDefaults.CHAT_MODEL }
                    directClient.generateWorkout(localKey, chatModel, desc)
                }
            }
        }

        var promotedReady = false
        var usedLivePcmPrewarm = false
        var fallbackToColdConnect = false
        var effectiveCleanText = cleanText
        var promotedLiveCallbacks: GeminiLiveCallbacks? = null
        var deferredPromotedState: VoiceState? = null
        var sessionGeneration: Long = activeSessionGeneration
        activeLatencyTrace = TurnLatencyTrace(
            vadEndMs = vadEndMs,
            wsPrewarmHit = false,
            escalateMode = if (effectiveCleanText != null) "text" else "pcm",
            escalatedAtMs = escalatedAtMs,
            wsSetupMs = 0L,
        )

        if (promoted != null) {
            // Promote the prewarmed WebSocket into the active session with ZERO reconnect!
            val promotedGen = gate.beginSession()
            activeSessionGeneration = promotedGen
            sessionGeneration = promotedGen
            val liveCallbacks = backgroundCallbacks(promoted.player, promotedGen)
            promotedLiveCallbacks = liveCallbacks
            var emitState: VoiceState? = null
            gate.runIfActive(promotedGen) {
                keepRunningMicForNextConnect = false
                geminiClient?.disconnect()
                geminiClient = promoted.client
                resolvedConfig = promoted.resolved
                activeDirectExecutor = promoted.directExecutor
                promoted.bridgeGeneration = promotedGen
                promoted.client.setFirstTurnOriginStopEpoch(initialStopGeneration)
                promoted.client.speechEndTimestampProvider = { audioCapture?.silenceStartMs ?: 0L }
                promoted.client.onFirstResponseLatency = ::recordFirstResponseLatency
                // Atomically mark promoted + replaying under leaf prewarmLock so buffered
                // pre-promotion callbacks preserve strict FIFO ordering with live incoming events.
                val (observedState, observedFailed, observedLivePcm) = synchronized(prewarmLock) {
                    val failedOrClosed = promoted.failed || promoted.cancelled ||
                        promoted.state == ClientState.ERROR || promoted.state == ClientState.DISCONNECTED
                    val readyNow = !failedOrClosed &&
                        (promoted.state == ClientState.CONNECTED || promoted.client.isConnected)
                    val liveAudio = readyNow && (promoted.streamedLiveAudio || prewarmUtteranceBuffer.size() > 0)
                    if (!failedOrClosed) {
                        promoted.promotedDelegate = liveCallbacks
                        promoted.promoted = true
                        promoted.replaying = true
                        if (liveAudio) {
                            promoted.streamedLiveAudio = true
                            promotingLivePcmPrewarm = true
                        } else {
                            promotingLivePcmPrewarm = false
                            prewarmUtteranceBuffer.clear()
                            prewarmAudioFilter.reset()
                        }
                    } else {
                        promoted.cancelled = true
                        promoted.bufferedCallbacks.clear()
                        promotingLivePcmPrewarm = false
                        prewarmUtteranceBuffer.clear()
                        prewarmAudioFilter.reset()
                    }
                    Triple(promoted.state, failedOrClosed, liveAudio)
                }
                if (observedFailed) {
                    geminiClient = null
                    fallbackToColdConnect = true
                    effectiveCleanText = effectiveCleanText?.takeUnless {
                        System1UtteranceEngine.hasAmbiguousOddTeenDuration(it)
                    }
                    activeLatencyTrace = activeLatencyTrace?.copy(
                        escalateMode = if (effectiveCleanText != null) "text" else "pcm",
                    )
                    pendingInitialStopEpoch = initialStopGeneration
                    pendingEscalatedText = effectiveCleanText
                    keepRunningMicForNextConnect = true
                    return@runIfActive
                }
                pendingInitialStopEpoch = null
                val now = clockMs()
                val isReadyNow = observedState == ClientState.CONNECTED || promoted.client.isConnected
                if (isReadyNow) {
                    promotedReady = true
                    usedLivePcmPrewarm = observedLivePcm
                    wakeTriggeredConnecting = false
                    pendingEscalatedText = null
                    promoted.client.speechEndTimestampProvider = { audioCapture?.silenceStartMs ?: 0L }
                    if (currentStateContext.isNotEmpty() && currentStateContext != promoted.initialStateContext) {
                        promoted.client.updateStateContext(currentStateContext)
                    }
                    if (usedLivePcmPrewarm) {
                        // Real-time PCM was already streamed into PrewarmSlot: skip sendTextPrompt
                        // and skip re-sending utteranceChunks (zero duplicate send!).
                        if (midUtterance) {
                            promoted.client.notifyUserSpeechObserved()
                            activeLatencyTrace = activeLatencyTrace?.copy(
                                wsPrewarmHit = true,
                                escalateMode = "dual_track_live_pcm",
                            )
                            emitState = VoiceState.LISTENING
                            watchdog.onListeningReady(now)
                            watchdog.onUserSpeechStart(now)
                        } else {
                            activeLatencyTrace = activeLatencyTrace?.copy(
                                wsPrewarmHit = true,
                                escalateMode = "live_pcm",
                            )
                            emitState = VoiceState.PROCESSING
                            watchdog.onPromptSent(now)
                        }
                    } else if (effectiveCleanText != null) {
                        activeLatencyTrace = activeLatencyTrace?.copy(wsPrewarmHit = true)
                        emitState = VoiceState.PROCESSING
                        promoted.client.sendTextPrompt(effectiveCleanText!!, endTurnSignal = true)
                        watchdog.onPromptSent(now)
                    } else {
                        activeLatencyTrace = activeLatencyTrace?.copy(wsPrewarmHit = true)
                        emitState = VoiceState.LISTENING
                        watchdog.onListeningReady(now)
                        if (midUtterance) {
                            promoted.client.notifyUserSpeechObserved()
                            watchdog.onUserSpeechStart(now)
                        }
                    }
                } else {
                    pendingEscalatedText = effectiveCleanText
                    wakeEscalatedWithUtterance = effectiveCleanText != null
                    emitState = VoiceState.CONNECTING
                    watchdog.onConnecting(now)
                }
                startWatchdog(promotedGen)
            }
            if (fallbackToColdConnect) {
                promoted.promotionGeneration.complete(0L)
                promoted.client.disconnect()
                connectBackground()
                sessionGeneration = activeSessionGeneration
            } else {
                // Defer emitting _voiceState until AFTER handoffRawTapToGemini completes so
                // MainActivity's Main.immediate collector cannot tear down the raw tap or
                // schedule liveFastCommandTap before handoffRawTapToGemini installs geminiCallback.
                deferredPromotedState = emitState
                if (usedLivePcmPrewarm) {
                    val modeLabel = if (midUtterance) "dual_track_live_pcm" else "live_pcm"
                    runCatching { Log.i(TAG, "Promoted prewarmed System 2 WS (escalate_mode=$modeLabel, ws_prewarm_hit=true)") }
                    flushPrewarmAudioBuffer(promoted, allowPromoted = true)
                }
            }
        } else {
            synchronized(prewarmLock) {
                promotingLivePcmPrewarm = false
                prewarmUtteranceBuffer.clear()
                prewarmAudioFilter.reset()
            }
            gate.runIfActive(activeSessionGeneration) {
                pendingEscalatedText = effectiveCleanText
            }
            connectBackground()
            sessionGeneration = activeSessionGeneration
        }

        val isCompletedUtteranceEscalation = !midUtterance && (effectiveCleanText != null || vadEndMs > 0L)
        var needStartMic = false
        var drainedUtteranceAudio = false
        synchronized(audioLock) {
            wakeWordTapActive = false
            val capture = audioCapture
            if (capture != null && capture.isCapturing && userActivated) {
                capture.handoffRawTapToGemini(
                    onAtomicBoundary = {
                        if (usedLivePcmPrewarm) {
                            // Live PCM already streamed into PrewarmSlot: skip drainPreRollBase64()
                            // and flush only any remaining unsent prewarmUtteranceBuffer chunks.
                            val remaining = synchronized(prewarmLock) {
                                promotingLivePcmPrewarm = false
                                prewarmAudioFilter.reset()
                                prewarmUtteranceBuffer.drainAll()
                            }
                            for (chunk in remaining) {
                                pendingAudioBuffer.enqueue(chunk)
                            }
                        } else {
                            // In fast-text mode, callers return ONLY trailing audio spoken after VAD
                            // endpoint (not utteranceChunks), so enqueue it to flush after sendTextPrompt().
                            val chunks = drainPreRollBase64()
                            if (chunks.isNotEmpty()) drainedUtteranceAudio = true
                            for (chunk in chunks) {
                                pendingAudioBuffer.enqueue(chunk)
                            }
                        }
                    },
                    geminiCallback = { pcmBase64 ->
                        gate.runIfActive(sessionGeneration) {
                            if (pendingEscalatedText != null) {
                                // Buffer post-escalation live speech (e.g. "no, stop!") to flush
                                // immediately after sendTextPrompt() on CONNECTED.
                                pendingAudioBuffer.enqueue(pcmBase64)
                                return@runIfActive
                            }
                            geminiClient?.takeIf { it.isConnected }?.let { client ->
                                drainPendingAudioLocked(client)
                                client.sendAudio(pcmBase64)
                            } ?: pendingAudioBuffer.enqueue(pcmBase64)
                        }
                    },
                )
                micActive = true
            } else {
                capture?.setRawPcmCallback(null)
                if (usedLivePcmPrewarm) {
                    val remaining = synchronized(prewarmLock) {
                        promotingLivePcmPrewarm = false
                        prewarmAudioFilter.reset()
                        prewarmUtteranceBuffer.drainAll()
                    }
                    for (chunk in remaining) {
                        pendingAudioBuffer.enqueue(chunk)
                    }
                } else {
                    val chunks = drainPreRollBase64()
                    if (chunks.isNotEmpty()) drainedUtteranceAudio = true
                    for (chunk in chunks) {
                        pendingAudioBuffer.enqueue(chunk)
                    }
                }
                needStartMic = true
            }
        }
        // Only treat PCM escalation as a completed utterance (PROCESSING + watchdog.onPromptSent)
        // when System 1 actually endpointed a post-wake utterance (cleanText != null || vadEndMs > 0),
        // NEVER on bare wake pre-roll handoff where the user has not finished speaking yet.
        if (effectiveCleanText != null || (isCompletedUtteranceEscalation && drainedUtteranceAudio)) {
            wakeEscalatedWithUtterance = true
        }
        // Emit promoted _voiceState strictly AFTER handoffRawTapToGemini completed so MainActivity
        // never tears down the raw tap or attaches liveFastCommandTap prematurely.
        deferredPromotedState?.let { next ->
            if (gate.isActive(sessionGeneration) && userActivated &&
                (next != VoiceState.CONNECTING || wakeTriggeredConnecting)
            ) {
                _voiceState.value = next
            }
        }
        if (promotedReady) {
            var emitPromotedProcessing = false
            gate.runIfActive(sessionGeneration) {
                val flushed = geminiClient?.takeIf { it.isConnected }?.let(::drainPendingAudioLocked) ?: 0
                if (!usedLivePcmPrewarm && effectiveCleanText == null && isCompletedUtteranceEscalation &&
                    flushed > 0 && _voiceState.value == VoiceState.LISTENING
                ) {
                    emitPromotedProcessing = true
                    watchdog.onPromptSent(clockMs())
                }
            }
            if (emitPromotedProcessing && gate.isActive(sessionGeneration) && userActivated) {
                _voiceState.value = VoiceState.PROCESSING
            }
        }
        if (!gate.isActive(sessionGeneration)) {
            if (promoted != null && !fallbackToColdConnect) {
                synchronized(prewarmLock) {
                    promoted.cancelled = true
                    promoted.bufferedCallbacks.clear()
                    promoted.replaying = false
                }
                promoted.promotionGeneration.complete(0L)
            }
            stopMicCapture()
            return
        }
        if (needStartMic) {
            startMicCapture(sessionGeneration)
        }
        if (promoted != null && !fallbackToColdConnect && promotedLiveCallbacks != null) {
            // 1. If a pre-promotion stop_treadmill / pause_program already arrived while sandboxed,
            //    trip StopFence BEFORE replay so stale buffered TextFallback is dropped cleanly
            //    while close_mic/tools remain gated during replay.
            if (promoted.client.consumeDeferredPrePromotionStopBeforeReplay()) {
                speculativeWorkoutCache.cancelAll()
                stopFence.trip()
            }
            // 2. Replay queued pre-promotion callbacks FIFO strictly outside gate/prewarmLock.
            replayBufferedPrewarmCallbacks(promoted, promotedLiveCallbacks, sessionGeneration)
            // 3. Atomically mark promoted for tool/StopFence execution and consume any stop that
            //    arrived during replay BEFORE completing promotionGeneration so earlier motion calls
            //    cannot race ahead of stop.
            if (promoted.client.markPromotedAndConsumeDeferredStop()) {
                speculativeWorkoutCache.cancelAll()
                stopFence.trip()
            }
            promoted.promotionGeneration.complete(sessionGeneration)
            if (usedLivePcmPrewarm && promoted.firstResponseSendToFirstMs >= 0L) {
                recordFirstResponseLatency(promoted.firstResponseSendToFirstMs)
            }
        }
    }

    /** Cancels an in-flight wake-word session if the activity pauses before Gemini finishes connecting. */
    fun cancelPendingWakeHandoff() {
        var endedGen: Long? = null
        gate.runIfActive(activeSessionGeneration) {
            if (wakeTriggeredConnecting && _voiceState.value == VoiceState.CONNECTING) {
                endedGen = endSessionLocked()
            }
        }
        endedGen?.let(::finishSessionEndedOutsideGate)
    }

    /**
     * Tears down any active Live voice session (`CONNECTING`, `LISTENING`, or `SPEAKING`) or
     * local post-wake listening window when the Activity leaves the foreground so zero live mic
     * stream or lit orb state survives backgrounding.
     */
    fun onActivityPaused() {
        cancelPrewarm()
        var exitedPostWake = false
        var endedGen: Long? = null
        gate.runIfActive(activeSessionGeneration) {
            if (postWakeListening && !userActivated) {
                postWakeListening = false
                exitedPostWake = true
            } else if (_voiceState.value != VoiceState.IDLE || userActivated) {
                endedGen = endSessionLocked()
            }
        }
        if (!exitedPostWake && endedGen == null && postWakeListening && !userActivated) {
            postWakeListening = false
            exitedPostWake = true
        }
        if (exitedPostWake && !userActivated && !postWakeListening && _voiceState.value == VoiceState.LISTENING) {
            _voiceState.value = VoiceState.IDLE
        }
        endedGen?.let(::finishSessionEndedOutsideGate)
    }

    fun interrupt() {
        val generation = activeSessionGeneration
        var interrupted = false
        gate.runIfActive(generation) {
            runCatching { Log.d(TAG, "interrupt() called — flushing player") }
            audioPlayer?.flush()
            watchdog.onListeningReady(clockMs())
            startWatchdog(generation)
            interrupted = true
        }
        if (interrupted && gate.isActive(generation) && userActivated) {
            _voiceState.value = VoiceState.LISTENING
        }
    }

    /**
     * Non-destructively ducks or restores Treddy's local speaker gain when on-device neural VAD
     * senses tentative user speech during playback, keeping incoming audio chunks intact so brief
     * echoes/coughs restore smoothly to 100% while genuine interruptions are confirmed and flushed
     * by server `onInterrupted()` (~100-200 ms later).
     */
    internal fun onLocalPlaybackDuckChanged(
        turnEpoch: Long = speakingTurnEpoch.get(),
        ducked: Boolean,
    ) {
        val generation = activeSessionGeneration
        gate.runIfActive(generation) {
            if (!userActivated) return@runIfActive
            if (turnEpoch != speakingTurnEpoch.get()) return@runIfActive
            if (ducked) {
                val speakingNow = _voiceState.value == VoiceState.SPEAKING || audioPlayer?.isActivelyOutputtingAudio == true
                if (!speakingNow) return@runIfActive
                audioPlayer?.setDucked(true)
                geminiClient?.notifyUserSpeechObserved()
                runCatching { Log.i(TAG, "Local barge-in ducking AudioPlayer volume (16%)") }
            } else {
                audioPlayer?.setDucked(false)
                runCatching { Log.i(TAG, "Restoring AudioPlayer volume (100%)") }
            }
        }
    }

    /**
     * Immediately silences Treddy's local speaker output when on-device neural VAD confirms
     * sustained user barge-in speech (~1.0s fallback if server `interrupted` is delayed), muting
     * remaining in-flight audio packets until `interrupted`, `turnComplete`, `toolCall`, or the
     * next turn's `onSpeakingStart`.
     */
    internal fun onLocalUserBargeIn(turnEpoch: Long = speakingTurnEpoch.get()) {
        val generation = activeSessionGeneration
        var emitListening = false
        gate.runIfActive(generation) {
            if (!userActivated) return@runIfActive
            if (turnEpoch != speakingTurnEpoch.get()) return@runIfActive
            val speakingNow = _voiceState.value == VoiceState.SPEAKING || audioPlayer?.isActivelyOutputtingAudio == true
            if (!speakingNow) return@runIfActive
            localBargeInMutedTurn = true
            midUtteranceTurnInFlight = false
            geminiClient?.notifyUserSpeechObserved()
            runCatching { Log.i(TAG, "Local neural barge-in confirmed — flushing AudioPlayer immediately") }
            audioPlayer?.flush()
            if (_voiceState.value == VoiceState.SPEAKING) {
                emitListening = true
            }
            val now = clockMs()
            watchdog.onListeningReady(now)
            watchdog.onUserSpeechStart(now)
            startWatchdog(generation)
        }
        if (emitListening && gate.isActive(generation) && userActivated && speakingTurnEpoch.get() == turnEpoch) {
            if (_voiceState.compareAndSet(VoiceState.SPEAKING, VoiceState.LISTENING)) {
                _midUtteranceTurnActive.value = false
            }
        }
    }

    // ── Mic capture ────────────────────────────────────────────────────

    @Volatile
    private var micActive = false

    private fun isMicActive() = micActive

    private fun startMicCapture(sessionGeneration: Long = activeSessionGeneration) {
        var shouldStart = false
        gate.runIfActive(sessionGeneration) {
            shouldStart = userActivated
        }
        if (!shouldStart) return

        micStarterForTest?.let { testStarter ->
            val ok = testStarter(sessionGeneration)
            if (ok) {
                micActive = true
            } else {
                var endedGen: Long? = null
                gate.runIfActive(sessionGeneration) {
                    endedGen = endSessionLocked()
                }
                endedGen?.let(::finishSessionEndedOutsideGate)
            }
            return
        }

        // Keep audioLock strictly a leaf lock — never invoke gate.* inside synchronized(audioLock).
        val started = synchronized(audioLock) {
            if (!userActivated) return@synchronized true
            if (audioCapture == null) {
                audioCapture = createAudioCaptureLocked()
            }
            val keepLiveTap = liveFastCommandTapActive && isLiveListeningForFastCommands
            audioCapture?.setRawPcmCallback(if (keepLiveTap) liveFastCommandTapCallback else null)
            wakeWordTapActive = false
            if (!micActive) {
                audioCapture?.resetSpeechTracking()
            }
            Log.d(TAG, "Starting mic capture...")
            audioCapture?.updateCallback { pcmBase64 ->
                gate.runIfActive(sessionGeneration) {
                    geminiClient?.takeIf { it.isConnected }?.let { client ->
                        drainPendingAudioLocked(client)
                        client.sendAudio(pcmBase64)
                    } ?: pendingAudioBuffer.enqueue(pcmBase64)
                }
            }
            val ok = audioCapture?.start() ?: false
            if (ok) {
                micActive = true
                Log.d(TAG, "Mic capture started successfully")
            }
            ok
        }
        if (!gate.isActive(sessionGeneration)) {
            stopMicCapture()
            return
        }
        if (!started) {
            Log.e(TAG, "Failed to start mic capture — check RECORD_AUDIO permission")
            var endedGen: Long? = null
            gate.runIfActive(sessionGeneration) {
                endedGen = endSessionLocked()
            }
            endedGen?.let(::finishSessionEndedOutsideGate) ?: stopMicCapture()
        }
    }

    /**
     * Stops ONLY the Gemini Live voice session sink ([onAudioChunk]). Never touches
     * [onRawPcmChunk] or [wakeWordTapActive] (owned exclusively by [detachWakeWordTap])
     * so server disconnects or late session teardowns cannot deafen wake-word listening.
     */
    private fun stopMicCapture() {
        synchronized(audioLock) {
            audioCapture?.updateCallback(null)
            micActive = false
            if (!wakeWordTapActive) {
                audioCapture?.stop()  // keeps AudioRecord alive for reuse while foregrounded
            }
        }
    }

    // ── Teardown ───────────────────────────────────────────────────────

    /**
     * Ends an active session inside [gate]'s monitor: cancels in-flight jobs,
     * advances [activeSessionGeneration] so late callbacks / fallbackJob cannot
     * act on stale state, and clears connection state WITHOUT calling
     * [stopMicCapture] or emitting `VoiceState.IDLE` (callers invoke
     * [finishSessionEndedOutsideGate] after releasing [gate] to prevent AB/BA lock
     * inversion with `Main.immediate` collectors -> `audioLock` -> `dispatchLock`!).
     */
    private fun endSessionLocked(): Long {
        connectJob?.cancel()
        connectJob = null
        wakeTriggeredConnecting = false
        reconnectJob?.cancel()
        reconnectJob = null
        fallbackJob?.cancel()
        fallbackJob = null
        val idleGeneration = gate.beginSession()
        activeSessionGeneration = idleGeneration
        teardownStateLocked()
        return idleGeneration
    }

    private fun teardownStateLocked() {
        postWakeListening = false
        midUtteranceTurnInFlight = false
        localBargeInMutedTurn = false
        activeSessionBackgroundMedia = false
        lastAssistantTurnAskedQuestion = false
        postReplyAutoCloseJob?.cancel()
        postReplyAutoCloseJob = null
        speakingTurnEpoch.incrementAndGet()
        promotingLivePcmPrewarm = false
        keepRunningMicForNextConnect = false
        wakeTriggeredConnecting = false
        wakeEscalatedWithUtterance = false
        isToolCallActive = false
        pendingInitialStopEpoch = null
        pendingEscalatedText = null
        activeLatencyTrace = null
        speculativeWorkoutCache.cancelAll()
        watchdogJob?.cancel()
        watchdogJob = null
        watchdog.reset()
        tokenRefreshJob?.cancel()
        tokenRefreshJob = null
        pendingAudioBuffer.clear()
        micActive = false
        geminiClient?.disconnect()
        geminiClient = null
        audioPlayer?.flush()
        userActivated = false   // precor-9_3x-hmo: teardown also means deactivated
        pendingPrompt = null
    }

    @Volatile
    private var deferredMicStarterForTest: (() -> Unit)? = null
    @Volatile
    internal var disableWatchdogForTest: Boolean = false
    @Volatile
    internal var webSocketFactoryForTest: ((OkHttpClient, Request, WebSocketListener) -> WebSocket)? = null
    @Volatile
    internal var audioPlayerForTest: AudioPlayer? = null
    @Volatile
    internal var localApiKeyOverrideForTest: String? = null
    @Volatile
    internal var micStarterForTest: ((Long) -> Boolean)? = null
    @Volatile
    internal var onEnqueuedAudioChunkForTest: ((String) -> Unit)? = null
    @Volatile
    internal var onVoiceLatencyLoggedForTest: ((String) -> Unit)? = null
    @Volatile
    internal var onTextFallbackForTest: ((String, List<String>) -> Unit)? = null
    @Volatile
    internal var prewarmToolPromotionTimeoutMsForTest: Long = PREWARM_TOOL_PROMOTION_TIMEOUT_MS

    internal fun setServerConnectedForTest(connected: Boolean) {
        serverConnected = connected
    }

    internal fun setCachedReusableConfigForTest(cfg: AppConfig?) {
        cachedReusableConfig = cfg
    }

    internal fun prewarmUtteranceBufferSizeForTest(): Int = synchronized(prewarmLock) {
        prewarmUtteranceBuffer.size()
    }

    internal fun prewarmBufferedCallbackCountForTest(): Int = synchronized(prewarmLock) {
        prewarmSlot?.bufferedCallbacks?.size ?: 0
    }

    internal fun evaluateWatchdogForTest(
        nowMs: Long,
        micSpeaking: Boolean = false,
        micLastSpeechMs: Long = 0L,
        micSilenceStartMs: Long = 0L,
    ): WatchdogAction = watchdog.evaluate(
        nowMs = nowMs,
        isConnecting = _voiceState.value == VoiceState.CONNECTING,
        isSpeakingOut = _voiceState.value == VoiceState.SPEAKING || isGeminiAudioPlaying,
        micSpeaking = micSpeaking,
        micLastSpeechMs = micLastSpeechMs,
        micSilenceStartMs = micSilenceStartMs,
    )

    /** Internal JVM test seam: activates a Live session directly and returns its callbacks for deterministic state-machine tests. */
    internal fun activateLiveCallbacksForTest(
        initialState: VoiceState = VoiceState.LISTENING,
        player: AudioPlayer = AudioPlayer(),
        micAlreadyActive: Boolean = true,
        onDeferredMicStart: (() -> Unit)? = null,
    ): GeminiLiveCallbacks {
        val gen = gate.beginSession()
        activeSessionGeneration = gen
        disableWatchdogForTest = true
        deferredMicStarterForTest = onDeferredMicStart
        gate.runIfActive(gen) {
            audioPlayer = player
            postWakeListening = false
            midUtteranceTurnInFlight = false
            lastSessionPlayedTts = false
            activeSessionBackgroundMedia = false
            lastAssistantTurnAskedQuestion = false
            userActivated = true
            micActive = micAlreadyActive
            isToolCallActive = false
        }
        _midUtteranceTurnActive.value = false
        _toolCallActive.value = false
        _voiceState.value = initialState
        return backgroundCallbacks(player, gen)
    }

    /** Full teardown called outside [gate]'s monitor (e.g. voice disable / server disconnect). */
    private fun teardownConnection() {
        runCatching { Log.d(TAG, "teardownConnection()") }
        teardownStateLocked()
        detachLiveFastCommandTap()
        stopMicCapture()
        _midUtteranceTurnActive.value = false
        _toolCallActive.value = false
        _voiceState.value = VoiceState.IDLE
        if (!voiceInputEnabled) {
            synchronized(audioLock) {
                audioCapture?.setRawPcmCallback(null)
                wakeWordTapActive = false
                liveFastCommandTapActive = false
                liveFastCommandTapCallback = null
                audioCapture?.release()
                audioCapture = null
            }
        }
    }

    /** Stops mic capture and emits IDLE strictly outside [gate]'s monitor (prevents AB/BA deadlock). */
    private fun finishSessionEndedOutsideGate(endedGeneration: Long) {
        detachLiveFastCommandTap()
        stopMicCapture()
        if (activeSessionGeneration == endedGeneration && !userActivated) {
            _midUtteranceTurnActive.value = false
            _toolCallActive.value = false
            _voiceState.value = VoiceState.IDLE
        }
    }

    override fun onCleared() {
        super.onCleared()
        cleared = true
        liveSpeechVadLoadJob?.cancel()
        liveSpeechVadLoadJob = null
        cancelPrewarm()
        configPrefetchJob?.cancel()
        tokenRefreshJob?.cancel()
        reconnectJob?.cancel()
        connectJob?.cancel()
        fallbackJob?.cancel()
        watchdogJob?.cancel()
        pendingAudioBuffer.clear()
        val leftoverVad: com.precor.treadmill.voice.system1.SileroVadDetector?
        synchronized(audioLock) {
            audioCapture?.updateCallback(null)
            audioCapture?.setRawPcmCallback(null)
            wakeWordTapActive = false
            liveFastCommandTapActive = false
            liveFastCommandTapCallback = null
            micActive = false
            audioCapture?.release()
            audioCapture = null
            leftoverVad = liveSpeechVad.getAndSet(null)
        }
        leftoverVad?.close()
        geminiClient?.disconnect()
        audioPlayer?.release()
    }
}
