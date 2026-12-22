package com.precor.treadmill.ble

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.ResponseBody.Companion.toResponseBody
import retrofit2.HttpException
import retrofit2.Response
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.UUID
import java.util.zip.CRC32
import kotlin.math.roundToInt

/**
 * Shared wire codec for `TRDY-GATT v1` (ESP32 NimBLE custom service) and `TRDY-BRIDGE v1`
 * (Raspberry Pi binary WebSocket bridge).
 *
 * Little-endian everywhere. Pure JVM / zero Android framework dependency so all wire vectors
 * are verified in fast JVM unit tests.
 */
object TreddyBleProtocol {

    // --- GATT Service & Characteristic UUIDs ---
    val SERVICE_UUID: UUID = UUID.fromString("74726564-6479-4001-8000-00805f9b34fb")
    val CHAR_CMD_STOP_PAUSE_UUID: UUID = UUID.fromString("74726564-6479-4002-8000-00805f9b34fb")
    val CHAR_CMD_CONTROL_UUID: UUID = UUID.fromString("74726564-6479-4003-8000-00805f9b34fb")
    val CHAR_STATE_NOTIFY_UUID: UUID = UUID.fromString("74726564-6479-4004-8000-00805f9b34fb")
    val CHAR_BULK_STREAM_UUID: UUID = UUID.fromString("74726564-6479-4005-8000-00805f9b34fb")
    val CHAR_OTA_CTRL_UUID: UUID = UUID.fromString("74726564-6479-4006-8000-00805f9b34fb")
    val CHAR_OTA_DATA_UUID: UUID = UUID.fromString("74726564-6479-4007-8000-00805f9b34fb")

    val CCCD_UUID: UUID = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")
    val GENERIC_ATTRIBUTE_SERVICE_UUID: UUID = UUID.fromString("00001801-0000-1000-8000-00805f9b34fb")
    val SERVICE_CHANGED_UUID: UUID = UUID.fromString("00002a05-0000-1000-8000-00805f9b34fb")

    // --- Characteristic IDs (TRDY-GATT v1 / TRDY-BRIDGE v1) ---
    const val CHAR_ID_CMD_STOP_PAUSE: Int = 1
    const val CHAR_ID_CMD_CONTROL: Int = 2
    const val CHAR_ID_STATE_NOTIFY: Int = 3
    const val CHAR_ID_BULK_STREAM: Int = 4
    const val CHAR_ID_OTA_CTRL: Int = 5
    const val CHAR_ID_OTA_DATA: Int = 6

    const val MAX_ATT_PAYLOAD: Int = 244
    const val PREFERRED_MTU: Int = 247
    const val STATE_NOTIFY_LEN: Int = 44
    const val STATE_MAGIC_0: Byte = 'T'.code.toByte()
    const val STATE_MAGIC_1: Byte = 'S'.code.toByte()
    const val STATE_VERSION: Int = 1

    fun uuidForCharId(charId: Int): UUID = when (charId) {
        CHAR_ID_CMD_STOP_PAUSE -> CHAR_CMD_STOP_PAUSE_UUID
        CHAR_ID_CMD_CONTROL -> CHAR_CMD_CONTROL_UUID
        CHAR_ID_STATE_NOTIFY -> CHAR_STATE_NOTIFY_UUID
        CHAR_ID_BULK_STREAM -> CHAR_BULK_STREAM_UUID
        CHAR_ID_OTA_CTRL -> CHAR_OTA_CTRL_UUID
        CHAR_ID_OTA_DATA -> CHAR_OTA_DATA_UUID
        else -> throw IllegalArgumentException("Unknown Treddy char_id=$charId")
    }

    fun charIdForUuid(uuid: UUID): Int? = when (uuid) {
        CHAR_CMD_STOP_PAUSE_UUID -> CHAR_ID_CMD_STOP_PAUSE
        CHAR_CMD_CONTROL_UUID -> CHAR_ID_CMD_CONTROL
        CHAR_STATE_NOTIFY_UUID -> CHAR_ID_STATE_NOTIFY
        CHAR_BULK_STREAM_UUID -> CHAR_ID_BULK_STREAM
        CHAR_OTA_CTRL_UUID -> CHAR_ID_OTA_CTRL
        CHAR_OTA_DATA_UUID -> CHAR_ID_OTA_DATA
        else -> null
    }

