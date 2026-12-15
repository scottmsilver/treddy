package com.precor.treadmill.ui.viewmodel

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.precor.treadmill.ble.BleTreadmillEngine
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.CoachChat
import com.precor.treadmill.data.remote.DeviceConnectionActivityTracker
import com.precor.treadmill.data.remote.DirectGeminiCoach
import com.precor.treadmill.data.remote.FlightRecorder
import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.PauseCommandGate
import com.precor.treadmill.data.remote.PauseResumeController
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillToolExecutor
import com.precor.treadmill.data.remote.WorkoutSessionNotes
import com.precor.treadmill.data.remote.replaceRunningProgramAtomically
import com.precor.treadmill.data.remote.toastText
import com.precor.treadmill.di.AppJson
import com.precor.treadmill.data.remote.TreadmillWebSocket
import com.precor.treadmill.data.remote.models.*
import com.precor.treadmill.data.remote.models.Profile
import com.precor.treadmill.discovery.BleDhcpRecoveryGate
import com.precor.treadmill.discovery.BleTreadmillDiscovery
import com.precor.treadmill.discovery.selectRecoveredServerUrl
import com.precor.treadmill.voice.GeminiDefaults
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import com.precor.treadmill.ui.util.LeadingGuard
import com.precor.treadmill.ui.util.TrailingDebounce
import com.precor.treadmill.ui.util.fmtDur
import com.precor.treadmill.ui.util.paceDisplay
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.*
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.*

// --- Client state data classes ---

data class TreadmillStatus(
    val proxy: Boolean = true,
    val emulate: Boolean = false,
    val emuSpeed: Int = 0,       // tenths of mph
    val emuIncline: Double = 0.0,  // percent (0.5 steps)
    val speed: Double? = null,   // live motor speed mph
    val incline: Double? = null, // live motor incline percent
    val motor: Map<String, String> = emptyMap(),
    val treadmillConnected: Boolean = false,
    val heartRate: Int = 0,
    val hrmConnected: Boolean = false,
    val hrmDevice: String = "",
)

data class SessionState(
    val active: Boolean = false,
    val elapsed: Double = 0.0,
    val distance: Double = 0.0,
    val vertFeet: Double = 0.0,
    val calories: Double = 0.0,
    val wallStartedAt: String = "",
    val endReason: String? = null,
)

data class ProgramState(
    val program: Program? = null,
    val running: Boolean = false,
    val paused: Boolean = false,
    val completed: Boolean = false,
    val currentInterval: Int = 0,
    val intervalElapsed: Double = 0.0,
    val totalElapsed: Double = 0.0,
    val totalDuration: Double = 0.0,
)

data class KVEntry(
    val ts: String,
    val src: String,
    val key: String,
    val value: String,
)

data class ConnectionUiStatus(
    val connected: Boolean = false,
    val activeTransportLabel: String = "BLE Auto",
    val detailText: String = "Connecting…",
    val badgeText: String = "Connecting",
    val isProbing: Boolean = false,
)

internal fun formatConnectionUiStatus(
    selectedMode: String,
    resolvedTransport: String,
    connected: Boolean,
    bridgeUrl: String,
): ConnectionUiStatus {
    val cleanBridge = bridgeUrl.trim().ifEmpty { ServerPreferences.DEFAULT_BLE_BRIDGE_URL }
    if (selectedMode == SmartGattPort.MODE_WIFI_LEGACY) {
        return ConnectionUiStatus(
            connected = connected,
            activeTransportLabel = "Wi-Fi",
            detailText = if (connected) "Connected over Wi-Fi" else "Disconnected",
            badgeText = if (connected) "Connected" else "Offline",
        )
    }
    if (resolvedTransport == SmartGattPort.TRANSPORT_PROBING && !connected) {
        return ConnectionUiStatus(
            connected = false,
            activeTransportLabel = "Direct BLE",
            detailText = "Scanning nearby over Bluetooth…",
            badgeText = "Scanning",
            isProbing = true,
        )
    }
    val effective = when {
        resolvedTransport == "ble_direct" || selectedMode == SmartGattPort.MODE_BLE_DIRECT -> "ble_direct"
        resolvedTransport == "ble_bridge" || selectedMode == SmartGattPort.MODE_BLE_BRIDGE -> "ble_bridge"
        else -> SmartGattPort.MODE_BLE_AUTO
    }
    return when (effective) {
        "ble_direct" -> ConnectionUiStatus(
            connected = connected,
            activeTransportLabel = "Direct BLE",
            detailText = if (connected) "Connected directly over Bluetooth" else "Connecting over Bluetooth…",
            badgeText = if (connected) "Connected" else "Connecting",
        )
        "ble_bridge" -> ConnectionUiStatus(
            connected = connected,
            activeTransportLabel = "Pi Bridge",
            detailText = if (connected) "Connected via $cleanBridge" else "Connecting to $cleanBridge…",
            badgeText = if (connected) "Connected" else "Connecting",
        )
        else -> ConnectionUiStatus(
            connected = connected,
            activeTransportLabel = "BLE Auto",
            detailText = if (connected) "Connected" else "Connecting…",
            badgeText = if (connected) "Connected" else "Connecting",
        )
    }
}

// --- Derived state ---

data class DerivedSession(
    val active: Boolean,
    val elapsed: Double,
    val displayElapsed: Double,
    val elapsedDisplay: String,
    val distance: Double,
    val distDisplay: String,
    val vertFeet: Double,
    val vertDisplay: String,
    val calories: Double,
    val caloriesDisplay: String,
    val pace: String,
    val speedMph: Double,
    val endReason: String?,
)

data class ElevationSegment(val x: Float, val w: Float, val y: Float)

data class DerivedProgram(
    val program: Program?,
    val running: Boolean,
    val paused: Boolean,
    val completed: Boolean,
    val currentInterval: Int,
    val intervalElapsed: Double,
    val totalElapsed: Double,
    val totalDuration: Double,
    val currentIv: Interval?,
    val nextIv: Interval?,
    val ivRemaining: Double,
    val totalRemaining: Double,
    val ivPct: Double,
    val timelinePos: Double,
    // Elevation profile data
    val segments: List<ElevationSegment>,
    val elevPosX: Float,
    val elevPosY: Float,
    val maxIncline: Double,
    val yAxisMax: Float,
    val intervalCount: Int,
    val intervalBoundaryXs: FloatArray,
) {
    override fun equals(other: Any?): Boolean {
        if (this === other) return true
        if (other !is DerivedProgram) return false
        return program == other.program && running == other.running && paused == other.paused &&
                completed == other.completed && currentInterval == other.currentInterval &&
                intervalElapsed == other.intervalElapsed && totalElapsed == other.totalElapsed &&
                totalDuration == other.totalDuration && currentIv == other.currentIv &&
                nextIv == other.nextIv && ivRemaining == other.ivRemaining &&
                totalRemaining == other.totalRemaining && ivPct == other.ivPct &&
                timelinePos == other.timelinePos && segments == other.segments &&
                elevPosX == other.elevPosX &&
                elevPosY == other.elevPosY && maxIncline == other.maxIncline && yAxisMax == other.yAxisMax &&
                intervalCount == other.intervalCount &&
                intervalBoundaryXs.contentEquals(other.intervalBoundaryXs)
    }

    override fun hashCode(): Int = program.hashCode() + running.hashCode() + totalElapsed.hashCode() +
            currentInterval.hashCode() + intervalCount.hashCode()
}

// --- Elevation profile constants (match useProgram.ts) ---
private const val ELEV_W = 400f
private const val ELEV_H = 140f
private const val ELEV_PAD = 10f
private const val MAX_KV_LOG = 500
private const val DIRTY_GRACE_MS = 500L
private const val TAG = "TreadmillVM"
private const val TIMER_BLEND = 0.15       // 15% correction per server update (~1Hz)
private const val TIMER_SNAP_MS = 2000L    // snap if drift > 2s (unpause, initial state)

data class ScheduleOverrideBanner(
    val holdSummary: String,
)

