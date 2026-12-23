package com.precor.treadmill.ble

import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.models.CreateProfileRequest
import com.precor.treadmill.data.remote.models.RunRecord
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** A finished run reaches the person who walked it, and the board lets go of it only then. */
class RunAttributionTest {
    @get:Rule val tmp = TemporaryFolder()

    private class Board : GattPort {
        override val connected = MutableStateFlow(true)
        override val notifications = MutableSharedFlow<GattNotification>(replay = 1, extraBufferCapacity = 16)
        override val transportLabel = "attribution_test"
        val acks = CopyOnWriteArrayList<ByteArray>()
        @Volatile var fetches = 0
        /** The link fails as the acknowledgement is sent. */
        @Volatile var loseAck = false
        @Volatile var run = RUN
        /** Called as the acknowledgement arrives. */
        @Volatile var onAck: () -> Unit = {}

        override fun connect() {}
        override fun disconnect() {}
        override suspend fun read(charId: Int, priority: GattPriority) = ByteArray(0)
        override suspend fun write(
            charId: Int, payload: ByteArray, writeType: GattWriteType, priority: GattPriority, coalesceKey: String?,
        ) {
            if (charId == TreddyBleProtocol.CHAR_ID_BULK_STREAM) {
                fetches++
                notifications.emit(
                    GattNotification(
                        TreddyBleProtocol.CHAR_ID_BULK_STREAM,
                        TreddyBleProtocol.encodeBulkNotify(
                            TreddyBleProtocol.BulkNotifyChunk(
                                payload[0].toInt() and 0xFF, 0, TreddyBleProtocol.BULK_FLAG_EOF, run.toByteArray(),
                            ),
                        ),
                    ),
                )
            } else if (charId == TreddyBleProtocol.CHAR_ID_CMD_CONTROL &&
                (payload[1].toInt() and 0xFF) == TreddyBleProtocol.ControlOp.ACK_RUN.code
            ) {
                onAck()
                acks += payload
                if (loseAck) throw GattException(GattException.STATUS_DISCONNECTED)
            }
        }

        suspend fun state(running: Boolean = false, pending: Boolean = false) {
            val flags = (if (running) TreddyBleProtocol.FLAG_RUNNING else 0) or
                (if (pending) TreddyBleProtocol.FLAG_LAST_RUN_PENDING else 0)
            val frame = TreddyBleProtocol.StateNotifyFrame(
                version = 1, mode = TreddyBleProtocol.MODE_EMULATE, flags = flags, stateSeq = 1,
                lastCmdSeqAck = 0, motorErr = 0, emuSpeedTenths = 0, emuInclineHalfPct = 0,
                busSpeedTenths = 0, busInclineHalfPct = 0, hrBpm = 0, curIv = 0, ivElapsedSec = 0,
                totalElapsedSec = 0, totalDurSec = 0, sessElapsedSec = 0, distMm = 0,
                vertTenthsFt = 0, calories = 0, progCrc16 = 0,
            )
            notifications.emit(GattNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, TreddyBleProtocol.encodeStateNotify(frame)))
        }

