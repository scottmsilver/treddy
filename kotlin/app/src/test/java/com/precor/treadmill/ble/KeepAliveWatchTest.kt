package com.precor.treadmill.ble

import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.FlightRecorder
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
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicLong

class KeepAliveWatchTest {
    @get:Rule
    val tmpDir = TemporaryFolder()

    @Test
    fun quietWhenEveryKeepAliveIsPromptAndOnTime() {
        val w = KeepAliveWatch()
        assertEquals(emptyList<KeepAliveWatch.Event>(), w.onWrite(0, 40, null))
        assertEquals(emptyList<KeepAliveWatch.Event>(), w.onWrite(1_040, 1_090, null))
    }

    @Test
    fun reportsASlowWriteAndTheSilenceItCaused() {
        val w = KeepAliveWatch()
        w.onWrite(0, 40, null)
        // 2026-12-17: about 4 s with no accepted keep-alive, and the board paused the belt.
        val events = w.onWrite(1_040, 4_300, null)
        assertEquals(listOf("hb_slow", "hb_gap"), events.map { it.name })
        assertEquals(3_260L, events[0].details["ms"])
        assertEquals(4_260L, events[1].details["gap_ms"])
    }

    @Test
    fun aRunOfFailuresIsOneEventThenTheGapSaysHowMany() {
        val w = KeepAliveWatch()
        w.onWrite(0, 40, null)
        assertEquals(listOf("hb_fail"), w.onWrite(1_040, 2_540, "timeout").map { it.name })
        assertEquals(emptyList<KeepAliveWatch.Event>(), w.onWrite(3_540, 5_040, "timeout"))
        val back = w.onWrite(6_040, 6_080, null)
        assertEquals(listOf("hb_gap"), back.map { it.name })
        assertEquals(2, back[0].details["fails"])
    }

    /** A connected port that answers everything at once; time comes from the test's clock. */
    private class Port : GattPort {
        override val connected: StateFlow<Boolean> = MutableStateFlow(true)
        override val notifications: SharedFlow<GattNotification> = MutableSharedFlow()
        override val transportLabel = "ble_bridge"
        val heartbeats = AtomicLong()
        override fun connect() {}
        override fun disconnect() {}
        override suspend fun write(charId: Int, payload: ByteArray, writeType: GattWriteType, priority: GattPriority, coalesceKey: String?) {
            if (coalesceKey == "heartbeat") heartbeats.incrementAndGet()
        }
        override suspend fun read(charId: Int, priority: GattPriority): ByteArray = ByteArray(0)
    }

    @Test
    fun engineWritesSlowKeepAlivesToTheFlightRecorderWithTheLink() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val lines = CopyOnWriteArrayList<String>()
            val recorder = FlightRecorder(logDir = null, logSink = { lines += it }, scope = scope)
            val port = Port()
            // Each clock read is 1.5 s after the last: every write looks slow and late.
            val now = AtomicLong()
            BleTreadmillEngine(
                port, LocalTreadmillStore(tmpDir.newFolder("s")), flightRecorder = recorder,
                scope = scope, heartbeatIntervalMs = 5L, clockMs = { now.addAndGet(1_500L) },
            )
            withTimeout(5_000L) { while (lines.none { "hb_gap" in it }) delay(10L) }
            assertTrue(port.heartbeats.get() >= 2)
            val slow = lines.first { "hb_slow" in it }
            assertTrue(slow, "\"tr\":\"ble_bridge\"" in slow)
            assertTrue(lines.first { "hb_gap" in it }.contains("\"tr\":\"ble_bridge\""))
        } finally {
            scope.cancel()
        }
    }
}
