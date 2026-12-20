package com.precor.treadmill.ble

import com.precor.treadmill.data.local.LocalTreadmillStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import com.precor.treadmill.data.remote.models.ConnectionMessage
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** The app shows the treadmill connected only while the board reports a fresh console (bit 13). */
class ConsoleFreshTest {
    @get:Rule
    val tmpDir = TemporaryFolder()

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    @After
    fun tearDown() = scope.cancel()

    private class Board : GattPort {
        override val connected: StateFlow<Boolean> = MutableStateFlow(true)
        val frames = MutableSharedFlow<GattNotification>(extraBufferCapacity = 8)
        override val notifications: SharedFlow<GattNotification> = frames
        override val transportLabel = "ble_bridge"
        override fun connect() {}
        override fun disconnect() {}
        override suspend fun write(charId: Int, payload: ByteArray, writeType: GattWriteType, priority: GattPriority, coalesceKey: String?) {}
        override suspend fun read(charId: Int, priority: GattPriority): ByteArray = ByteArray(0)
    }

    private fun frame(flags: Int, seq: Int) = TreddyBleProtocol.StateNotifyFrame(
        version = 1, mode = TreddyBleProtocol.MODE_EMULATE, flags = flags, stateSeq = seq,
        lastCmdSeqAck = 0, motorErr = 0, emuSpeedTenths = 0, emuInclineHalfPct = 0,
        busSpeedTenths = 0, busInclineHalfPct = 0, hrBpm = 0, curIv = 0, ivElapsedSec = 0,
        totalElapsedSec = 0, totalDurSec = 0, sessElapsedSec = 0, distMm = 0,
        vertTenthsFt = 0, calories = 0, progCrc16 = 0,
    )

    private fun connectedFor(flags: Int): Boolean = runBlocking {
        val board = Board()
        val engine = BleTreadmillEngine(board, LocalTreadmillStore(tmpDir.newFolder()), scope = scope, heartbeatIntervalMs = 60_000L)
        withTimeout(5_000) { board.frames.subscriptionCount.first { it > 0 } }
        board.frames.tryEmit(GattNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, TreddyBleProtocol.encodeStateNotify(frame(flags, 1))))
        withTimeout(5_000) { while (engine.latestFrame() == null) delay(5) }
        engine.currentStatus().treadmillConnected
    }

    @Test
    fun consoleFreshFlagDecodes() {
        val f = frame(TreddyBleProtocol.FLAG_CONSOLE_FRESH, 1)
        assertTrue(f.consoleFresh)
        assertFalse(frame(TreddyBleProtocol.FLAG_TREAD_OK, 1).consoleFresh)
        // Unknown high bits are ignored (Postel).
        assertTrue(frame(TreddyBleProtocol.FLAG_CONSOLE_FRESH or (1 shl 15), 1).consoleFresh)
    }

    @Test
    fun treadOkAndConsoleFresh_isConnected() {
        assertTrue(connectedFor(TreddyBleProtocol.FLAG_TREAD_OK or TreddyBleProtocol.FLAG_CONSOLE_FRESH))
    }

    @Test
    fun treadOkWithoutConsoleFresh_isNotConnected() {
        assertFalse(connectedFor(TreddyBleProtocol.FLAG_TREAD_OK))
    }

    @Test
    fun consoleFreshWithoutTreadOk_isNotConnected() {
        assertFalse(connectedFor(TreddyBleProtocol.FLAG_CONSOLE_FRESH))
    }

    private fun emit(board: Board, flags: Int, seq: Int) =
        board.frames.tryEmit(GattNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, TreddyBleProtocol.encodeStateNotify(frame(flags, seq))))

    private fun connectionEdges(first: Int, second: Int): List<Boolean> = runBlocking {
        val board = Board()
        val engine = BleTreadmillEngine(board, LocalTreadmillStore(tmpDir.newFolder()), scope = scope, heartbeatIntervalMs = 60_000L)
        val edges = java.util.concurrent.CopyOnWriteArrayList<Boolean>()
        val job = scope.launch(start = kotlinx.coroutines.CoroutineStart.UNDISPATCHED) { engine.messages.collect { if (it is ConnectionMessage) edges.add(it.connected) } }
        withTimeout(5_000) { board.frames.subscriptionCount.first { it > 0 } }
        emit(board, first, 1)
        withTimeout(5_000) { while (edges.isEmpty()) delay(5) }
        emit(board, second, 2)
        withTimeout(5_000) { while (edges.size < 2) delay(5) }
        job.cancel()
        edges.toList()
    }

    @Test
    fun consoleGoingQuiet_emitsDisconnectedEdge() {
        val both = TreddyBleProtocol.FLAG_TREAD_OK or TreddyBleProtocol.FLAG_CONSOLE_FRESH
        assertEquals(listOf(true, false), connectionEdges(both, TreddyBleProtocol.FLAG_TREAD_OK))
    }

    @Test
    fun consoleReturning_emitsConnectedEdge() {
        val both = TreddyBleProtocol.FLAG_TREAD_OK or TreddyBleProtocol.FLAG_CONSOLE_FRESH
        assertEquals(listOf(false, true), connectionEdges(TreddyBleProtocol.FLAG_TREAD_OK, both))
    }
}
