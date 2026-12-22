package com.precor.treadmill

import android.Manifest
import android.content.Intent
import android.content.pm.ApplicationInfo
import androidx.compose.foundation.layout.fillMaxSize
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import android.view.WindowManager
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.lifecycleScope
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.service.WorkoutBleService
import com.precor.treadmill.ui.navigation.AppNavigation
import com.precor.treadmill.ui.theme.PrecorTreadmillTheme
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import com.precor.treadmill.ui.viewmodel.VoiceState
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import com.precor.treadmill.voice.OnnxWakeWordDetector
import com.precor.treadmill.voice.PreRollAudioBuffer
import com.precor.treadmill.voice.VoiceAudioFilter
import com.precor.treadmill.voice.VoiceAudioFilterConfig
import com.precor.treadmill.voice.VoiceAudioFilterMode
import com.precor.treadmill.voice.WakeWordSecondStageVerifier
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.voice.system1.LocalVoiceFeedback
import com.precor.treadmill.voice.system1.System1Decision
import com.precor.treadmill.voice.system1.System1Intent
import com.precor.treadmill.voice.system1.System1ParsedSlot
import com.precor.treadmill.voice.system1.System1SlotParser
import com.precor.treadmill.voice.system1.System1UtteranceEngine
import com.precor.treadmill.voice.system1.System1VoicePipeline
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.distinctUntilChanged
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
        const val ACTION_VOICE_AUDIO_FILTER = "com.precor.treadmill.VOICE_AUDIO_FILTER"
        /** Debug builds: `--es suite quick|belt|soak|walkaway [--ei soak_min N] [--ef mph X]`. */
        const val ACTION_TORTURE = "com.precor.treadmill.TORTURE"

        /** Started copies of this screen (main thread). A new copy starts before the old one stops. */
        private var startedCopies = 0
        private const val LOCAL_TTS_ECHO_TAIL_MS = 650L
        /** Speaker echo-tail delay on Gemini SPEAKING -> LISTENING before re-arming fast local commands. */
        private const val LIVE_SPEAKING_ECHO_TAIL_MS = 400L
    }

    private val treadmillViewModel: TreadmillViewModel by viewModel()
    private val voiceViewModel: VoiceViewModel by viewModel()
    private val serverPreferences: ServerPreferences by inject()
    private val stopFence: StopFence by inject()
    private val tortureRunner: com.precor.treadmill.torture.TortureRunner by inject()
    private val debuggable: Boolean
        get() = (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0
    private val blePermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions(),
    ) { results ->
        Log.i(TAG, "BLE/notification permission results: $results")
    }
    private val activityDestroyed = AtomicBoolean(false)
    private val pendingWakeDetector = AtomicReference<OnnxWakeWordDetector?>(null)
    private val pendingSystem1Pipeline = AtomicReference<System1VoicePipeline?>(null)
    private var wakeWordDetector: OnnxWakeWordDetector? = null
    @Volatile
    private var system1Pipeline: System1VoicePipeline? = null
    private var localVoiceFeedback: LocalVoiceFeedback? = null
    private var wakeWordInitJob: Job? = null
    private var system1InitJob: Job? = null
    private var wakeWordDetectionJob: Job? = null
    private var wakeWordStateJob: Job? = null
    private var wakeWordHandoffJob: Job? = null
    private var wakeWordStage2Job: Job? = null
    private var wakeWordRearmJob: Job? = null
    private var system1ResultJob: Job? = null
    private var system1PrewarmJob: Job? = null
    private var system1ContextJob: Job? = null
    private var system1CommandJob: Job? = null
    private var liveFastCommandJob: Job? = null
    private var toolCallObserverJob: Job? = null
    @Volatile
    private var liveFastCommandArmed = false
    private var lastObservedPostWake = false
    private var localTtsRearmJob: Job? = null
    private var wakeWordForeground = false
    // "Hey Treddy" answers only once someone has picked a profile (Home and Run), never on
    // "Who's walking?" or setup; set from AppNavigation as the screen changes.
    private var wakeWordScreenAllowed = false
    private var wakeWordListening = false
    private var wakeWordHandoffInProgress = false
    @Volatile
    private var wakeWordStage2InFlight = false
    private var localTtsSpeaking = false
    private var pendingPostWakeLocalTts = false
    private var voiceInputEnabled = false
    private var voiceInputPreferenceLoaded = false
    @Volatile
    private var wakeWordSensitivity = WakeWordSensitivity.DEFAULT
    private var wakeWordSensitivityLoaded = false
    private var handsFreeWorkoutCommands = false
    private var pendingVoiceToggleIntent = false
    private val wakeWordActivationPolicy = WakeWordActivationPolicy()
    private val preRollBuffer = PreRollAudioBuffer()
    private val postWakeFeedLock = Any()
    @Volatile
    private var postWakePrewarmFeedActive = false

    private fun stopPostWakePrewarmFeed() {
        synchronized(postWakeFeedLock) {
            postWakePrewarmFeedActive = false
        }
    }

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
                androidx.compose.foundation.layout.Box(androidx.compose.ui.Modifier.fillMaxSize()) {
                    AppNavigation(
                        onVoiceInputDisabled = ::disableVoiceInputImmediately,
                        onWakeWordScreenAllowed = ::setWakeWordScreenAllowed,
                    )
                    if (debuggable) {
                        com.precor.treadmill.ui.screens.debug.TortureStrip(
                            runner = tortureRunner,
                            modifier = androidx.compose.ui.Modifier.align(androidx.compose.ui.Alignment.TopCenter),
                        )
                    }
                }
            }
        }

        voiceViewModel.attachSpeechVadAssets(applicationContext.assets)
        observeVoiceInputPreference()
        observeActiveWorkoutBleService()
        requestBlePermissionsIfNeeded()

        // A recreated screen gets its old intent again: a torture run must not start twice.
        if (savedInstanceState == null || intent.action != ACTION_TORTURE) handleVoiceTestIntent(intent)
        // A torture run that died with the app left the link mode changed: put the owner's back.
        tortureRunner.recoverInterruptedRun { Log.i(TAG, "Restored transport mode $it after an interrupted torture run") }
    }

    private fun requestBlePermissionsIfNeeded() {
        val needed = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT) !=
                PackageManager.PERMISSION_GRANTED
            ) {
                needed += Manifest.permission.BLUETOOTH_CONNECT
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_SCAN) !=
                PackageManager.PERMISSION_GRANTED
            ) {
                needed += Manifest.permission.BLUETOOTH_SCAN
            }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
                PackageManager.PERMISSION_GRANTED
            ) {
                needed += Manifest.permission.POST_NOTIFICATIONS
            }
        }
        if (needed.isNotEmpty()) {
            blePermissionLauncher.launch(needed.toTypedArray())
        }
    }

    private fun observeActiveWorkoutBleService() {
        lifecycleScope.launch {
            combine(
                treadmillViewModel.activeWorkoutKeepAlive,
                treadmillViewModel.transportMode,
            ) { keepAlive, mode -> keepAlive && mode != SmartGattPort.MODE_WIFI_LEGACY }
                .distinctUntilChanged()
                .collect { shouldRunFgs ->
                    if (shouldRunFgs) {
                        WorkoutBleService.start(applicationContext)
                    } else {
                        WorkoutBleService.stop(applicationContext)
                    }
                }
        }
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
                    wakeWordStage2Job?.cancel()
                    wakeWordStage2Job = null
                    wakeWordStage2InFlight = false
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
            serverPreferences.wakeWordSensitivity.distinctUntilChanged().collect { key ->
                val wasEnabled = wakeWordSensitivity.isEnabled
                val sensitivity = WakeWordSensitivity.fromKey(key)
                wakeWordSensitivity = sensitivity
                wakeWordSensitivityLoaded = true
                wakeWordActivationPolicy.setSensitivity(sensitivity)
                if (!sensitivity.isEnabled) {
                    val exitedPostWake = voiceViewModel.exitPostWakeListening()
                    wakeWordHandoffJob?.cancel()
                    wakeWordHandoffJob = null
                    wakeWordStage2Job?.cancel()
                    wakeWordStage2Job = null
                    wakeWordStage2InFlight = false
                    wakeWordRearmJob?.cancel()
                    wakeWordRearmJob = null
                    wakeWordHandoffInProgress = false
                    wakeWordActivationPolicy.invalidatePendingHandoffs()
                    wakeWordActivationPolicy.onListeningStopped()
                    wakeWordDetector?.setActive(false)
                    wakeWordDetector?.reset()
                    if (exitedPostWake || wasEnabled) {
                        system1Pipeline?.reset()
                    }
                    if (!needsAudioTap) {
                        localTtsRearmJob?.cancel()
                        localTtsRearmJob = null
                        wakeWordListening = false
                        stopWakeWordCapture(releaseMicIfIdle = true)
                    } else if (voiceInputEnabled && wakeWordForeground) {
                        // Keep shared mic tap alive for Hands-Free / moving-belt Emergency Stop even with Wake Word OFF.
                        startWakeWordPrototype()
                    }
                } else if (voiceInputEnabled && wakeWordForeground) {
                    wakeWordDetector?.reset()
                    wakeWordDetector?.setActive(true)
                    if (wakeWordListening) {
                        // Mic tap stayed alive for Hands-Free while Wake Word was OFF;
                        // explicitly notify policy so cooldown/startup state arms cleanly.
                        wakeWordActivationPolicy.onListeningStarted(SystemClock.elapsedRealtime())
                    }
                    startWakeWordPrototype()
                }
            }
        }
        lifecycleScope.launch {
            serverPreferences.handsFreeWorkoutCommands.collect { enabled ->
                handsFreeWorkoutCommands = enabled
                syncSystem1RuntimeContext()
                if (!needsAudioTap) {
                    localTtsRearmJob?.cancel()
                    localTtsRearmJob = null
                    wakeWordListening = false
                    stopWakeWordCapture(releaseMicIfIdle = true)
                } else if (enabled && voiceInputEnabled && wakeWordForeground) {
                    startWakeWordPrototype()
                }
            }
        }
        system1ContextJob?.cancel()
        system1ContextJob = lifecycleScope.launch {
            voiceViewModel.liveWorkoutContext.collect {
                syncSystem1RuntimeContext()
                if (voiceInputEnabled && wakeWordForeground) {
                    if (needsAudioTap &&
                        ((!wakeWordListening && voiceViewModel.voiceState.value == VoiceState.IDLE) || wakeWordDetector == null)
                    ) {
                        startWakeWordPrototype()
                    } else if (!needsAudioTap && wakeWordListening && voiceViewModel.voiceState.value == VoiceState.IDLE) {
                        localTtsRearmJob?.cancel()
                        localTtsRearmJob = null
                        wakeWordListening = false
                        stopWakeWordCapture(releaseMicIfIdle = true)
                    }
                }
            }
        }
    }

    private val needsAudioTap: Boolean
        get() = wakeWordSensitivity.isEnabled || handsFreeWorkoutCommands || voiceViewModel.liveWorkoutContext.value.beltMoving

    private fun syncSystem1RuntimeContext() {
        val ctx = voiceViewModel.liveWorkoutContext.value
        val activeLive = liveFastCommandArmed &&
            voiceViewModel.isLiveListeningForFastCommands &&
            voiceInputEnabled && wakeWordForeground && !localTtsSpeaking
        system1Pipeline?.updateRuntimeContext(
            System1VoicePipeline.RuntimeContext(
                workoutActive = ctx.workoutActive,
                beltMoving = ctx.beltMoving,
                programPaused = ctx.programPaused,
                hadRecentTreddyTurn = voiceViewModel.hadRecentTreddyTurn(),
                handsFreeEnabled = handsFreeWorkoutCommands && voiceInputEnabled && wakeWordForeground,
                activeLiveListening = activeLive,
            ),
        )
    }

    private fun disableLiveFastCommandTap() {
        liveFastCommandJob?.cancel()
        liveFastCommandJob = null
        liveFastCommandArmed = false
        voiceViewModel.detachLiveFastCommandTap()
        syncSystem1RuntimeContext()
    }

    private fun scheduleLiveFastCommandTap(fromSpeaking: Boolean) {
        val sys1 = system1Pipeline
        if (sys1 == null || !sys1.isRouterAvailable) return
        if (!voiceInputEnabled || !wakeWordForeground || localTtsSpeaking) return
        if (!voiceViewModel.isLiveListeningForFastCommands) return
        if (liveFastCommandArmed && !fromSpeaking && !voiceViewModel.isGeminiAudioPlaying) {
            syncSystem1RuntimeContext()
            return
        }
        liveFastCommandJob?.cancel()
        liveFastCommandJob = lifecycleScope.launch {
            var waitedForAudio = fromSpeaking
            while (voiceViewModel.isGeminiAudioPlaying) {
                waitedForAudio = true
                delay(50L)
                if (!voiceInputEnabled || !wakeWordForeground || localTtsSpeaking ||
                    !voiceViewModel.isLiveListeningForFastCommands
                ) {
                    return@launch
                }
            }
            if (waitedForAudio) {
                delay(LIVE_SPEAKING_ECHO_TAIL_MS)
            }
            if (!voiceInputEnabled || !wakeWordForeground || localTtsSpeaking) return@launch
            if (!voiceViewModel.isLiveListeningForFastCommands || voiceViewModel.isGeminiAudioPlaying) return@launch
            var attached = voiceViewModel.attachLiveFastCommandTap { pcmBytes, len ->
                system1Pipeline?.submitPcm16(pcmBytes, len)
            }
            if (!attached) {
                delay(150L)
                if (voiceInputEnabled && wakeWordForeground && !localTtsSpeaking &&
                    voiceViewModel.isLiveListeningForFastCommands && !voiceViewModel.isGeminiAudioPlaying
                ) {
                    attached = voiceViewModel.attachLiveFastCommandTap { pcmBytes, len ->
                        system1Pipeline?.submitPcm16(pcmBytes, len)
                    }
                }
            }
            if (attached && voiceViewModel.isLiveListeningForFastCommands && !voiceViewModel.isGeminiAudioPlaying) {
                liveFastCommandArmed = true
                system1Pipeline?.reset()
                system1Pipeline?.setActive(true)
                syncSystem1RuntimeContext()
                Log.i(TAG, "SYS1_LIVE_FAST_ARMED fromSpeaking=$fromSpeaking waitedForAudio=$waitedForAudio")
            }
        }
    }

    private fun setWakeWordScreenAllowed(allowed: Boolean) {
        if (wakeWordScreenAllowed == allowed) return
        wakeWordScreenAllowed = allowed
        // Start the detector's flush and quiet-baseline over, so a "Hey Treddy" heard where wake
        // is off can't carry its streak onto the next screen and fire there.
        wakeWordDetector?.reset()
        wakeWordActivationPolicy.onListeningStopped()
        if (wakeWordListening) wakeWordActivationPolicy.onListeningStarted(SystemClock.elapsedRealtime())
        // A wake heard on Home that is still listening for its command ends when Home is left.
        if (!allowed) {
            stopPostWakePrewarmFeed()
            if (voiceViewModel.exitPostWakeListening()) system1Pipeline?.reset()
        }
    }

    private fun disableVoiceInputImmediately() {
        voiceInputEnabled = false
        pendingVoiceToggleIntent = false
        wakeWordHandoffJob?.cancel()
        wakeWordHandoffJob = null
        wakeWordStage2Job?.cancel()
        wakeWordStage2Job = null
        wakeWordStage2InFlight = false
        wakeWordRearmJob?.cancel()
        wakeWordRearmJob = null
        localTtsRearmJob?.cancel()
        localTtsRearmJob = null
        disableLiveFastCommandTap()
        wakeWordHandoffInProgress = false
        wakeWordListening = false
        wakeWordActivationPolicy.invalidatePendingHandoffs()
        wakeWordActivationPolicy.onListeningStopped()
        stopWakeWordCapture(releaseMicIfIdle = true)
    }

    private fun stopWakeWordCapture(releaseMicIfIdle: Boolean) {
        stopPostWakePrewarmFeed()
        wakeWordDetector?.setActive(false)
        wakeWordDetector?.reset()
        system1Pipeline?.setActive(false)
        system1Pipeline?.reset()
        preRollBuffer.clear()
        voiceViewModel.detachWakeWordTap(releaseIfIdle = releaseMicIfIdle)
    }

    private fun onLocalSpeechPlaybackChanged(speaking: Boolean) {
        lifecycleScope.launch {
            // Guard against stale Binder onStart(true) delivered after stopSpeaking() already cleared active ID.
            if (speaking && localVoiceFeedback?.isSpeakingNow != true) {
                return@launch
            }
            localTtsSpeaking = speaking
            if (speaking) {
                stopPostWakePrewarmFeed()
                localTtsRearmJob?.cancel()
                localTtsRearmJob = null
                wakeWordStage2Job?.cancel()
                wakeWordStage2Job = null
                wakeWordStage2InFlight = false
                voiceViewModel.exitPostWakeListening()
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
                        wakeWordForeground && voiceInputEnabled && needsAudioTap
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
                        detector.setActive(wakeWordSensitivity.isEnabled)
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
            ACTION_TORTURE -> {
                if (!debuggable) {
                    Log.w(TAG, "Ignoring TORTURE on non-debuggable build")
                    return
                }
                val suite = runCatching {
                    com.precor.treadmill.torture.Suite.valueOf(intent.getStringExtra("suite").orEmpty().uppercase())
                }.getOrNull() ?: run {
                    Log.w(TAG, "TORTURE: unknown suite ${intent.getStringExtra("suite")}")
                    return
                }
                val mph = intent.getFloatExtra("mph", com.precor.treadmill.torture.BeltGuard.DEFAULT_MPH.toFloat()).toDouble()
                val soakMin = intent.getIntExtra("soak_min", 45)
                val started = tortureRunner.start(suite, mph, soakMin)
                Log.i(TAG, "TORTURE $suite mph=$mph soak_min=$soakMin started=$started")
            }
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
            ACTION_VOICE_AUDIO_FILTER -> {
                val isDebuggable = (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0
                if (!isDebuggable) {
                    Log.w(TAG, "Ignoring VOICE_AUDIO_FILTER on non-debuggable build")
                    return
                }
                if (intent.hasExtra("mode")) {
                    val requested = VoiceAudioFilterMode.fromKey(intent.getStringExtra("mode"))
                    if (requested != null) {
                        VoiceAudioFilterConfig.mode = requested
                    } else {
                        Log.w(TAG, "Unknown VOICE_AUDIO_FILTER mode: ${intent.getStringExtra("mode")}")
                    }
                }
                if (intent.hasExtra("capture_next")) {
                    val captureNext = intent.getBooleanExtra("capture_next", false)
                    if (captureNext) {
                        val outFile = java.io.File(applicationContext.cacheDir, "voice_debug/last_session_raw.pcm")
                        VoiceAudioFilterConfig.armNextSessionRawCapture(outFile.absolutePath)
                    } else {
                        VoiceAudioFilterConfig.armNextSessionRawCapture(null)
                    }
                }
                Log.i(
                    TAG,
                    "VOICE_AUDIO_FILTER mode=${VoiceAudioFilterConfig.mode.key} captureNext=${VoiceAudioFilterConfig.isRawCaptureArmed}",
                )
            }
            else -> return
        }
    }

    /**
     * Native ONNX Runtime wake-word + System 1 (Silero VAD + local streaming STT + fast router)
     * running on the single shared [AudioCapture].
     *
     * Loads the lightweight [OnnxWakeWordDetector] FIRST (~0.3 s) so wake listening starts
     * immediately, then loads [System1VoicePipeline] (~2.4 s for Sherpa-ONNX STT) asynchronously
     * in the background and attaches it live to the shared audio fan-out.
     */
    private fun startWakeWordPrototype() {
        if (!voiceInputEnabled || !wakeWordSensitivityLoaded || !needsAudioTap) return
        wakeWordDetector?.let { detector ->
            if (voiceViewModel.voiceState.value == VoiceState.IDLE && wakeWordRearmJob?.isActive != true) {
                startWakeWordListening(detector)
            }
            if (system1Pipeline == null && system1InitJob?.isActive != true) {
                launchSystem1PipelineInit(detector)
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
            // Construct under NonCancellable and hand off through pendingWakeDetector so even if
            // lifecycleScope cancels before resuming on Main, either NonCancellable or onDestroy()
            // atomically closes the native session with zero leak.
            try {
                withContext(Dispatchers.Default + NonCancellable) {
                    val detector = OnnxWakeWordDetector(assetManager = applicationContext.assets)
                    pendingWakeDetector.getAndSet(detector)?.close()
                    if (activityDestroyed.get()) {
                        pendingWakeDetector.getAndSet(null)?.close()
                    }
                }
            } catch (e: Exception) {
                Log.e(TAG, "Native ONNX wake-word detector failed to initialize", e)
                return@launch
            }
            val detector = pendingWakeDetector.getAndSet(null) ?: return@launch

            if (!isActive || isDestroyed || isFinishing) {
                detector.close()
                return@launch
            }
            wakeWordDetector = detector
            if (localVoiceFeedback == null) {
                localVoiceFeedback = LocalVoiceFeedback(
                    context = applicationContext,
                    onSpeechPlaybackChanged = ::onLocalSpeechPlaybackChanged,
                    enableTts = false,
                )
            }

            // Load heavy System 1 (Silero VAD + Sherpa-ONNX STT + System 1 Router) asynchronously
            // so OnnxWakeWordDetector is live in ~0.3 s instead of blocking ~2.7 s on STT load.
            launchSystem1PipelineInit(detector)

            wakeWordDetectionJob = lifecycleScope.launch {
                detector.scores.collect { sample ->
                    if (!wakeWordSensitivity.isEnabled) return@collect
                    if (!wakeWordScreenAllowed) return@collect
                    if (wakeWordStage2InFlight) return@collect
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
                    val detectedAtMs = SystemClock.elapsedRealtime()
                    val activationPeak = maxOf(sample.score, wakeWordActivationPolicy.lastActivationPeakScore())
                    val handoffGeneration = wakeWordActivationPolicy.currentHandoffGeneration()
                    val wakeStopGen = stopFence.current()
                    wakeWordListening = false
                    wakeWordActivationPolicy.onListeningStopped()
                    detector.setActive(false)
                    detector.reset()

                    val activeSys1 = system1Pipeline
                    if (activationPeak >= WakeWordSecondStageVerifier.BYPASS_SCORE_THRESHOLD || activeSys1 == null) {
                        activateVerifiedWakeWord(detector, handoffGeneration, stage2DetectedAtMs = null)
                        return@collect
                    }

                    // Borderline Stage 1 spike (peak < 0.96): verify pre-roll buffer with one-shot
                    // zipformer-en-20M off Main before chiming, lighting the orb, or opening voice.
                    wakeWordStage2InFlight = true
                    wakeWordStage2Job?.cancel()
                    var launchedStage2Job: Job? = null
                    launchedStage2Job = lifecycleScope.launch(start = CoroutineStart.LAZY) {
                        val result = try {
                            WakeWordSecondStageVerifier.verify(
                                score = activationPeak,
                                peekPreRoll = {
                                    preRollBuffer.peekRecent(WakeWordSecondStageVerifier.STAGE2_PRE_ROLL_CHUNKS)
                                },
                                transcribe = { chunks, isCancelled ->
                                    activeSys1.transcribeOneShot(chunks, isCancelled)
                                },
                            )
                        } finally {
                            if (wakeWordStage2Job === launchedStage2Job) {
                                wakeWordStage2InFlight = false
                                wakeWordStage2Job = null
                            }
                        }
                        if (
                            !isActive || !wakeWordForeground || !voiceInputEnabled ||
                            !wakeWordSensitivity.isEnabled || !wakeWordScreenAllowed ||
                            localTtsSpeaking ||
                            !wakeWordActivationPolicy.isHandoffCurrent(handoffGeneration) ||
                            voiceViewModel.voiceState.value != VoiceState.IDLE ||
                            stopFence.isStale(wakeStopGen)
                        ) {
                            if (
                                isActive && wakeWordForeground && voiceInputEnabled &&
                                !localTtsSpeaking &&
                                needsAudioTap && voiceViewModel.voiceState.value == VoiceState.IDLE
                            ) {
                                wakeWordActivationPolicy.onStage2Rejected(SystemClock.elapsedRealtime())
                                rearmWakeDetectorOnlyAfterStage2(detector)
                            }
                            return@launch
                        }
                        if (!result.accepted) {
                            Log.i(
                                TAG,
                                "WAKE_WORD_STAGE2_REJECTED score=${"%.4f".format(activationPeak)} " +
                                    "reason=${result.matchReason} len=${result.transcriptLength} elapsedMs=${result.elapsedMs}",
                            )
                            wakeWordActivationPolicy.onStage2Rejected(SystemClock.elapsedRealtime())
                            rearmWakeDetectorOnlyAfterStage2(detector)
                            return@launch
                        }
                        Log.i(
                            TAG,
                            "WAKE_WORD_STAGE2_ACCEPTED score=${"%.4f".format(activationPeak)} " +
                                "decision=${result.decision} reason=${result.matchReason} " +
                                "len=${result.transcriptLength} elapsedMs=${result.elapsedMs}",
                        )
                        activateVerifiedWakeWord(detector, handoffGeneration, stage2DetectedAtMs = detectedAtMs)
                    }
                    wakeWordStage2Job = launchedStage2Job
                    launchedStage2Job.start()
                }
            }

            var lastObservedVoiceState = voiceViewModel.voiceState.value
            lastObservedPostWake = voiceViewModel.isPostWakeListening
            toolCallObserverJob?.cancel()
            toolCallObserverJob = lifecycleScope.launch {
                combine(
                    voiceViewModel.toolCallActive,
                    voiceViewModel.midUtteranceTurnActive,
                ) { tool, mid -> tool || mid }
                    .distinctUntilChanged()
                    .collect { suppressFast ->
                        if (suppressFast) {
                            disableLiveFastCommandTap()
                            system1Pipeline?.setActive(false)
                            system1Pipeline?.reset()
                        } else if (voiceViewModel.isLiveListeningForFastCommands) {
                            scheduleLiveFastCommandTap(fromSpeaking = false)
                        }
                    }
            }
            wakeWordStateJob = lifecycleScope.launch {
                voiceViewModel.voiceState.collect { state ->
                    val prevState = lastObservedVoiceState
                    val isPostWakeNow = state == VoiceState.LISTENING && voiceViewModel.isPostWakeListening
                    val endedVoiceSession = prevState != VoiceState.IDLE && state == VoiceState.IDLE
                    val endedPostWakeSession = lastObservedPostWake && state == VoiceState.IDLE
                    lastObservedVoiceState = state
                    lastObservedPostWake = isPostWakeNow
                    val playedTts = if (endedVoiceSession && !endedPostWakeSession) {
                        voiceViewModel.consumeLastSessionPlayedTts()
                    } else {
                        false
                    }
                    if (endedVoiceSession && !endedPostWakeSession) {
                        wakeWordActivationPolicy.onVoiceSessionEnded(
                            nowMs = SystemClock.elapsedRealtime(),
                            playedTts = playedTts,
                        )
                    } else if (endedPostWakeSession) {
                        // Cancel any in-flight local post-wake VAD window immediately (e.g. user tapped orb).
                        system1Pipeline?.reset()
                        if (!localTtsSpeaking) {
                            wakeWordActivationPolicy.onVoiceSessionEnded(
                                nowMs = SystemClock.elapsedRealtime(),
                                playedTts = false,
                            )
                        }
                    }
                    if (state == VoiceState.IDLE && wakeWordForeground && voiceInputEnabled && needsAudioTap) {
                        stopPostWakePrewarmFeed()
                        disableLiveFastCommandTap()
                        wakeWordRearmJob?.cancel()
                        if (endedVoiceSession && playedTts) {
                            // Wait out AudioPlayer's speaker echo tail with detector + VAD paused so zero
                            // TTS echo enters the ONNX ring buffers, then reset() and re-arm cleanly.
                            wakeWordRearmJob = lifecycleScope.launch {
                                delay(WakeWordActivationPolicy.POST_TTS_COOLDOWN_MS)
                                if (
                                    !localTtsSpeaking &&
                                    voiceViewModel.voiceState.value == VoiceState.IDLE &&
                                    wakeWordForeground && voiceInputEnabled && needsAudioTap
                                ) {
                                    startWakeWordListening(detector)
                                }
                            }
                        } else {
                            startWakeWordListening(detector)
                        }
                    } else if (isPostWakeNow) {
                        // Keep shared AudioCapture tap + System 1 post-wake capture alive while
                        // the orb shows instant LISTENING feedback.
                    } else {
                        stopPostWakePrewarmFeed()
                        wakeWordHandoffJob?.cancel()
                        wakeWordHandoffJob = null
                        wakeWordStage2Job?.cancel()
                        wakeWordStage2Job = null
                        wakeWordStage2InFlight = false
                        wakeWordRearmJob?.cancel()
                        wakeWordRearmJob = null
                        localTtsRearmJob?.cancel()
                        localTtsRearmJob = null
                        system1CommandJob?.cancel()
                        system1CommandJob = null
                        // Cancel any playing local confirmation TTS immediately when user taps Live mic.
                        localVoiceFeedback?.stopSpeaking()
                        localTtsSpeaking = false
                        pendingPostWakeLocalTts = false
                        wakeWordHandoffInProgress = false
                        wakeWordListening = false
                        wakeWordActivationPolicy.invalidatePendingHandoffs()
                        wakeWordActivationPolicy.onListeningStopped()
                        if (voiceViewModel.isLiveListeningForFastCommands) {
                            // Keep fast local System 1 safety & control commands armed during silent-speaker
                            // Gemini Live LISTENING/PROCESSING (400 ms echo-tail on SPEAKING -> LISTENING).
                            wakeWordDetector?.setActive(false)
                            wakeWordDetector?.reset()
                            preRollBuffer.clear()
                            voiceViewModel.detachWakeWordTap(releaseIfIdle = false)
                            if (prevState == VoiceState.SPEAKING) {
                                disableLiveFastCommandTap()
                                system1Pipeline?.setActive(false)
                                system1Pipeline?.reset()
                            }
                            scheduleLiveFastCommandTap(fromSpeaking = prevState == VoiceState.SPEAKING)
                        } else {
                            disableLiveFastCommandTap()
                            stopWakeWordCapture(releaseMicIfIdle = false)
                        }
                    }
                }
            }
        }
    }

    /**
     * Re-arms ONLY the wake-word detector after a Stage 2 rejection without resetting
     * [system1Pipeline] or clearing [preRollBuffer], so any concurrent hands-free STOP
     * or workout command in flight is never wiped.
     */
    private fun rearmWakeDetectorOnlyAfterStage2(detector: OnnxWakeWordDetector) {
        if (wakeWordListening || wakeWordHandoffInProgress || wakeWordStage2InFlight || localTtsSpeaking) return
        if (!voiceInputEnabled || !wakeWordForeground || !needsAudioTap) return
        if (voiceViewModel.voiceState.value != VoiceState.IDLE) return
        detector.reset()
        detector.setActive(wakeWordSensitivity.isEnabled)
        wakeWordActivationPolicy.onListeningStarted(SystemClock.elapsedRealtime())
        wakeWordListening = true
    }

    private fun activateVerifiedWakeWord(
        detector: OnnxWakeWordDetector,
        handoffGeneration: Long,
        stage2DetectedAtMs: Long? = null,
    ) {
        val activeSys1 = system1Pipeline
        // When Stage 2 ran (~160 ms), drain ONLY chunks captured strictly after Stage 1 detection
        // so same-breath speech ("Hey Treddy, stop") spoken during Stage 2 is preserved cleanly
        // without replaying "Hey Treddy" itself; on 0 ms bypass keep DIRECT_WAKE_CHUNKS.
        val drainTrailingForWake: () -> List<ByteArray> = {
            if (stage2DetectedAtMs != null) {
                preRollBuffer.drainSince(stage2DetectedAtMs)
            } else {
                preRollBuffer.drainRecent(PreRollAudioBuffer.DIRECT_WAKE_CHUNKS)
            }
        }
        // When System 1 ONNX router + VAD + local STT are available, evaluate post-wake
        // speech locally first (< 250 ms direct commands without opening Gemini; seamless
        // full-utterance escalation to Gemini Live on ESCALATE_SYS2 / low confidence).
        if (activeSys1 != null && activeSys1.isRouterAvailable) {
            stopPostWakePrewarmFeed()
            if (!voiceViewModel.enterPostWakeListening()) {
                if (voiceViewModel.voiceState.value == VoiceState.IDLE) {
                    startWakeWordListening(detector)
                }
                return
            }
            localVoiceFeedback?.playAckEarcon()
            // Atomically drain trailing pre-roll, seed prewarmUtteranceBuffer, start System 1
            // post-wake capture, and enable live post-wake PCM forwarding with zero dropped or
            // duplicated 128 ms chunks across either ready-socket or cold-fallback paths.
            synchronized(postWakeFeedLock) {
                val drained = drainTrailingForWake()
                voiceViewModel.seedPostWakePrewarmAudio(drained)
                activeSys1.beginPostWakeCapture(drained)
                postWakePrewarmFeedActive = true
            }
            syncSystem1RuntimeContext()
            return
        }

        // Direct handoff to System 2 (Gemini Live) when System 1 router isn't ready yet.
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
                            val fallbackFilter = VoiceAudioFilter()
                            drainTrailingForWake().map { pcm ->
                                Base64.encodeToString(fallbackFilter.filterCopy(pcm), Base64.NO_WRAP)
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
                needsAudioTap &&
                wakeWordActivationPolicy.isHandoffCurrent(handoffGeneration)
            ) {
                startWakeWordListening(detector)
            }
        }
    }

    private fun launchSystem1PipelineInit(detector: OnnxWakeWordDetector) {
        if (system1Pipeline != null || system1InitJob?.isActive == true) return
        system1InitJob = lifecycleScope.launch {
            try {
                withContext(Dispatchers.Default + NonCancellable) {
                    val sys1 = System1VoicePipeline.tryCreate(
                        assetManager = applicationContext.assets,
                        stopFence = stopFence,
                        hadRecentTreddyTurnProvider = { voiceViewModel.hadRecentTreddyTurn() },
                    )
                    if (sys1 != null) {
                        pendingSystem1Pipeline.getAndSet(sys1)?.close()
                        if (activityDestroyed.get()) {
                            pendingSystem1Pipeline.getAndSet(null)?.close()
                        }
                    }
                }
            } catch (e: Exception) {
                Log.e(TAG, "System 1 voice pipeline failed to initialize", e)
                return@launch
            }
            val sys1 = pendingSystem1Pipeline.getAndSet(null) ?: return@launch
            if (!isActive || isDestroyed || isFinishing || activityDestroyed.get()) {
                sys1.close()
                return@launch
            }
            system1Pipeline = sys1
            syncSystem1RuntimeContext()
            if (wakeWordListening && !localTtsSpeaking && voiceViewModel.voiceState.value == VoiceState.IDLE) {
                sys1.reset()
                sys1.setActive(true)
            } else if (!localTtsSpeaking && voiceViewModel.isLiveListeningForFastCommands) {
                scheduleLiveFastCommandTap(fromSpeaking = false)
            }

            system1PrewarmJob?.cancel()
            system1PrewarmJob = lifecycleScope.launch {
                sys1.prewarmEvents.collect {
                    if (voiceInputEnabled && wakeWordForeground && wakeWordScreenAllowed && voiceViewModel.isPostWakeListening) {
                        voiceViewModel.prewarmSystem2()
                    }
                }
            }

            system1ResultJob?.cancel()
            system1ResultJob = lifecycleScope.launch {
                sys1.results.collect { result ->
                    if (!voiceInputEnabled || !wakeWordForeground) return@collect
                    val inPostWakeUi = voiceViewModel.isPostWakeListening
                    val hasActiveLiveSession = voiceViewModel.voiceState.value != VoiceState.IDLE && !inPostWakeUi
                    val inActiveLiveFast = !result.postWakeWord && voiceViewModel.isLiveListeningForFastCommands
                    val isSafetyStopOrPause =
                        result.decision is System1Decision.ExecuteLocal &&
                            (result.decision.intent == System1Intent.STOP || result.decision.intent == System1Intent.PAUSE)
                    if (result.postWakeWord) {
                        // Drop stale buffered post-wake results if the user already cancelled via orb tap / pause.
                        if (!inPostWakeUi) return@collect
                        if (!wakeWordSensitivity.isEnabled || !wakeWordScreenAllowed) {
                            voiceViewModel.exitPostWakeListening()
                            return@collect
                        }
                    } else {
                        // Never drop a hands-free safety STOP/PAUSE that raced enterPostWakeListening()
                        // OR a Live-session STOP/PAUSE that raced SPEAKING / toolCallStart!
                        val allowHandsFreeDuringPostWake = inPostWakeUi && isSafetyStopOrPause
                        val allowLiveSafetyStop = isSafetyStopOrPause && hasActiveLiveSession
                        if (!inActiveLiveFast && !allowLiveSafetyStop) {
                            if (voiceViewModel.voiceState.value != VoiceState.IDLE && !allowHandsFreeDuringPostWake) {
                                return@collect
                            }
                            if (inPostWakeUi && !isSafetyStopOrPause) return@collect
                            val allowBeltMovingEmergencyStop =
                                result.decision is System1Decision.ExecuteLocal &&
                                    result.decision.intent == System1Intent.STOP &&
                                    voiceViewModel.liveWorkoutContext.value.beltMoving
                            if (!allowBeltMovingEmergencyStop &&
                                (!handsFreeWorkoutCommands || !voiceViewModel.liveWorkoutContext.value.workoutActive)
                            ) {
                                return@collect
                            }
                        } else if (inActiveLiveFast && !isSafetyStopOrPause && voiceViewModel.isGeminiAudioPlaying) {
                            // Never let Gemini's own speaker output trigger non-safety belt controls or dismiss.
                            return@collect
                        } else if ((inActiveLiveFast || hasActiveLiveSession) &&
                            result.decision is System1Decision.ExecuteLocal &&
                            !isSafetyStopOrPause
                        ) {
                            // Never let a buffered hands-free non-safety control (e.g. SPEED_UP) preempt
                            // an active Gemini Live session.
                            return@collect
                        }
                    }
                    when (val decision = result.decision) {
                        is System1Decision.ExecuteLocal -> {
                            val liveCtx = voiceViewModel.liveWorkoutContext.value
                            val shouldEscalateOverrideFor2B = result.postWakeWord &&
                                liveCtx.hasUpcomingStructuredStages &&
                                when (decision.intent) {
                                    System1Intent.SET_SPEED -> {
                                        val target = (decision.slot as? System1ParsedSlot.Speed)?.mph
                                        target != null && target > 0.0
                                    }
                                    System1Intent.SPEED_UP, System1Intent.SPEED_DOWN -> {
                                        val delta = (decision.slot as? System1ParsedSlot.SpeedDelta)?.deltaMph
                                        val target = delta?.let { liveCtx.speedMph + it }
                                        target != null && target > 0.05 && target <= System1SlotParser.MAX_SPEED_MPH + 1e-6
                                    }
                                    System1Intent.SET_INCLINE -> true
                                    System1Intent.INCLINE_UP, System1Intent.INCLINE_DOWN -> {
                                        val delta = (decision.slot as? System1ParsedSlot.InclineDelta)?.deltaPercent
                                        delta != null && (liveCtx.inclinePct + delta) in
                                            (System1SlotParser.MIN_INCLINE_PCT - 1e-6)..(System1SlotParser.MAX_INCLINE_PCT + 1e-6)
                                    }
                                    else -> false
                                }
                            if (shouldEscalateOverrideFor2B) {
                                escalateSystem1ResultToLive(
                                    result = result,
                                    reason = "structured_override_clarify_live",
                                    detector = detector,
                                    sys1 = sys1,
                                )
                                return@collect
                            }
                            val preemptActiveLive = inActiveLiveFast || (!result.postWakeWord && isSafetyStopOrPause && hasActiveLiveSession)
                            Log.i(
                                TAG,
                                "SYS1_LOCAL intent=${decision.intent} conf=${"%.2f".format(decision.confidence)} " +
                                    "liveFast=$preemptActiveLive recovered=${result.recoveredByOneShot}",
                            )
                            val rearmPostSession = result.postWakeWord || preemptActiveLive
                            if (preemptActiveLive) {
                                // Preempt Gemini Live FIRST so WS closes immediately (zero double-execution,
                                // zero audio collision), then execute the local command & confirm locally.
                                stopPostWakePrewarmFeed()
                                disableLiveFastCommandTap()
                                voiceViewModel.dismissVoiceSession()
                            } else if (result.postWakeWord || (inPostWakeUi && isSafetyStopOrPause)) {
                                stopPostWakePrewarmFeed()
                                voiceViewModel.exitPostWakeListening()
                            }
                            if (decision.intent == System1Intent.STOP || decision.intent == System1Intent.PAUSE) {
                                // Safety priority: trip StopFence + cancel any in-flight non-stop command
                                // and dispatch STOP/PAUSE immediately without head-of-line blocking.
                                // Keep the HTTP call NonCancellable while keeping confirmation TTS cancellable
                                // on pause/Live transition.
                                stopFence.trip()
                                system1CommandJob?.cancel()
                                system1CommandJob = lifecycleScope.launch {
                                    val outcome = withContext(NonCancellable) {
                                        voiceViewModel.executeLocalSystem1CommandWithOutcome(
                                            intent = decision.intent,
                                            slot = decision.slot,
                                        )
                                    }
                                    if (!isActive) return@launch
                                    if (outcome.succeeded) {
                                        localVoiceFeedback?.playAckEarcon()
                                    } else if (outcome.message.isNotEmpty()) {
                                        Toast.makeText(this@MainActivity, outcome.message, Toast.LENGTH_SHORT).show()
                                    }
                                    if (rearmPostSession) {
                                        rearmAfterLocalSystem1(detector)
                                    }
                                }
                                return@collect
                            }
                            if (stopFence.isStale(result.stopGeneration)) {
                                if (rearmPostSession) rearmAfterLocalSystem1(detector)
                                return@collect
                            }
                            // Launch non-stop HTTP dispatch off the collect loop so STOP/PAUSE can preempt immediately.
                            system1CommandJob = lifecycleScope.launch {
                                val outcome = voiceViewModel.executeLocalSystem1CommandWithOutcome(
                                    intent = decision.intent,
                                    slot = decision.slot,
                                    expectedStopGeneration = result.stopGeneration,
                                )
                                if (!isActive) return@launch
                                if (outcome.succeeded) {
                                    localVoiceFeedback?.playAckEarcon()
                                } else if (outcome.message.isNotEmpty()) {
                                    Toast.makeText(this@MainActivity, outcome.message, Toast.LENGTH_SHORT).show()
                                }
                                if (rearmPostSession) {
                                    rearmAfterLocalSystem1(detector)
                                }
                            }
                        }
                        is System1Decision.SpeakStatus -> {
                            // Only escalate status queries when explicitly post-wake ("Hey Treddy, ...");
                            // never open an unprompted Gemini Live session from hands-free chatter.
                            if (result.postWakeWord) {
                                escalateSystem1ResultToLive(
                                    result = result,
                                    reason = "status_query_live_voice",
                                    detector = detector,
                                    sys1 = sys1,
                                )
                            }
                        }
                        is System1Decision.RefuseUnsafe -> {
                            Log.w(TAG, "SYS1_REFUSED_UNSAFE: ${decision.reason}")
                            if (result.postWakeWord) {
                                stopPostWakePrewarmFeed()
                                voiceViewModel.exitPostWakeListening()
                            }
                            Toast.makeText(this@MainActivity, "Out of safe range", Toast.LENGTH_SHORT).show()
                            if (result.postWakeWord) {
                                rearmAfterLocalSystem1(detector)
                            }
                        }
                        is System1Decision.DismissSession -> {
                            Log.i(TAG, "SYS1_DISMISS reason=${decision.reason}")
                            stopPostWakePrewarmFeed()
                            if (inActiveLiveFast) disableLiveFastCommandTap()
                            voiceViewModel.dismissVoiceSession()
                            if (decision.reason != "post_wake_silence_timeout") {
                                localVoiceFeedback?.playAckEarcon()
                            }
                            rearmAfterLocalSystem1(detector)
                        }
                        is System1Decision.Ignore -> {
                            if (result.postWakeWord) {
                                stopPostWakePrewarmFeed()
                                voiceViewModel.exitPostWakeListening()
                                rearmAfterLocalSystem1(detector)
                            }
                        }
                        is System1Decision.EscalateToSystem2 -> {
                            escalateSystem1ResultToLive(
                                result = result,
                                reason = decision.reason,
                                detector = detector,
                                sys1 = sys1,
                            )
                        }
                    }
                }
            }
        }
    }

    private fun escalateSystem1ResultToLive(
        result: com.precor.treadmill.voice.system1.System1PipelineResult,
        reason: String,
        detector: OnnxWakeWordDetector,
        sys1: System1VoicePipeline,
    ) {
        // P0 #3: drop pre-stop speech escalation if a Stop/Pause tripped StopFence
        // so Gemini cannot stamp a pre-stop command with a fresh post-stop epoch.
        if (stopFence.isStale(result.stopGeneration)) {
            Log.i(TAG, "SYS1_ESCALATE dropped (stale after stop)")
            stopPostWakePrewarmFeed()
            voiceViewModel.exitPostWakeListening()
            rearmAfterLocalSystem1(detector)
            return
        }
        val fastText = result.transcript.takeIf {
            System1UtteranceEngine.shouldUseFastTextEscalation(
                transcript = it,
                reason = reason,
                truncated = result.truncatedByMaxLength,
                midUtterance = result.midUtteranceEscalation,
            )
        }
        Log.i(
            TAG,
            "SYS1_ESCALATE reason=$reason mode=${if (fastText != null) "text" else "pcm"} " +
                "midUtterance=${result.midUtteranceEscalation} chunks=${result.utterancePcmChunks.size}",
        )
        lastObservedPostWake = false
        wakeWordListening = false
        wakeWordActivationPolicy.onListeningStopped()
        detector.setActive(false)
        detector.reset()
        sys1.setActive(false)
        sys1.reset()
        val utteranceChunks = result.utterancePcmChunks
        val endedAtMs = result.endedAtMs
        voiceViewModel.activateAfterWakeWord(
            initialStopGeneration = result.stopGeneration,
            escalatedText = fastText,
            vadEndMs = result.vadEndMs,
            midUtterance = result.midUtteranceEscalation,
            drainPreRollBase64 = {
                val trailingFilter = VoiceAudioFilter()
                val trailingSinceEndpoint = preRollBuffer.drainSince(endedAtMs).map { pcm ->
                    trailingFilter.filterCopy(pcm)
                }
                // Fast-text mode already sends the utterance transcript as text,
                // so preserve ONLY trailing audio spoken after VAD endpoint
                // (e.g. immediate "no, stop!" barge-in) instead of replaying utteranceChunks.
                val chunksToSend = if (fastText != null) {
                    trailingSinceEndpoint
                } else {
                    utteranceChunks + trailingSinceEndpoint
                }
                chunksToSend.map { pcm ->
                    Base64.encodeToString(pcm, Base64.NO_WRAP)
                }
            },
        )
        stopPostWakePrewarmFeed()
        preRollBuffer.clear()
        if (voiceViewModel.isPostWakeListening) {
            voiceViewModel.exitPostWakeListening()
        }
        if (voiceViewModel.voiceState.value == VoiceState.IDLE) {
            rearmAfterLocalSystem1(detector)
        }
    }

    private fun rearmAfterLocalSystem1(detector: OnnxWakeWordDetector) {
        if (
            !localTtsSpeaking &&
            voiceViewModel.voiceState.value == VoiceState.IDLE &&
            wakeWordForeground && voiceInputEnabled && needsAudioTap
        ) {
            wakeWordActivationPolicy.onVoiceSessionEnded(
                nowMs = SystemClock.elapsedRealtime(),
                playedTts = false,
            )
            startWakeWordListening(detector)
        }
    }

    private fun startWakeWordListening(detector: OnnxWakeWordDetector) {
        if (wakeWordListening || wakeWordHandoffInProgress || wakeWordStage2InFlight || localTtsSpeaking) return
        if (!voiceInputEnabled || !wakeWordForeground || !needsAudioTap) return
        if (voiceViewModel.voiceState.value != VoiceState.IDLE) return
        try {
            preRollBuffer.clear()
            detector.reset()
            detector.setActive(wakeWordSensitivity.isEnabled)
            system1Pipeline?.reset()
            system1Pipeline?.setActive(true)
            syncSystem1RuntimeContext()
            wakeWordActivationPolicy.onListeningStarted(SystemClock.elapsedRealtime())
            val attached = voiceViewModel.attachWakeWordTap(
                onDeadAudioCapture = {
                    lifecycleScope.launch {
                        voiceViewModel.exitPostWakeListening()
                        wakeWordListening = false
                        wakeWordActivationPolicy.onListeningStopped()
                    }
                },
            ) { pcmBytes, len ->
                val nowMs = SystemClock.elapsedRealtime()
                val feedPostWake: Boolean
                synchronized(postWakeFeedLock) {
                    preRollBuffer.push(pcmBytes, len, nowMs)
                    feedPostWake = postWakePrewarmFeedActive
                }
                if (feedPostWake) {
                    voiceViewModel.submitPostWakePcm16(pcmBytes, len)
                }
                if (wakeWordSensitivity.isEnabled) {
                    detector.submitPcm16(pcmBytes, len)
                }
                system1Pipeline?.submitPcm16(pcmBytes, len)
            }
            if (attached) {
                wakeWordListening = true
                Log.i(TAG, "WAKE_WORD_LISTENING phrase=hey_treddy sensitivity=${wakeWordSensitivity.key} handsFree=$handsFreeWorkoutCommands")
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

    override fun onStart() {
        super.onStart()
        startedCopies++
        treadmillViewModel.onActivityStarted(System.identityHashCode(this))
    }

    override fun onResume() {
        super.onResume()
        wakeWordForeground = true
        syncSystem1RuntimeContext()
        if (voiceInputEnabled) startWakeWordPrototype()
    }

    override fun onStop() {
        // A torture run needs the app in front; leaving ends it, and the belt guard stops the belt.
        // Another copy of this screen coming to the front is not leaving.
        startedCopies--
        if (startedCopies <= 0 && !isChangingConfigurations && tortureRunner.isActive()) tortureRunner.cancel()
        treadmillViewModel.onActivityStopped(System.identityHashCode(this))
        super.onStop()
    }

    override fun onPause() {
        wakeWordForeground = false
        syncSystem1RuntimeContext()
        wakeWordHandoffJob?.cancel()
        wakeWordHandoffJob = null
        wakeWordStage2Job?.cancel()
        wakeWordStage2Job = null
        wakeWordStage2InFlight = false
        wakeWordRearmJob?.cancel()
        wakeWordRearmJob = null
        localTtsRearmJob?.cancel()
        localTtsRearmJob = null
        system1CommandJob?.cancel()
        system1CommandJob = null
        disableLiveFastCommandTap()
        // P0 #1: stop local TTS and clear localTtsSpeaking so resume can never stay stuck muted.
        localVoiceFeedback?.stopSpeaking()
        localTtsSpeaking = false
        pendingPostWakeLocalTts = false
        wakeWordHandoffInProgress = false
        wakeWordListening = false
        wakeWordActivationPolicy.invalidatePendingHandoffs()
        wakeWordActivationPolicy.onListeningStopped()
        // Cancel any wake-triggered CONNECTING session FIRST so userActivated/voiceState
        // return to IDLE before releasing the shared AudioRecord below.
        voiceViewModel.cancelPendingWakeHandoff()
        // P1 #11: tear down any active Live voice session (LISTENING/SPEAKING) on backgrounding.
        voiceViewModel.onActivityPaused()
        stopWakeWordCapture(releaseMicIfIdle = true)
        super.onPause()
    }

    override fun onDestroy() {
        activityDestroyed.set(true)
        wakeWordInitJob?.cancel()
        system1InitJob?.cancel()
        wakeWordHandoffJob?.cancel()
        wakeWordStage2Job?.cancel()
        wakeWordStage2InFlight = false
        wakeWordRearmJob?.cancel()
        localTtsRearmJob?.cancel()
        wakeWordDetectionJob?.cancel()
        wakeWordStateJob?.cancel()
        system1PrewarmJob?.cancel()
        system1ResultJob?.cancel()
        system1ContextJob?.cancel()
        system1CommandJob?.cancel()
        liveFastCommandJob?.cancel()
        toolCallObserverJob?.cancel()
        liveFastCommandArmed = false
        wakeWordListening = false
        localTtsSpeaking = false
        pendingPostWakeLocalTts = false
        wakeWordActivationPolicy.onListeningStopped()
        stopWakeWordCapture(releaseMicIfIdle = true)
        pendingSystem1Pipeline.getAndSet(null)?.close()
        pendingWakeDetector.getAndSet(null)?.close()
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
