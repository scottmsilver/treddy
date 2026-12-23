package com.precor.treadmill.fakeboard

import com.precor.treadmill.ble.GattException
import com.precor.treadmill.ble.GattNotification
import com.precor.treadmill.ble.GattPort
import com.precor.treadmill.ble.GattPriority
import com.precor.treadmill.ble.GattWriteType
import com.precor.treadmill.ble.TreddyBleProtocol

import com.precor.treadmill.ble.TreddyBleProtocol.AttError
import com.precor.treadmill.ble.TreddyBleProtocol.ControlOp
import com.precor.treadmill.ble.TreddyBleProtocol.IntervalSubOp
import com.precor.treadmill.ble.TreddyBleProtocol.PackedInterval
import com.precor.treadmill.ble.TreddyBleProtocol.ProgCommitAction
import com.precor.treadmill.ble.TreddyBleProtocol.StopOp
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.di.AppJson
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import kotlinx.serialization.json.putJsonObject
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * A treadmill board in software, for the uiTest build only (the emulator has no board and must
 * never reach the real one). It speaks TRDY-GATT v1 with the app's own [TreddyBleProtocol]:
 * a STATE_NOTIFY frame every board second, the CMD_STOP_PAUSE and CMD_CONTROL commands, and the
 * BULK_STREAM replies the engine asks for. Programs run on its own clock, the reported belt
 * speed follows the commanded speed, and a running belt safety-pauses when keep-alives stop
 * for the board's 4 s lease or the link drops. No radio and no Android BLE classes.
 *
 * [secondMs] is how long one board second lasts (tests shorten it).
 */
