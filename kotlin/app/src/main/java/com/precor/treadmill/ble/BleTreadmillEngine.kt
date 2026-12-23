package com.precor.treadmill.ble

import android.util.Log
import com.precor.treadmill.data.local.BoardRunKey
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.FlightRecorder
import com.precor.treadmill.data.remote.models.*
import com.precor.treadmill.di.AppJson
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import java.io.ByteArrayOutputStream
import java.time.Instant
import java.util.TreeMap
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.roundToInt
import kotlin.math.roundToLong

/**
 * High-level BLE protocol engine bridging a [GattPort] (`AndroidBleGattPort`, `BridgeGattPort`,
 * `SmartGattPort`, or `ChaosGattPort` in tests) to the app's [ServerMessage] stream and
 * [BleTreadmillApi] commands.
 *
 * Responsibilities:
 * - Decodes 44 B `STATE_NOTIFY` frames into `StatusMessage`, `ProgramMessage`, `SessionMessage`,
 *   `HRMessage`, and `ConnectionMessage`
 * - Sends 1 Hz `Heartbeat` frames while connected (Layer 2 `AppDeadman = 4.0 s` renewal)
 * - Auto-fetches `BULK_STREAM(PROG_JSON)` whenever `progCrc16` changes to an unknown program
 * - Auto-fetches `BULK_STREAM(LAST_RUN_JSON)` when `FLAG_LAST_RUN_PENDING` is set, persists into
 *   [LocalTreadmillStore], and sends `CMD_CONTROL(ACK_RUN)`
 * - Auto-fetches `BULK_STREAM(HRM_JSON)` on `hrmConnected` edges
 * - Maps ATT `0x80..0x8B` errors to `BoardRefusalException(409/400)` with exact error strings
 */