        companion object {
            const val RUN = """{"run_seq":7,"end_reason":"user_stop","program_crc16":0,"elapsed_s":300,""" +
                """"total_elapsed_s":300,"distance_mm":500000,"calories_tenths":420,"program_name":"Hills"}"""
        }
    }

    private lateinit var dir: File
    private lateinit var store: LocalTreadmillStore
    private lateinit var engine: BleTreadmillEngine
    private val board = Board()
    @Volatile private var now = 0L

    private fun test(block: suspend () -> Unit) = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            dir = tmp.newFolder()
            store = LocalTreadmillStore(dir)
            engine = BleTreadmillEngine(board, store, scope = scope, heartbeatIntervalMs = 60_000L, clockMs = { now })
            block()
        } finally {
            scope.cancel()
        }
    }

    private suspend fun until(what: String, check: suspend () -> Boolean) = try {
        withTimeout(5_000) { while (!check()) delay(5) }
    } catch (e: kotlinx.coroutines.TimeoutCancellationException) {
        throw AssertionError("never happened: $what")
    }

    private fun add(name: String) = store.createProfile(CreateProfileRequest(name = name)).id

    private suspend fun walkAs(id: String) {
        assertTrue(store.selectProfile(id).ok)
        board.state(running = true)
        until("session starts") { store.sessionLive.value }
    }

    @Test fun ackIsSentOnlyAfterTheRunIsStored() = test {
        val sam = add("Sam")
        var storedAtAck = false
        board.onAck = { storedAtAck = "\"Hills\"" in File(dir, "local_store/profiles/$sam/runs.json").readText() }
        walkAs(sam)
        board.loseAck = true
        board.state(pending = true)
        until("ack") { board.acks.size == 1 }
        assertTrue(storedAtAck)
        assertEquals(1, store.getRuns().size)
        assertFalse(store.sessionLive.value)

        // The board offers the same run again, now with someone else picked.
        board.loseAck = false
        store.selectProfile(add("Alex"))
        until("second ack") { board.state(pending = true); delay(20); board.acks.size >= 2 }
        until("let go") { !store.sessionUnfinished }
        assertTrue(store.getRuns().isEmpty())
        store.selectProfile(sam)
        assertEquals(1, store.getRuns().size)
    }

    @Test fun noAckWhenTheWriteFails_andTheNextFrameRetries() = test {
        val sam = add("Sam")
        walkAs(sam)
        val block = File(dir, "local_store/profiles/$sam/runs.json.tmp").apply { mkdirs() }
        board.state(pending = true)
        until("fetch") { board.fetches >= 1 }
        delay(200)
        assertTrue(board.acks.isEmpty())
        assertTrue(store.getRuns().isEmpty())
        block.delete()
        until("ack") { board.state(pending = true); delay(20); board.acks.isNotEmpty() }
        assertEquals(1, store.getRuns().size)
    }

    @Test fun theWalkerGetsTheRun_whenSomeoneElseIsActiveAtReconnect() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        walkAs(sam)
        board.connected.value = false
        until("link loss noted") { !store.sessionLive.value }
        assertTrue(store.selectProfile(alex).ok)
        board.connected.value = true
        board.state(pending = true)
        until("ack") { board.acks.isNotEmpty() }
        assertTrue(store.getRuns().isEmpty())
        store.selectProfile(sam)
        assertEquals(1, store.getRuns().size)
    }

    @Test fun aShortDropMidWorkoutLocksSwitchingAgainOnTheNextFrame() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        walkAs(sam)
        board.connected.value = false
        until("link loss noted") { !store.sessionLive.value }
        board.connected.value = true
        board.state(running = true)
        until("live again") { store.sessionLive.value }
        assertEquals("workout active", store.selectProfile(alex).error)
    }

    @Test fun idleWithNothingPendingClearsTheOwner() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        walkAs(sam)
        idleUntilNoRunIsComing()
        store.selectProfile(alex)
        store.recordCompletedRun(RunRecord(id = "x", elapsed = 5.0))
        assertEquals(1, store.getRuns().size)
    }

    /** The board stops first and latches the run up to a second later. */
    @Test fun switchingInTheGapBeforeTheRunIsReady_stillGivesItToTheWalker() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        walkAs(sam)
        board.state()
        until("stopped") { !store.sessionLive.value }
        assertTrue(store.selectProfile(alex).ok)
        now += 1_500
        board.state(pending = true)
        until("ack") { board.acks.isNotEmpty() }
        assertTrue(store.getRuns().isEmpty())
        store.selectProfile(sam)
        assertEquals(1, store.getRuns().size)
    }

    /** What the board answers when a frame from before the acknowledgement asks again. */
    @Test fun anEmptyRunIsNeitherStoredNorAcknowledged() = test {
        walkAs(add("Sam"))
        board.run = """{"run_seq":0}"""
        board.state(pending = true)
        until("fetch") { board.fetches >= 1 }
        delay(200)
        assertTrue(store.getRuns().isEmpty())
        assertTrue(board.acks.isEmpty())
    }

    private suspend fun idleUntilNoRunIsComing() {
        board.state()
        until("idle") { !store.sessionLive.value }
        now += BleTreadmillEngine.RUN_SETTLE_MS
        board.state()
        until("nothing coming") { !store.sessionUnfinished }
    }

    /** The answer was lost, the treadmill was switched off, and someone walks the very same thing. */
    @Test fun anIdenticalRunAfterAnUnheardAcknowledgementIsKept() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        walkAs(sam)
        board.loseAck = true
        board.state(pending = true)
        until("ack") { board.acks.size == 1 }
        board.loseAck = false
        board.state()
        until("stopped") { !store.sessionLive.value }
        walkAs(alex)
        board.state(pending = true)
        until("ack") { board.acks.size >= 2 }
        assertEquals(1, store.getRuns().size)
        store.selectProfile(sam)
        assertEquals(1, store.getRuns().size)
    }

    @Test fun tortureRunsAreAckedButNotStored_andReleaseTheOwner() = test {
        val sam = add("Sam")
        val alex = add("Alex")
        engine.keepRunsOutOfHistory = true
        walkAs(sam)
        board.state(pending = true)
        until("ack") { board.acks.isNotEmpty() }
        assertTrue(store.getRuns().isEmpty())
        idleUntilNoRunIsComing()
        store.selectProfile(alex)
        store.recordCompletedRun(RunRecord(id = "x", elapsed = 5.0))
        assertEquals(1, store.getRuns().size)
    }
}
