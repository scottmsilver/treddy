package com.precor.treadmill.fakeboard

import com.precor.treadmill.ble.GattException
import com.precor.treadmill.ble.GattPriority
import com.precor.treadmill.ble.TreddyBleProtocol

import com.precor.treadmill.ble.TreddyBleProtocol.StateNotifyFrame
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.mapNotNull
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test
import java.util.concurrent.CopyOnWriteArrayList

/**
 * The emulator's stand-in for the board: it speaks TRDY-GATT v1 through the app's own encoders,
 * runs programs on its own clock, and stops the belt when the keep-alives stop, as the board does.
 * One board second lasts [SECOND_MS] here so the tests run fast.
 */
class FakeBoardGattPortTest {

    private companion object {
        const val SECOND_MS = 40L
        const val WAIT_MS = 5_000L
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private lateinit var board: FakeBoardGattPort
    private val frames = CopyOnWriteArrayList<StateNotifyFrame>()
    private var seq = 0
    private var keepAlive: Job? = null

    @Before
    fun setUp() {
        board = FakeBoardGattPort(scope, secondMs = SECOND_MS)
        scope.launch {
            board.notifications.collect { n ->
                if (n.charId == TreddyBleProtocol.CHAR_ID_STATE_NOTIFY) {
                    TreddyBleProtocol.decodeStateNotify(n.payload)?.let { frames += it }
                }
            }
        }
        runBlocking { delay(20) } // collector subscribed before anything is sent
        board.connect()
    }

    @After
    fun tearDown() = scope.cancel()

    private suspend fun control(payload: ByteArray) =
        board.write(TreddyBleProtocol.CHAR_ID_CMD_CONTROL, payload)

    private suspend fun stopPause(op: TreddyBleProtocol.StopOp) =
        board.write(TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE, TreddyBleProtocol.encodeStopPause(seq++, op), priority = GattPriority.P0_STOP_PAUSE)

    /** Keep-alives once a board second, as the engine sends them. */
    private fun startKeepAlive() {
        keepAlive = scope.launch {
            while (true) {
                runCatching { control(TreddyBleProtocol.encodeHeartbeat(seq++)) }
                delay(SECOND_MS)
            }
        }
    }

    private suspend fun pushProgram(intervals: List<TreddyBleProtocol.PackedInterval>, name: String = "Two Step") {
        val crc32 = TreddyBleProtocol.computeProgramCrc32(name, false, intervals)
        control(TreddyBleProtocol.encodeProgBegin(seq++, intervals.size, false, crc32, 180, 0, name))
        for ((start, batch) in TreddyBleProtocol.chunkIntervals(intervals)) {
            control(TreddyBleProtocol.encodeProgChunk(seq++, start, batch))
        }
        control(TreddyBleProtocol.encodeProgCommit(seq++, TreddyBleProtocol.ProgCommitAction.START))
    }

    private suspend fun awaitFrame(what: String, predicate: (StateNotifyFrame) -> Boolean): StateNotifyFrame =
        try {
            withTimeout(WAIT_MS) {
                board.notifications
                    .mapNotNull { TreddyBleProtocol.decodeStateNotify(it.payload) }
                    .first(predicate)
            }
        } catch (e: kotlinx.coroutines.TimeoutCancellationException) {
            fail("no frame where $what within ${WAIT_MS}ms; last=${frames.lastOrNull()}")
            throw e
        }

    private val twoIntervals = listOf(
        TreddyBleProtocol.PackedInterval(durationSec = 2, speedTenths = 25, inclineHalfPct = 2, name = "Warm"),
        TreddyBleProtocol.PackedInterval(durationSec = 30, speedTenths = 35, inclineHalfPct = 6, name = "Climb"),
    )

    @Test
    fun `reports a fresh console until a test silences it`() = runBlocking<Unit> {
        assertTrue(awaitFrame("fresh") { true }.consoleFresh)
        board.consoleQuiet = true
        val quiet = awaitFrame("quiet") { !it.consoleFresh }
        assertTrue(quiet.treadOk)
    }

    @Test
    fun `answers a state notify frame every board second while connected`() = runBlocking<Unit> {
        val first = awaitFrame("any") { true }
        val later = awaitFrame("a later sequence") { it.stateSeq >= first.stateSeq + 2 }
        assertTrue(later.treadOk)
        assertFalse(later.running)
        assertEquals(0, later.emuSpeedTenths)
    }

    @Test
    fun `a two interval program runs, then moves to the second interval on its own clock`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(twoIntervals)

        val running = awaitFrame("RUNNING") { it.running }
        assertEquals(0, running.curIv)
        assertEquals(25, running.emuSpeedTenths)
        assertEquals(32L, running.totalDurSec)
        assertEquals(
            TreddyBleProtocol.computeProgramCrc16("Two Step", false, twoIntervals),
            running.progCrc16,
        )

        val second = awaitFrame("cur_iv == 1") { it.curIv == 1 }
        assertTrue(second.running)
        assertEquals("speed follows the second interval", 35, second.emuSpeedTenths)
        assertEquals("the belt reports the commanded speed", 35, second.busSpeedTenths)
        assertEquals(6, second.emuInclineHalfPct)
    }

