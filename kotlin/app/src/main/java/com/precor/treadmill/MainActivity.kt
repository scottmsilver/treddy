package com.precor.treadmill

import android.Manifest
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.os.Bundle
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.lifecycleScope
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.ui.navigation.AppNavigation
import com.precor.treadmill.ui.theme.PrecorTreadmillTheme
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import com.precor.treadmill.voice.OnnxWakeWordDetector
import com.precor.treadmill.voice.PreRollAudioBuffer
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.voice.system1.LocalVoiceFeedback
import com.precor.treadmill.voice.system1.System1Decision
import com.precor.treadmill.voice.system1.System1Intent
import com.precor.treadmill.voice.system1.System1VoicePipeline
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.koin.android.ext.android.inject
import org.koin.androidx.viewmodel.ext.android.viewModel
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

class MainActivity : ComponentActivity() {
    companion object {
        private const val TAG = "MainActivity"
        const val ACTION_VOICE_TEST = "com.precor.treadmill.VOICE_TEST"
        const val ACTION_VOICE_TOGGLE = "com.precor.treadmill.VOICE_TOGGLE"
        const val ACTION_SET_GEMINI_KEY = "com.precor.treadmill.SET_GEMINI_KEY"
        private const val LOCAL_TTS_ECHO_TAIL_MS = 650L
    }

