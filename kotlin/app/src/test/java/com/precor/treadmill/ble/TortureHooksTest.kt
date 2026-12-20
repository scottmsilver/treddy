package com.precor.treadmill.ble

import com.precor.treadmill.data.local.LocalTreadmillStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.take
import kotlinx.coroutines.flow.toList
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.util.concurrent.atomic.AtomicInteger

/** What the torture test needs from the engine: every keep-alive, and when the last state arrived. */
class TortureHooksTest {
    @get:Rule
    val tmpDir = TemporaryFolder()

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    @After
    fun tearDown() = scope.cancel()

    private class Board(private val failEvery: Int = 0) : GattPort {
        override val connected: StateFlow<Boolean> = MutableStateFlow(true)
        val frames = MutableSharedFlow<GattNotification>(extraBufferCapacity = 8)
        override val notifications: SharedFlow<GattNotification> = frames
        override val transportLabel = "ble_bridge"
        private val beats = AtomicInteger(0)
        override fun connect() {}
        override fun disconnect() {}
        override suspend fun write(charId: Int, payload: ByteArray, writeType: GattWriteType, priority: GattPriority, coalesceKey: String?) {
            if (coalesceKey == "heartbeat" && failEvery > 0 && beats.incrementAndGet() % failEvery == 0) {
                throw GattException(GattException.STATUS_TIMEOUT, "write timeout")
            }
        }
        override suspend fun read(charId: Int, priority: GattPriority): ByteArray = ByteArray(0)
    }

    @Test
    fun everyKeepAliveIsPublishedWithItsLink() = runBlocking {
        val board = Board(failEvery = 2)
        val engine = BleTreadmillEngine(board, LocalTreadmillStore(tmpDir.newFolder()), scope = scope, heartbeatIntervalMs = 30L)
        val samples = withTimeout(5_000) { engine.keepAlives.take(4).toList() }
        samples.forEach { assertEquals("ble_bridge", it.link) }
        assertEquals("every second keep-alive fails", 2, samples.count { it.error != null })
        samples.forEach { assert(it.doneAtMs >= it.sentAtMs) }
    }

    @Test
    fun latestFrameCarriesItsArrivalTime() = runBlocking {
        val board = Board()
        val now = AtomicInteger(1_000)
        val engine = BleTreadmillEngine(board, LocalTreadmillStore(tmpDir.newFolder()), scope = scope,
            heartbeatIntervalMs = 60_000L, clockMs = { now.get().toLong() })
        assertNull(engine.latestFrame())
        val frame = TreddyBleProtocol.StateNotifyFrame(
            version = 1, mode = TreddyBleProtocol.MODE_EMULATE, flags = TreddyBleProtocol.FLAG_TREAD_OK, stateSeq = 7,
            lastCmdSeqAck = 0, motorErr = 0, emuSpeedTenths = 15, emuInclineHalfPct = 0,
            busSpeedTenths = 15, busInclineHalfPct = 0, hrBpm = 0, curIv = 0, ivElapsedSec = 0,
            totalElapsedSec = 0, totalDurSec = 0, sessElapsedSec = 0, distMm = 0,
            vertTenthsFt = 0, calories = 0, progCrc16 = 0,
        )
        now.set(5_000)
        // A notification emitted before the engine listens is dropped: wait for it to listen.
        withTimeout(5_000) { board.frames.subscriptionCount.first { it > 0 } }
        board.frames.tryEmit(GattNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, TreddyBleProtocol.encodeStateNotify(frame)))
        val timed = withTimeout(5_000) { while (engine.latestFrame() == null) delay(5); engine.latestFrame() }
        assertNotNull(timed)
        assertEquals(15, timed!!.frame.emuSpeedTenths)
        assertEquals(5_000L, timed.atMs)
    }
}
