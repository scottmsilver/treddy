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
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.koin.android.ext.android.inject
import org.koin.androidx.viewmodel.ext.android.viewModel

class MainActivity : ComponentActivity() {
    companion object {
        private const val TAG = "MainActivity"
        const val ACTION_VOICE_TEST = "com.precor.treadmill.VOICE_TEST"
        const val ACTION_VOICE_TOGGLE = "com.precor.treadmill.VOICE_TOGGLE"
        const val ACTION_SET_GEMINI_KEY = "com.precor.treadmill.SET_GEMINI_KEY"
    }

    private val voiceViewModel: VoiceViewModel by viewModel()
    private val serverPreferences: ServerPreferences by inject()
    private var wakeWordDetector: OnnxWakeWordDetector? = null
    private var wakeWordInitJob: Job? = null
    private var wakeWordDetectionJob: Job? = null
    private var wakeWordStateJob: Job? = null
    private var wakeWordHandoffJob: Job? = null
    private var wakeWordRearmJob: Job? = null
    private var wakeWordForeground = false
    private var wakeWordListening = false
    private var wakeWordHandoffInProgress = false
    private var voiceInputEnabled = false
    private var voiceInputPreferenceLoaded = false
    private var wakeWordSensitivity = WakeWordSensitivity.DEFAULT
    private var wakeWordSensitivityLoaded = false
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
    }

    private fun disableVoiceInputImmediately() {
        voiceInputEnabled = false
        pendingVoiceToggleIntent = false
        wakeWordHandoffJob?.cancel()
        wakeWordHandoffJob = null
        wakeWordRearmJob?.cancel()
        wakeWordRearmJob = null
        wakeWordHandoffInProgress = false
        wakeWordListening = false
        wakeWordActivationPolicy.invalidatePendingHandoffs()
        wakeWordActivationPolicy.onListeningStopped()
        stopWakeWordCapture(releaseMicIfIdle = true)
    }

    private fun stopWakeWordCapture(releaseMicIfIdle: Boolean) {
        wakeWordDetector?.setActive(false)
        wakeWordDetector?.reset()
        preRollBuffer.clear()
        voiceViewModel.detachWakeWordTap(releaseIfIdle = releaseMicIfIdle)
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
     * Native ONNX Runtime wake-word pipeline running on the single shared [AudioCapture].
     * Persistent OrtSessions eliminate per-frame model reloads; zero-handoff mic tee +
     * trailing pre-roll let same-breath commands flow straight into Gemini Live.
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
            // Construct under NonCancellable so if onDestroy() cancels wakeWordInitJob mid-load,
            // we still receive the detector reference and immediately close() its native OrtSessions.
            val detector = try {
                withContext(Dispatchers.Default + NonCancellable) {
                    OnnxWakeWordDetector(assetManager = applicationContext.assets)
                }
            } catch (e: Exception) {
                Log.e(TAG, "Native ONNX wake-word detector failed to initialize", e)
                return@launch
            }

            if (!isActive || isDestroyed || isFinishing) {
                detector.close()
                return@launch
            }
            wakeWordDetector = detector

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
                    // Pause + instantly reset ONNX ring buffers; VoiceViewModel atomically detaches
                    // the raw PCM tap, drains preRollBuffer, and attaches Gemini streaming between
                    // consecutive AudioCapture chunks (0 ms gap, zero lost or duplicated chunks).
                    wakeWordListening = false
                    wakeWordActivationPolicy.onListeningStopped()
                    detector.setActive(false)
                    detector.reset()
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
                                        preRollBuffer.drainAll().map { pcm ->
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
                        // If activation could not leave IDLE (e.g. server disconnected or mic unavailable),
                        // resume listening cleanly with failed-activation backoff instead of stalling.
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
                            // Wait out AudioPlayer's speaker echo tail with detector paused so zero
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

    private fun startWakeWordListening(detector: OnnxWakeWordDetector) {
        if (wakeWordListening || wakeWordHandoffInProgress) return
        if (!voiceInputEnabled || !wakeWordForeground || !wakeWordSensitivity.isEnabled) return
        if (voiceViewModel.voiceState.value != VoiceState.IDLE) return
        try {
            preRollBuffer.clear()
            detector.reset()
            detector.setActive(true)
            wakeWordActivationPolicy.onListeningStarted(SystemClock.elapsedRealtime())
            val attached = voiceViewModel.attachWakeWordTap { pcmBytes, len ->
                preRollBuffer.push(pcmBytes, len)
                detector.submitPcm16(pcmBytes, len)
            }
            if (attached) {
                wakeWordListening = true
                Log.i(TAG, "WAKE_WORD_LISTENING phrase=hey_treddy sensitivity=${wakeWordSensitivity.key}")
            } else {
                wakeWordListening = false
                detector.setActive(false)
                wakeWordActivationPolicy.onListeningStopped()
            }
        } catch (e: Exception) {
            wakeWordListening = false
            detector.setActive(false)
            wakeWordActivationPolicy.onListeningStopped()
            Log.w(TAG, "Unable to start wake-word listening", e)
        }
    }

    override fun onResume() {
        super.onResume()
        wakeWordForeground = true
        if (voiceInputEnabled) startWakeWordPrototype()
    }

    override fun onPause() {
        wakeWordForeground = false
        wakeWordHandoffJob?.cancel()
        wakeWordHandoffJob = null
        wakeWordRearmJob?.cancel()
        wakeWordRearmJob = null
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
        wakeWordInitJob?.cancel()
        wakeWordHandoffJob?.cancel()
        wakeWordRearmJob?.cancel()
        wakeWordDetectionJob?.cancel()
        wakeWordStateJob?.cancel()
        wakeWordListening = false
        wakeWordActivationPolicy.onListeningStopped()
        stopWakeWordCapture(releaseMicIfIdle = true)
        wakeWordDetector?.close()
        wakeWordDetector = null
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