class BleTreadmillEngine(
    private val port: GattPort,
    private val localStore: LocalTreadmillStore,
    private val flightRecorder: FlightRecorder? = null,
    private val json: Json = AppJson,
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
    private val heartbeatIntervalMs: Long = DEFAULT_HEARTBEAT_MS,
    private val bulkTimeoutMs: Long = DEFAULT_BULK_TIMEOUT_MS,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    companion object {
        private const val TAG = "BleTreadmillEngine"
        const val DEFAULT_HEARTBEAT_MS = 1_000L
        const val DEFAULT_BULK_TIMEOUT_MS = 3_500L

        /**
         * The board stops first and saves the run on its next one-second tick. Idle for this long
         * with no run waiting means none is coming.
         */
        const val RUN_SETTLE_MS = 2_500L
        private const val METERS_PER_MILE = 1_609.344
    }

    @Serializable
    internal data class LastRunPayload(
        @SerialName("run_seq") val runSeq: Long = 0L,
        @SerialName("end_reason") val endReason: String = "user_stop",
        @SerialName("program_crc32") val programCrc32: Long = 0L,
        @SerialName("program_crc16") val programCrc16: Int = 0,
        @SerialName("cur_iv") val curIv: Int = 0,
        @SerialName("iv_elapsed_s") val ivElapsedSec: Int = 0,
        @SerialName("total_elapsed_s") val totalElapsedSec: Long = 0L,
        @SerialName("elapsed_s") val elapsedSec: Long = 0L,
        @SerialName("distance_m") val distanceM: Double = 0.0,
        @SerialName("distance_mm") val distanceMm: Long = 0L,
        @SerialName("vert_tenths_ft") val vertTenthsFt: Int = 0,
        @SerialName("calories") val calories: Double? = null,
        @SerialName("calories_tenths") val caloriesTenths: Int = 0,
        @SerialName("program_name") val programName: String? = null,
        @SerialName("program_completed") val programCompleted: Boolean = false,
        @SerialName("is_manual") val isManual: Boolean = false,
    )

    val connected: StateFlow<Boolean> = port.connected
    val transportLabel: String get() = port.transportLabel
    val activeTransport: StateFlow<String> =
        port.activeTransportFlow ?: kotlinx.coroutines.flow.MutableStateFlow(port.transportLabel)

    private val _messages = MutableSharedFlow<ServerMessage>(extraBufferCapacity = 128)
    val messages: SharedFlow<ServerMessage> = _messages.asSharedFlow()

    private val _keepAlives = MutableSharedFlow<KeepAliveSample>(extraBufferCapacity = 256)
    /** Torture test: runs the board finishes are acknowledged but not added to history. */
    @Volatile var keepRunsOutOfHistory: Boolean = false

    /** Torture test's last resort: send no keep-alives, so the board's own lease stops the belt. */
    @Volatile var holdKeepAlivesForTest: Boolean = false

    /** Every keep-alive write, ok or failed, for anyone timing them (the torture test). */
    val keepAlives: SharedFlow<KeepAliveSample> = _keepAlives.asSharedFlow()

    private val cmdSeq = AtomicInteger(1)
    private val bulkReqSeq = AtomicInteger(1)
    private var heartbeatJob: Job? = null

    private val stateLock = Any()
    private var lastFrame: TreddyBleProtocol.StateNotifyFrame? = null
    private var lastFrameAtMs = 0L
    private var lastStatus: StatusMessage = StatusMessage(
        proxy = true,
        emulate = false,
        emuSpeed = 0,
        emuSpeedMph = 0.0,
        emuIncline = 0.0,
        treadmillConnected = false,
    )
    private var lastProgramMsg: ProgramMessage = ProgramMessage()
    private var cachedProgram: Program? = null
    private var cachedProgramCrc16: Int = 0
    private var cachedHrmDevice: String = ""
    private var lastTreadOk: Boolean? = null
    private var lastHrmConnected: Boolean = false
    private var sessionWallStartedAt: String = ""

    private val progFetchInFlight = AtomicBoolean(false)
    private val lastRunFetchInFlight = AtomicBoolean(false)
    private val hrmFetchInFlight = AtomicBoolean(false)

    private class BulkAssembly(
        val deferred: CompletableDeferred<String>,
        val chunks: TreeMap<Int, ByteArray> = TreeMap(),
    )

    private val pendingBulks = ConcurrentHashMap<Int, BulkAssembly>()

    private enum class SessionPhase { UNKNOWN, LIVE, ENDED, NO_RUN_COMING }

    // Guarded by sessionLock.
    private val sessionLock = Any()
    private var sessionPhase = SessionPhase.UNKNOWN
    private var idleSinceMs = 0L

    init {
        scope.launch {
            port.connected.collect { isUp ->
                if (isUp) {
                    startHeartbeatLoop()
                } else {
                    stopHeartbeatLoop()
                    failPendingBulks("ble_disconnected")
                    // Elsewhere: waiting for a slow disk here would hold up the next keep-alive.
                    scope.launch { noteSession(null) }
                }
            }
        }
        scope.launch {
            port.notifications.collect { notif ->
                handleNotification(notif)
            }
        }
    }

    fun connect() = port.connect()

    fun disconnect() {
        stopHeartbeatLoop()
        port.disconnect()
    }

    fun currentStatus(): StatusMessage = synchronized(stateLock) { lastStatus }

    fun currentProgram(): ProgramMessage = synchronized(stateLock) { lastProgramMsg }

    fun latestFrame(): TimedFrame? = synchronized(stateLock) { lastFrame?.let { TimedFrame(it, lastFrameAtMs) } }

    /** Seed the cached program locally (e.g., right after pushing a program to the board). */
    fun cacheProgram(program: Program, crc16: Int) {
        synchronized(stateLock) {
            cachedProgram = program
            cachedProgramCrc16 = crc16 and 0xFFFF
            lastProgramMsg = lastProgramMsg.copy(
                program = program,
                totalDuration = program.intervals.sumOf { it.duration },
            )
        }
    }

    // --- P0 Safety Commands (CMD_STOP_PAUSE) ---

    suspend fun stopProgram(): ProgramMessage = mapAttErrors {
        val payload = TreddyBleProtocol.encodeStopPause(nextSeq(), TreddyBleProtocol.StopOp.STOP)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P0_STOP_PAUSE,
        )
        synchronized(stateLock) {
            lastProgramMsg = lastProgramMsg.copy(running = false, paused = false)
            lastProgramMsg
        }
    }

    suspend fun emergencyStop(): ProgramMessage = mapAttErrors {
        val payload = TreddyBleProtocol.encodeStopPause(nextSeq(), TreddyBleProtocol.StopOp.EMERGENCY_STOP)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P0_STOP_PAUSE,
        )
        synchronized(stateLock) {
            lastProgramMsg = lastProgramMsg.copy(running = false, paused = false)
            lastStatus = lastStatus.copy(emuSpeed = 0, emuSpeedMph = 0.0, emuIncline = 0.0)
            lastProgramMsg
        }
    }

    suspend fun pauseProgram(action: String?): ProgramMessage = mapAttErrors {
        val op = when (action?.lowercase()) {
            "resume" -> TreddyBleProtocol.StopOp.RESUME
            "pause" -> TreddyBleProtocol.StopOp.PAUSE
            else -> if (currentProgram().paused) TreddyBleProtocol.StopOp.RESUME else TreddyBleProtocol.StopOp.PAUSE
        }
        val payload = TreddyBleProtocol.encodeStopPause(nextSeq(), op)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P0_STOP_PAUSE,
        )
        synchronized(stateLock) {
            lastProgramMsg = when (op) {
                TreddyBleProtocol.StopOp.PAUSE -> lastProgramMsg.copy(paused = true)
                TreddyBleProtocol.StopOp.RESUME -> lastProgramMsg.copy(running = true, paused = false)
                else -> lastProgramMsg
            }
            lastProgramMsg
        }
    }

    suspend fun setProxy(): StatusMessage = mapAttErrors {
        val payload = TreddyBleProtocol.encodeStopPause(nextSeq(), TreddyBleProtocol.StopOp.PROXY_HANDBACK)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P0_STOP_PAUSE,
        )
        synchronized(stateLock) {
            lastStatus = lastStatus.copy(proxy = true, emulate = false, emuSpeed = 0, emuSpeedMph = 0.0)
            lastStatus
        }
    }

    /**
     * Whether the board has a relay fault latched right now: a fresh read of its state, since the
     * last notification can be missing (just connected) or out of date. Falls back to the last
     * notification only when the read fails.
     */
    suspend fun readFaultLatched(): Boolean {
        val fresh = try {
            TreddyBleProtocol.decodeStateNotify(
                port.read(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, GattPriority.P1_MOTION_CONTROL),
            )
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            null
        }
        return fresh?.fault ?: synchronized(stateLock) { lastFrame?.fault == true }
    }

    suspend fun resetFault(): GenericOkResponse = mapAttErrors {
        val payload = TreddyBleProtocol.encodeStopPause(nextSeq(), TreddyBleProtocol.StopOp.RESET_FAULT)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P0_STOP_PAUSE,
        )
        GenericOkResponse(ok = true)
    }

    // --- P1 Motion & Program Control (CMD_CONTROL) ---

    suspend fun setSpeed(mph: Double): StatusMessage = mapAttErrors {
        val tenths = TreddyBleProtocol.mphToTenths(mph)
        val payload = TreddyBleProtocol.encodeSetSpeed(nextSeq(), tenths)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
            coalesceKey = "speed",
        )
        synchronized(stateLock) {
            lastStatus = lastStatus.copy(emuSpeed = tenths, emuSpeedMph = tenths / 10.0)
            lastStatus
        }
    }

    suspend fun setIncline(pct: Double): StatusMessage = mapAttErrors {
        val halfPct = TreddyBleProtocol.inclineToHalfPct(pct)
        val payload = TreddyBleProtocol.encodeSetIncline(nextSeq(), halfPct)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
            coalesceKey = "incline",
        )
        synchronized(stateLock) {
            lastStatus = lastStatus.copy(emuIncline = halfPct / 2.0)
            lastStatus
        }
    }

    suspend fun setEmulate(enabled: Boolean): StatusMessage = mapAttErrors {
        val payload = TreddyBleProtocol.encodeSetEmulate(nextSeq(), enabled)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )
        synchronized(stateLock) {
            lastStatus = lastStatus.copy(emulate = enabled, proxy = !enabled)
            lastStatus
        }
    }

    suspend fun setUserMetrics(weightLbs: Int, vestLbs: Int, ftmsOverrideAllowed: Boolean = false) = mapAttErrors {
        val payload = TreddyBleProtocol.encodeSetUserMetrics(nextSeq(), weightLbs, vestLbs, ftmsOverrideAllowed)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )
    }

    suspend fun quickStart(
        speed: Double,
        incline: Double,
        durationMinutes: Int,
        weightLbs: Int,
        vestLbs: Int,
    ): GenericOkResponse = mapAttErrors {
        val payload = TreddyBleProtocol.encodeQuickStart(
            seq = nextSeq(),
            speedTenths = TreddyBleProtocol.mphToTenths(speed),
            inclineHalfPct = TreddyBleProtocol.inclineToHalfPct(incline),
            durationMinutes = durationMinutes,
            weightLbs = weightLbs,
            vestLbs = vestLbs,
        )
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )
        GenericOkResponse(ok = true)
    }

    suspend fun pushAndCommitProgram(
        program: Program,
        action: TreddyBleProtocol.ProgCommitAction,
        weightLbs: Int,
        vestLbs: Int,
    ): ProgramMessage = mapAttErrors {
        val packed = program.intervals.take(24).map { iv ->
            TreddyBleProtocol.PackedInterval(
                durationSec = iv.duration.roundToInt().coerceAtLeast(1),
                speedTenths = TreddyBleProtocol.mphToTenths(iv.speed),
                inclineHalfPct = TreddyBleProtocol.inclineToHalfPct(iv.incline),
                name = iv.name.take(24),
            )
        }
        val manual = program.manual == true
        val crc32 = TreddyBleProtocol.computeProgramCrc32(program.name, manual, packed)
        val crc16 = TreddyBleProtocol.computeProgramCrc16(program.name, manual, packed)

        val begin = TreddyBleProtocol.encodeProgBegin(
            seq = nextSeq(),
            intervalCount = packed.size,
            manual = manual,
            crc32 = crc32,
            weightLbs = weightLbs,
            vestLbs = vestLbs,
            name = program.name,
        )
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = begin,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P2_BULK_OTA,
        )

        for ((startIdx, batch) in TreddyBleProtocol.chunkIntervals(packed)) {
            val chunk = TreddyBleProtocol.encodeProgChunk(nextSeq(), startIdx, batch)
            port.write(
                charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
                payload = chunk,
                writeType = GattWriteType.WITH_RESPONSE,
                priority = GattPriority.P2_BULK_OTA,
            )
        }

        val commit = TreddyBleProtocol.encodeProgCommit(nextSeq(), action)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = commit,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )

        cacheProgram(program, crc16)
        synchronized(stateLock) {
            val runningNow = action != TreddyBleProtocol.ProgCommitAction.LOAD
            lastProgramMsg = lastProgramMsg.copy(
                program = program,
                running = runningNow,
                paused = false,
                completed = false,
                currentInterval = 0,
                intervalElapsed = 0.0,
                totalElapsed = 0.0,
                totalDuration = program.intervals.sumOf { it.duration },
            )
            lastProgramMsg
        }
    }

    suspend fun startLoadedProgram(): ProgramMessage = mapAttErrors {
        val payload = TreddyBleProtocol.encodeIntervalOp(
            seq = nextSeq(),
            sub = TreddyBleProtocol.IntervalSubOp.START_LOADED,
            delta = 0,
        )
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )
        synchronized(stateLock) {
            lastProgramMsg = lastProgramMsg.copy(running = true, paused = false, completed = false)
            lastProgramMsg
        }
    }

    suspend fun intervalOp(sub: TreddyBleProtocol.IntervalSubOp, delta: Int = 0): ProgramMessage = mapAttErrors {
        val payload = TreddyBleProtocol.encodeIntervalOp(nextSeq(), sub, delta)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )
        currentProgram()
    }

    suspend fun hrmOp(sub: TreddyBleProtocol.HrmSubOp, address: String = ""): GenericOkResponse = mapAttErrors {
        val payload = TreddyBleProtocol.encodeHrmOp(nextSeq(), sub, address)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = payload,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )
        GenericOkResponse(ok = true)
    }

    // --- P2 Bulk Stream Reads (BULK_STREAM) ---

    suspend fun fetchBulkJson(kind: TreddyBleProtocol.BulkKind, arg: Int = 0): String = mapAttErrors {
        val reqId = (bulkReqSeq.getAndIncrement() and 0xFF).let { if (it == 0) 1 else it }
        val deferred = CompletableDeferred<String>()
        val assembly = BulkAssembly(deferred)
        pendingBulks[reqId] = assembly
        try {
            val req = TreddyBleProtocol.encodeBulkRequest(reqId, kind, arg)
            port.write(
                charId = TreddyBleProtocol.CHAR_ID_BULK_STREAM,
                payload = req,
                writeType = GattWriteType.WITH_RESPONSE,
                priority = GattPriority.P2_BULK_OTA,
            )
            withTimeout(bulkTimeoutMs) { deferred.await() }
        } finally {
            pendingBulks.remove(reqId, assembly)
        }
    }

    suspend fun fetchHrmStatus(): HrmStatusResponse {
        val raw = runCatching { fetchBulkJson(TreddyBleProtocol.BulkKind.HRM_JSON) }.getOrNull()
        if (raw != null) {
            val parsed = runCatching { json.decodeFromString(HrmStatusResponse.serializer(), raw) }.getOrNull()
            if (parsed != null) {
                synchronized(stateLock) { cachedHrmDevice = parsed.device }
                if (parsed.availableDevices.isNotEmpty()) {
                    _messages.tryEmit(ScanResultMessage(devices = parsed.availableDevices))
                }
                return parsed
            }
        }
        val st = currentStatus()
        return HrmStatusResponse(
            heartRate = st.heartRate,
            connected = st.hrmConnected,
            device = st.hrmDevice,
        )
    }

    suspend fun fetchLog(lines: Int): LogResponse {
        val raw = fetchBulkJson(TreddyBleProtocol.BulkKind.LOG_JSON, arg = lines.coerceIn(1, 0xFFFF))
        return json.decodeFromString(LogResponse.serializer(), raw)
    }

    suspend fun fetchProgramFromBoard(): ProgramMessage {
        val raw = fetchBulkJson(TreddyBleProtocol.BulkKind.PROG_JSON)
        val elem = json.parseToJsonElement(raw).jsonObject
        val msg = if ("intervals" in elem && "program" !in elem) {
            val prog = json.decodeFromString(Program.serializer(), raw)
            currentProgram().copy(program = prog, totalDuration = prog.intervals.sumOf { it.duration })
        } else {
            json.decodeFromString(ProgramMessage.serializer(), raw)
        }
        val prog = msg.program
        synchronized(stateLock) {
            if (prog != null) {
                cachedProgram = prog
                val frameCrc = lastFrame?.progCrc16 ?: 0
                if (frameCrc != 0) cachedProgramCrc16 = frameCrc
            }
            lastProgramMsg = msg
        }
        _messages.tryEmit(msg)
        return msg
    }

    // --- Internal Notification Dispatch ---

    private fun handleNotification(notif: GattNotification) {
        when (notif.charId) {
            TreddyBleProtocol.CHAR_ID_STATE_NOTIFY -> handleStateNotify(notif.payload)
            TreddyBleProtocol.CHAR_ID_BULK_STREAM -> handleBulkChunk(notif.payload)
        }
    }

    private fun handleStateNotify(payload: ByteArray) {
        val frame = TreddyBleProtocol.decodeStateNotify(payload) ?: return

        val needProgFetch: Boolean
        val needLastRunFetch: Boolean
        val needHrmFetch: Boolean
        val treadChanged: Boolean
        val statusMsg: StatusMessage
        val progMsg: ProgramMessage
        val sessMsg: SessionMessage
        val hrMsg: HRMessage?
        // "Connected" = tread talking AND console frames fresh (board bit 13). Gates only speed/incline UI; Stop never reads it.
        val consoleLive = frame.treadOk && frame.consoleFresh

        synchronized(stateLock) {
            lastFrame = frame
            lastFrameAtMs = clockMs()
            treadChanged = lastTreadOk != consoleLive
            lastTreadOk = consoleLive

            val motorMap = if (frame.motorErr != 0) {
                mapOf("err" to "E${frame.motorErr}")
            } else {
                emptyMap()
            }
            statusMsg = StatusMessage(
                proxy = frame.isProxy,
                emulate = frame.isEmulate,
                emuSpeed = frame.emuSpeedTenths,
                emuSpeedMph = TreddyBleProtocol.tenthsToMph(frame.emuSpeedTenths),
                emuIncline = TreddyBleProtocol.halfPctToIncline(frame.emuInclineHalfPct),
                speed = if (frame.busSpeedTenths >= 0) TreddyBleProtocol.tenthsToMph(frame.busSpeedTenths) else null,
                incline = if (frame.busInclineHalfPct >= 0) TreddyBleProtocol.halfPctToIncline(frame.busInclineHalfPct) else null,
                motor = motorMap,
                treadmillConnected = consoleLive,
                heartRate = frame.hrBpm,
                hrmConnected = frame.hrmConnected,
                hrmDevice = if (frame.hrmConnected) cachedHrmDevice else "",
            )
            lastStatus = statusMsg

            needProgFetch = frame.progCrc16 != 0 && frame.progCrc16 != cachedProgramCrc16
            if (frame.progCrc16 == 0) {
                cachedProgramCrc16 = 0
            }

            progMsg = ProgramMessage(
                program = if (frame.progCrc16 != 0 && frame.progCrc16 == cachedProgramCrc16) cachedProgram else null,
                running = frame.running,
                paused = frame.paused,
                completed = frame.completed,
                currentInterval = frame.curIv,
                intervalElapsed = frame.ivElapsedSec.toDouble(),
                totalElapsed = frame.totalElapsedSec.toDouble(),
                totalDuration = frame.totalDurSec.toDouble(),
            )
            lastProgramMsg = progMsg.copy(program = progMsg.program ?: lastProgramMsg.program)

            if (frame.sessionActive && sessionWallStartedAt.isEmpty()) {
                sessionWallStartedAt = Instant.now().toString()
            } else if (!frame.sessionActive) {
                sessionWallStartedAt = ""
            }
            sessMsg = SessionMessage(
                active = frame.sessionActive,
                elapsed = frame.sessElapsedSec.toDouble(),
                distance = (frame.distMm / 1000.0) / METERS_PER_MILE,
                vertFeet = frame.vertTenthsFt / 10.0,
                calories = frame.calories.toDouble(),
                wallStartedAt = sessionWallStartedAt,
            )

            needHrmFetch = frame.hrmConnected && (!lastHrmConnected || cachedHrmDevice.isEmpty())
            val hrmChanged = frame.hrmConnected != lastHrmConnected || frame.hrBpm != lastStatus.heartRate
            lastHrmConnected = frame.hrmConnected
            hrMsg = if (hrmChanged || frame.hrmConnected) {
                HRMessage(
                    bpm = frame.hrBpm,
                    connected = frame.hrmConnected,
                    device = if (frame.hrmConnected) cachedHrmDevice else "",
                )
            } else {
                null
            }

            needLastRunFetch = frame.lastRunPending
        }

        if (treadChanged) {
            _messages.tryEmit(ConnectionMessage(connected = consoleLive))
        }
        _messages.tryEmit(statusMsg)
        _messages.tryEmit(progMsg)
        _messages.tryEmit(sessMsg)
        hrMsg?.let { _messages.tryEmit(it) }
        noteSession(frame)

        if (needProgFetch && progFetchInFlight.compareAndSet(false, true)) {
            scope.launch {
                try {
                    fetchProgramFromBoard()
                } catch (e: CancellationException) {
                    throw e
                } catch (t: Throwable) {
                    runCatching { Log.w(TAG, "Auto ProgJson fetch failed: ${t.message}") }
                } finally {
                    progFetchInFlight.set(false)
                }
            }
        }

        if (needLastRunFetch && lastRunFetchInFlight.compareAndSet(false, true)) {
            scope.launch {
                try {
                    pullAndAckLastRun()
                } catch (e: CancellationException) {
                    throw e
                } catch (t: Throwable) {
                    runCatching { Log.w(TAG, "Auto LastRunJson fetch failed: ${t.message}") }
                } finally {
                    lastRunFetchInFlight.set(false)
                }
            }
        }

        if (needHrmFetch && hrmFetchInFlight.compareAndSet(false, true)) {
            scope.launch {
                try {
                    fetchHrmStatus()
                } catch (e: CancellationException) {
                    throw e
                } catch (_: Throwable) {
                    // Best-effort device name fetch
                } finally {
                    hrmFetchInFlight.set(false)
                }
            }
        }
    }

    /**
     * Tells the store when a workout starts and ends; null means the link is down. Only changes
     * reach the store, which writes to disk, and nothing it throws may stop frame handling.
     */
    private fun noteSession(frame: TreddyBleProtocol.StateNotifyFrame?) = synchronized(sessionLock) {
        if (frame == null && port.connected.value) return@synchronized // already back
        // The board let go of the last run, though the app may not have heard its answer.
        if (frame?.lastRunPending == false) runCatching { localStore.noteRunAcknowledged() }
        // A frame handled after the link dropped must not bring the workout back.
        val live = frame?.takeIf { port.connected.value }
        val next = when {
            live == null -> SessionPhase.UNKNOWN
            live.sessionActive -> SessionPhase.LIVE
            sessionPhase == SessionPhase.NO_RUN_COMING && !live.lastRunPending -> SessionPhase.NO_RUN_COMING
            else -> {
                if (sessionPhase != SessionPhase.ENDED || live.lastRunPending) idleSinceMs = clockMs()
                if (clockMs() - idleSinceMs >= RUN_SETTLE_MS) SessionPhase.NO_RUN_COMING else SessionPhase.ENDED
            }
        }
        if (next == sessionPhase) {
            runCatching { localStore.retryUnsaved() }
            return@synchronized
        }
        sessionPhase = next
        runCatching {
            when (next) {
                SessionPhase.UNKNOWN -> localStore.noteLinkLost()
                SessionPhase.LIVE -> localStore.noteSessionStarted()
                SessionPhase.ENDED -> localStore.noteSessionEnded()
                SessionPhase.NO_RUN_COMING -> localStore.noteNoRunComing()
            }
        }.onFailure { t -> runCatching { Log.w(TAG, "Couldn't note the session: ${t.message}") } }
    }

    private suspend fun pullAndAckLastRun() {
        // If we haven't fetched the board's current program yet, fetch it first so
        // recordCompletedRun can link the run to the matching history entry.
        val hasProg = synchronized(stateLock) { cachedProgram != null }
        val hasCrc = synchronized(stateLock) { (lastFrame?.progCrc16 ?: 0) != 0 }
        if (!hasProg && hasCrc) {
            runCatching { fetchProgramFromBoard() }
        }
        val raw = fetchBulkJson(TreddyBleProtocol.BulkKind.LAST_RUN_JSON)
        val lr = json.decodeFromString(LastRunPayload.serializer(), raw)
        // The board has no run to give: this frame was sent before it got the last acknowledgement.
        if (lr.runSeq == 0L && lr.elapsedSec == 0L && lr.totalElapsedSec == 0L) return
        val prog = synchronized(stateLock) { cachedProgram }
        val elapsedS = if (lr.totalElapsedSec > 0L) lr.totalElapsedSec else lr.elapsedSec
        val distMeters = if (lr.distanceMm > 0L) lr.distanceMm / 1000.0 else lr.distanceM
        val cals = lr.calories ?: (lr.caloriesTenths / 10.0)
        val runRecord = RunRecord(
            id = localStore.runId(
                BoardRunKey(
                    runSeq = lr.runSeq,
                    elapsedSec = elapsedS,
                    distanceMm = (distMeters * 1000.0).roundToLong(),
                    caloriesTenths = (cals * 10.0).roundToLong(),
                    endReason = lr.endReason,
                    programCrc16 = lr.programCrc16,
                ),
            ),
            endedAt = Instant.now().toString(),
            elapsed = elapsedS.toDouble(),
            distance = distMeters / METERS_PER_MILE,
            vertFeet = lr.vertTenthsFt / 10.0,
            calories = cals,
            endReason = lr.endReason,
            programName = lr.programName ?: prog?.name,
            programCompleted = lr.programCompleted || lr.endReason == "completed",
            isManual = lr.isManual,
            transport = transportLabel,
        )
        if (!keepRunsOutOfHistory) {
            val stored = localStore.recordCompletedRun(
                run = runRecord,
                program = prog,
                lastInterval = lr.curIv,
                lastElapsedSec = elapsedS.toDouble(),
            )
            if (!stored) {
                // The board keeps the run and offers it again in its next frame.
                flightRecorder?.recordBle("run_not_stored", mapOf("run_seq" to lr.runSeq, "tr" to transportLabel))
                return
            }
        }
        val ack = TreddyBleProtocol.encodeAckRun(nextSeq(), lr.runSeq)
        port.write(
            charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
            payload = ack,
            writeType = GattWriteType.WITH_RESPONSE,
            priority = GattPriority.P1_MOTION_CONTROL,
        )
        runCatching { localStore.noteRunAcknowledged() }
        flightRecorder?.recordBle("ack_run", mapOf("run_seq" to lr.runSeq, "reason" to lr.endReason, "tr" to transportLabel))
    }

    private fun handleBulkChunk(payload: ByteArray) {
        val chunk = TreddyBleProtocol.decodeBulkNotify(payload) ?: return
        val assembly = pendingBulks[chunk.reqId] ?: return
        synchronized(assembly) {
            assembly.chunks[chunk.chunkIndex] = chunk.payload
            if (chunk.isEof) {
                val out = ByteArrayOutputStream()
                for ((_, bytes) in assembly.chunks) {
                    out.write(bytes)
                }
                assembly.deferred.complete(out.toString(Charsets.UTF_8.name()))
            }
        }
    }

    private fun startHeartbeatLoop() {
        heartbeatJob?.cancel()
        heartbeatJob = scope.launch {
            val watch = KeepAliveWatch()
            while (isActive && port.connected.value) {
                if (holdKeepAlivesForTest) { delay(heartbeatIntervalMs); continue }
                val sentAt = clockMs()
                var error: String? = null
                try {
                    val hb = TreddyBleProtocol.encodeHeartbeat(nextSeq())
                    port.write(
                        charId = TreddyBleProtocol.CHAR_ID_CMD_CONTROL,
                        payload = hb,
                        writeType = GattWriteType.WITH_RESPONSE,
                        priority = GattPriority.P1_MOTION_CONTROL,
                        coalesceKey = "heartbeat",
                    )
                } catch (e: CancellationException) {
                    throw e
                } catch (t: Throwable) {
                    // Link drop or transient busy; loop retries while connected
                    error = t.message ?: t.javaClass.simpleName
                }
                // Never let the record of a keep-alive stop the keep-alives.
                runCatching {
                    val doneAt = clockMs()
                    _keepAlives.tryEmit(KeepAliveSample(sentAt, doneAt, transportLabel, error))
                    for (ev in watch.onWrite(sentAt, doneAt, error)) {
                        flightRecorder?.recordBle(ev.name, ev.details + ("tr" to transportLabel))
                    }
                }
                delay(heartbeatIntervalMs)
            }
        }
    }

    private fun stopHeartbeatLoop() {
        heartbeatJob?.cancel()
        heartbeatJob = null
    }

    private fun failPendingBulks(reason: String) {
        val err = GattException(GattException.STATUS_DISCONNECTED, reason)
        for (k in pendingBulks.keys.toList()) {
            pendingBulks.remove(k)?.deferred?.completeExceptionally(err)
        }
    }

    private fun nextSeq(): Int = cmdSeq.getAndIncrement() and 0xFF

    private suspend inline fun <T> mapAttErrors(block: () -> T): T {
        return try {
            block()
        } catch (e: GattException) {
            val att = e.attError
            if (att != null) {
                throw att.toRefusal()
            }
            throw e
        }
    }
}
