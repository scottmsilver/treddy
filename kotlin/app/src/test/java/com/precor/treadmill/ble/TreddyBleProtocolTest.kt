package com.precor.treadmill.ble

import com.precor.treadmill.data.remote.PauseResumeController
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class TreddyBleProtocolTest {

    @Test
    fun uuidsAndCharIds_matchSharedWireContract() {
        assertEquals("74726564-6479-4001-8000-00805f9b34fb", TreddyBleProtocol.SERVICE_UUID.toString())
        assertEquals("74726564-6479-4002-8000-00805f9b34fb", TreddyBleProtocol.uuidForCharId(1).toString())
        assertEquals("74726564-6479-4003-8000-00805f9b34fb", TreddyBleProtocol.uuidForCharId(2).toString())
        assertEquals("74726564-6479-4004-8000-00805f9b34fb", TreddyBleProtocol.uuidForCharId(3).toString())
        assertEquals("74726564-6479-4005-8000-00805f9b34fb", TreddyBleProtocol.uuidForCharId(4).toString())
        assertEquals("74726564-6479-4006-8000-00805f9b34fb", TreddyBleProtocol.uuidForCharId(5).toString())
        assertEquals("74726564-6479-4007-8000-00805f9b34fb", TreddyBleProtocol.uuidForCharId(6).toString())
        for (id in 1..6) {
            assertEquals(id, TreddyBleProtocol.charIdForUuid(TreddyBleProtocol.uuidForCharId(id)))
        }
    }

    @Test
    fun cmdStopPause_wireVectors() {
        assertArrayEquals(byteArrayOf(0x01, 0x01), TreddyBleProtocol.encodeStopPause(1, TreddyBleProtocol.StopOp.STOP))
        assertArrayEquals(byteArrayOf(0x02, 0x02), TreddyBleProtocol.encodeStopPause(2, TreddyBleProtocol.StopOp.EMERGENCY_STOP))
        assertArrayEquals(byteArrayOf(0x03, 0x03), TreddyBleProtocol.encodeStopPause(3, TreddyBleProtocol.StopOp.PAUSE))
        assertArrayEquals(byteArrayOf(0x04, 0x04), TreddyBleProtocol.encodeStopPause(4, TreddyBleProtocol.StopOp.RESUME))
        assertArrayEquals(byteArrayOf(0x05, 0x05), TreddyBleProtocol.encodeStopPause(5, TreddyBleProtocol.StopOp.PROXY_HANDBACK))
        assertArrayEquals(byteArrayOf(0x06, 0x06), TreddyBleProtocol.encodeStopPause(6, TreddyBleProtocol.StopOp.RESET_FAULT))
    }

    @Test
    fun cmdControl_littleEndianWireVectors() {
        // Heartbeat: [seq, 1]
        assertArrayEquals(byteArrayOf(0x0A, 0x01), TreddyBleProtocol.encodeHeartbeat(10))

        // SetSpeed(3.5 mph -> 35 tenths = 0x0023 LE): [seq, 2, 0x23, 0x00]
        assertArrayEquals(byteArrayOf(0x0B, 0x02, 0x23, 0x00), TreddyBleProtocol.encodeSetSpeed(11, 35))

        // SetIncline(6.5% -> 13 half-pct = 0x000D LE): [seq, 3, 0x0D, 0x00]
        assertArrayEquals(byteArrayOf(0x0C, 0x03, 0x0D, 0x00), TreddyBleProtocol.encodeSetIncline(12, 13))

        // SetEmulate(true): [seq, 4, 1]
        assertArrayEquals(byteArrayOf(0x0D, 0x04, 0x01), TreddyBleProtocol.encodeSetEmulate(13, true))

        // SetUserMetrics(170 lbs=0x00AA, 20 lbs=0x0014, ftmsOverride=true):
        assertArrayEquals(
            byteArrayOf(0x0E, 0x05, 0xAA.toByte(), 0x00, 0x14, 0x00, 0x01),
            TreddyBleProtocol.encodeSetUserMetrics(14, 170, 20, true),
        )

        // QuickStart(3.0 mph=30, 2.0%=4, 45 min, 160 lbs, 0 vest)
        assertArrayEquals(
            byteArrayOf(0x0F, 0x06, 30, 0, 4, 0, 45, 0, 160.toByte(), 0, 0, 0),
            TreddyBleProtocol.encodeQuickStart(15, 30, 4, 45, 160, 0),
        )

        // ProgCommit(Start=1)
        assertArrayEquals(
            byteArrayOf(0x10, 0x09, 0x01),
            TreddyBleProtocol.encodeProgCommit(16, TreddyBleProtocol.ProgCommitAction.START),
        )

        // IntervalOp(Extend=3, +60s = 0x0000003C LE)
        assertArrayEquals(
            byteArrayOf(0x11, 0x0A, 0x03, 0x3C, 0x00, 0x00, 0x00),
            TreddyBleProtocol.encodeIntervalOp(17, TreddyBleProtocol.IntervalSubOp.EXTEND, 60),
        )

        // IntervalOp(StartLoaded=5, delta=0)
        assertArrayEquals(
            byteArrayOf(0x13, 0x0A, 0x05, 0x00, 0x00, 0x00, 0x00),
            TreddyBleProtocol.encodeIntervalOp(19, TreddyBleProtocol.IntervalSubOp.START_LOADED, 0),
        )

        // HrmOp(Scan=1), HrmOp(Forget=2), HrmOp(Select=3, raw addr bytes without length prefix)
        assertArrayEquals(byteArrayOf(0x14, 0x0B, 0x01), TreddyBleProtocol.encodeHrmOp(20, TreddyBleProtocol.HrmSubOp.SCAN))
        assertArrayEquals(byteArrayOf(0x15, 0x0B, 0x02), TreddyBleProtocol.encodeHrmOp(21, TreddyBleProtocol.HrmSubOp.FORGET))
        assertArrayEquals(
            byteArrayOf(0x16, 0x0B, 0x03) + "AA:BB:CC".toByteArray(),
            TreddyBleProtocol.encodeHrmOp(22, TreddyBleProtocol.HrmSubOp.SELECT, "AA:BB:CC"),
        )

        // AckRun(runSeq=0x01020304 LE)
        assertArrayEquals(
            byteArrayOf(0x12, 0x0C, 0x04, 0x03, 0x02, 0x01),
            TreddyBleProtocol.encodeAckRun(18, 0x01020304L),
        )
    }

    @Test
    fun progBegin_preservesUpTo64ByteNamesMatchingCanonicalCrc() {
        val longName = "A".repeat(52)
        val intervals = listOf(TreddyBleProtocol.PackedInterval(120, 35, 4, "Climb"))
        val crc = TreddyBleProtocol.computeProgramCrc32(longName, manual = false, intervals = intervals)
        val begin = TreddyBleProtocol.encodeProgBegin(1, 1, false, crc, 160, 0, longName)
        assertEquals(52, begin[12].toInt() and 0xFF)
        assertEquals(13 + 52, begin.size)
    }

    @Test
    fun progBeginAndChunk_respectMtu244Bound() {
        val intervals = (1..24).map { i ->
            TreddyBleProtocol.PackedInterval(
                durationSec = 120,
                speedTenths = 35,
                inclineHalfPct = 4,
                name = "Stage $i",
            )
        }
        val crc = TreddyBleProtocol.computeProgramCrc32("Hill Pyramid", manual = false, intervals = intervals)
        val begin = TreddyBleProtocol.encodeProgBegin(1, intervals.size, false, crc, 160, 10, "Hill Pyramid")
        assertTrue(begin.size <= TreddyBleProtocol.MAX_ATT_PAYLOAD)
        assertEquals(7, begin[1].toInt() and 0xFF)
        assertEquals(24, begin[2].toInt() and 0xFF)

        val chunks = TreddyBleProtocol.chunkIntervals(intervals)
        assertTrue("24 intervals should fit in <= 3 MTU-244 chunks", chunks.size in 1..3)
        var total = 0
        for ((start, batch) in chunks) {
            val encoded = TreddyBleProtocol.encodeProgChunk(2, start, batch)
            assertTrue(encoded.size <= TreddyBleProtocol.MAX_ATT_PAYLOAD)
            assertEquals(start, encoded[2].toInt() and 0xFF)
            assertEquals(batch.size, encoded[3].toInt() and 0xFF)
            total += batch.size
        }
        assertEquals(24, total)
    }

    @Test
    fun stateNotify_44ByteRoundTrip_andExactOffsets() {
        val frame = TreddyBleProtocol.StateNotifyFrame(
            version = 1,
            mode = TreddyBleProtocol.MODE_EMULATE,
            flags = TreddyBleProtocol.FLAG_RELAY or TreddyBleProtocol.FLAG_TREAD_OK or
                TreddyBleProtocol.FLAG_RUNNING or TreddyBleProtocol.FLAG_HRM_CONNECTED,
            stateSeq = 0x1234,
            lastCmdSeqAck = 0x56,
            motorErr = 0,
            emuSpeedTenths = 35,
            emuInclineHalfPct = 6,
            busSpeedTenths = -1,
            busInclineHalfPct = -1,
            hrBpm = 142,
            curIv = 2,
            ivElapsedSec = 95,
            totalElapsedSec = 615L,
            totalDurSec = 1800L,
            sessElapsedSec = 615L,
            distMm = 1_609_344L,
            vertTenthsFt = 425,
            calories = 185,
            progCrc16 = 0xBEEF,
        )
        val bytes = TreddyBleProtocol.encodeStateNotify(frame)
        assertEquals(44, bytes.size)
        assertEquals('T'.code.toByte(), bytes[0])
        assertEquals('S'.code.toByte(), bytes[1])
        assertEquals(1.toByte(), bytes[2])

        val decoded = TreddyBleProtocol.decodeStateNotify(bytes)
        assertNotNull(decoded)
        assertEquals(frame, decoded)
        assertTrue(decoded!!.isEmulate)
        assertTrue(decoded.running)
        assertFalse(decoded.paused)
        assertEquals(-1, decoded.busSpeedTenths)
        assertEquals(0xBEEF, decoded.progCrc16)

        // Bad magic or short length returns null
        assertNull(TreddyBleProtocol.decodeStateNotify(bytes.copyOf(43)))
        val badMagic = bytes.copyOf().also { it[0] = 'X'.code.toByte() }
        assertNull(TreddyBleProtocol.decodeStateNotify(badMagic))
    }

    @Test
    fun bulkStream_requestAndNotifyChunkRoundTrip() {
        val req = TreddyBleProtocol.encodeBulkRequest(7, TreddyBleProtocol.BulkKind.PROG_JSON, 200)
        assertArrayEquals(byteArrayOf(7, 2, 200.toByte(), 0), req)

        val chunk = TreddyBleProtocol.BulkNotifyChunk(
            reqId = 7,
            chunkIndex = 0,
            flags = TreddyBleProtocol.BULK_FLAG_EOF,
            payload = """{"ok":true}""".toByteArray(),
        )
        val encoded = TreddyBleProtocol.encodeBulkNotify(chunk)
        val decoded = TreddyBleProtocol.decodeBulkNotify(encoded)
        assertEquals(chunk, decoded)
        assertTrue(decoded!!.isEof)
    }

    @Test
    fun attErrors_0x81To0x8B_mapToHttp409WithExactStrings() {
        val safetyPaused = TreddyBleProtocol.AttError.fromCode(0x82)!!
        val ex82 = safetyPaused.toHttpException()
        assertEquals(409, ex82.code())
        val body82 = PauseResumeController.readErrorBody(ex82)
        assertTrue(body82.contains("program executor is safety-paused"))

        val consoleBelt = TreddyBleProtocol.AttError.fromCode(0x87)!!
        val ex87 = consoleBelt.toHttpException()
        assertEquals(409, ex87.code())
        assertEquals(
            "the console has the belt; resume the program to take it back",
            PauseResumeController.extractJsonError(PauseResumeController.readErrorBody(ex87)),
        )

        for (code in 0x81..0x8B) {
            val err = TreddyBleProtocol.AttError.fromCode(code)
            assertNotNull("Missing AttError for 0x${code.toString(16)}", err)
            assertEquals(409, err!!.httpStatus)
        }
    }

    @Test
    fun crc16CcittNonzero_matchesStandardVector() {
        assertEquals(0x29B1, TreddyBleProtocol.crc16CcittNonzero("123456789".toByteArray()))
    }

    @Test
    fun bridgeFrames_encodeAndDecodeRoundTrip() {
        val req = TreddyBleProtocol.encodeBridgeRequest(
            TreddyBleProtocol.BRIDGE_REQ_WRITE_RSP,
            reqId = 0x0102,
            charId = 1,
            payload = byteArrayOf(0x05, 0x03),
        )
        assertArrayEquals(byteArrayOf(0x01, 0x02, 0x01, 0x01, 0x05, 0x03), req)

        val replyBytes = TreddyBleProtocol.encodeBridgeReply(
            TreddyBleProtocol.BRIDGE_RSP_READ,
            reqId = 42,
            status = 0,
            data = byteArrayOf(1, 2, 3),
        )
        val reply = TreddyBleProtocol.decodeBridgeServerFrame(replyBytes) as TreddyBleProtocol.BridgeFrame.Reply
        assertEquals(TreddyBleProtocol.BRIDGE_RSP_READ, reply.msgType)
        assertEquals(42, reply.reqId)
        assertEquals(0, reply.status)
        assertArrayEquals(byteArrayOf(1, 2, 3), reply.data)

        val notifyBytes = TreddyBleProtocol.encodeBridgeNotify(3, byteArrayOf(9, 8, 7))
        val notify = TreddyBleProtocol.decodeBridgeServerFrame(notifyBytes) as TreddyBleProtocol.BridgeFrame.Notify
        assertEquals(3, notify.charId)
        assertArrayEquals(byteArrayOf(9, 8, 7), notify.payload)

        val bleUp = TreddyBleProtocol.decodeBridgeServerFrame(TreddyBleProtocol.encodeBridgeBleState(true))
        assertEquals(TreddyBleProtocol.BridgeFrame.BleState(true), bleUp)
    }
}
