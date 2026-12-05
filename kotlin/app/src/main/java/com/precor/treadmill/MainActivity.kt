package com.precor.treadmill

import android.Manifest
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.os.Bundle
import android.os.SystemClock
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
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.rementia.openwakeword.lib.WakeWordEngine
import com.rementia.openwakeword.lib.model.WakeWordModel
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import org.koin.androidx.viewmodel.ext.android.viewModel
import org.koin.android.ext.android.inject

class MainActivity : ComponentActivity() {
    companion object {
        private const val TAG = "MainActivity"
        const val ACTION_VOICE_TEST = "com.precor.treadmill.VOICE_TEST"
        const val ACTION_VOICE_TOGGLE = "com.precor.treadmill.VOICE_TOGGLE"
        const val ACTION_SET_GEMINI_KEY = "com.precor.treadmill.SET_GEMINI_KEY"
    }

    private val voiceViewModel: VoiceViewModel by viewModel()
    private val serverPreferences: ServerPreferences by inject()
    private var wakeWordEngine: WakeWordEngine? = null
    private var wakeWordDetectionJob: Job? = null
    private var wakeWordStateJob: Job? = null
    private var wakeWordHandoffJob: Job? = null
    private var wakeWordForeground = false
    private var wakeWordListening = false
    private var wakeWordHandoffInProgress = false
    private var voiceInputEnabled = false
    private var voiceInputPreferenceLoaded = false
    private var wakeWordSensitivity = WakeWordSensitivity.DEFAULT
    private var wakeWordSensitivityLoaded = false
    private var pendingVoiceToggleIntent = false
    private val wakeWordActivationPolicy = WakeWordActivationPolicy()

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
                    wakeWordHandoffInProgress = false
                    wakeWordListening = false
                    wakeWordActivationPolicy.invalidatePendingHandoffs()
                    wakeWordActivationPolicy.onListeningStopped()
                    wakeWordEngine?.stop()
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
                    wakeWordHandoffInProgress = false
                    wakeWordListening = false
                    wakeWordActivationPolicy.invalidatePendingHandoffs()
                    wakeWordActivationPolicy.onListeningStopped()
                    wakeWordEngine?.stop()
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
        wakeWordHandoffInProgress = false
        wakeWordListening = false
        wakeWordActivationPolicy.invalidatePendingHandoffs()
        wakeWordActivationPolicy.onListeningStopped()
        wakeWordEngine?.stop()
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
     * OpenWakeWord integration using the wrapper's AudioRecord and the bundled
     * full-precision Hey Treddy classifier. Voice activation recreates AudioCapture
     * after the detector releases the microphone.
     */
    private fun startWakeWordPrototype() {
        if (!voiceInputEnabled || !wakeWordSensitivityLoaded || !wakeWordSensitivity.isEnabled) return
        wakeWordEngine?.let { engine ->
            if (voiceViewModel.voiceState.value == VoiceState.IDLE) {
                startWakeWordListening(engine)
            }
            return
        }

        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            Log.w(TAG, "Wake-word prototype disabled: RECORD_AUDIO not granted")
            return
        }

        try {
            val engine = WakeWordEngine(
                context = applicationContext,
                models = listOf(
                    WakeWordModel(
                        name = "Hey Treddy",
                        modelPath = "hey_treddy.onnx",
                        // Delegate thresholding, multi-frame confirmation, buffer-flush warmup,
                        // and cooldowns to WakeWordActivationPolicy via the per-frame scores flow.
                        threshold = 1.01f,
                    )
                ),
                detectionCooldownMs = 0L,
            )
            wakeWordEngine = engine

            wakeWordDetectionJob = lifecycleScope.launch {
                engine.scores.collect { sample ->
                    if (!wakeWordActivationPolicy.shouldActivate(
                            score = sample.score,
                            nowMs = SystemClock.elapsedRealtime(),
                        )
                    ) {
                        return@collect
                    }
                    Log.i(
                        TAG,
                        "WAKE_WORD_DETECTED name=${sample.model.name} score=${sample.score} sensitivity=${wakeWordSensitivity.key}",
                    )
                    val handoffGeneration = wakeWordActivationPolicy.currentHandoffGeneration()
                    // Stop detector immediately and kick off Gemini Live WS connect right away
                    // in parallel with AudioRecord release (overlap cuts ~300 ms + ~700 ms).
                    wakeWordListening = false
                    wakeWordActivationPolicy.onListeningStopped()
                    engine.stop()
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
                                voiceViewModel.activateAfterWakeWord()
                            }
                        } finally {
                            if (wakeWordActivationPolicy.isHandoffCurrent(handoffGeneration)) {
                                wakeWordHandoffInProgress = false
                            }
                        }
                        // If activation could not leave IDLE (e.g. server disconnected or mic unavailable),
                        // resume listening cleanly so policy arms its re-arm cooldown instead of stalling.
                        if (
                            voiceViewModel.voiceState.value == VoiceState.IDLE &&
                            voiceInputEnabled && wakeWordForeground &&
                            wakeWordSensitivity.isEnabled &&
                            wakeWordActivationPolicy.isHandoffCurrent(handoffGeneration)
                        ) {
                            startWakeWordListening(engine)
                        }
                    }
                }
            }

            var lastObservedVoiceState = voiceViewModel.voiceState.value
            wakeWordStateJob = lifecycleScope.launch {
                voiceViewModel.voiceState.collect { state ->
                    val endedVoiceSession = lastObservedVoiceState != VoiceState.IDLE && state == VoiceState.IDLE
                    lastObservedVoiceState = state
                    if (endedVoiceSession) {
                        wakeWordActivationPolicy.onVoiceSessionEnded(SystemClock.elapsedRealtime())
                    }
                    if (state == VoiceState.IDLE && wakeWordForeground && voiceInputEnabled && wakeWordSensitivity.isEnabled) {
                        Log.i(TAG, "WAKE_WORD_LISTENING phrase=hey_treddy sensitivity=${wakeWordSensitivity.key}")
                        startWakeWordListening(engine)
                    } else {
                        wakeWordHandoffJob?.cancel()
                        wakeWordHandoffJob = null
                        wakeWordHandoffInProgress = false
                        wakeWordListening = false
                        wakeWordActivationPolicy.invalidatePendingHandoffs()
                        wakeWordActivationPolicy.onListeningStopped()
                        engine.stop()
                    }
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Wake-word prototype failed to initialize", e)
        }
    }

    private fun startWakeWordListening(engine: WakeWordEngine) {
        if (wakeWordListening || wakeWordHandoffInProgress) return
        if (!voiceInputEnabled || !wakeWordForeground || !wakeWordSensitivity.isEnabled) return
        try {
            wakeWordActivationPolicy.onListeningStarted(SystemClock.elapsedRealtime())
            engine.start()
            wakeWordListening = true
        } catch (e: Exception) {
            wakeWordListening = false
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
        wakeWordHandoffInProgress = false
        wakeWordListening = false
        wakeWordActivationPolicy.invalidatePendingHandoffs()
        wakeWordActivationPolicy.onListeningStopped()
        wakeWordEngine?.stop()
        voiceViewModel.cancelPendingWakeHandoff()
        super.onPause()
    }

    override fun onDestroy() {
        wakeWordHandoffJob?.cancel()
        wakeWordDetectionJob?.cancel()
        wakeWordStateJob?.cancel()
        wakeWordListening = false
        wakeWordActivationPolicy.onListeningStopped()
        wakeWordEngine?.release()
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