    // --- ATT Application Error Codes (0x80..0x8B, matching ble_core::treddy) ---
    enum class AttError(val code: Int, val httpStatus: Int, val message: String) {
        BAD_FORMAT(0x80, 400, "invalid command frame"),
        NOT_OWNER(0x81, 409, "another control surface owns the belt"),
        INHIBITED(0x82, 409, "program executor is safety-paused"),
        REFUSED(0x83, 409, "command refused in current state"),
        EXITING(0x84, 409, "normal safety exit in progress"),
        GEN_EXHAUSTED(0x85, 409, "session generation exhausted"),
        PROXY_ONLY(0x86, 409, "proxy-only build refuses motion"),
        CONSOLE_HAS_BELT(0x87, 409, "the console has the belt; resume the program to take it back"),
        AUTH_REQUIRED(0x88, 409, "session authentication required"),
        BUSY(0x89, 409, "device busy; try again"),
        NO_PAUSED_PROG(0x8A, 409, "no paused program to resume"),
        FAULT_LATCHED(0x8B, 409, "relay fault; press a console button or Reset");

        fun toHttpException(): HttpException {
            val escaped = message.replace("\\", "\\\\").replace("\"", "\\\"")
            val body = """{"error":"$escaped"}""".toResponseBody("application/json".toMediaType())
            return HttpException(Response.error<Any>(httpStatus, body))
        }

        companion object {
            fun fromCode(code: Int): AttError? = entries.firstOrNull { it.code == (code and 0xFF) }
        }
    }

    // --- CMD_STOP_PAUSE (char_id=1): [seq: u8, op: u8] ---
    enum class StopOp(val code: Int) {
        STOP(1),
        EMERGENCY_STOP(2),
        PAUSE(3),
        RESUME(4),
        PROXY_HANDBACK(5),
        RESET_FAULT(6),
    }

    fun encodeStopPause(seq: Int, op: StopOp): ByteArray =
        byteArrayOf((seq and 0xFF).toByte(), (op.code and 0xFF).toByte())

    // --- CMD_CONTROL (char_id=2): [seq: u8, op: u8, body...] ---
    enum class ControlOp(val code: Int) {
        HEARTBEAT(1),
        SET_SPEED(2),
        SET_INCLINE(3),
        SET_EMULATE(4),
        SET_USER_METRICS(5),
        QUICK_START(6),
        PROG_BEGIN(7),
        PROG_CHUNK(8),
        PROG_COMMIT(9),
        INTERVAL_OP(10),
        HRM_OP(11),
        ACK_RUN(12),
        AUTH_SESSION(13),
    }

    enum class ProgCommitAction(val code: Int) {
        LOAD(0),
        START(1),
        REPLACE_ACTIVE(2),
    }

    enum class IntervalSubOp(val code: Int) {
        SKIP(1),
        PREV(2),
        EXTEND(3),
        ADJUST_DURATION(4),
        START_LOADED(5),
    }

    enum class HrmSubOp(val code: Int) {
        SCAN(1),
        FORGET(2),
        SELECT(3),
    }

    fun encodeHeartbeat(seq: Int): ByteArray =
        byteArrayOf((seq and 0xFF).toByte(), ControlOp.HEARTBEAT.code.toByte())