class TreadmillViewModel(
    private val api: TreadmillApi,
    private val webSocket: TreadmillWebSocket,
    private val prefs: ServerPreferences,
    private val geminiDirectClient: GeminiDirectClient? = null,
    private val bleDiscovery: BleTreadmillDiscovery? = null,
    private val stopFence: StopFence = StopFence(),
    private val timelineState: ActiveRunTimelineState = ActiveRunTimelineState(),
    private val workoutSessionNotes: WorkoutSessionNotes = WorkoutSessionNotes(),
    private val connectionActivityTracker: DeviceConnectionActivityTracker = DeviceConnectionActivityTracker(),
    private val pauseCommandGate: PauseCommandGate = PauseCommandGate(),
    private val flightRecorder: FlightRecorder? = null,
    private val bleEngine: BleTreadmillEngine? = null,
) : ViewModel() {

    // --- Core state ---
    private val _status = MutableStateFlow(TreadmillStatus())
    val status: StateFlow<TreadmillStatus> = _status.asStateFlow()

    private val _session = MutableStateFlow(SessionState())
    val session: StateFlow<SessionState> = _session.asStateFlow()

    private val _program = MutableStateFlow(ProgramState())
    val program: StateFlow<ProgramState> = _program.asStateFlow()

    private val _kvLog = MutableStateFlow<List<KVEntry>>(emptyList())
    val kvLog: StateFlow<List<KVEntry>> = _kvLog.asStateFlow()

    private val _transportMode = MutableStateFlow(ServerPreferences.DEFAULT_TRANSPORT_MODE)
    val transportMode: StateFlow<String> = _transportMode.asStateFlow()

    /** True while a workout or belt motion is active — keeps WorkoutBleService FGS & BLE alive across screen-dim. */
    val activeWorkoutKeepAlive: StateFlow<Boolean> = combine(_program, _status) { pgm, stat ->
        pgm.running || pgm.paused || stat.emuSpeed > 0
    }.distinctUntilChanged().stateIn(viewModelScope, SharingStarted.Eagerly, false)

    val wsConnected: StateFlow<Boolean> = if (bleEngine != null) {
        combine(_transportMode, bleEngine.connected, webSocket.connected) { mode, bleConn, wsConn ->
            if (mode == SmartGattPort.MODE_WIFI_LEGACY) wsConn else bleConn
        }.stateIn(viewModelScope, SharingStarted.Eagerly, false)
    } else {
        webSocket.connected
    }

    private val fallbackTransportFlow = MutableStateFlow(SmartGattPort.MODE_WIFI_LEGACY)
    val connectionUiStatus: StateFlow<ConnectionUiStatus> = combine(
        _transportMode,
        bleEngine?.activeTransport ?: fallbackTransportFlow,
        wsConnected,
        prefs.bleBridgeUrl.distinctUntilChanged(),
    ) { mode, activeTrans, conn, bridgeUrl ->
        formatConnectionUiStatus(
            selectedMode = mode,
            resolvedTransport = activeTrans,
            connected = conn,
            bridgeUrl = bridgeUrl,
        )
    }.distinctUntilChanged().stateIn(
        viewModelScope,
        SharingStarted.WhileSubscribed(5000),
        ConnectionUiStatus(),
    )
    private val _foregroundActive = MutableStateFlow(true)
    private val foregroundOwnersLock = Any()
    private val activeForegroundOwners = mutableSetOf<Int>()

    /** Pauses background WS reconnects & BLE recovery scans while Activity is STOPPED (screen off). */
    fun setForegroundActive(active: Boolean) {
        synchronized(foregroundOwnersLock) {
            if (!active) activeForegroundOwners.clear()
        }
        _foregroundActive.value = active
    }

    /** Owner-safe foreground tracking so overlapping Activity recreation `old.onStop()` never drops `new.onStart()`. */
    fun onActivityStarted(ownerId: Int) {
        synchronized(foregroundOwnersLock) {
            activeForegroundOwners.add(ownerId)
        }
        _foregroundActive.value = true
    }

    fun onActivityStopped(ownerId: Int) {
        val stillForeground = synchronized(foregroundOwnersLock) {
            activeForegroundOwners.remove(ownerId)
            activeForegroundOwners.isNotEmpty()
        }
        _foregroundActive.value = stillForeground
    }

    private val _hrmDevices = MutableStateFlow<List<HrmDevice>>(emptyList())
    val hrmDevices: StateFlow<List<HrmDevice>> = _hrmDevices.asStateFlow()

    // --- Profile state ---
    private val _activeProfile = MutableStateFlow<Profile?>(null)
    val activeProfile: StateFlow<Profile?> = _activeProfile.asStateFlow()

    private val _guestMode = MutableStateFlow(false)
    val guestMode: StateFlow<Boolean> = _guestMode.asStateFlow()

    private val _profiles = MutableStateFlow<List<Profile>>(emptyList())
    val profiles: StateFlow<List<Profile>> = _profiles.asStateFlow()

    /** Emits Unit each time the profile changes (for VoiceViewModel to invalidate config). */
    private val _profileChanged = MutableSharedFlow<Unit>(extraBufferCapacity = 4)
    val profileChanged: SharedFlow<Unit> = _profileChanged.asSharedFlow()

    // --- Toast ---
    private val _toast = MutableSharedFlow<String>(extraBufferCapacity = 8)
    val toast: SharedFlow<String> = _toast.asSharedFlow()

    /** Emits Unit when direct AI coach tools start/resume a workout or belt motion. */
    private val _workoutStarted = MutableSharedFlow<Unit>(extraBufferCapacity = 4)
    val workoutStarted: SharedFlow<Unit> = _workoutStarted.asSharedFlow()

    // --- 2B Screen-override hold banner ("Holding ... · Keep stages") ---
    private val _scheduleOverrideBanner = MutableStateFlow<ScheduleOverrideBanner?>(null)
    val scheduleOverrideBanner: StateFlow<ScheduleOverrideBanner?> = _scheduleOverrideBanner.asStateFlow()
    private var overrideBannerJob: Job? = null
    private var keepUpcomingStagesJob: Job? = null

    // --- Safety stop fence shared across UI Stop, Direct Coach, and Voice ---
    private val stopGeneration: AtomicLong = stopFence.counter
    private val sessionTransitions = SessionTransitionTracker()
    private val dhcpRecoveryGate = BleDhcpRecoveryGate()

    // --- AI coach chat ---
    private val directGeminiCoach: DirectGeminiCoach? = geminiDirectClient?.let { client ->
        val resolveChatModel: suspend () -> String = {
            prefs.geminiChatModel.first().trim().ifEmpty { GeminiDefaults.CHAT_MODEL }
        }
        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = { desc ->
                val key = prefs.geminiApiKey.first().trim()
                client.generateWorkout(key, resolveChatModel(), desc)
            },
            onWorkoutStarted = { _workoutStarted.tryEmit(Unit) },
            onStopTripped = { tripStopAndCancelDebounces() },
            isProgramRunningUnpaused = { val p = _program.value; p.running && !p.paused },
            isProgramPausedAtRest = {
                val p = _program.value
                val s = _status.value
                wsConnected.value &&
                    p.running && p.paused &&
                    s.emulate && s.emuSpeed == 0 &&
                    (s.speed ?: 0.0) <= 0.05
            },
            liveProgramProvider = { currentProjectedProgramMessage() },
            timelineState = timelineState,
            workoutSessionNotes = workoutSessionNotes,
            liveSpeedInclineProvider = {
                val s = _status.value
                val mph = if (s.emulate) s.emuSpeed / 10.0 else (s.speed ?: 0.0)
                val inc = if (s.emulate) s.emuIncline else (s.incline ?: 0.0)
                mph to inc
            },
            onProgramModified = { projected ->
                applyProjectedProgramState(projected)
                clearScheduleOverrideBanner()
            },
            pauseCommandGate = pauseCommandGate,
            flightRecorder = flightRecorder,
        )
        DirectGeminiCoach(
            geminiClient = client,
            toolExecutor = executor,
            apiKeyProvider = { prefs.geminiApiKey.first() },
            chatModelProvider = resolveChatModel,
            smartassProvider = { prefs.smartassMode.first() },
            stateContextProvider = ::buildCoachStateContext,
            stopGenerationProvider = { stopGeneration.get() },
            workoutSessionNotes = workoutSessionNotes,
        )
    }

    private val coachChat = CoachChat(
        api = api,
        json = AppJson,
        directCoach = directGeminiCoach?.let { coach -> coach::send },
    )

    private fun buildCoachStateContext(): String {
        val stat = _status.value
        val pgm = _program.value
        val speedMph = if (stat.emulate) stat.emuSpeed / 10.0 else (stat.speed ?: 0.0)
        val incline = if (stat.emulate) stat.emuIncline else (stat.incline ?: 0.0)
        val lines = mutableListOf(
            "Speed: $speedMph mph",
            "Incline: $incline%",
            "Mode: ${if (stat.emulate) "emulate" else "proxy"}",
        )
        if (stat.hrmConnected && stat.heartRate > 0) {
            lines += "Heart Rate: ${stat.heartRate} bpm"
        }
        if (pgm.running) {
            lines += "Program: \"${pgm.program?.name ?: "unnamed"}\" running"
            pgm.program?.intervals?.getOrNull(pgm.currentInterval)?.let { iv ->
                lines += "Current interval: \"${iv.name}\""
            }
            if (pgm.paused) lines += "PAUSED"
        }
        val notesBlock = workoutSessionNotes.formattedContextBlock()
        if (notesBlock.isNotBlank()) {
            lines += notesBlock
        }
        return lines.joinToString("\n")
    }

    /** Send [message] to the coach; returns what to show now. A deferred (ESP32) answer is toasted when its /ws frame lands. */
    suspend fun sendChat(message: String): String = coachChat.send(message).toastText()

    // --- Encouragement (bounce animation in timer area) ---
    private val _encouragement = MutableStateFlow<String?>(null)
    val encouragement: StateFlow<String?> = _encouragement.asStateFlow()

    fun clearEncouragement() { _encouragement.value = null }

    /** Show a bounce message in the timer area. Auto-clears after [durationMs]. */
    fun showMessage(msg: String, durationMs: Long = 4000L) {
        _encouragement.value = msg
        viewModelScope.launch {
            delay(durationMs)
            // Only clear if still showing the same message
            if (_encouragement.value == msg) _encouragement.value = null
        }
    }

    // --- Pure client-side timer with gradual drift correction ---
    // Instead of anchoring to server elapsed and interpolating forward (which causes
    // visible bouncing when server updates arrive late), we maintain a local start time
    // and count up independently. On each server update, we blend toward the server value
    // using exponential smoothing — never snapping, always smooth.
    private var timerStartMs = 0L       // SystemClock.elapsedRealtime() base
    private var timerInitialized = false

    // --- Dirty guard timestamps ---
    private var dirtySpeed = 0L
    private var dirtyIncline = 0L

    // --- Debounced API calls (guarded by shared StopFence so a queued slider POST can never
    //     restart the belt after a spoken or UI Stop/Pause) ---
    private val debouncedSetSpeed = TrailingDebounce<Pair<Double, Long>>(150, viewModelScope) { (mph, gen) ->
        if (stopFence.isStale(gen)) return@TrailingDebounce
        try {
            api.setSpeed(SpeedRequest(mph))
        } catch (e: CancellationException) {
            throw e
        } catch (e: Throwable) {
            Log.e(TAG, "Failed to set speed", e)
        }
    }

    private val debouncedSetIncline = TrailingDebounce<Pair<Double, Long>>(150, viewModelScope) { (inc, gen) ->
        if (stopFence.isStale(gen)) return@TrailingDebounce
        try {
            api.setIncline(InclineRequest(inc))
        } catch (e: CancellationException) {
            throw e
        } catch (e: Throwable) {
            Log.e(TAG, "Failed to set incline", e)
        }
    }

    private fun liveSpeedIncline(): Pair<Double, Double> {
        val s = _status.value
        val mph = if (s.emulate) s.emuSpeed / 10.0 else (s.speed ?: 0.0)
        val inc = if (s.emulate) s.emuIncline else (s.incline ?: 0.0)
        return mph to inc
    }

    private val debouncedScreenProgramHold = TrailingDebounce<Long>(600, viewModelScope) { gen ->
        if (stopFence.isStale(gen)) return@TrailingDebounce
        val cur = _program.value
        val curProg = cur.program ?: return@TrailingDebounce
        if (!cur.running || cur.paused || curProg.manual == true || curProg.intervals.isEmpty()) return@TrailingDebounce

        val (liveMph, liveInc) = liveSpeedIncline()
        if (liveMph < 0.5) return@TrailingDebounce
        val targetMph = (liveMph.coerceIn(0.5, 12.0) * 10.0).roundToInt() / 10.0
        val targetInc = (liveInc.coerceIn(0.0, 15.0) * 2.0).roundToInt() / 2.0
        val curMsg = currentProjectedProgramMessage() ?: return@TrailingDebounce
        val split = ActiveRunTimelineState.splitAtNow(curMsg)
        // Never extend a final stage with < 10s left by clamping up to 10s.
        if (!split.hadUpcomingStages && split.rawRemainingSec < ActiveRunTimelineState.MIN_FUTURE_INTERVAL_SEC) {
            return@TrailingDebounce
        }

        val futureProgram = Program(
            name = curProg.name.trim().ifEmpty { "Workout" }.take(40),
            manual = false,
            intervals = listOf(
                Interval(
                    name = ActiveRunTimelineState.holdIntervalName(targetMph, targetInc),
                    duration = split.remainingProgramSec.toDouble(),
                    speed = targetMph,
                    incline = targetInc,
                ),
            ),
        )
        val revision = timelineState.beginMutation()
        val prevSnapshot = timelineState.snapshot()
        val prevProgramState = _program.value
        val nowMs = SystemClock.elapsedRealtime()
        val optimistic = timelineState.installSplice(
            prefix = split.walkedPrefix,
            futureProgram = futureProgram,
            nowMs = nowMs,
            paused = false,
        )
        applyProjectedProgramState(optimistic)
        try {
            val boardState = replaceRunningProgramAtomically(api, futureProgram) { stopFence.isStale(gen) }
            if (boardState == null || !boardState.running || stopFence.isStale(gen)) {
                timelineState.rollbackIfRevision(revision, prevSnapshot)
                if (timelineState.currentRevision() == revision && _program.value.running && !_program.value.paused) {
                    _program.value = prevProgramState
                }
                return@TrailingDebounce
            }
            applyProjectedProgramState(timelineState.project(boardState, SystemClock.elapsedRealtime()))
            if (timelineState.hasActiveBackup(SystemClock.elapsedRealtime())) {
                showScheduleOverrideBanner(
                    "Holding ${"%.1f".format(targetMph)} mph · ${"%.1f".format(targetInc)}%",
                )
            }
        } catch (e: CancellationException) {
            timelineState.rollbackIfRevision(revision, prevSnapshot)
            if (timelineState.currentRevision() == revision && _program.value.running && !_program.value.paused) {
                _program.value = prevProgramState
            }
            throw e
        } catch (e: Exception) {
            timelineState.rollbackIfRevision(revision, prevSnapshot)
            if (timelineState.currentRevision() == revision && _program.value.running && !_program.value.paused) {
                _program.value = prevProgramState
            }
            Log.e(TAG, "Failed to flatten program on screen override", e)
        }
    }

    private fun tripStopAndCancelDebounces() {
        stopGeneration.incrementAndGet()
        debouncedSetSpeed.cancel()
        debouncedSetIncline.cancel()
        debouncedScreenProgramHold.cancel()
        keepUpcomingStagesJob?.cancel()
        keepUpcomingStagesJob = null
    }

    // --- Leading guards ---
    private val startGuard = LeadingGuard(1000)
    private val stopGuard = LeadingGuard(1000)
    private val skipGuard = LeadingGuard(400)
    private val prevGuard = LeadingGuard(400)
    private val extendGuard = LeadingGuard(400)
    private val resetGuard = LeadingGuard(1000)
    private val modeGuard = LeadingGuard(1000)

    @Volatile
    private var lastBoardSnapshotAtMs: Long = Long.MIN_VALUE

    private fun captureBoardSnapshot(trigger: String) {
        val recorder = flightRecorder ?: return
        val now = SystemClock.elapsedRealtime()
        if (lastBoardSnapshotAtMs != Long.MIN_VALUE && (now - lastBoardSnapshotAtMs) < 5_000L) return
        lastBoardSnapshotAtMs = now
        viewModelScope.launch {
            val logResp = runCatching { api.getLog(lines = 40) }.getOrNull() ?: return@launch
            recorder.recordBoardSnapshot(
                trigger = trigger,
                safety = logResp.safety,
                criticalEvents = logResp.criticalEvents,
                recentEvents = logResp.recentEvents,
                tailLines = logResp.lines.takeLast(16),
                flight = logResp.flight,
            )
        }
    }

    private val pauseResumeController = PauseResumeController(
        scope = viewModelScope,
        api = api,
        currentProgram = {
            val p = _program.value
            ProgramMessage(
                program = p.program,
                running = p.running,
                paused = p.paused,
                completed = p.completed,
                currentInterval = p.currentInterval,
                intervalElapsed = p.intervalElapsed,
                totalElapsed = p.totalElapsed,
                totalDuration = p.totalDuration,
            )
        },
        isBeltCommandingMotion = {
            val s = _status.value
            s.emulate && s.emuSpeed > 0
        },
        onTripStop = {
            tripStopAndCancelDebounces()
            dirtySpeed = SystemClock.elapsedRealtime()
            _status.update { it.copy(emuSpeed = 0) }
            timelineState.beginMutation()
            timelineState.clearBackup()
            clearScheduleOverrideBanner()
        },
        onClearTimelineForHardStop = {
            timelineState.clear()
            clearScheduleOverrideBanner()
        },
        onProgramUpdated = { msg -> handleProgramUpdate(msg) },
        onStatusUpdated = { msg -> handleStatusUpdate(msg) },
        onZeroOptimisticSpeed = {
            dirtySpeed = SystemClock.elapsedRealtime()
            _status.update { it.copy(emuSpeed = 0) }
        },
        onToast = { msg -> _toast.tryEmit(msg) },
        errorLog = { msg, err ->
            if (err != null) Log.e(TAG, msg, err) else Log.w(TAG, msg)
        },
        pauseCommandGate = pauseCommandGate,
        flightRecorder = flightRecorder,
        onUnexpectedConflict = { trigger -> captureBoardSnapshot(trigger) },
    )

    // --- Derived state (with local clock interpolation at 10Hz) ---
    // Local ticker emits at 100ms intervals for smooth timer display
    private val localTicker = flow {
        while (true) {
            emit(SystemClock.elapsedRealtime())
            delay(100)
        }
    }

    val derivedSession: StateFlow<DerivedSession> = combine(
        _session, _status, _program, localTicker
    ) { sess, stat, pgm, now ->
        val speedMph = if (stat.emulate) stat.emuSpeed / 10.0 else (stat.speed ?: 0.0)

        // Pure client-side timer: count from local start, never snap
        val displayElapsed = if (sess.active && !pgm.paused && timerInitialized) {
            max(0.0, (now - timerStartMs) / 1000.0)
        } else {
            sess.elapsed
        }

        DerivedSession(
            active = sess.active,
            elapsed = sess.elapsed,
            displayElapsed = displayElapsed,
            elapsedDisplay = fmtDur(displayElapsed.toInt()),
            distance = sess.distance,
            distDisplay = "%.2f".format(sess.distance),
            vertFeet = sess.vertFeet,
            vertDisplay = sess.vertFeet.roundToInt().let { if (it >= 1000) "%,d".format(it) else it.toString() },
            calories = sess.calories,
            caloriesDisplay = sess.calories.roundToInt().let { if (it >= 1000) "%,d".format(it) else it.toString() },
            pace = paceDisplay(speedMph),
            speedMph = speedMph,
            endReason = sess.endReason,
        )
    }.stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), DerivedSession(
        active = false, elapsed = 0.0, displayElapsed = 0.0, elapsedDisplay = "0:00", distance = 0.0,
        distDisplay = "0.00", vertFeet = 0.0, vertDisplay = "0", calories = 0.0,
        caloriesDisplay = "0", pace = "--:--", speedMph = 0.0, endReason = null,
    ))

    val derivedProgram: StateFlow<DerivedProgram> = _program.map { pgm ->
        computeDerivedProgram(pgm)
    }.stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), computeDerivedProgram(ProgramState()))

    init {
        viewModelScope.launch {
            prefs.transportMode.distinctUntilChanged().collect { mode ->
                _transportMode.value = mode
            }
        }

        // BLE transport lifecycle: kept alive whenever foregrounded OR activeWorkoutKeepAlive is true
        // (screen-dim / split-screen during active workout via WorkoutBleService FGS).
        bleEngine?.let { ble ->
            viewModelScope.launch {
                combine(
                    prefs.transportMode.distinctUntilChanged(),
                    prefs.bleBridgeUrl.distinctUntilChanged(),
                    _foregroundActive,
                    activeWorkoutKeepAlive,
                ) { mode, bridgeUrl, fg, keepAlive ->
                    Triple(mode, bridgeUrl, fg || keepAlive)
                }
                    .distinctUntilChanged()
                    .collect { (mode, _, shouldBeUp) ->
                        if (mode == SmartGattPort.MODE_WIFI_LEGACY || !shouldBeUp) {
                            ble.disconnect()
                        } else {
                            ble.disconnect()
                            ble.connect()
                        }
                    }
            }
            viewModelScope.launch {
                ble.messages.collect { msg ->
                    if (_transportMode.value != SmartGattPort.MODE_WIFI_LEGACY) {
                        handleMessage(msg)
                    }
                }
            }
        }

        // Connect legacy Wi-Fi WebSocket when in wifi_legacy mode (or when bleEngine is null in legacy tests).
        viewModelScope.launch {
            var lastAppliedUrl: String? = null
            combine(
                prefs.serverUrl.distinctUntilChanged(),
                prefs.transportMode.distinctUntilChanged(),
                _foregroundActive,
            ) { url, mode, foreground -> Triple(url, mode, foreground) }
                .distinctUntilChanged()
                .collect { (url, mode, foreground) ->
                    val useWifi = bleEngine == null || mode == SmartGattPort.MODE_WIFI_LEGACY
                    if (url != lastAppliedUrl) {
                        lastAppliedUrl = url
                        stopGeneration.incrementAndGet()
                        pauseResumeController.invalidatePendingTransactions("server_url_changed")
                        connectionActivityTracker.reset()
                        coachChat.resetServerMode()
                        directGeminiCoach?.clearHistory()
                        workoutSessionNotes.clear()
                        timelineState.clear()
                        clearScheduleOverrideBanner()
                        sessionTransitions.reset()
                        _session.value = SessionState()
                        _encouragement.value = null
                    }
                    if (!useWifi || !foreground || url.isBlank()) {
                        webSocket.disconnect()
                        if (!foreground) bleDiscovery?.stop(clearResults = false)
                    } else {
                        webSocket.connect(url)
                    }
                }
        }

        viewModelScope.launch {
            webSocket.messages.collect { msg ->
                if (bleEngine == null || _transportMode.value == SmartGattPort.MODE_WIFI_LEGACY) {
                    handleMessage(msg)
                }
            }
        }

        viewModelScope.launch {
            timelineState.programModified.collect { projected ->
                applyProjectedProgramState(projected)
                clearScheduleOverrideBanner()
            }
        }

        // Keep the single pooled HTTPS socket warm while the belt is moving so Pause/Stop never
        // pays a cold 1-4.5s ESP32 TLS handshake after 30s of walking without button presses.
        // Uses lock-free GET / on REST_BASE_URL only when no HTTP call is in flight and idle >= 18s.
        viewModelScope.launch {
            combine(
                webSocket.connected,
                _foregroundActive,
                _status,
                _program,
            ) { wsConn, fg, stat, pgm ->
                fg && wsConn && stat.emulate && (stat.emuSpeed > 0 || (pgm.running && !pgm.paused))
            }
                .distinctUntilChanged()
                .collectLatest { activeRun ->
                    if (!activeRun) return@collectLatest
                    while (true) {
                        if (connectionActivityTracker.shouldWarmNow(DeviceConnectionActivityTracker.DEFAULT_WARM_IDLE_MS)) {
                            try {
                                api.pingBanner()
                            } catch (e: CancellationException) {
                                throw e
                            } catch (_: Throwable) {
                                // Best-effort warmer; real commands handle errors on their own lane.
                            }
                        }
                        delay(5_000L)
                    }
                }
        }

        // Fetch initial program state on connect
        viewModelScope.launch {
            webSocket.connected.collect { connected ->
                if (connected) {
                    dhcpRecoveryGate.onConnected()
                    runCatching {
                        val pgm = api.getProgram()
                        if (pgm.program != null) {
                            handleProgramUpdate(pgm)
                        }
                    }
                }
            }
        }

        // Silent DHCP-change auto-recovery: if /ws stays disconnected >= 6s with a saved
        // serverUrl while foregrounded and BLE scan permission is already granted, run a bounded
        // 5s passive BLE scan (rate-limited to >= 30s) and switch automatically on an unambiguous match.
        bleDiscovery?.let { ble ->
            viewModelScope.launch {
                combine(
                    webSocket.connected,
                    prefs.serverUrl,
                    _foregroundActive,
                ) { connected, url, foreground -> Triple(connected, url, foreground) }
                    .distinctUntilChanged()
                    .collectLatest { (connected, savedUrl, foreground) ->
                        if (!foreground || connected || savedUrl.isBlank()) return@collectLatest
                        delay(6_000L)
                        while (_foregroundActive.value && !webSocket.connected.value) {
                            if (dhcpRecoveryGate.shouldScanNow(SystemClock.elapsedRealtime(), connected = false, savedUrl = savedUrl)) {
                                val found = try {
                                    ble.scanOnce(durationMs = 5_000L)
                                } catch (e: CancellationException) {
                                    throw e
                                } catch (_: Exception) {
                                    emptyList()
                                }
                                val recovered = selectRecoveredServerUrl(savedUrl, found)
                                if (_foregroundActive.value) {
                                    if (!webSocket.connected.value && recovered != null) {
                                        Log.i(TAG, "Recovered treadmill URL via passive BLE beacon: $recovered")
                                        prefs.setServerUrl(recovered)
                                        return@collectLatest
                                    }
                                }
                            }
                            delay(30_000L)
                        }
                    }
            }
        }
    }

    // --- Message handling ---

    private fun handleMessage(msg: ServerMessage) {
        when (msg) {
            is StatusMessage -> handleStatusUpdate(msg)
            is SessionMessage -> handleSessionUpdate(msg)
            is ProgramMessage -> handleProgramUpdate(msg)
            is ConnectionMessage -> handleConnectionUpdate(msg)
            is KVMessage -> handleKVUpdate(msg)
            is HRMessage -> handleHRUpdate(msg)
            is ScanResultMessage -> handleScanResult(msg)
            is ProfileChangedMessage -> handleProfileChanged(msg)
            is CoachMessage -> coachChat.onFrame(msg)?.let { _toast.tryEmit(it.toastText()) }
            is UnknownMessage -> {} // ignored
        }
    }

    private fun handleStatusUpdate(msg: StatusMessage) {
        val prev = _status.value
        val unexpectedSafetyCut = prev.emulate && !msg.emulate &&
            _program.value.running && !_program.value.paused
        if ((prev.emulate && !msg.emulate) || (prev.treadmillConnected && !msg.treadmillConnected)) {
            stopGeneration.incrementAndGet()
        }
        val now = SystemClock.elapsedRealtime()
        val speedDirty = now - dirtySpeed < DIRTY_GRACE_MS
        val inclineDirty = now - dirtyIncline < DIRTY_GRACE_MS

        val newEmuSpeed = if (speedDirty) prev.emuSpeed else msg.emuSpeed
        val newEmuIncline = if (inclineDirty) prev.emuIncline else msg.emuIncline
        val newSpeed = msg.speed ?: prev.speed
        val prevSpeedVal = prev.speed ?: 0.0
        val newSpeedVal = newSpeed ?: 0.0
        val speedZeroCross = (prevSpeedVal <= 0.05) != (newSpeedVal <= 0.05)
        val prevErr = prev.motor["err"].orEmpty()
        val newErr = msg.motor["err"].orEmpty()

        if (flightRecorder != null) {
            val edge = LinkedHashMap<String, Any?>()
            if (prev.emulate != msg.emulate) edge["em"] = if (msg.emulate) 1 else 0
            if (prev.proxy != msg.proxy) edge["px"] = if (msg.proxy) 1 else 0
            if (prev.treadmillConnected != msg.treadmillConnected) edge["cn"] = if (msg.treadmillConnected) 1 else 0
            if (prev.emuSpeed != newEmuSpeed) edge["es"] = newEmuSpeed
            if (prev.emuIncline != newEmuIncline) edge["ei"] = newEmuIncline
            if (speedZeroCross || abs(prevSpeedVal - newSpeedVal) >= 0.3) edge["sp"] = newSpeed
            if (prevErr != newErr) edge["me"] = newErr
            if (edge.isNotEmpty()) {
                flightRecorder.recordWsStatusEdge(edge)
            }
        }
        if (unexpectedSafetyCut) {
            captureBoardSnapshot("unexpected_emulate_drop")
        }

        _status.update { cur ->
            cur.copy(
                proxy = msg.proxy,
                emulate = msg.emulate,
                emuSpeed = if (speedDirty) cur.emuSpeed else msg.emuSpeed,
                emuIncline = if (inclineDirty) cur.emuIncline else msg.emuIncline,
                speed = msg.speed ?: cur.speed,
                incline = msg.incline ?: cur.incline,
                motor = msg.motor,
                treadmillConnected = msg.treadmillConnected,
                heartRate = msg.heartRate,
                hrmConnected = msg.hrmConnected,
                hrmDevice = msg.hrmDevice,
            )
        }
    }

    private fun handleSessionUpdate(msg: SessionMessage) {
        val now = SystemClock.elapsedRealtime()
        if (msg.active) {
            val targetStartMs = now - (msg.elapsed * 1000).toLong()
            if (!timerInitialized) {
                // First update — snap to server elapsed
                timerStartMs = targetStartMs
                timerInitialized = true
            } else {
                // Gradual drift correction via exponential blend
                val drift = targetStartMs - timerStartMs
                if (abs(drift) > TIMER_SNAP_MS) {
                    timerStartMs = targetStartMs  // large drift (unpause, etc.) — snap
                } else {
                    timerStartMs += (drift * TIMER_BLEND).toLong()
                }
            }
        } else {
            timerInitialized = false
        }

        _session.update {
            SessionState(
                active = msg.active,
                elapsed = msg.elapsed,
                distance = msg.distance,
                vertFeet = msg.vertFeet,
                calories = msg.calories,
                wallStartedAt = msg.wallStartedAt,
                endReason = msg.endReason,
            )
        }
        val transition = sessionTransitions.onSessionUpdate(msg)
        if (transition.sessionEnded) {
            stopGeneration.incrementAndGet()
            workoutSessionNotes.clear()
            clearScheduleOverrideBanner()
            transition.toastMessage?.let { _toast.tryEmit(it) }
        }
    }

    private fun handleProgramUpdate(rawMsg: ProgramMessage) {
        val prev = _program.value
        val msg = timelineState.project(rawMsg, SystemClock.elapsedRealtime())
        if (flightRecorder != null) {
            val edge = LinkedHashMap<String, Any?>()
            if (prev.running != msg.running) edge["rn"] = if (msg.running) 1 else 0
            if (prev.paused != msg.paused) edge["ps"] = if (msg.paused) 1 else 0
            if (prev.completed != msg.completed) edge["cp"] = if (msg.completed) 1 else 0
            if (prev.currentInterval != msg.currentInterval) edge["iv"] = msg.currentInterval
            val nextName = msg.program?.name ?: prev.program?.name
            if (prev.program?.name != nextName) edge["nm"] = nextName
            if (edge.isNotEmpty()) {
                flightRecorder.recordWsProgramEdge(edge)
            }
        }
        applyProjectedProgramState(msg)
        if (!msg.running || msg.paused) {
            timelineState.clearBackup()
            clearScheduleOverrideBanner()
        }
        if (!msg.running) {
            sessionTransitions.onProgramUpdate(msg)
            _encouragement.value = null
        } else {
            sessionTransitions.onProgramUpdate(msg)?.let { _encouragement.value = it }
        }
    }

    private fun applyProjectedProgramState(msg: ProgramMessage) {
        _program.update { cur ->
            ProgramState(
                program = msg.program ?: cur.program,  // Keep existing if null
                running = msg.running,
                paused = msg.paused,
                completed = msg.completed,
                currentInterval = msg.currentInterval,
                intervalElapsed = msg.intervalElapsed,
                totalElapsed = msg.totalElapsed,
                totalDuration = msg.totalDuration,
            )
        }
    }

    private fun currentProjectedProgramMessage(): ProgramMessage? {
        val p = _program.value
        val prog = p.program ?: return null
        return ProgramMessage(
            program = prog,
            running = p.running,
            paused = p.paused,
            completed = p.completed,
            currentInterval = p.currentInterval,
            intervalElapsed = p.intervalElapsed,
            totalElapsed = p.totalElapsed,
            totalDuration = p.totalDuration,
        )
    }

    private fun showScheduleOverrideBanner(summary: String) {
        overrideBannerJob?.cancel()
        _scheduleOverrideBanner.value = ScheduleOverrideBanner(summary)
        overrideBannerJob = viewModelScope.launch {
            delay(ActiveRunTimelineState.DEFAULT_BANNER_TTL_MS)
            _scheduleOverrideBanner.value = null
        }
    }

    private fun clearScheduleOverrideBanner() {
        overrideBannerJob?.cancel()
        overrideBannerJob = null
        _scheduleOverrideBanner.value = null
    }

    fun dismissScheduleOverrideBanner() {
        timelineState.clearBackup()
        clearScheduleOverrideBanner()
    }

    fun keepUpcomingStages() {
        flightRecorder?.recordUi("keep_upcoming_stages")
        debouncedScreenProgramHold.cancel()
        keepUpcomingStagesJob?.cancel()
        keepUpcomingStagesJob = null
        clearScheduleOverrideBanner()
        val curMsg = currentProjectedProgramMessage() ?: return
        if (!curMsg.running || curMsg.paused) {
            timelineState.clearBackup()
            return
        }
        val (liveMph, liveInc) = liveSpeedIncline()
        if (liveMph < 0.5) {
            timelineState.clearBackup()
            return
        }
        val mph = (liveMph.coerceIn(0.5, 12.0) * 10.0).roundToInt() / 10.0
        val inc = (liveInc.coerceIn(0.0, 15.0) * 2.0).roundToInt() / 2.0
        val nowMs = SystemClock.elapsedRealtime()
        val plan = timelineState.consumeBackupForKeepStages(curMsg, mph, inc, nowMs) ?: return
        val gen = stopFence.current()
        val revision = timelineState.beginMutation()
        val prevSnapshot = timelineState.snapshot()
        val prevProgramState = _program.value
        val optimistic = timelineState.installSplice(
            prefix = plan.walkedPrefix,
            futureProgram = plan.futureProgram,
            nowMs = nowMs,
            paused = false,
        )
        applyProjectedProgramState(optimistic)
        keepUpcomingStagesJob = viewModelScope.launch {
            if (stopFence.isStale(gen)) {
                timelineState.rollbackIfRevision(revision, prevSnapshot)
                if (timelineState.currentRevision() == revision && _program.value.running && !_program.value.paused) {
                    _program.value = prevProgramState
                }
                return@launch
            }
            try {
                val boardState = replaceRunningProgramAtomically(api, plan.futureProgram) { stopFence.isStale(gen) }
                if (boardState == null || !boardState.running || stopFence.isStale(gen)) {
                    timelineState.rollbackIfRevision(revision, prevSnapshot)
                    if (timelineState.currentRevision() == revision && _program.value.running && !_program.value.paused) {
                        _program.value = prevProgramState
                    }
                    return@launch
                }
                applyProjectedProgramState(timelineState.project(boardState, SystemClock.elapsedRealtime()))
            } catch (e: CancellationException) {
                timelineState.rollbackIfRevision(revision, prevSnapshot)
                if (timelineState.currentRevision() == revision && _program.value.running && !_program.value.paused) {
                    _program.value = prevProgramState
                }
                throw e
            } catch (e: Exception) {
                timelineState.rollbackIfRevision(revision, prevSnapshot)
                if (timelineState.currentRevision() == revision && _program.value.running && !_program.value.paused) {
                    _program.value = prevProgramState
                }
                Log.e(TAG, "Failed to restore upcoming stages", e)
                _toast.tryEmit("Failed to restore upcoming stages")
            }
        }
    }

    private fun scheduleScreenProgramHoldIfNeeded(gen: Long) {
        val cur = _program.value
        val prog = cur.program ?: return
        if (!cur.running || cur.paused || prog.manual == true || prog.intervals.isEmpty()) return
        val (liveMph, _) = liveSpeedIncline()
        if (liveMph < 0.5) return
        val curMsg = currentProjectedProgramMessage() ?: return
        timelineState.captureBackupIfNeeded(curMsg, SystemClock.elapsedRealtime())
        debouncedScreenProgramHold.invoke(gen)
    }

    private fun handleConnectionUpdate(msg: ConnectionMessage) {
        if (!msg.connected) stopGeneration.incrementAndGet()
        _status.update { it.copy(treadmillConnected = msg.connected) }
    }

    private fun handleKVUpdate(msg: KVMessage) {
        val entry = KVEntry(
            ts = msg.ts?.let { "%.2f".format(it) } ?: "",
            src = msg.source,
            key = msg.key,
            value = msg.value,
        )
        _kvLog.update { log ->
            val newLog = log + entry
            if (newLog.size > MAX_KV_LOG) newLog.drop(100) else newLog
        }
        if (msg.source == "motor") {
            _status.update {
                val updated = it.motor + (msg.key to msg.value)
                it.copy(motor = if (updated.size > 20) updated.toList().takeLast(20).toMap() else updated)
            }
        }
    }

    private fun handleHRUpdate(msg: HRMessage) {
        _status.update { it.copy(
            heartRate = msg.bpm,
            hrmConnected = msg.connected,
            hrmDevice = msg.device,
        ) }
    }

    private fun handleScanResult(msg: ScanResultMessage) {
        _hrmDevices.value = msg.devices
    }

    private fun handleProfileChanged(msg: ProfileChangedMessage) {
        _activeProfile.value = msg.profile
        _guestMode.value = msg.guestMode
        directGeminiCoach?.clearHistory()
        workoutSessionNotes.clear()
        timelineState.clear()
        clearScheduleOverrideBanner()
        _profileChanged.tryEmit(Unit)
    }

    // --- Actions ---

    fun setSpeed(mph: Double) {
        val clamped = (mph * 10).roundToInt().coerceIn(0, 120)
        flightRecorder?.recordUi("set_speed", mapOf("mph" to clamped / 10.0))
        dirtySpeed = SystemClock.elapsedRealtime()
        _status.update { it.copy(emuSpeed = clamped) }
        val gen = stopFence.current()
        debouncedSetSpeed.invoke(mph to gen)
        if (clamped > 0) scheduleScreenProgramHoldIfNeeded(gen)
    }

    fun setIncline(value: Double) {
        // Safety: application layer enforces 0..15 (hardware accepts 0..99). Per CLAUDE.md.
        val clamped = (Math.round(value * 2) / 2.0).coerceIn(0.0, 15.0)
        flightRecorder?.recordUi("set_incline", mapOf("incline" to clamped))
        dirtyIncline = SystemClock.elapsedRealtime()
        _status.update { it.copy(emuIncline = clamped) }
        val gen = stopFence.current()
        debouncedSetIncline.invoke(clamped to gen)
        scheduleScreenProgramHoldIfNeeded(gen)
    }

    fun adjustSpeed(deltaTenths: Int) {
        val cur = _status.value.emuSpeed
        val newSpeed = (cur + deltaTenths).coerceIn(0, 120)
        flightRecorder?.recordUi("adjust_speed", mapOf("delta" to deltaTenths, "target_mph" to newSpeed / 10.0))
        dirtySpeed = SystemClock.elapsedRealtime()
        _status.update { it.copy(emuSpeed = newSpeed) }
        val gen = stopFence.current()
        debouncedSetSpeed.invoke((newSpeed / 10.0) to gen)
        if (newSpeed > 0) scheduleScreenProgramHoldIfNeeded(gen)
    }

    fun adjustIncline(delta: Double) {
        val cur = _status.value.emuIncline
        // Safety: application layer enforces 0..15 (hardware accepts 0..99). Per CLAUDE.md.
        val newInc = (Math.round((cur + delta) * 2) / 2.0).coerceIn(0.0, 15.0)
        flightRecorder?.recordUi("adjust_incline", mapOf("delta" to delta, "target" to newInc))
        dirtyIncline = SystemClock.elapsedRealtime()
        _status.update { it.copy(emuIncline = newInc) }
        val gen = stopFence.current()
        debouncedSetIncline.invoke(newInc to gen)
        scheduleScreenProgramHoldIfNeeded(gen)
    }

    /** Emergency stop — never debounced, fires all three API calls simultaneously. */
    fun emergencyStop() {
        flightRecorder?.recordUi("emergency_stop")
        pauseResumeController.invalidatePendingTransactions("emergency_stop")
        tripStopAndCancelDebounces()
        timelineState.clear()
        clearScheduleOverrideBanner()
        _status.update { it.copy(emuSpeed = 0, emuIncline = 0.0) }
        dirtySpeed = SystemClock.elapsedRealtime()
        dirtyIncline = SystemClock.elapsedRealtime()
        viewModelScope.launch {
            val ble = bleEngine
            if (ble != null && _transportMode.value != SmartGattPort.MODE_WIFI_LEGACY) {
                runCatching { ble.emergencyStop() }
                    .onFailure {
                        Log.e(TAG, "Failed BLE atomic emergencyStop; falling back", it)
                        runCatching { api.stopProgram() }
                    }
            } else {
                // Stop first, on its own lane (STOP_LANE); on the ESP32
                // stopProgram alone stops the belt (one stop path).
                launch { runCatching { api.stopProgram() }
                    .onFailure { Log.e(TAG, "Failed to stop program (emergency)", it) } }
                launch { runCatching { api.setSpeed(SpeedRequest(0.0)) }
                    .onFailure { Log.e(TAG, "Failed to set speed (emergency)", it) } }
                launch { runCatching { api.setIncline(InclineRequest(0.0)) }
                    .onFailure { Log.e(TAG, "Failed to set incline (emergency)", it) } }
            }
        }
    }

    fun resetAll() {
        flightRecorder?.recordUi("reset_all")
        pauseResumeController.invalidatePendingTransactions("reset_all")
        tripStopAndCancelDebounces()
        timelineState.clear()
        workoutSessionNotes.clear()
        clearScheduleOverrideBanner()
        viewModelScope.launch {
            resetGuard.tryExecuteSuspend {
                _status.update { it.copy(emuSpeed = 0, emuIncline = 0.0) }
                dirtySpeed = SystemClock.elapsedRealtime()
                dirtyIncline = SystemClock.elapsedRealtime()
                runCatching { api.reset() }
                    .onFailure { Log.e(TAG, "Failed to reset", it) }
            }
        }
    }

    fun startProgram() {
        flightRecorder?.recordUi("start_program")
        pauseResumeController.invalidatePendingTransactions("start_program")
        viewModelScope.launch {
            startGuard.tryExecuteSuspend {
                runCatching { api.startProgram() }
                    .onFailure {
                        Log.e(TAG, "Failed to start program", it)
                        _toast.tryEmit("Failed to start program")
                    }
            }
        }
    }

    fun stopProgram() {
        flightRecorder?.recordUi("stop_program")
        pauseResumeController.invalidatePendingTransactions("stop_program")
        tripStopAndCancelDebounces()
        timelineState.clear()
        clearScheduleOverrideBanner()
        viewModelScope.launch {
            stopGuard.tryExecuteSuspend {
                runCatching { api.stopProgram() }
                    .onFailure {
                        Log.e(TAG, "Failed to stop program", it)
                        _toast.tryEmit("Failed to stop program")
                    }
            }
        }
    }

    fun requestPauseProgram() {
        val p = _program.value
        val s = _status.value
        flightRecorder?.recordUi(
            "pause_button",
            mapOf("running" to p.running, "paused" to p.paused, "emulate" to s.emulate, "emu_speed" to s.emuSpeed),
        )
        pauseResumeController.requestPause(fromRedStopButton = false)
    }

    fun requestStopOrPauseFromRedButton() {
        val p = _program.value
        val s = _status.value
        flightRecorder?.recordUi(
            "red_stop_button",
            mapOf("running" to p.running, "paused" to p.paused, "emulate" to s.emulate, "emu_speed" to s.emuSpeed),
        )
        pauseResumeController.requestPause(fromRedStopButton = true)
    }

    fun requestResumeProgram() {
        val p = _program.value
        flightRecorder?.recordUi("resume_button", mapOf("running" to p.running, "paused" to p.paused))
        pauseResumeController.requestResume()
    }

    fun pauseProgram() {
        if (_program.value.paused) {
            requestResumeProgram()
        } else {
            requestPauseProgram()
        }
    }

    fun skipInterval() {
        flightRecorder?.recordUi("skip_interval")
        viewModelScope.launch {
            skipGuard.tryExecuteSuspend {
                runCatching { api.skipInterval() }
                    .onFailure { Log.e(TAG, "Failed to skip interval", it) }
            }
        }
    }

    fun prevInterval() {
        flightRecorder?.recordUi("prev_interval")
        viewModelScope.launch {
            prevGuard.tryExecuteSuspend {
                runCatching { api.prevInterval() }
                    .onFailure { Log.e(TAG, "Failed to go to previous interval", it) }
            }
        }
    }

    fun extendInterval(seconds: Int) {
        flightRecorder?.recordUi("extend_interval", mapOf("seconds" to seconds))
        viewModelScope.launch {
            extendGuard.tryExecuteSuspend {
                runCatching { api.extendInterval(ExtendRequest(seconds)) }
                    .onFailure { Log.e(TAG, "Failed to extend interval", it) }
            }
        }
    }

    fun setMode(mode: String) {
        viewModelScope.launch {
            modeGuard.tryExecuteSuspend {
                if (mode == "emulate") {
                    runCatching { api.setEmulate(EmulateRequest(true)) }
                        .onFailure { Log.e(TAG, "Failed to set emulate mode", it) }
                } else {
                    runCatching { api.setProxy(ProxyRequest(true)) }
                        .onFailure { Log.e(TAG, "Failed to set proxy mode", it) }
                }
            }
        }
    }

    fun adjustDuration(deltaSeconds: Int) {
        viewModelScope.launch {
            runCatching { api.adjustDuration(AdjustDurationRequest(deltaSeconds)) }
                .onFailure { Log.e(TAG, "Failed to adjust duration", it) }
        }
    }

    fun quickStart(speed: Double = 3.0, incline: Double = 0.0, durationMinutes: Int = 60) {
        flightRecorder?.recordUi("quick_start", mapOf("speed" to speed, "incline" to incline, "mins" to durationMinutes))
        pauseResumeController.invalidatePendingTransactions("quick_start")
        timelineState.clear()
        clearScheduleOverrideBanner()
        viewModelScope.launch {
            startGuard.tryExecuteSuspend {
                runCatching { api.quickStart(QuickStartRequest(speed, incline, durationMinutes)) }
                    .onFailure {
                        Log.e(TAG, "Failed to quick start", it)
                        _toast.tryEmit("Failed to start workout")
                    }
            }
        }
    }

    fun selectHrmDevice(address: String) {
        viewModelScope.launch {
            runCatching { api.selectHrmDevice(HrmSelectRequest(address)) }
                .onFailure { Log.e(TAG, "Failed to select HRM device", it) }
        }
    }

    fun forgetHrmDevice() {
        viewModelScope.launch {
            runCatching { api.forgetHrmDevice() }
                .onFailure { Log.e(TAG, "Failed to forget HRM device", it) }
        }
    }

    fun scanHrmDevices() {
        viewModelScope.launch {
            runCatching { api.scanHrmDevices() }
                .onFailure { Log.e(TAG, "Failed to scan HRM devices", it) }
        }
    }

    // --- Profile actions ---

    fun fetchProfiles() {
        viewModelScope.launch {
            runCatching { api.getProfiles() }
                .onSuccess { _profiles.value = it }
                .onFailure { Log.e(TAG, "Failed to fetch profiles", it) }
        }
    }

    fun fetchActiveProfile() {
        viewModelScope.launch {
            runCatching { api.getActiveProfile() }
                .onSuccess {
                    _activeProfile.value = it.profile
                    _guestMode.value = it.guestMode
                }
                .onFailure { Log.e(TAG, "Failed to fetch active profile", it) }
        }
    }

    fun stopAndReset(onDone: () -> Unit) {
        flightRecorder?.recordUi("stop_and_reset")
        pauseResumeController.invalidatePendingTransactions("stop_and_reset")
        tripStopAndCancelDebounces()
        timelineState.clear()
        workoutSessionNotes.clear()
        clearScheduleOverrideBanner()
        viewModelScope.launch {
            runCatching { api.stopProgram() }
            runCatching { api.reset() }
            onDone()
        }
    }

    fun selectProfile(id: String, onSuccess: () -> Unit = {}, onError: (String) -> Unit = {}) {
        viewModelScope.launch {
            runCatching { api.selectProfile(SelectProfileRequest(id)) }
                .onSuccess {
                    if (it.ok) {
                        directGeminiCoach?.clearHistory()
                        fetchActiveProfile()
                        onSuccess()
                    } else {
                        onError(it.error ?: "Failed to select profile")
                    }
                }
                .onFailure {
                    Log.e(TAG, "Failed to select profile", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun startGuest(onSuccess: () -> Unit = {}, onError: (String) -> Unit = {}) {
        viewModelScope.launch {
            runCatching { api.startGuest() }
                .onSuccess {
                    if (it.ok) {
                        directGeminiCoach?.clearHistory()
                        _guestMode.value = true
                        _activeProfile.value = null
                        onSuccess()
                    } else {
                        onError(it.error ?: "Failed to start guest mode")
                    }
                }
                .onFailure {
                    Log.e(TAG, "Failed to start guest mode", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun createProfile(
        name: String,
        color: String? = null,
        initials: String? = null,
        weightLbs: Double? = null,
        onSuccess: (Profile) -> Unit = {},
        onError: (String) -> Unit = {},
    ) {
        viewModelScope.launch {
            runCatching { api.createProfile(CreateProfileRequest(name, color, initials, weightLbs)) }
                .onSuccess {
                    fetchProfiles()
                    onSuccess(it)
                }
                .onFailure {
                    Log.e(TAG, "Failed to create profile", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun renameProfile(id: String, name: String, onSuccess: () -> Unit = {}, onError: (String) -> Unit = {}) {
        viewModelScope.launch {
            runCatching { api.updateProfile(id, UpdateProfileRequest(name = name)) }
                .onSuccess {
                    fetchActiveProfile()
                    onSuccess()
                }
                .onFailure {
                    Log.e(TAG, "Failed to rename profile", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun deleteProfile(id: String, onSuccess: () -> Unit = {}, onError: (String) -> Unit = {}) {
        viewModelScope.launch {
            runCatching { api.deleteProfile(id) }
                .onSuccess {
                    if (it.ok) {
                        fetchProfiles()
                        fetchActiveProfile()
                        onSuccess()
                    } else {
                        onError(it.error ?: "Cannot delete profile")
                    }
                }
                .onFailure {
                    Log.e(TAG, "Failed to delete profile", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun uploadAvatar(id: String, imageBytes: ByteArray, onSuccess: () -> Unit = {}, onError: (String) -> Unit = {}) {
        viewModelScope.launch {
            runCatching {
                val requestBody = imageBytes.toRequestBody("image/jpeg".toMediaType())
                val part = okhttp3.MultipartBody.Part.createFormData("file", "avatar.jpg", requestBody)
                api.uploadAvatar(id, part)
            }
                .onSuccess {
                    if (it.ok) {
                        fetchActiveProfile()
                        fetchProfiles()
                        onSuccess()
                    } else {
                        onError(it.error ?: "Upload failed")
                    }
                }
                .onFailure {
                    Log.e(TAG, "Failed to upload avatar", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun deleteAvatar(id: String, onSuccess: () -> Unit = {}, onError: (String) -> Unit = {}) {
        viewModelScope.launch {
            runCatching { api.deleteAvatar(id) }
                .onSuccess {
                    if (it.ok) {
                        fetchActiveProfile()
                        fetchProfiles()
                        onSuccess()
                    } else {
                        onError(it.error ?: "Failed to remove avatar")
                    }
                }
                .onFailure {
                    Log.e(TAG, "Failed to delete avatar", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun updateProfileColor(id: String, color: String, onSuccess: () -> Unit = {}, onError: (String) -> Unit = {}) {
        viewModelScope.launch {
            runCatching { api.updateProfile(id, UpdateProfileRequest(color = color)) }
                .onSuccess {
                    fetchActiveProfile()
                    fetchProfiles()
                    onSuccess()
                }
                .onFailure {
                    Log.e(TAG, "Failed to update profile color", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    fun convertGuest(
        name: String,
        color: String? = null,
        initials: String? = null,
        weightLbs: Double? = null,
        onSuccess: (Profile) -> Unit = {},
        onError: (String) -> Unit = {},
    ) {
        viewModelScope.launch {
            runCatching { api.convertGuest(ConvertGuestRequest(name, color, initials, weightLbs)) }
                .onSuccess {
                    directGeminiCoach?.clearHistory()
                    _activeProfile.value = it
                    _guestMode.value = false
                    fetchProfiles()
                    onSuccess(it)
                }
                .onFailure {
                    Log.e(TAG, "Failed to convert guest", it)
                    onError(it.message ?: "Network error")
                }
        }
    }

    override fun onCleared() {
        super.onCleared()
        webSocket.disconnect()
        bleEngine?.disconnect()
    }

    // --- Elevation profile computation (port from useProgram.ts) ---

    private fun computeDerivedProgram(pgm: ProgramState): DerivedProgram {
        val intervals = pgm.program?.intervals ?: emptyList()
        val totalDur = if (pgm.totalDuration > 0) pgm.totalDuration else intervals.sumOf { it.duration.toDouble() }

        // Build staircase segments: one per interval with x, width, y
        var x = 0f
        val segments = mutableListOf<ElevationSegment>()
        var maxInc = 0.0
        if (totalDur > 0) {
            for (iv in intervals) {
                if (iv.incline > maxInc) maxInc = iv.incline
            }
        }
        // Autoscale Y-axis to smallest nice ceiling above max incline
        val yAxisMax = when {
            maxInc <= 0 -> 5f
            maxInc <= 5 -> 5f
            maxInc <= 10 -> 10f
            else -> 15f
        }
        if (totalDur > 0) {
            for (iv in intervals) {
                val segW = (iv.duration / totalDur * ELEV_W).toFloat()
                val y = (ELEV_H - ELEV_PAD - (iv.incline / yAxisMax) * (ELEV_H - ELEV_PAD * 2)).toFloat()
                segments.add(ElevationSegment(x, segW, y))
                x += segW
            }
        }

        val intervalBoundaryXs = if (totalDur > 0 && intervals.isNotEmpty()) {
            val xs = FloatArray(intervals.size + 1)
            var cumX = 0f
            for ((idx, iv) in intervals.withIndex()) {
                xs[idx] = cumX
                cumX += (iv.duration / totalDur * ELEV_W).toFloat()
            }
            xs[intervals.size] = ELEV_W
            xs
        } else {
            FloatArray(0)
        }

        val currentIv = if (pgm.program != null && pgm.currentInterval < intervals.size)
            intervals[pgm.currentInterval] else null
        val nextIv = if (pgm.program != null && pgm.currentInterval + 1 < intervals.size)
            intervals[pgm.currentInterval + 1] else null
        val ivRemaining = if (currentIv != null) max(0.0, currentIv.duration - pgm.intervalElapsed) else 0.0
        val totalRemaining = max(0.0, totalDur - pgm.totalElapsed)
        val ivPct = if (currentIv != null && currentIv.duration > 0)
            min(100.0, pgm.intervalElapsed / currentIv.duration * 100) else 0.0
        val timelinePos = if (totalDur > 0) min(100.0, pgm.totalElapsed / totalDur * 100) else 0.0
        val elevPosX = min(ELEV_W, (timelinePos / 100 * ELEV_W).toFloat())
        val elevPosY = if (segments.isNotEmpty()) evalStaircaseY(segments, elevPosX) else ELEV_H / 2

        return DerivedProgram(
            program = pgm.program,
            running = pgm.running,
            paused = pgm.paused,
            completed = pgm.completed,
            currentInterval = pgm.currentInterval,
            intervalElapsed = pgm.intervalElapsed,
            totalElapsed = pgm.totalElapsed,
            totalDuration = totalDur,
            currentIv = currentIv,
            nextIv = nextIv,
            ivRemaining = ivRemaining,
            totalRemaining = totalRemaining,
            ivPct = ivPct,
            timelinePos = timelinePos,
            segments = segments,
            elevPosX = elevPosX,
            elevPosY = elevPosY,
            maxIncline = maxInc,
            yAxisMax = yAxisMax,
            intervalCount = intervals.size,
            intervalBoundaryXs = intervalBoundaryXs,
        )
    }

    companion object {
        const val ELEV_WIDTH = ELEV_W
        const val ELEV_HEIGHT = ELEV_H
        const val ELEV_PADDING = ELEV_PAD

        /** Ramp width in chart units — represents incline transition time.
         *  The ramp starts at the interval boundary and slopes into the next interval. */
        private const val RAMP_W = 8f

        /** Evaluate staircase-with-ramps Y at a given x position. */
        fun evalStaircaseY(segments: List<ElevationSegment>, x: Float): Float {
            val n = segments.size
            if (n == 0) return ELEV_H / 2
            if (n == 1) return segments[0].y

            for (i in 0 until n - 1) {
                val seg = segments[i]
                val next = segments[i + 1]
                val boundary = seg.x + seg.w

                if (x <= boundary) return seg.y

                if (seg.y != next.y) {
                    val ramp = minOf(RAMP_W, next.w * 0.3f)
                    if (x < boundary + ramp) {
                        val t = (x - boundary) / ramp
                        return seg.y + t * (next.y - seg.y)
                    }
                }
            }

            return segments[n - 1].y
        }
    }
}
