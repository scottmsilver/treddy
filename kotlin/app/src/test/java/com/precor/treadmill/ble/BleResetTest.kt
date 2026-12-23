package com.precor.treadmill.ble

import com.precor.treadmill.data.remote.BoardRefusalException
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
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.util.concurrent.CopyOnWriteArrayList

/**
 * Reset over Bluetooth must end the program (paused or not) and stop the belt, not only
 * clear a relay fault, and must not report success over a fault that stays latched.
 */
class BleResetTest {

    @get:Rule
    val tmpDir = TemporaryFolder()

    /** A board whose RESET_FAULT answer follows the ESP32: refused unless a fault is latched and clearable. */
    private class Board(@Volatile var faultLatched: Boolean, private val faultClears: Boolean) : GattPort {
        override val connected: StateFlow<Boolean> = MutableStateFlow(true)
        private val _notifications = MutableSharedFlow<GattNotification>(replay = 1)
        override val notifications: SharedFlow<GattNotification> = _notifications
        override val transportLabel = "reset_test"
        val stopPauseOps = CopyOnWriteArrayList<Int>()

        override fun connect() {}
        override fun disconnect() {}

        override suspend fun write(
            charId: Int,
            payload: ByteArray,
            writeType: GattWriteType,
            priority: GattPriority,
            coalesceKey: String?,
        ) {
            if (charId != TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE) return
            val op = payload[1].toInt() and 0xFF
            stopPauseOps += op
            if (op == TreddyBleProtocol.StopOp.RESET_FAULT.code) {
                if (!(faultLatched && faultClears)) throw GattException(TreddyBleProtocol.AttError.FAULT_LATCHED.code)
                faultLatched = false
            }
        }

        /** The board answers a state read with its current frame, as the ESP32 does. */
        override suspend fun read(charId: Int, priority: GattPriority): ByteArray =
            if (charId == TreddyBleProtocol.CHAR_ID_STATE_NOTIFY) TreddyBleProtocol.encodeStateNotify(pausedFrame()) else ByteArray(0)

        fun emitPausedState() {
            _notifications.tryEmit(GattNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY,
                TreddyBleProtocol.encodeStateNotify(pausedFrame())))
        }

        /** A paused program, belt at zero, with the fault flag as it stands. */
        private fun pausedFrame(): TreddyBleProtocol.StateNotifyFrame {
            val flags = TreddyBleProtocol.FLAG_TREAD_OK or TreddyBleProtocol.FLAG_RUNNING or
                TreddyBleProtocol.FLAG_PAUSED or (if (faultLatched) TreddyBleProtocol.FLAG_FAULT else 0)
            return TreddyBleProtocol.StateNotifyFrame(
                version = 1, mode = TreddyBleProtocol.MODE_EMULATE, flags = flags, stateSeq = 1,
                lastCmdSeqAck = 0, motorErr = 0, emuSpeedTenths = 0, emuInclineHalfPct = 0,
                busSpeedTenths = 0, busInclineHalfPct = 0, hrBpm = 0, curIv = 0, ivElapsedSec = 13,
                totalElapsedSec = 13, totalDurSec = 798, sessElapsedSec = 13, distMm = 0,
                vertTenthsFt = 0, calories = 0, progCrc16 = 0,
            )
        }
    }

    private val stop = TreddyBleProtocol.StopOp.STOP.code
    private val resetFault = TreddyBleProtocol.StopOp.RESET_FAULT.code

    private fun withBoard(board: Board, notifyFirst: Boolean = true, block: suspend (Board, BleTreadmillEngine, BleTreadmillApi) -> Unit) = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder())
            val engine = BleTreadmillEngine(board, store, scope = scope, heartbeatIntervalMs = 60_000L)
            if (notifyFirst) {
                board.emitPausedState()
                withTimeout(5_000) { while (!engine.currentProgram().paused) delay(10) }
            }
            block(board, engine, BleTreadmillApi(engine, store))
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun reset_pausedProgramWithNoFault_stopsItAndSucceeds() = withBoard(Board(faultLatched = false, faultClears = false)) { board, engine, api ->
        assertTrue(api.reset().ok)
        assertEquals(listOf(stop), board.stopPauseOps)
        assertFalse(engine.currentProgram().running)
        assertFalse(engine.currentProgram().paused)
    }

    @Test
    fun reset_withAClearableFault_stopsThenClearsIt() = withBoard(Board(faultLatched = true, faultClears = true)) { board, engine, api ->
        assertTrue(api.reset().ok)
        assertEquals(listOf(stop, resetFault), board.stopPauseOps)
    }

    @Test
    fun reset_withAFaultThatWontClear_stillStopsButFails() = withBoard(Board(faultLatched = true, faultClears = false)) { board, engine, api ->
        val err = runCatching { api.reset() }.exceptionOrNull()
        assertEquals(409, (err as BoardRefusalException).code)
        assertEquals(listOf(stop, resetFault), board.stopPauseOps)
    }

    @Test
    fun reset_beforeAnyStateNotification_stillClearsALatchedFault() =
        withBoard(Board(faultLatched = true, faultClears = true), notifyFirst = false) { board, _, api ->
            assertTrue(api.reset().ok)
            assertEquals(listOf(stop, resetFault), board.stopPauseOps)
            assertFalse(board.faultLatched)
        }
}