    fun encodeSetSpeed(seq: Int, speedTenths: Int): ByteArray {
        val buf = leBuffer(4)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.SET_SPEED.code.toByte())
        buf.putShort(speedTenths.coerceIn(0, 0xFFFF).toShort())
        return buf.array()
    }

    fun encodeSetIncline(seq: Int, inclineHalfPct: Int): ByteArray {
        val buf = leBuffer(4)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.SET_INCLINE.code.toByte())
        buf.putShort(inclineHalfPct.coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort())
        return buf.array()
    }

    fun encodeSetEmulate(seq: Int, enabled: Boolean): ByteArray =
        byteArrayOf(
            (seq and 0xFF).toByte(),
            ControlOp.SET_EMULATE.code.toByte(),
            if (enabled) 1 else 0,
        )

    fun encodeSetUserMetrics(
        seq: Int,
        weightLbs: Int,
        vestLbs: Int,
        ftmsOverrideAllowed: Boolean = false,
    ): ByteArray {
        val buf = leBuffer(7)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.SET_USER_METRICS.code.toByte())
        buf.putShort(weightLbs.coerceIn(0, 0xFFFF).toShort())
        buf.putShort(vestLbs.coerceIn(0, 0xFFFF).toShort())
        buf.put(if (ftmsOverrideAllowed) 1 else 0)
        return buf.array()
    }

    fun encodeQuickStart(
        seq: Int,
        speedTenths: Int,
        inclineHalfPct: Int,
        durationMinutes: Int,
        weightLbs: Int,
        vestLbs: Int,
    ): ByteArray {
        val buf = leBuffer(12)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.QUICK_START.code.toByte())
        buf.putShort(speedTenths.coerceIn(0, 0xFFFF).toShort())
        buf.putShort(inclineHalfPct.coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort())
        buf.putShort(durationMinutes.coerceIn(0, 0xFFFF).toShort())
        buf.putShort(weightLbs.coerceIn(0, 0xFFFF).toShort())
        buf.putShort(vestLbs.coerceIn(0, 0xFFFF).toShort())
        return buf.array()
    }

    data class PackedInterval(
        val durationSec: Int,
        val speedTenths: Int,
        val inclineHalfPct: Int,
        val name: String,
    )

    /**
     * `ProgBegin`: `[seq:u8, op=7, n_iv:u8, flags:u8, crc32:u32, weight:u16, vest:u16, nameLen:u8, name...]`
     * `flags` bit 0 = manual.
     */
    fun encodeProgBegin(
        seq: Int,
        intervalCount: Int,
        manual: Boolean,
        crc32: Long,
        weightLbs: Int,
        vestLbs: Int,
        name: String,
    ): ByteArray {
        val nameBytes = name.toByteArray(Charsets.UTF_8).let {
            if (it.size > 64) it.copyOf(64) else it
        }
        val buf = leBuffer(2 + 1 + 1 + 4 + 2 + 2 + 1 + nameBytes.size)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.PROG_BEGIN.code.toByte())
        buf.put((intervalCount and 0xFF).toByte())
        buf.put(if (manual) 1 else 0)
        buf.putInt((crc32 and 0xFFFFFFFFL).toInt())
        buf.putShort(weightLbs.coerceIn(0, 0xFFFF).toShort())
        buf.putShort(vestLbs.coerceIn(0, 0xFFFF).toShort())
        buf.put(nameBytes.size.toByte())
        buf.put(nameBytes)
        return buf.array()
    }

    /**
     * `ProgChunk`: `[seq:u8, op=8, start:u8, cnt:u8, [dur:u16, spd:u8, inc:i8, nLen:u8, name]...]`
     */
    fun encodeProgChunk(
        seq: Int,
        startIndex: Int,
        intervals: List<PackedInterval>,
    ): ByteArray {
        val encoded = intervals.map { iv ->
            val nb = iv.name.toByteArray(Charsets.UTF_8).let {
                if (it.size > 24) it.copyOf(24) else it
            }
            Triple(iv, nb, 2 + 1 + 1 + 1 + nb.size)
        }
        val totalLen = 4 + encoded.sumOf { it.third }
        require(totalLen <= MAX_ATT_PAYLOAD) { "ProgChunk exceeds $MAX_ATT_PAYLOAD bytes ($totalLen)" }
        val buf = leBuffer(totalLen)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.PROG_CHUNK.code.toByte())
        buf.put((startIndex and 0xFF).toByte())
        buf.put((intervals.size and 0xFF).toByte())
        for ((iv, nb, _) in encoded) {
            buf.putShort(iv.durationSec.coerceIn(1, 0xFFFF).toShort())
            buf.put(iv.speedTenths.coerceIn(0, 255).toByte())
            buf.put(iv.inclineHalfPct.coerceIn(-128, 127).toByte())
            buf.put(nb.size.toByte())
            buf.put(nb)
        }
        return buf.array()
    }

    /** Packs intervals into MTU-safe `ProgChunk` batches (each <= [maxPayload] bytes). */
    fun chunkIntervals(
        intervals: List<PackedInterval>,
        maxPayload: Int = MAX_ATT_PAYLOAD,
    ): List<Pair<Int, List<PackedInterval>>> {
        val chunks = mutableListOf<Pair<Int, List<PackedInterval>>>()
        var idx = 0
        while (idx < intervals.size) {
            var bytes = 4 // header: seq, op, start, cnt
            val batch = mutableListOf<PackedInterval>()
            val start = idx
            while (idx < intervals.size) {
                val iv = intervals[idx]
                val nameLen = iv.name.toByteArray(Charsets.UTF_8).size.coerceAtMost(24)
                val ivLen = 5 + nameLen
                if (batch.isNotEmpty() && bytes + ivLen > maxPayload) break
                batch += iv
                bytes += ivLen
                idx++
            }
            chunks += start to batch
        }
        return chunks
    }

    fun encodeProgCommit(seq: Int, action: ProgCommitAction): ByteArray =
        byteArrayOf((seq and 0xFF).toByte(), ControlOp.PROG_COMMIT.code.toByte(), action.code.toByte())

    fun encodeIntervalOp(seq: Int, sub: IntervalSubOp, delta: Int = 0): ByteArray {
        val buf = leBuffer(7)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.INTERVAL_OP.code.toByte())
        buf.put(sub.code.toByte())
        buf.putInt(delta)
        return buf.array()
    }

    fun encodeHrmOp(seq: Int, sub: HrmSubOp, address: String = ""): ByteArray {
        val addrBytes = if (sub == HrmSubOp.SELECT) {
            address.toByteArray(Charsets.UTF_8).let { if (it.size > 32) it.copyOf(32) else it }
        } else {
            ByteArray(0)
        }
        val buf = leBuffer(3 + addrBytes.size)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.HRM_OP.code.toByte())
        buf.put(sub.code.toByte())
        if (addrBytes.isNotEmpty()) {
            buf.put(addrBytes)
        }
        return buf.array()
    }

    fun encodeAckRun(seq: Int, runSeq: Long): ByteArray {
        val buf = leBuffer(6)
        buf.put((seq and 0xFF).toByte())
        buf.put(ControlOp.ACK_RUN.code.toByte())
        buf.putInt((runSeq and 0xFFFFFFFFL).toInt())
        return buf.array()
    }

    fun encodeAuthSession(seq: Int, hmac32: ByteArray): ByteArray {
        require(hmac32.size == 32) { "AuthSession HMAC must be 32 bytes" }
        val out = ByteArray(34)
        out[0] = (seq and 0xFF).toByte()
        out[1] = ControlOp.AUTH_SESSION.code.toByte()
        System.arraycopy(hmac32, 0, out, 2, 32)
        return out
    }

    /** Computes canonical IEEE CRC-32 matching `ble_core::treddy::compute_program_crc32`. */
    fun computeProgramCrc32(name: String, manual: Boolean, intervals: List<PackedInterval>): Long {
        val crc = CRC32()
        feedCanonicalProgram(name, manual, intervals) { bytes -> crc.update(bytes) }
        return crc.value
    }

    /** Computes canonical non-zero CRC-16-CCITT matching `ble_core::treddy::StagedProgram::canonical_crc16`. */
    fun computeProgramCrc16(name: String, manual: Boolean, intervals: List<PackedInterval>): Int {
        if (intervals.isEmpty()) return 0
        var state = 0xFFFF
        feedCanonicalProgram(name, manual, intervals) { bytes ->
            state = updateCrc16Ccitt(state, bytes)
        }
        return if (state == 0) 1 else state
    }

    fun crc16CcittNonzero(data: ByteArray): Int {
        val v = updateCrc16Ccitt(0xFFFF, data)
        return if (v == 0) 1 else v
    }

    private fun updateCrc16Ccitt(initial: Int, data: ByteArray): Int {
        var crc = initial and 0xFFFF
        for (b in data) {
            crc = crc xor ((b.toInt() and 0xFF) shl 8)
            repeat(8) {
                crc = if ((crc and 0x8000) != 0) {
                    ((crc shl 1) xor 0x1021) and 0xFFFF
                } else {
                    (crc shl 1) and 0xFFFF
                }
            }
        }
        return crc
    }

    private fun feedCanonicalProgram(
        name: String,
        manual: Boolean,
        intervals: List<PackedInterval>,
        feed: (ByteArray) -> Unit,
    ) {
        val count = intervals.size.coerceAtMost(24)
        val flags = if (manual) 1 else 0
        val nb = name.toByteArray(Charsets.UTF_8).let { if (it.size > 64) it.copyOf(64) else it }
        feed(byteArrayOf(count.toByte(), flags.toByte(), nb.size.toByte()))
        feed(nb)
        for (i in 0 until count) {
            val iv = intervals[i]
            val dur = iv.durationSec.coerceIn(1, 0xFFFF)
            val inb = iv.name.toByteArray(Charsets.UTF_8).let { if (it.size > 24) it.copyOf(24) else it }
            feed(
                byteArrayOf(
                    (dur and 0xFF).toByte(),
                    ((dur ushr 8) and 0xFF).toByte(),
                    iv.speedTenths.coerceIn(0, 255).toByte(),
                    iv.inclineHalfPct.coerceIn(-128, 127).toByte(),
                    inb.size.toByte(),
                ),
            )
            feed(inb)
        }
    }

    // --- STATE_NOTIFY (char_id=3, fixed 44 B) ---
    // Offsets:
    //  0..2="TS", 2=ver(1), 3=mode, 4..6=flags(u16), 6..8=state_seq(u16), 8=last_cmd_seq_ack(u8),
    //  9=motor_err(u8), 10..12=emu_spd(u16), 12..14=emu_inc(i16), 14..16=bus_spd(i16),
    //  16..18=bus_inc(i16), 18=hr_bpm(u8), 19=cur_iv(u8), 20..22=iv_elap(u16),
    //  22..26=tot_elap(u32), 26..30=tot_dur(u32), 30..34=sess_elap(u32), 34..38=dist_mm(u32),
    //  38..40=vert_tenths(u16), 40..42=cals(u16), 42..44=prog_crc16(u16).

    const val FLAG_RELAY = 1 shl 0
    const val FLAG_FAULT = 1 shl 1
    const val FLAG_INHIBITED = 1 shl 2
    const val FLAG_TREAD_OK = 1 shl 3
    const val FLAG_RUNNING = 1 shl 4
    const val FLAG_PAUSED = 1 shl 5
    const val FLAG_COMPLETED = 1 shl 6
    const val FLAG_HRM_CONNECTED = 1 shl 7
    const val FLAG_LAST_RUN_PENDING = 1 shl 8
    const val FLAG_MANUAL = 1 shl 9
    const val FLAG_AUTH_REQUIRED = 1 shl 10
    const val FLAG_AUTH_OK = 1 shl 11
    const val FLAG_FTMS_OVERRIDE = 1 shl 12
    /** Console frames are fresh by the controller's own console_not_fresh rule (board STATE_FLAG_CONSOLE_FRESH). */
    const val FLAG_CONSOLE_FRESH = 1 shl 13

    const val MODE_PROXY = 0
    const val MODE_EMULATE = 1
    const val MODE_EXITING = 2
    const val MODE_FAULT = 3

    data class StateNotifyFrame(
        val version: Int,
        val mode: Int,
        val flags: Int,
        val stateSeq: Int,
        val lastCmdSeqAck: Int,
        val motorErr: Int,
        val emuSpeedTenths: Int,
        val emuInclineHalfPct: Int,
        val busSpeedTenths: Int, // -1 means null / unobserved
        val busInclineHalfPct: Int, // -1 means null / unobserved
        val hrBpm: Int,
        val curIv: Int,
        val ivElapsedSec: Int,
        val totalElapsedSec: Long,
        val totalDurSec: Long,
        val sessElapsedSec: Long,
        val distMm: Long,
        val vertTenthsFt: Int,
        val calories: Int,
        val progCrc16: Int,
    ) {
        val isEmulate: Boolean get() = mode == MODE_EMULATE
        val isProxy: Boolean get() = mode == MODE_PROXY
        val relayOn: Boolean get() = (flags and FLAG_RELAY) != 0
        val fault: Boolean get() = (flags and FLAG_FAULT) != 0
        val inhibited: Boolean get() = (flags and FLAG_INHIBITED) != 0
        val treadOk: Boolean get() = (flags and FLAG_TREAD_OK) != 0
        val consoleFresh: Boolean get() = (flags and FLAG_CONSOLE_FRESH) != 0
        val running: Boolean get() = (flags and FLAG_RUNNING) != 0
        val paused: Boolean get() = (flags and FLAG_PAUSED) != 0
        val completed: Boolean get() = (flags and FLAG_COMPLETED) != 0
        val hrmConnected: Boolean get() = (flags and FLAG_HRM_CONNECTED) != 0
        val lastRunPending: Boolean get() = (flags and FLAG_LAST_RUN_PENDING) != 0
        val isManual: Boolean get() = (flags and FLAG_MANUAL) != 0
        // The board's own rule (program_core::metrics::session_live): a program runs, paused
        // included, or the belt is commanded to move. emuSpeedTenths is the board's commanded speed
        // in every mode; the motor-tap bus speed lags a stop and can drop out, so it isn't used.
        // A finished session keeps showing its time, so elapsed time must not count either.
        val sessionActive: Boolean get() = running || emuSpeedTenths > 0
    }

    fun decodeStateNotify(data: ByteArray): StateNotifyFrame? {
        if (data.size < STATE_NOTIFY_LEN) return null
        if (data[0] != STATE_MAGIC_0 || data[1] != STATE_MAGIC_1) return null
        val ver = data[2].toInt() and 0xFF
        if (ver != STATE_VERSION) return null
        val buf = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN)
        buf.position(3)
        val mode = buf.get().toInt() and 0xFF
        val flags = buf.short.toInt() and 0xFFFF
        val stateSeq = buf.short.toInt() and 0xFFFF
        val lastCmdSeqAck = buf.get().toInt() and 0xFF
        val motorErr = buf.get().toInt() and 0xFF
        val emuSpd = buf.short.toInt() and 0xFFFF
        val emuInc = buf.short.toInt()
        val busSpd = buf.short.toInt()
        val busInc = buf.short.toInt()
        val hrBpm = buf.get().toInt() and 0xFF
        val curIv = buf.get().toInt() and 0xFF
        val ivElap = buf.short.toInt() and 0xFFFF
        val totElap = buf.int.toLong() and 0xFFFFFFFFL
        val totDur = buf.int.toLong() and 0xFFFFFFFFL
        val sessElap = buf.int.toLong() and 0xFFFFFFFFL
        val distMm = buf.int.toLong() and 0xFFFFFFFFL
        val vertTenths = buf.short.toInt() and 0xFFFF
        val cals = buf.short.toInt() and 0xFFFF
        val progCrc16 = buf.short.toInt() and 0xFFFF
        return StateNotifyFrame(
            version = ver,
            mode = mode,
            flags = flags,
            stateSeq = stateSeq,
            lastCmdSeqAck = lastCmdSeqAck,
            motorErr = motorErr,
            emuSpeedTenths = emuSpd,
            emuInclineHalfPct = emuInc,
            busSpeedTenths = busSpd,
            busInclineHalfPct = busInc,
            hrBpm = hrBpm,
            curIv = curIv,
            ivElapsedSec = ivElap,
            totalElapsedSec = totElap,
            totalDurSec = totDur,
            sessElapsedSec = sessElap,
            distMm = distMm,
            vertTenthsFt = vertTenths,
            calories = cals,
            progCrc16 = progCrc16,
        )
    }

    fun encodeStateNotify(frame: StateNotifyFrame): ByteArray {
        val buf = leBuffer(STATE_NOTIFY_LEN)
        buf.put(STATE_MAGIC_0)
        buf.put(STATE_MAGIC_1)
        buf.put((frame.version and 0xFF).toByte())
        buf.put((frame.mode and 0xFF).toByte())
        buf.putShort((frame.flags and 0xFFFF).toShort())
        buf.putShort((frame.stateSeq and 0xFFFF).toShort())
        buf.put((frame.lastCmdSeqAck and 0xFF).toByte())
        buf.put((frame.motorErr and 0xFF).toByte())
        buf.putShort((frame.emuSpeedTenths and 0xFFFF).toShort())
        buf.putShort(frame.emuInclineHalfPct.toShort())
        buf.putShort(frame.busSpeedTenths.toShort())
        buf.putShort(frame.busInclineHalfPct.toShort())
        buf.put((frame.hrBpm and 0xFF).toByte())
        buf.put((frame.curIv and 0xFF).toByte())
        buf.putShort((frame.ivElapsedSec and 0xFFFF).toShort())
        buf.putInt((frame.totalElapsedSec and 0xFFFFFFFFL).toInt())
        buf.putInt((frame.totalDurSec and 0xFFFFFFFFL).toInt())
        buf.putInt((frame.sessElapsedSec and 0xFFFFFFFFL).toInt())
        buf.putInt((frame.distMm and 0xFFFFFFFFL).toInt())
        buf.putShort((frame.vertTenthsFt and 0xFFFF).toShort())
        buf.putShort((frame.calories and 0xFFFF).toShort())
        buf.putShort((frame.progCrc16 and 0xFFFF).toShort())
        return buf.array()
    }

    // --- BULK_STREAM (char_id=4) ---
    // Write:  [req_id:u8, kind:u8(1=LogJson,2=ProgJson,3=HrmJson,4=LastRunJson), arg:u16]
    // Notify: [req_id:u8, chunk_idx:u16, flags:u8(bit0=EOF), utf8...]
    enum class BulkKind(val code: Int) {
        LOG_JSON(1),
        PROG_JSON(2),
        HRM_JSON(3),
        LAST_RUN_JSON(4),
    }

    const val BULK_FLAG_EOF = 1 shl 0

    fun encodeBulkRequest(reqId: Int, kind: BulkKind, arg: Int = 0): ByteArray {
        val buf = leBuffer(4)
        buf.put((reqId and 0xFF).toByte())
        buf.put((kind.code and 0xFF).toByte())
        buf.putShort((arg and 0xFFFF).toShort())
        return buf.array()
    }

    data class BulkNotifyChunk(
        val reqId: Int,
        val chunkIndex: Int,
        val flags: Int,
        val payload: ByteArray,
    ) {
        val isEof: Boolean get() = (flags and BULK_FLAG_EOF) != 0

        override fun equals(other: Any?): Boolean {
            if (this === other) return true
            if (other !is BulkNotifyChunk) return false
            return reqId == other.reqId &&
                chunkIndex == other.chunkIndex &&
                flags == other.flags &&
                payload.contentEquals(other.payload)
        }

        override fun hashCode(): Int {
            var res = reqId
            res = 31 * res + chunkIndex
            res = 31 * res + flags
            res = 31 * res + payload.contentHashCode()
            return res
        }
    }

    fun decodeBulkNotify(data: ByteArray): BulkNotifyChunk? {
        if (data.size < 4) return null
        val buf = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN)
        val reqId = buf.get().toInt() and 0xFF
        val chunkIdx = buf.short.toInt() and 0xFFFF
        val flags = buf.get().toInt() and 0xFF
        val payload = data.copyOfRange(4, data.size)
        return BulkNotifyChunk(reqId = reqId, chunkIndex = chunkIdx, flags = flags, payload = payload)
    }

    fun encodeBulkNotify(chunk: BulkNotifyChunk): ByteArray {
        val buf = leBuffer(4 + chunk.payload.size)
        buf.put((chunk.reqId and 0xFF).toByte())
        buf.putShort((chunk.chunkIndex and 0xFFFF).toShort())
        buf.put((chunk.flags and 0xFF).toByte())
        buf.put(chunk.payload)
        return buf.array()
    }

    // --- TRDY-BRIDGE v1 (Binary WebSocket frames) ---
    // Client->Bridge: [msg_type:u8(1=WriteRsp,2=WriteNoRsp,3=Read,4=Ping), req_id:u16_le, char_id:u8, payload...]
    // Bridge->Client replies: [0x81|0x82|0x83|0x84, req_id:u16_le, status_or_connected:u8, data...]
    // Async notifications: [0x90, 0, 0, char_id:u8, payload...], [0x91, 0, 0, ble_connected:u8]

    const val BRIDGE_REQ_WRITE_RSP = 1
    const val BRIDGE_REQ_WRITE_NO_RSP = 2
    const val BRIDGE_REQ_READ = 3
    const val BRIDGE_REQ_PING = 4

    const val BRIDGE_RSP_WRITE_RSP = 0x81
    const val BRIDGE_RSP_WRITE_NO_RSP = 0x82
    const val BRIDGE_RSP_READ = 0x83
    const val BRIDGE_RSP_PING = 0x84
    const val BRIDGE_ASYNC_NOTIFY = 0x90
    const val BRIDGE_ASYNC_BLE_STATE = 0x91

    fun encodeBridgeRequest(
        msgType: Int,
        reqId: Int,
        charId: Int,
        payload: ByteArray = ByteArray(0),
    ): ByteArray {
        val buf = leBuffer(4 + payload.size)
        buf.put((msgType and 0xFF).toByte())
        buf.putShort((reqId and 0xFFFF).toShort())
        buf.put((charId and 0xFF).toByte())
        buf.put(payload)
        return buf.array()
    }

    sealed interface BridgeFrame {
        data class Reply(
            val msgType: Int,
            val reqId: Int,
            val status: Int,
            val data: ByteArray,
        ) : BridgeFrame {
            override fun equals(other: Any?): Boolean {
                if (this === other) return true
                if (other !is Reply) return false
                return msgType == other.msgType && reqId == other.reqId &&
                    status == other.status && data.contentEquals(other.data)
            }

            override fun hashCode(): Int {
                var r = msgType
                r = 31 * r + reqId
                r = 31 * r + status
                r = 31 * r + data.contentHashCode()
                return r
            }
        }

        data class Notify(
            val charId: Int,
            val payload: ByteArray,
        ) : BridgeFrame {
            override fun equals(other: Any?): Boolean {
                if (this === other) return true
                if (other !is Notify) return false
                return charId == other.charId && payload.contentEquals(other.payload)
            }

            override fun hashCode(): Int = 31 * charId + payload.contentHashCode()
        }

        data class BleState(val connected: Boolean) : BridgeFrame
    }

    fun decodeBridgeServerFrame(bytes: ByteArray): BridgeFrame? {
        if (bytes.size < 4) return null
        val buf = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
        val msgType = buf.get().toInt() and 0xFF
        val reqId = buf.short.toInt() and 0xFFFF
        val field3 = buf.get().toInt() and 0xFF
        val rest = bytes.copyOfRange(4, bytes.size)
        return when (msgType) {
            BRIDGE_RSP_WRITE_RSP, BRIDGE_RSP_WRITE_NO_RSP, BRIDGE_RSP_READ, BRIDGE_RSP_PING ->
                BridgeFrame.Reply(msgType = msgType, reqId = reqId, status = field3, data = rest)
            BRIDGE_ASYNC_NOTIFY ->
                BridgeFrame.Notify(charId = field3, payload = rest)
            BRIDGE_ASYNC_BLE_STATE ->
                BridgeFrame.BleState(connected = field3 != 0)
            else -> null
        }
    }

    fun encodeBridgeReply(msgType: Int, reqId: Int, status: Int, data: ByteArray = ByteArray(0)): ByteArray {
        val buf = leBuffer(4 + data.size)
        buf.put((msgType and 0xFF).toByte())
        buf.putShort((reqId and 0xFFFF).toShort())
        buf.put((status and 0xFF).toByte())
        buf.put(data)
        return buf.array()
    }

    fun encodeBridgeNotify(charId: Int, payload: ByteArray): ByteArray {
        val buf = leBuffer(4 + payload.size)
        buf.put(BRIDGE_ASYNC_NOTIFY.toByte())
        buf.putShort(0)
        buf.put((charId and 0xFF).toByte())
        buf.put(payload)
        return buf.array()
    }

    fun encodeBridgeBleState(connected: Boolean): ByteArray =
        byteArrayOf(BRIDGE_ASYNC_BLE_STATE.toByte(), 0, 0, if (connected) 1 else 0)

    // --- Unit conversions ---
    fun mphToTenths(mph: Double): Int = (mph * 10.0).roundToInt().coerceIn(0, 120)
    fun tenthsToMph(tenths: Int): Double = tenths / 10.0
    fun inclineToHalfPct(pct: Double): Int = (pct * 2.0).roundToInt().coerceIn(0, 30)
    fun halfPctToIncline(halfPct: Int): Double = halfPct / 2.0

    private fun leBuffer(size: Int): ByteBuffer =
        ByteBuffer.allocate(size).order(ByteOrder.LITTLE_ENDIAN)
}