    private val voiceViewModel: VoiceViewModel by viewModel()
    private val serverPreferences: ServerPreferences by inject()
    private val stopFence: StopFence by inject()
    private val activityDestroyed = AtomicBoolean(false)
    private val pendingInitResources = AtomicReference<Pair<OnnxWakeWordDetector, System1VoicePipeline?>?>(null)
    private var wakeWordDetector: OnnxWakeWordDetector? = null
    private var system1Pipeline: System1VoicePipeline? = null
    private var localVoiceFeedback: LocalVoiceFeedback? = null
    private var wakeWordInitJob: Job? = null
    private var wakeWordDetectionJob: Job? = null
    private var wakeWordStateJob: Job? = null
    private var wakeWordHandoffJob: Job? = null
    private var wakeWordRearmJob: Job? = null
    private var system1ResultJob: Job? = null
    private var system1ContextJob: Job? = null
    private var system1CommandJob: Job? = null
    private var localTtsRearmJob: Job? = null
    private var wakeWordForeground = false
    private var wakeWordListening = false
    private var wakeWordHandoffInProgress = false
    private var localTtsSpeaking = false
    private var pendingPostWakeLocalTts = false
    private var voiceInputEnabled = false
    private var voiceInputPreferenceLoaded = false
    private var wakeWordSensitivity = WakeWordSensitivity.DEFAULT
    private var wakeWordSensitivityLoaded = false
    private var handsFreeWorkoutCommands = true
    private var pendingVoiceToggleIntent = false
    private val wakeWordActivationPolicy = WakeWordActivationPolicy()
    private val preRollBuffer = PreRollAudioBuffer()

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)

        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        // Hide system navigation bar — sticky immersive so it auto-hides after swipe
        val insetsController = WindowCompat.getInsetsController(window, window.decorView)
        insetsController.hide(WindowInsetsCompat.Type.systemBars())
        insetsController.systemBarsBehavior =
            WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE

        setContent {
            PrecorTreadmillTheme {
                AppNavigation(onVoiceInputDisabled = ::disableVoiceInputImmediately)
            }
        }

        observeVoiceInputPreference()

        handleVoiceTestIntent(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleVoiceTestIntent(intent)
    }

    private fun observeVoiceInputPreference() {
        lifecycleScope.launch {
            serverPreferences.voiceInputEnabled.collect { enabled ->
                voiceInputEnabled = enabled
                voiceInputPreferenceLoaded = true
                val activatePendingVoice = pendingVoiceToggleIntent
                pendingVoiceToggleIntent = false
                voiceViewModel.setVoiceInputEnabled(enabled)
                if (!enabled) {
                    wakeWordHandoffJob?.cancel()
                    wakeWordHandoffJob = null
                    wakeWordRearmJob?.cancel()
                    wakeWordRearmJob = null
                    localTtsRearmJob?.cancel()
                    localTtsRearmJob = null
                    wakeWordHandoffInProgress = false
                    wakeWordListening = false
                    wakeWordActivationPolicy.invalidatePendingHandoffs()
                    wakeWordActivationPolicy.onListeningStopped()
                    stopWakeWordCapture(releaseMicIfIdle = true)
                } else {
                    if (activatePendingVoice) voiceViewModel.toggle()
                    if (wakeWordForeground) startWakeWordPrototype()
                }
            }
        }
        lifecycleScope.launch {
            serverPreferences.wakeWordSensitivity.collect { key ->
                val sensitivity = WakeWordSensitivity.fromKey(key)
                wakeWordSensitivity = sensitivity
                wakeWordSensitivityLoaded = true
                wakeWordActivationPolicy.setSensitivity(sensitivity)
                if (!sensitivity.isEnabled) {
                    wakeWordHandoffJob?.cancel()
                    wakeWordHandoffJob = null
                    wakeWordRearmJob?.cancel()
                    wakeWordRearmJob = null
                    localTtsRearmJob?.cancel()
                    localTtsRearmJob = null
                    wakeWordHandoffInProgress = false
                    wakeWordListening = false
                    wakeWordActivationPolicy.invalidatePendingHandoffs()
                    wakeWordActivationPolicy.onListeningStopped()
                    stopWakeWordCapture(releaseMicIfIdle = true)
                } else if (voiceInputEnabled && wakeWordForeground) {
                    startWakeWordPrototype()
                }
            }
        }
        lifecycleScope.launch {
            serverPreferences.handsFreeWorkoutCommands.collect { enabled ->
                handsFreeWorkoutCommands = enabled
                syncSystem1RuntimeContext()
            }
        }
    }

    private fun syncSystem1RuntimeContext() {
        val ctx = voiceViewModel.liveWorkoutContext.value
        system1Pipeline?.updateRuntimeContext(
            System1VoicePipeline.RuntimeContext(
                workoutActive = ctx.workoutActive,
                programPaused = ctx.programPaused,
                hadRecentTreddyTurn = voiceViewModel.hadRecentTreddyTurn(),
                handsFreeEnabled = handsFreeWorkoutCommands && voiceInputEnabled && wakeWordForeground,
            ),
        )
    }

    private fun disableVoiceInputImmediately() {
        voiceInputEnabled = false
        pendingVoiceToggleIntent = false
        wakeWordHandoffJob?.cancel()
        wakeWordHandoffJob = null
        wakeWordRearmJob?.cancel()
        wakeWordRearmJob = null
        localTtsRearmJob?.cancel()
        localTtsRearmJob = null
        wakeWordHandoffInProgress = false
        wakeWordListening = false
        wakeWordActivationPolicy.invalidatePendingHandoffs()
        wakeWordActivationPolicy.onListeningStopped()
        stopWakeWordCapture(releaseMicIfIdle = true)
    }

    private fun stopWakeWordCapture(releaseMicIfIdle: Boolean) {
        wakeWordDetector?.setActive(false)
        wakeWordDetector?.reset()
        system1Pipeline?.setActive(false)
        system1Pipeline?.reset()
        preRollBuffer.clear()
        voiceViewModel.detachWakeWordTap(releaseIfIdle = releaseMicIfIdle)
    }

    private fun onLocalSpeechPlaybackChanged(speaking: Boolean) {
        lifecycleScope.launch {
            localTtsSpeaking = speaking
            if (speaking) {
                localTtsRearmJob?.cancel()
                localTtsRearmJob = null
                wakeWordDetector?.setActive(false)
                wakeWordDetector?.reset()
                system1Pipeline?.setActive(false)
                system1Pipeline?.reset()
            } else {
                localTtsRearmJob?.cancel()
                localTtsRearmJob = lifecycleScope.launch {
                    delay(LOCAL_TTS_ECHO_TAIL_MS)
                    if (
                        !localTtsSpeaking &&
                        voiceViewModel.voiceState.value == VoiceState.IDLE &&
                        wakeWordForeground && voiceInputEnabled && wakeWordSensitivity.isEnabled
                    ) {
                        val wasPostWakeTts = pendingPostWakeLocalTts
                        pendingPostWakeLocalTts = false
                        if (wasPostWakeTts) {
                            wakeWordActivationPolicy.onVoiceSessionEnded(
                                nowMs = SystemClock.elapsedRealtime(),
                                playedTts = true,
                            )
                        }
                        val detector = wakeWordDetector ?: return@launch
                        detector.reset()
                        detector.setActive(true)
                        system1Pipeline?.reset()
                        system1Pipeline?.setActive(true)
                        syncSystem1RuntimeContext()
                        if (!wakeWordListening && !wakeWordHandoffInProgress) {
                            startWakeWordListening(detector)
                        }
                    }
                }
            }
        }
    }

    private fun handleVoiceTestIntent(intent: Intent) {
        when (intent.action) {
            ACTION_VOICE_TEST -> {
                val cmd = intent.getStringExtra("cmd") ?: return
                Log.d(TAG, "Voice test command: $cmd")
                voiceViewModel.sendTestCommand(cmd)
            }
            ACTION_VOICE_TOGGLE -> {
                Log.d(TAG, "Voice toggle (mic mode)")
                if (!voiceInputPreferenceLoaded) pendingVoiceToggleIntent = true
                else if (voiceInputEnabled) voiceViewModel.toggle()
            }
            ACTION_SET_GEMINI_KEY -> {
                // Safe debug-only ADB provisioning helper: never active in release builds, never logs key value.
                val isDebuggable = (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0
                if (!isDebuggable) {
                    Log.w(TAG, "Ignoring SET_GEMINI_KEY on non-debuggable build")
                    return
                }
                val hasKey = intent.hasExtra("key")
                val key = intent.getStringExtra("key")
                val liveModel = if (intent.hasExtra("live_model")) intent.getStringExtra("live_model") else null
                val chatModel = if (intent.hasExtra("chat_model")) intent.getStringExtra("chat_model") else null
                lifecycleScope.launch {
                    if (hasKey && key != null) {
                        val trimmed = key.trim()
                        if (trimmed.isNotEmpty() && !com.precor.treadmill.data.preferences.isValidApiKeyFormat(trimmed)) {
                            Log.w(TAG, "Rejected malformed AI coach API key via debug intent")
                            return@launch
                        }
                        serverPreferences.setGeminiApiKey(trimmed)
                    }
                    if (liveModel != null) {
                        serverPreferences.setGeminiLiveModel(liveModel)
                    }
                    if (chatModel != null) {
                        serverPreferences.setGeminiChatModel(chatModel)
                    }
                    Log.i(TAG, "Updated local AI coach config via debug intent (keySet=${!key.isNullOrBlank()})")
                }
            }
            else -> return
        }
    }

    /**
     * Native ONNX Runtime wake-word + System 1 (Silero VAD + local streaming STT + fast router)
     * running on the single shared [AudioCapture].
     */
    private fun startWakeWordPrototype() {
        if (!voiceInputEnabled || !wakeWordSensitivityLoaded || !wakeWordSensitivity.isEnabled) return
        wakeWordDetector?.let { detector ->
            if (voiceViewModel.voiceState.value == VoiceState.IDLE && wakeWordRearmJob?.isActive != true) {
                startWakeWordListening(detector)
            }
            return
        }

        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            Log.w(TAG, "Wake-word detector disabled: RECORD_AUDIO not granted")
            return
        }

        if (wakeWordInitJob?.isActive == true) return
        wakeWordInitJob = lifecycleScope.launch {
            // Construct under NonCancellable and hand off through pendingInitResources so even if
            // lifecycleScope cancels before resuming on Main, either NonCancellable or onDestroy()
            // atomically closes both native sessions with zero leak.
            try {
                withContext(Dispatchers.Default + NonCancellable) {
                    val detector = OnnxWakeWordDetector(assetManager = applicationContext.assets)
                    val sys1 = System1VoicePipeline.tryCreate(
                        assetManager = applicationContext.assets,
                        stopFence = stopFence,
                    )
                    val pair = detector to sys1
                    pendingInitResources.getAndSet(pair)?.let { (oldDet, oldSys1) ->
                        oldSys1?.close()
                        oldDet.close()
                    }
                    if (activityDestroyed.get()) {
                        pendingInitResources.getAndSet(null)?.let { (d, s) ->
                            s?.close()
                            d.close()
                        }
                    }
                }
            } catch (e: Exception) {
                Log.e(TAG, "Native ONNX wake-word detector failed to initialize", e)
                return@launch
            }
            val (detector, sys1) = pendingInitResources.getAndSet(null) ?: return@launch

            if (!isActive || isDestroyed || isFinishing) {
                sys1?.close()
                detector.close()
                return@launch
            }
            wakeWordDetector = detector
            system1Pipeline = sys1
            if (localVoiceFeedback == null) {
                localVoiceFeedback = LocalVoiceFeedback(
                    context = applicationContext,
                    onSpeechPlaybackChanged = ::onLocalSpeechPlaybackChanged,
                )
            }
            syncSystem1RuntimeContext()

            system1ContextJob = lifecycleScope.launch {
                voiceViewModel.liveWorkoutContext.collect {
                    syncSystem1RuntimeContext()
                }
            }

            if (sys1 != null) {
                system1ResultJob = lifecycleScope.launch {
                    sys1.results.collect { result ->
                        if (!voiceInputEnabled || !wakeWordForeground || !wakeWordSensitivity.isEnabled) return@collect
                        if (voiceViewModel.voiceState.value != VoiceState.IDLE) return@collect
                        if (!result.postWakeWord && (!handsFreeWorkoutCommands || !voiceViewModel.liveWorkoutContext.value.workoutActive)) {
                            return@collect
                        }
                        when (val decision = result.decision) {
                            is System1Decision.ExecuteLocal -> {
                                Log.i(TAG, "SYS1_LOCAL intent=${decision.intent} conf=${"%.2f".format(decision.confidence)}")
                                if (decision.intent == System1Intent.STOP) {
                                    // Safety priority: trip StopFence + cancel any in-flight non-stop command
                                    // and dispatch STOP immediately without head-of-line blocking in collect.
                                    stopFence.trip()
                                    system1CommandJob?.cancel()
                                    lifecycleScope.launch {
                                        val spoken = voiceViewModel.executeLocalSystem1Command(
                                            intent = System1Intent.STOP,
                                            slot = decision.slot,
                                        )
                                        val speaking = speakLocalConfirmation(spoken, result.postWakeWord)
                                        if (!speaking && result.postWakeWord) {
                                            rearmAfterLocalSystem1(detector)
                                        }
                                    }
                                    return@collect
                                }
                                if (stopFence.isStale(result.stopGeneration)) {
                                    if (result.postWakeWord) rearmAfterLocalSystem1(detector)
                                    return@collect
                                }
                                // Launch non-stop HTTP dispatch off the collect loop so STOP can preempt immediately.
                                system1CommandJob = lifecycleScope.launch {
                                    val spoken = voiceViewModel.executeLocalSystem1Command(
                                        intent = decision.intent,
                                        slot = decision.slot,
                                        expectedStopGeneration = result.stopGeneration,
                                    )
                                    val speaking = speakLocalConfirmation(spoken, result.postWakeWord)
                                    if (!speaking && result.postWakeWord) {
                                        rearmAfterLocalSystem1(detector)
                                    }
                                }
                            }
                            is System1Decision.SpeakStatus -> {
                                val reply = voiceViewModel.buildLocalStatusReply()
                                val speaking = speakLocalConfirmation(reply, result.postWakeWord)
                                if (!speaking && result.postWakeWord) {
                                    rearmAfterLocalSystem1(detector)
                                }
                            }
                            is System1Decision.RefuseUnsafe -> {
                                Log.w(TAG, "SYS1_REFUSED_UNSAFE: ${decision.reason}")
                                val speaking = speakLocalConfirmation("Out of safe range", result.postWakeWord)
                                if (!speaking && result.postWakeWord) {
                                    rearmAfterLocalSystem1(detector)
                                }
                            }
                            System1Decision.DismissSession -> {
                                Log.i(TAG, "SYS1_DISMISS")
                                voiceViewModel.dismissVoiceSession()
                                localVoiceFeedback?.playAckEarcon()
                                rearmAfterLocalSystem1(detector)
                            }
                            is System1Decision.Ignore -> {
                                if (result.postWakeWord) {
                                    rearmAfterLocalSystem1(detector)
                                }
                            }
                            is System1Decision.EscalateToSystem2 -> {
                                Log.i(TAG, "SYS1_ESCALATE reason=${decision.reason} chunks=${result.utterancePcmChunks.size}")
                                wakeWordListening = false
                                wakeWordActivationPolicy.onListeningStopped()
                                detector.setActive(false)
                                detector.reset()
                                sys1.setActive(false)
                                sys1.reset()
                                val fullUtteranceBase64 = result.utterancePcmChunks.map { pcm ->
                                    Base64.encodeToString(pcm, Base64.NO_WRAP)
                                }
                                voiceViewModel.activateAfterWakeWord(
                                    drainPreRollBase64 = {
                                        preRollBuffer.clear()
                                        fullUtteranceBase64
                                    },
                                )
                                if (voiceViewModel.voiceState.value == VoiceState.IDLE) {
                                    rearmAfterLocalSystem1(detector)
                                }
                            }
                        }
                    }
                }
            }

            wakeWordDetectionJob = lifecycleScope.launch {
                detector.scores.collect { sample ->
                    if (!wakeWordActivationPolicy.shouldActivate(
                            score = sample.score,
                            nowMs = sample.timestampMs,
                        )
                    ) {
                        return@collect
                    }
                    Log.i(
                        TAG,
                        "WAKE_WORD_DETECTED name=${sample.name} score=${sample.score} sensitivity=${wakeWordSensitivity.key}",
                    )
                    val handoffGeneration = wakeWordActivationPolicy.currentHandoffGeneration()
                    wakeWordListening = false
                    wakeWordActivationPolicy.onListeningStopped()
                    detector.setActive(false)
                    detector.reset()

                    // When System 1 ONNX router + VAD + local STT are available, evaluate post-wake
                    // speech locally first (< 250 ms direct commands without opening Gemini; seamless
                    // full-utterance PCM escalation to Gemini Live on ESCALATE_SYS2 / low confidence).
                    val activeSys1 = system1Pipeline
                    if (activeSys1 != null && activeSys1.isRouterAvailable) {
                        localVoiceFeedback?.playAckEarcon()
                        val trailingPreRoll = preRollBuffer.drainRecent(PreRollAudioBuffer.DIRECT_WAKE_CHUNKS)
                        syncSystem1RuntimeContext()
                        activeSys1.beginPostWakeCapture(trailingPreRoll)
                        return@collect
                    }

                    // Direct 0 ms handoff to System 2 (Gemini Live) when System 1 router isn't bundled yet.
                    activeSys1?.setActive(false)
                    activeSys1?.reset()
                    wakeWordHandoffJob?.cancel()
                    wakeWordHandoffInProgress = true
                    wakeWordHandoffJob = lifecycleScope.launch {
                        try {
                            if (
                                voiceInputEnabled && wakeWordForeground &&
                                wakeWordSensitivity.isEnabled &&
                                wakeWordActivationPolicy.isHandoffCurrent(handoffGeneration) &&
                                voiceViewModel.voiceState.value == VoiceState.IDLE
                            ) {
                                voiceViewModel.activateAfterWakeWord(
                                    drainPreRollBase64 = {
                                        preRollBuffer.drainRecent(PreRollAudioBuffer.DIRECT_WAKE_CHUNKS).map { pcm ->
                                            Base64.encodeToString(pcm, Base64.NO_WRAP)
                                        }
                                    },
                                )
                            }
                        } finally {
                            if (wakeWordActivationPolicy.isHandoffCurrent(handoffGeneration)) {
                                wakeWordHandoffInProgress = false
                            }
                        }
                        if (
                            voiceViewModel.voiceState.value == VoiceState.IDLE &&
                            voiceInputEnabled && wakeWordForeground &&
                            wakeWordSensitivity.isEnabled &&
                            wakeWordActivationPolicy.isHandoffCurrent(handoffGeneration)
                        ) {
                            startWakeWordListening(detector)
                        }
                    }
                }
            }

            var lastObservedVoiceState = voiceViewModel.voiceState.value
            wakeWordStateJob = lifecycleScope.launch {
                voiceViewModel.voiceState.collect { state ->
                    val endedVoiceSession = lastObservedVoiceState != VoiceState.IDLE && state == VoiceState.IDLE
                    lastObservedVoiceState = state
                    val playedTts = if (endedVoiceSession) voiceViewModel.consumeLastSessionPlayedTts() else false
                    if (endedVoiceSession) {
                        wakeWordActivationPolicy.onVoiceSessionEnded(
                            nowMs = SystemClock.elapsedRealtime(),
                            playedTts = playedTts,
                        )
                    }
                    if (state == VoiceState.IDLE && wakeWordForeground && voiceInputEnabled && wakeWordSensitivity.isEnabled) {
                        wakeWordRearmJob?.cancel()
                        if (endedVoiceSession && playedTts) {
                            // Wait out AudioPlayer's speaker echo tail with detector + VAD paused so zero
                            // TTS echo enters the ONNX ring buffers, then reset() and re-arm cleanly.
                            wakeWordRearmJob = lifecycleScope.launch {
                                delay(WakeWordActivationPolicy.POST_TTS_COOLDOWN_MS)
                                if (
                                    voiceViewModel.voiceState.value == VoiceState.IDLE &&
                                    wakeWordForeground && voiceInputEnabled && wakeWordSensitivity.isEnabled
                                ) {
                                    startWakeWordListening(detector)
                                }
                            }
                        } else {
                            startWakeWordListening(detector)
                        }
                    } else {
                        wakeWordHandoffJob?.cancel()
                        wakeWordHandoffJob = null
                        wakeWordRearmJob?.cancel()
                        wakeWordRearmJob = null
                        localTtsRearmJob?.cancel()
                        localTtsRearmJob = null
                        wakeWordHandoffInProgress = false
                        wakeWordListening = false
                        wakeWordActivationPolicy.invalidatePendingHandoffs()
                        wakeWordActivationPolicy.onListeningStopped()
                        stopWakeWordCapture(releaseMicIfIdle = false)
                    }
                }
            }
        }
    }

    private fun speakLocalConfirmation(phrase: String, postWakeWord: Boolean): Boolean {
        if (phrase.isEmpty()) return false
        val speaking = localVoiceFeedback?.speakConfirmation(phrase) == true
        if (speaking && postWakeWord) {
            pendingPostWakeLocalTts = true
        }
        return speaking
    }

    private fun rearmAfterLocalSystem1(detector: OnnxWakeWordDetector) {
        if (
            !localTtsSpeaking &&
            voiceViewModel.voiceState.value == VoiceState.IDLE &&
            wakeWordForeground && voiceInputEnabled && wakeWordSensitivity.isEnabled
        ) {
            wakeWordActivationPolicy.onVoiceSessionEnded(
                nowMs = SystemClock.elapsedRealtime(),
                playedTts = false,
            )
            startWakeWordListening(detector)
        }
    }

    private fun startWakeWordListening(detector: OnnxWakeWordDetector) {
        if (wakeWordListening || wakeWordHandoffInProgress || localTtsSpeaking) return
        if (!voiceInputEnabled || !wakeWordForeground || !wakeWordSensitivity.isEnabled) return
        if (voiceViewModel.voiceState.value != VoiceState.IDLE) return
        try {
            preRollBuffer.clear()
            detector.reset()
            detector.setActive(true)
            system1Pipeline?.reset()
            system1Pipeline?.setActive(true)
            syncSystem1RuntimeContext()
            wakeWordActivationPolicy.onListeningStarted(SystemClock.elapsedRealtime())
            val attached = voiceViewModel.attachWakeWordTap { pcmBytes, len ->
                preRollBuffer.push(pcmBytes, len)
                detector.submitPcm16(pcmBytes, len)
                system1Pipeline?.submitPcm16(pcmBytes, len)
            }
            if (attached) {
                wakeWordListening = true
                Log.i(TAG, "WAKE_WORD_LISTENING phrase=hey_treddy sensitivity=${wakeWordSensitivity.key}")
            } else {
                wakeWordListening = false
                detector.setActive(false)
                system1Pipeline?.setActive(false)
                wakeWordActivationPolicy.onListeningStopped()
            }
        } catch (e: Exception) {
            wakeWordListening = false
            detector.setActive(false)
            system1Pipeline?.setActive(false)
            wakeWordActivationPolicy.onListeningStopped()
            Log.w(TAG, "Unable to start wake-word listening", e)
        }
    }

    override fun onResume() {
        super.onResume()
        wakeWordForeground = true
        syncSystem1RuntimeContext()
        if (voiceInputEnabled) startWakeWordPrototype()
    }

    override fun onPause() {
        wakeWordForeground = false
        syncSystem1RuntimeContext()
        wakeWordHandoffJob?.cancel()
        wakeWordHandoffJob = null
        wakeWordRearmJob?.cancel()
        wakeWordRearmJob = null
        localTtsRearmJob?.cancel()
        localTtsRearmJob = null
        system1CommandJob?.cancel()
        system1CommandJob = null
        pendingPostWakeLocalTts = false
        wakeWordHandoffInProgress = false
        wakeWordListening = false
        wakeWordActivationPolicy.invalidatePendingHandoffs()
        wakeWordActivationPolicy.onListeningStopped()
        // Cancel any wake-triggered CONNECTING session FIRST so userActivated/voiceState
        // return to IDLE before releasing the shared AudioRecord below.
        voiceViewModel.cancelPendingWakeHandoff()
        stopWakeWordCapture(releaseMicIfIdle = true)
        super.onPause()
    }

    override fun onDestroy() {
        activityDestroyed.set(true)
        wakeWordInitJob?.cancel()
        wakeWordHandoffJob?.cancel()
        wakeWordRearmJob?.cancel()
        localTtsRearmJob?.cancel()
        wakeWordDetectionJob?.cancel()
        wakeWordStateJob?.cancel()
        system1ResultJob?.cancel()
        system1ContextJob?.cancel()
        system1CommandJob?.cancel()
        wakeWordListening = false
        pendingPostWakeLocalTts = false
        wakeWordActivationPolicy.onListeningStopped()
        stopWakeWordCapture(releaseMicIfIdle = true)
        pendingInitResources.getAndSet(null)?.let { (d, s) ->
            s?.close()
            d.close()
        }
        system1Pipeline?.close()
        system1Pipeline = null
        wakeWordDetector?.close()
        wakeWordDetector = null
        localVoiceFeedback?.close()
        localVoiceFeedback = null
        super.onDestroy()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) {
            // Re-hide nav bar when focus returns (e.g. after dialog or app switch)
            val insetsController = WindowCompat.getInsetsController(window, window.decorView)
            insetsController.hide(WindowInsetsCompat.Type.systemBars())
            insetsController.systemBarsBehavior =
                WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        }
    }
}