class FakeBoardGattPort(
    private val scope: CoroutineScope,
    private val secondMs: Long = 1_000L,
    private val log: (String) -> Unit = {},
) : GattPort {

    companion object {
        const val TRANSPORT_LABEL = "fake_board"
        /** uiTest-only package: verifyFakeBoard fails debug and release if any class lives in it. */
        const val NAMESPACE = "com.precor.treadmill.fakeboard"
        const val LEASE_SECONDS = 4
        private const val MAX_INTERVALS = 24
        private const val BULK_CHUNK_BYTES = 200
        private const val MM_PER_TENTH_MPH_SECOND = 44.704 // 1609344 mm/mi / 36000
    }

    private val _connected = MutableStateFlow(false)
    override val connected: StateFlow<Boolean> = _connected.asStateFlow()

    private val _notifications = MutableSharedFlow<GattNotification>(extraBufferCapacity = 128)
    override val notifications: SharedFlow<GattNotification> = _notifications.asSharedFlow()

    override val transportLabel: String = TRANSPORT_LABEL

    private class Staged(val count: Int, val manual: Boolean, val crc32: Long, val name: String) {
        val intervals = arrayOfNulls<PackedInterval>(count)
    }

    private class LoadedProgram(val name: String, val manual: Boolean, val intervals: MutableList<PackedInterval>) {
        val crc16: Int = TreddyBleProtocol.computeProgramCrc16(name, manual, intervals)
        val totalSec: Long get() = intervals.sumOf { it.durationSec.toLong() }
    }

    // Board state; every field is guarded by [lock].
    private val lock = Any()
    private var mode = TreddyBleProtocol.MODE_PROXY
    private var speedTenths = 0
    private var inclineHalfPct = 0
    private var program: LoadedProgram? = null
    private var staged: Staged? = null
    private var running = false
    private var paused = false
    private var inhibited = false
    private var completed = false
    private var curIv = 0
    private var ivElapsed = 0
    private var totalElapsed = 0L
    private var sessElapsed = 0L
    private var distMm = 0.0
    private var stateSeq = 0
    private var lastSeq = 0
    private var runSeq = 0L
    private var pendingRun: String? = null

    /** Test hook: the console has gone quiet, so the board stops reporting CONSOLE_FRESH. */
    @Volatile var consoleQuiet = false

    private var tickJob: Job? = null
    private var leaseJob: Job? = null
    /** Bumped by every renewal and stop: a lease timer that fires late may not pause a renewed belt. */
    private var leaseGen = 0L

    override fun connect() {
        synchronized(lock) {
            if (_connected.value) return
            _connected.value = true
            tickJob = scope.launch {
                while (isActive) {
                    delay(secondMs)
                    tick()
                }
            }
        }
        log("connect: fake board up (no radio, no bridge)")
        notifyState()
    }

    override fun disconnect() {
        synchronized(lock) {
            if (!_connected.value) return
            _connected.value = false
            tickJob?.cancel()
            tickJob = null
            // The board expires the peer's lease when the link drops.
            safetyPause()
        }
        log("disconnect")
    }

    override fun dropLinkForTest() = disconnect()

    override suspend fun write(
        charId: Int,
        payload: ByteArray,
        writeType: GattWriteType,
        priority: GattPriority,
        coalesceKey: String?,
    ) {
        if (!_connected.value) throw GattException(GattException.STATUS_DISCONNECTED, "fake board not connected")
        when (charId) {
            TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE -> synchronized(lock) { stopPause(payload) }
            TreddyBleProtocol.CHAR_ID_CMD_CONTROL -> synchronized(lock) { control(payload) }
            TreddyBleProtocol.CHAR_ID_BULK_STREAM -> { bulk(payload); return }
            else -> reject(AttError.REFUSED)
        }
        notifyState()
    }

    override suspend fun read(charId: Int, priority: GattPriority): ByteArray {
        if (!_connected.value) throw GattException(GattException.STATUS_DISCONNECTED, "fake board not connected")
        if (charId != TreddyBleProtocol.CHAR_ID_STATE_NOTIFY) reject(AttError.REFUSED)
        return synchronized(lock) { TreddyBleProtocol.encodeStateNotify(frame()) }
    }

    private fun reject(error: AttError, why: String = ""): Nothing =
        throw GattException(error.code, if (why.isEmpty()) error.message else "${error.message}: $why")

    // --- CMD_STOP_PAUSE ---

    private fun stopPause(payload: ByteArray) {
        if (payload.size < 2) reject(AttError.BAD_FORMAT, "short stop frame")
        lastSeq = payload[0].toInt() and 0xFF
        val op = StopOp.entries.firstOrNull { it.code == (payload[1].toInt() and 0xFF) } ?: reject(AttError.BAD_FORMAT, "stop op")
        log("cmd $op")
        when (op) {
            StopOp.STOP, StopOp.EMERGENCY_STOP -> endSession(if (op == StopOp.STOP) "user_stop" else "emergency_stop", completedNow = false)
            StopOp.PAUSE -> if (running && !paused) {
                paused = true
                stopBelt()
            }
            StopOp.RESUME -> {
                if (!running || !paused) reject(AttError.NO_PAUSED_PROG)
                paused = false
                inhibited = false
                driveInterval()
                renewLease()
            }
            StopOp.PROXY_HANDBACK -> {
                if (running && !paused) paused = true
                stopBelt()
            }
            StopOp.RESET_FAULT -> Unit
        }
    }

    // --- CMD_CONTROL ---

    private fun control(payload: ByteArray) {
        if (payload.size < 2) reject(AttError.BAD_FORMAT, "short control frame")
        lastSeq = payload[0].toInt() and 0xFF
        val op = ControlOp.entries.firstOrNull { it.code == (payload[1].toInt() and 0xFF) } ?: reject(AttError.BAD_FORMAT, "control op")
        val body = ByteBuffer.wrap(payload, 2, payload.size - 2).order(ByteOrder.LITTLE_ENDIAN)
        if (op != ControlOp.HEARTBEAT) log("cmd $op")
        try {
            when (op) {
                ControlOp.HEARTBEAT -> renewLease()
                ControlOp.SET_SPEED -> {
                    // Only Resume moves a paused belt, as on the board.
                    if (inhibited) reject(AttError.INHIBITED, "safety-paused; resume first")
                    if (running && paused) reject(AttError.REFUSED, "paused; resume first")
                    speedTenths = (body.short.toInt() and 0xFFFF).coerceIn(0, 120)
                    mode = if (speedTenths > 0 || running) TreddyBleProtocol.MODE_EMULATE else mode
                    renewLease()
                }
                ControlOp.SET_INCLINE -> {
                    inclineHalfPct = body.short.toInt().coerceIn(0, 30)
                    renewLease()
                }
                ControlOp.SET_EMULATE -> {
                    mode = if (body.get().toInt() != 0) TreddyBleProtocol.MODE_EMULATE else TreddyBleProtocol.MODE_PROXY
                    if (mode == TreddyBleProtocol.MODE_PROXY) stopBelt()
                }
                ControlOp.QUICK_START -> {
                    val spd = body.short.toInt() and 0xFFFF
                    val inc = body.short.toInt()
                    val minutes = (body.short.toInt() and 0xFFFF).coerceAtLeast(1)
                    val iv = PackedInterval(minutes * 60, spd.coerceIn(0, 120), inc.coerceIn(0, 30), "Manual")
                    startProgram(LoadedProgram("Manual", manual = true, intervals = mutableListOf(iv)))
                }
                ControlOp.PROG_BEGIN -> {
                    val count = body.get().toInt() and 0xFF
                    val flags = body.get().toInt() and 0xFF
                    val crc32 = body.int.toLong() and 0xFFFFFFFFL
                    body.short; body.short // weight, vest
                    val name = body.string(body.get().toInt() and 0xFF)
                    if (count !in 1..MAX_INTERVALS) reject(AttError.BAD_FORMAT, "interval count $count")
                    staged = Staged(count, manual = flags and 1 != 0, crc32 = crc32, name = name)
                }
                ControlOp.PROG_CHUNK -> {
                    val s = staged ?: reject(AttError.REFUSED)
                    val start = body.get().toInt() and 0xFF
                    val count = body.get().toInt() and 0xFF
                    for (i in start until start + count) {
                        if (i >= s.count) reject(AttError.BAD_FORMAT, "chunk past interval count")
                        val dur = body.short.toInt() and 0xFFFF
                        val spd = body.get().toInt() and 0xFF
                        val inc = body.get().toInt()
                        s.intervals[i] = PackedInterval(dur, spd, inc, body.string(body.get().toInt() and 0xFF))
                    }
                }
                ControlOp.PROG_COMMIT -> {
                    val code = body.get().toInt() and 0xFF
                    val action = ProgCommitAction.entries.firstOrNull { it.code == code }
                        ?: reject(AttError.BAD_FORMAT, "commit action")
                    val s = staged ?: reject(AttError.REFUSED)
                    staged = null
                    val ivs = s.intervals.toList()
                    if (ivs.any { it == null }) reject(AttError.BAD_FORMAT, "intervals missing")
                    val list = ivs.filterNotNull().toMutableList()
                    if (TreddyBleProtocol.computeProgramCrc32(s.name, s.manual, list) != s.crc32) reject(AttError.BAD_FORMAT, "crc32 mismatch")
                    val loaded = LoadedProgram(s.name, s.manual, list)
                    when (action) {
                        ProgCommitAction.LOAD -> {
                            if (running) reject(AttError.REFUSED)
                            program = loaded
                            completed = false
                            resetProgramClock()
                        }
                        ProgCommitAction.START, ProgCommitAction.REPLACE_ACTIVE -> startProgram(loaded)
                    }
                }
                ControlOp.INTERVAL_OP -> intervalOp(body.get().toInt() and 0xFF, body.int)
                ControlOp.ACK_RUN -> if ((body.int.toLong() and 0xFFFFFFFFL) == runSeq) pendingRun = null
                ControlOp.SET_USER_METRICS, ControlOp.HRM_OP, ControlOp.AUTH_SESSION -> Unit
            }
        } catch (_: java.nio.BufferUnderflowException) {
            reject(AttError.BAD_FORMAT, "$op frame too short")
        }
    }

    private fun intervalOp(sub: Int, delta: Int) {
        val p = program ?: reject(AttError.REFUSED)
        when (IntervalSubOp.entries.firstOrNull { it.code == sub } ?: reject(AttError.BAD_FORMAT, "interval op $sub")) {
            IntervalSubOp.START_LOADED -> if (!running) startProgram(p) else reject(AttError.REFUSED)
            IntervalSubOp.SKIP -> {
                if (!running) reject(AttError.REFUSED)
                // Program time is real time: the interval left is cut to the time spent in it.
                p.intervals[curIv] = p.intervals[curIv].copy(durationSec = ivElapsed.coerceAtLeast(1))
                nextInterval()
            }
            IntervalSubOp.PREV -> {
                if (!running) reject(AttError.REFUSED)
                curIv = (curIv - 1).coerceAtLeast(0)
                ivElapsed = 0
                driveInterval()
            }
            IntervalSubOp.EXTEND, IntervalSubOp.ADJUST_DURATION -> {
                if (!running) reject(AttError.REFUSED)
                val iv = p.intervals[curIv]
                p.intervals[curIv] = iv.copy(durationSec = (iv.durationSec + delta).coerceIn(ivElapsed + 1, 0xFFFF))
            }
        }
    }

    // --- Program clock ---

    private fun startProgram(p: LoadedProgram) {
        if (p.intervals.isEmpty()) reject(AttError.REFUSED)
        program = p
        running = true
        paused = false
        inhibited = false
        completed = false
        resetProgramClock()
        sessElapsed = 0
        distMm = 0.0
        driveInterval()
        renewLease()
    }

    private fun resetProgramClock() {
        curIv = 0
        ivElapsed = 0
        totalElapsed = 0
    }

    /** A running, unpaused program's belt takes the current interval's speed and incline. */
    private fun driveInterval() {
        if (!running || paused) return
        val iv = program?.intervals?.getOrNull(curIv) ?: return
        mode = TreddyBleProtocol.MODE_EMULATE
        speedTenths = iv.speedTenths.coerceIn(0, 120)
        inclineHalfPct = iv.inclineHalfPct.coerceIn(0, 30)
    }

    private fun nextInterval() {
        val p = program ?: return
        if (curIv + 1 >= p.intervals.size) {
            endSession("completed", completedNow = true)
        } else {
            curIv++
            ivElapsed = 0
            driveInterval()
        }
    }

    private fun tick() {
        synchronized(lock) {
            if (running && !paused) {
                ivElapsed++
                totalElapsed++
                val iv = program?.intervals?.getOrNull(curIv)
                if (iv != null && ivElapsed >= iv.durationSec) nextInterval()
            }
            if (running || speedTenths > 0) {
                sessElapsed++
                distMm += speedTenths * MM_PER_TENTH_MPH_SECOND
            }
        }
        notifyState()
    }

    private fun endSession(reason: String, completedNow: Boolean) {
        val p = program
        if (running || speedTenths > 0 || sessElapsed > 0) {
            runSeq++
            pendingRun = buildJsonObject {
                put("run_seq", runSeq)
                put("end_reason", reason)
                put("program_crc16", p?.crc16 ?: 0)
                put("cur_iv", curIv)
                put("iv_elapsed_s", ivElapsed)
                put("total_elapsed_s", totalElapsed)
                put("elapsed_s", sessElapsed)
                put("distance_mm", distMm.toLong())
                put("calories", sessElapsed / 10.0)
                p?.let { put("program_name", it.name) }
                put("program_completed", completedNow)
                put("is_manual", p?.manual == true)
            }.toString()
        }
        running = false
        paused = false
        inhibited = false
        completed = completedNow
        stopBelt()
        mode = TreddyBleProtocol.MODE_PROXY
        sessElapsed = 0
        distMm = 0.0
        if (!completedNow) resetProgramClock()
    }

    private fun stopBelt() {
        speedTenths = 0
        leaseGen++
        leaseJob?.cancel()
        leaseJob = null
    }

    // --- Keep-alive lease ---

    /** The belt is (or is about to be) moving under the app's control. */
    private fun moving(): Boolean = (running && !paused) || speedTenths > 0

    private fun renewLease() {
        val gen = ++leaseGen
        leaseJob?.cancel()
        if (!moving()) {
            leaseJob = null
            return
        }
        leaseJob = scope.launch {
            delay(LEASE_SECONDS * secondMs)
            val expired = synchronized(lock) {
                (gen == leaseGen).also { if (it) safetyPause() }
            }
            if (expired) {
                log("lease expired: safety pause")
                notifyState()
            }
        }
    }

    /** What the board does when the app's lease runs out: the belt stops and a program holds. */
    private fun safetyPause() {
        if (!moving()) return
        if (running) {
            paused = true
            inhibited = true
        } else {
            mode = TreddyBleProtocol.MODE_PROXY
        }
        stopBelt()
    }

    // --- STATE_NOTIFY ---

    private fun frame(): TreddyBleProtocol.StateNotifyFrame {
        val p = program
        var flags = TreddyBleProtocol.FLAG_TREAD_OK
        if (!consoleQuiet) flags = flags or TreddyBleProtocol.FLAG_CONSOLE_FRESH
        if (mode == TreddyBleProtocol.MODE_EMULATE) flags = flags or TreddyBleProtocol.FLAG_RELAY
        if (running) flags = flags or TreddyBleProtocol.FLAG_RUNNING
        if (paused) flags = flags or TreddyBleProtocol.FLAG_PAUSED
        if (inhibited) flags = flags or TreddyBleProtocol.FLAG_INHIBITED
        if (completed) flags = flags or TreddyBleProtocol.FLAG_COMPLETED
        if (pendingRun != null) flags = flags or TreddyBleProtocol.FLAG_LAST_RUN_PENDING
        if (p?.manual == true) flags = flags or TreddyBleProtocol.FLAG_MANUAL
        return TreddyBleProtocol.StateNotifyFrame(
            version = TreddyBleProtocol.STATE_VERSION,
            mode = mode,
            flags = flags,
            stateSeq = stateSeq++ and 0xFFFF,
            lastCmdSeqAck = lastSeq,
            motorErr = 0,
            emuSpeedTenths = speedTenths,
            emuInclineHalfPct = inclineHalfPct,
            busSpeedTenths = speedTenths,
            busInclineHalfPct = inclineHalfPct,
            hrBpm = 0,
            curIv = curIv,
            ivElapsedSec = ivElapsed,
            totalElapsedSec = totalElapsed,
            totalDurSec = p?.totalSec ?: 0L,
            sessElapsedSec = sessElapsed,
            distMm = distMm.toLong(),
            vertTenthsFt = 0,
            calories = (sessElapsed / 10).toInt(),
            progCrc16 = p?.crc16 ?: 0,
        )
    }

    private fun notifyState() {
        if (!_connected.value) return
        val bytes = synchronized(lock) { TreddyBleProtocol.encodeStateNotify(frame()) }
        _notifications.tryEmit(GattNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, bytes))
    }

    // --- BULK_STREAM ---

    private fun bulk(payload: ByteArray) {
        if (payload.size < 4) reject(AttError.BAD_FORMAT, "short bulk request")
        val reqId = payload[0].toInt() and 0xFF
        val kind = TreddyBleProtocol.BulkKind.entries.firstOrNull { it.code == (payload[1].toInt() and 0xFF) }
            ?: reject(AttError.BAD_FORMAT, "bulk kind")
        val json = synchronized(lock) {
            when (kind) {
                TreddyBleProtocol.BulkKind.PROG_JSON -> programJson()
                TreddyBleProtocol.BulkKind.HRM_JSON -> """{"heart_rate":0,"connected":false,"device":"","available_devices":[]}"""
                TreddyBleProtocol.BulkKind.LOG_JSON -> buildJsonObject {
                    putJsonObject("build") { put("commit", kotlinx.serialization.json.JsonPrimitive("fake board")) }
                    putJsonArray("lines") { add(kotlinx.serialization.json.JsonPrimitive("fake board (uiTest build)")) }
                }.toString()
                TreddyBleProtocol.BulkKind.LAST_RUN_JSON -> pendingRun ?: "{}"
            }
        }
        val bytes = json.toByteArray(Charsets.UTF_8)
        val chunks = bytes.toList().chunked(BULK_CHUNK_BYTES).ifEmpty { listOf(emptyList()) }
        chunks.forEachIndexed { i, part ->
            val chunk = TreddyBleProtocol.BulkNotifyChunk(
                reqId = reqId,
                chunkIndex = i,
                flags = if (i == chunks.lastIndex) TreddyBleProtocol.BULK_FLAG_EOF else 0,
                payload = part.toByteArray(),
            )
            _notifications.tryEmit(GattNotification(TreddyBleProtocol.CHAR_ID_BULK_STREAM, TreddyBleProtocol.encodeBulkNotify(chunk)))
        }
    }

    private fun programJson(): String {
        val p = program ?: return "{}"
        val prog = Program(
            name = p.name,
            manual = p.manual,
            intervals = p.intervals.map {
                Interval(
                    name = it.name,
                    duration = it.durationSec.toDouble(),
                    speed = TreddyBleProtocol.tenthsToMph(it.speedTenths),
                    incline = TreddyBleProtocol.halfPctToIncline(it.inclineHalfPct),
                )
            },
        )
        return AppJson.encodeToString(Program.serializer(), prog)
    }

    private fun ByteBuffer.string(len: Int): String {
        val bytes = ByteArray(len)
        get(bytes)
        return String(bytes, Charsets.UTF_8)
    }
}