    @Test
    fun `stop gives speed zero and not running`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(twoIntervals)
        awaitFrame("RUNNING") { it.running && it.emuSpeedTenths > 0 }

        stopPause(TreddyBleProtocol.StopOp.STOP)

        val stopped = awaitFrame("stopped") { !it.running }
        assertEquals(0, stopped.emuSpeedTenths)
        assertEquals(0, stopped.busSpeedTenths)
        assertFalse(stopped.paused)
        assertFalse(stopped.sessionActive)
    }

    @Test
    fun `with no keep-alive for 4 board seconds the board safety-pauses`() = runBlocking<Unit> {
        pushProgram(twoIntervals.map { it.copy(durationSec = 60) })
        val lastCommandAt = System.nanoTime()
        val running = awaitFrame("RUNNING") { it.running && !it.paused }

        val paused = awaitFrame("safety-paused") { it.paused }
        val waitedMs = (System.nanoTime() - lastCommandAt) / 1_000_000
        assertTrue("paused ${waitedMs}ms after the last command, too soon for a 4 s lease", waitedMs >= 2 * SECOND_MS)
        assertTrue("program ran ${paused.totalElapsedSec} board seconds before the pause", paused.totalElapsedSec in 2L..4L)
        assertTrue("still a program, held", paused.running)
        assertTrue(paused.inhibited)
        assertEquals(0, paused.emuSpeedTenths)
        assertEquals(running.curIv, paused.curIv)

        stopPause(TreddyBleProtocol.StopOp.RESUME)
        val resumed = awaitFrame("resumed") { it.running && !it.paused }
        assertFalse(resumed.inhibited)
        assertEquals(running.emuSpeedTenths, resumed.emuSpeedTenths)
    }

    @Test
    fun `keep-alives hold the lease`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(twoIntervals.map { it.copy(durationSec = 60) })
        val running = awaitFrame("RUNNING") { it.running }
        awaitFrame("8 board seconds on") { it.totalElapsedSec >= running.totalElapsedSec + 8 }
        assertFalse("paused despite keep-alives", frames.last().paused)
    }

    @Test
    fun `set speed moves the belt and the reported speed follows it`() = runBlocking<Unit> {
        startKeepAlive()
        control(TreddyBleProtocol.encodeSetSpeed(seq++, 31))
        val moving = awaitFrame("speed 3.1") { it.emuSpeedTenths == 31 }
        assertEquals(31, moving.busSpeedTenths)
        assertTrue(moving.isEmulate)
        assertTrue(moving.sessionActive)
        val later = awaitFrame("distance") { it.distMm > 0 }
        assertTrue(later.sessElapsedSec > 0)

        control(TreddyBleProtocol.encodeSetSpeed(seq++, 0))
        assertEquals(0, awaitFrame("speed 0") { it.emuSpeedTenths == 0 }.busSpeedTenths)
    }

    @Test
    fun `pause and resume a program`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(twoIntervals.map { it.copy(durationSec = 60) })
        awaitFrame("RUNNING") { it.running }
        stopPause(TreddyBleProtocol.StopOp.PAUSE)
        val paused = awaitFrame("paused") { it.paused }
        assertEquals(0, paused.emuSpeedTenths)
        assertFalse("a user pause is not a safety inhibit", paused.inhibited)
        stopPause(TreddyBleProtocol.StopOp.RESUME)
        assertEquals(25, awaitFrame("resumed") { it.running && !it.paused }.emuSpeedTenths)
    }

    @Test
    fun `resume with nothing paused is refused as the board refuses it`() = runBlocking<Unit> {
        try {
            stopPause(TreddyBleProtocol.StopOp.RESUME)
            fail("resume accepted with no paused program")
        } catch (e: GattException) {
            assertEquals(TreddyBleProtocol.AttError.NO_PAUSED_PROG, e.attError)
        }
    }

    @Test
    fun `a program whose crc does not match what was sent is refused`() = runBlocking<Unit> {
        control(TreddyBleProtocol.encodeProgBegin(seq++, 2, false, 0x1234L, 180, 0, "Bad"))
        for ((start, batch) in TreddyBleProtocol.chunkIntervals(twoIntervals)) {
            control(TreddyBleProtocol.encodeProgChunk(seq++, start, batch))
        }
        try {
            control(TreddyBleProtocol.encodeProgCommit(seq++, TreddyBleProtocol.ProgCommitAction.START))
            fail("commit accepted with a wrong crc")
        } catch (e: GattException) {
            assertEquals(TreddyBleProtocol.AttError.BAD_FORMAT, e.attError)
        }
    }

    @Test
    fun `the program it runs can be read back over the bulk stream`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(twoIntervals)
        awaitFrame("RUNNING") { it.running }
        val chunks = CopyOnWriteArrayList<TreddyBleProtocol.BulkNotifyChunk>()
        val collector = scope.launch {
            board.notifications.collect { n ->
                if (n.charId == TreddyBleProtocol.CHAR_ID_BULK_STREAM) {
                    TreddyBleProtocol.decodeBulkNotify(n.payload)?.let { chunks += it }
                }
            }
        }
        delay(20)
        board.write(
            TreddyBleProtocol.CHAR_ID_BULK_STREAM,
            TreddyBleProtocol.encodeBulkRequest(7, TreddyBleProtocol.BulkKind.PROG_JSON),
            priority = GattPriority.P2_BULK_OTA,
        )
        withTimeout(WAIT_MS) { while (chunks.none { it.isEof }) delay(10) }
        collector.cancel()
        val body = chunks.sortedBy { it.chunkIndex }.joinToString("") { it.payload.toString(Charsets.UTF_8) }
        assertTrue(body, body.contains("\"Two Step\""))
        assertTrue(body, body.contains("\"Climb\""))
        assertTrue(chunks.all { it.reqId == 7 })
    }

    @Test
    fun `a finished run is offered once, then acknowledged`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(listOf(TreddyBleProtocol.PackedInterval(2, 20, 0, "Short")), name = "Short")
        val done = awaitFrame("completed with a run pending") { it.completed && it.lastRunPending }
        assertFalse(done.running)
        assertEquals(0, done.emuSpeedTenths)

        control(TreddyBleProtocol.encodeAckRun(seq++, 1))
        awaitFrame("no run pending") { !it.lastRunPending }
    }

    @Test
    fun `the state can be read as well as notified`() = runBlocking<Unit> {
        val bytes = board.read(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY)
        assertNotNull(TreddyBleProtocol.decodeStateNotify(bytes))
    }

    @Test
    fun `disconnected, it refuses writes and stops notifying`() = runBlocking<Unit> {
        board.disconnect()
        assertFalse(board.connected.value)
        try {
            control(TreddyBleProtocol.encodeHeartbeat(seq++))
            fail("write accepted while disconnected")
        } catch (e: GattException) {
            assertEquals(GattException.STATUS_DISCONNECTED, e.status)
        }
    }

    @Test
    fun `losing the link safety-pauses a running program, as the board does on a peer disconnect`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(twoIntervals.map { it.copy(durationSec = 60) })
        awaitFrame("RUNNING") { it.running }
        keepAlive?.cancel()
        board.disconnect()
        board.connect()
        val frame = awaitFrame("paused after the drop") { true }
        assertTrue(frame.paused)
        assertTrue(frame.inhibited)
        assertEquals(0, frame.emuSpeedTenths)
    }

    @Test
    fun `the fake lives in the uiTest-only namespace the release check scans for`() {
        assertEquals(FakeBoardGattPort.NAMESPACE, FakeBoardGattPort::class.java.packageName)
        assertEquals("com.precor.treadmill.fakeboard", FakeBoardGattPort.NAMESPACE)
    }

    /** Skip, Prev and SetSpeed while paused must leave the belt still; only Resume moves it. */
    private suspend fun assertHeldStill(inhibited: Boolean) {
        val refusal = if (inhibited) TreddyBleProtocol.AttError.INHIBITED else TreddyBleProtocol.AttError.REFUSED
        try {
            control(TreddyBleProtocol.encodeSetSpeed(seq++, 40))
            fail("set speed accepted while paused")
        } catch (e: GattException) {
            assertEquals(refusal, e.attError)
        }
        assertEquals(0, readFrame().emuSpeedTenths)

        control(TreddyBleProtocol.encodeIntervalOp(seq++, TreddyBleProtocol.IntervalSubOp.SKIP))
        val skipped = readFrame()
        assertEquals("skip moved on", 1, skipped.curIv)
        assertTrue(skipped.paused)
        assertEquals("skip restored motion while paused", 0, skipped.emuSpeedTenths)
        assertEquals(0, skipped.busSpeedTenths)

        control(TreddyBleProtocol.encodeIntervalOp(seq++, TreddyBleProtocol.IntervalSubOp.PREV))
        val back = readFrame()
        assertEquals(0, back.curIv)
        assertTrue(back.paused)
        assertEquals("prev restored motion while paused", 0, back.emuSpeedTenths)

        // Still held a board second later: nothing queued motion behind the pause.
        delay(2 * SECOND_MS)
        assertEquals(0, readFrame().emuSpeedTenths)

        stopPause(TreddyBleProtocol.StopOp.RESUME)
        val resumed = readFrame()
        assertFalse(resumed.paused)
        assertFalse(resumed.inhibited)
        assertEquals("resume drives the current interval", 25, resumed.emuSpeedTenths)
    }

    private suspend fun readFrame(): StateNotifyFrame =
        TreddyBleProtocol.decodeStateNotify(board.read(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY))!!

    @Test
    fun `a user-paused program stays still through skip, prev and set speed until resume`() = runBlocking<Unit> {
        startKeepAlive()
        pushProgram(twoIntervals.map { it.copy(durationSec = 60) })
        awaitFrame("RUNNING") { it.running && it.emuSpeedTenths > 0 }
        stopPause(TreddyBleProtocol.StopOp.PAUSE)
        assertFalse(readFrame().inhibited)
        assertHeldStill(inhibited = false)
    }

    @Test
    fun `a safety-paused program stays still through skip, prev and set speed until resume`() = runBlocking<Unit> {
        pushProgram(twoIntervals.map { it.copy(durationSec = 60) })
        awaitFrame("safety-paused") { it.paused && it.inhibited }
        startKeepAlive()
        assertHeldStill(inhibited = true)
    }
}
