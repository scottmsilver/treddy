package com.precor.treadmill.ble

import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.SaveWorkoutRequest
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.runBlocking
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import retrofit2.HttpException
import java.io.File

/**
 * A program load the board refuses (0x83 on PROG_COMMIT) must reach the caller as a 409 and leave
 * the app's history, active entry, workout stats and loaded program exactly as they were.
 */
class BleLoadRefusalTest {

    @get:Rule
    val tmpDir = TemporaryFolder()

    /** A board that accepts the upload but answers the commit with REFUSED while [refuse] is set. */
    private class Board : GattPort {
        @Volatile var refuse = false
        override val connected: StateFlow<Boolean> = MutableStateFlow(true)
        override val notifications: SharedFlow<GattNotification> = MutableSharedFlow(replay = 1)
        override val transportLabel = "refusal_test"
        override fun connect() {}
        override fun disconnect() {}
        override suspend fun write(
            charId: Int, payload: ByteArray, writeType: GattWriteType, priority: GattPriority, coalesceKey: String?,
        ) {
            if (refuse && charId == TreddyBleProtocol.CHAR_ID_CMD_CONTROL && priority == GattPriority.P1_MOTION_CONTROL) {
                throw GattException(TreddyBleProtocol.AttError.REFUSED.code)
            }
        }
        override suspend fun read(charId: Int, priority: GattPriority): ByteArray = ByteArray(0)
    }

    private val first = Program("First", false, listOf(Interval("a", 300.0, 3.0, 1.0)))
    private val second = Program("Second", false, listOf(Interval("b", 600.0, 3.5, 4.0)))

    private fun snapshot(dir: File): Map<String, String> =
        dir.walkTopDown().filter { it.isFile }.associate { it.relativeTo(dir).path to it.readText() }

    private fun withApi(block: suspend (Board, LocalTreadmillStore, BleTreadmillApi, BleTreadmillEngine, File) -> Unit) = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val dir = tmpDir.newFolder()
            val board = Board()
            val store = LocalTreadmillStore(dir)
            val engine = BleTreadmillEngine(board, store, scope = scope, heartbeatIntervalMs = 60_000L)
            block(board, store, BleTreadmillApi(engine, store), engine, dir)
        } finally {
            scope.cancel()
        }
    }

    private suspend fun assertRefused(block: suspend () -> Unit) {
        val err = runCatching { block() }.exceptionOrNull()
        assertTrue("expected HttpException, got $err", err is HttpException)
        assertEquals(409, (err as HttpException).code())
    }

    @Test
    fun refusedProgramLoad_failsAndLeavesStateUntouched() = withApi { board, store, api, engine, dir ->
        api.loadProgram(first)
        val before = snapshot(dir)
        val programBefore = engine.currentProgram().program
        board.refuse = true
        assertRefused { api.loadProgram(second) }
        assertEquals(before, snapshot(dir))
        assertEquals(programBefore, engine.currentProgram().program)
        assertNull(store.getHistory().firstOrNull { it.program?.name == "Second" })
    }

    @Test
    fun refusedWorkoutLoad_failsAndLeavesStateUntouched() = withApi { board, store, api, engine, dir ->
        api.loadProgram(first)
        val id = store.saveWorkout(SaveWorkoutRequest(program = second, source = "manual")).workout!!.id
        val before = snapshot(dir)
        val programBefore = engine.currentProgram().program
        board.refuse = true
        assertRefused { api.loadWorkout(id) }
        assertEquals(before, snapshot(dir))
        assertEquals(programBefore, engine.currentProgram().program)
    }

    @Test
    fun refusedHistoryLoad_failsAndLeavesStateUntouched() = withApi { board, store, api, engine, dir ->
        val secondId = store.recordProgramLoaded(second).id
        api.loadProgram(first)
        val before = snapshot(dir)
        val programBefore = engine.currentProgram().program
        board.refuse = true
        assertRefused { api.loadFromHistory(secondId) }
        assertEquals(before, snapshot(dir))
        assertEquals(programBefore, engine.currentProgram().program)
    }

    @Test
    fun refusedGpxLoad_failsAndLeavesStateUntouched() = withApi { board, _, api, engine, dir ->
        api.loadProgram(first)
        val before = snapshot(dir)
        val programBefore = engine.currentProgram().program
        board.refuse = true
        val gpx = """<?xml version="1.0"?><gpx version="1.1"><trk><name>Ridge</name><trkseg>
            <trkpt lat="37.7749" lon="-122.4194"><ele>10.0</ele></trkpt>
            <trkpt lat="37.7760" lon="-122.4194"><ele>16.0</ele></trkpt>
            <trkpt lat="37.7775" lon="-122.4194"><ele>32.0</ele></trkpt>
            <trkpt lat="37.7790" lon="-122.4194"><ele>32.0</ele></trkpt>
            </trkseg></trk></gpx>"""
        val part = MultipartBody.Part.createFormData("file", "r.gpx", gpx.toRequestBody("application/gpx+xml".toMediaType()))
        assertRefused { api.uploadGpx(part) }
        assertEquals(before, snapshot(dir))
        assertEquals(programBefore, engine.currentProgram().program)
    }
}
