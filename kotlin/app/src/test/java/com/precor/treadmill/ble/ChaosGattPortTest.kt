package com.precor.treadmill.ble

import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.remote.PauseResumeController
import com.precor.treadmill.data.remote.models.*
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.OkHttpClient
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger

class ChaosGattPortTest {

    @get:Rule
    val tmpDir = TemporaryFolder()

    /**
     * Deterministic chaos-injecting [GattPort] backed by [SerializedGattActor].
     */
    private class ChaosGattPort(
        private val scope: CoroutineScope,
        private val p0PreemptTimeoutMs: Long = 150L,
        private val onWrite: suspend (charId: Int, payload: ByteArray, writeType: GattWriteType) -> Unit = { _, _, _ -> },
    ) : GattPort {
        override val transportLabel: String = "chaos_test"
        private val _connected = MutableStateFlow(true)
        override val connected: StateFlow<Boolean> = _connected.asStateFlow()
        private val _notifications = MutableSharedFlow<GattNotification>(extraBufferCapacity = 64)
        override val notifications: SharedFlow<GattNotification> = _notifications.asSharedFlow()

        val recordedWrites = CopyOnWriteArrayList<Pair<Int, ByteArray>>()
        val preemptEvents = CopyOnWriteArrayList<String>()

        private val actor = SerializedGattActor(
            ops = object : RawGattOperations {
                override suspend fun executeWrite(charId: Int, payload: ByteArray, writeType: GattWriteType) {
                    recordedWrites += charId to payload.copyOf()
                    onWrite(charId, payload, writeType)
                }

                override suspend fun executeRead(charId: Int): ByteArray = ByteArray(0)
            },
            scope = scope,
            p0PreemptTimeoutMs = p0PreemptTimeoutMs,
            busyRetryDelayMs = 10L,
            onPreempt = { preemptEvents += it },
        )

        /**
         * Delivers a notification once the engine is listening. The flow has no replay, so one
         * sent before the engine's collector subscribes is dropped, and under load that lost the
         * seeded state frame.
         */
        suspend fun emitNotification(charId: Int, payload: ByteArray) {
            _notifications.subscriptionCount.first { it > 0 }
            _notifications.emit(GattNotification(charId, payload))
        }

        fun setConnected(up: Boolean) {
            _connected.value = up
        }

        override fun connect() { _connected.value = true }
        override fun disconnect() {
            _connected.value = false
            actor.cancelAll("disconnect")
        }

        override suspend fun write(
            charId: Int,
            payload: ByteArray,
            writeType: GattWriteType,
            priority: GattPriority,
            coalesceKey: String?,
        ) = actor.enqueueWrite(charId, payload, writeType, priority, coalesceKey)

        override suspend fun read(charId: Int, priority: GattPriority): ByteArray =
            actor.enqueueRead(charId, priority)
    }

    @Test
    fun busy201_retriesAutomaticallyAndSucceeds() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val attempts = AtomicInteger(0)
            val port = ChaosGattPort(scope) { _, _, _ ->
                if (attempts.incrementAndGet() <= 2) {
                    throw GattException(GattException.STATUS_WRITE_BUSY_201, "BUSY")
                }
            }
            port.write(TreddyBleProtocol.CHAR_ID_CMD_CONTROL, TreddyBleProtocol.encodeSetSpeed(1, 35))
            assertEquals(3, attempts.get())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun gatt133_propagatesErrorWithoutCorruptingSubsequentWrites() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val call = AtomicInteger(0)
            val port = ChaosGattPort(scope) { _, _, _ ->
                if (call.incrementAndGet() == 1) {
                    throw GattException(GattException.STATUS_GATT_ERROR_133, "GATT 133")
                }
            }
            val first = runCatching {
                port.write(TreddyBleProtocol.CHAR_ID_CMD_CONTROL, TreddyBleProtocol.encodeSetSpeed(1, 30))
            }
            assertTrue(first.isFailure)
            assertEquals(133, (first.exceptionOrNull() as GattException).status)

            // Subsequent write recovers cleanly
            port.write(TreddyBleProtocol.CHAR_ID_CMD_CONTROL, TreddyBleProtocol.encodeSetSpeed(2, 35))
            assertEquals(2, call.get())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun p0StopPause_preemptsStalledP2BulkWithin300ms() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val p2Started = CompletableDeferred<Unit>()
            val port = ChaosGattPort(scope, p0PreemptTimeoutMs = 120L) { charId, _, _ ->
                if (charId == TreddyBleProtocol.CHAR_ID_BULK_STREAM) {
                    p2Started.complete(Unit)
                    delay(5_000L) // Stalled P2 op
                }
            }

            val p2Job = launch {
                runCatching {
                    port.write(
                        charId = TreddyBleProtocol.CHAR_ID_BULK_STREAM,
                        payload = TreddyBleProtocol.encodeBulkRequest(1, TreddyBleProtocol.BulkKind.LOG_JSON),
                        priority = GattPriority.P2_BULK_OTA,
                    )
                }
            }
            p2Started.await()

            val t0 = System.nanoTime() / 1_000_000L
            port.write(
                charId = TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE,
                payload = TreddyBleProtocol.encodeStopPause(1, TreddyBleProtocol.StopOp.STOP),
                priority = GattPriority.P0_STOP_PAUSE,
            )
            val elapsedMs = (System.nanoTime() / 1_000_000L) - t0
            p2Job.join()

            assertTrue("P0 must preempt stalled P2 within <=300ms, took ${elapsedMs}ms", elapsedMs <= 300L)
            assertTrue(port.preemptEvents.isNotEmpty())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun safetyPausedAtt0x82_handledByPauseResumeControllerWithoutHardStopWhenBeltAtRest() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_82"))
            val stopCalled = AtomicInteger(0)
            val port = ChaosGattPort(scope) { charId, payload, _ ->
                if (charId == TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE) {
                    val op = payload[1].toInt() and 0xFF
                    if (op == TreddyBleProtocol.StopOp.PAUSE.code) {
                        throw GattException(TreddyBleProtocol.AttError.INHIBITED.code)
                    } else if (op == TreddyBleProtocol.StopOp.STOP.code) {
                        stopCalled.incrementAndGet()
                    }
                }
            }
            val engine = BleTreadmillEngine(port, store, scope = scope, heartbeatIntervalMs = 60_000L)
            val api = BleTreadmillApi(engine, store)

            // Seed STATE_NOTIFY showing emulate=true, emuSpeed=0, busSpeed=0, running=true, paused=true
            val atRestFrame = TreddyBleProtocol.StateNotifyFrame(
                version = 1,
                mode = TreddyBleProtocol.MODE_EMULATE,
                flags = TreddyBleProtocol.FLAG_RELAY or TreddyBleProtocol.FLAG_TREAD_OK or
                    TreddyBleProtocol.FLAG_RUNNING or TreddyBleProtocol.FLAG_PAUSED,
                stateSeq = 1,
                lastCmdSeqAck = 0,
                motorErr = 0,
                emuSpeedTenths = 0,
                emuInclineHalfPct = 0,
                busSpeedTenths = 0,
                busInclineHalfPct = 0,
                hrBpm = 0,
                curIv = 0,
                ivElapsedSec = 30,
                totalElapsedSec = 30,
                totalDurSec = 600,
                sessElapsedSec = 30,
                distMm = 50_000,
                vertTenthsFt = 0,
                calories = 5,
                progCrc16 = 0,
            )
            port.emitNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, TreddyBleProtocol.encodeStateNotify(atRestFrame))
            // Wait for the engine to apply the frame; a fixed sleep lost this race under load.
            withTimeout(5_000L) { while (!engine.currentProgram().paused) delay(10L) }

            val updatedPgm = CompletableDeferred<ProgramMessage>()
            val ctrl = PauseResumeController(
                scope = scope,
                api = api,
                currentProgram = { ProgramMessage(running = true, paused = false) },
                isBeltCommandingMotion = { false },
                onTripStop = {},
                onClearTimelineForHardStop = {},
                onProgramUpdated = { updatedPgm.complete(it) },
                onStatusUpdated = {},
                onZeroOptimisticSpeed = {},
                onToast = {},
            )

            ctrl.requestPause()
            val settled = withTimeout(2_000L) { updatedPgm.await() }
            assertTrue("Expected settled paused state", settled.paused)
            assertEquals("Must NOT escalate safety-paused at rest to hard stop", 0, stopCalled.get())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun programCrc16Mismatch_fetchesProgJson_andLastRunPending_recordsAndAcks() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_bulk"))
            val ackedRunSeq = CompletableDeferred<Long>()
            lateinit var port: ChaosGattPort
            port = ChaosGattPort(scope) { charId, payload, _ ->
                if (charId == TreddyBleProtocol.CHAR_ID_BULK_STREAM) {
                    val reqId = payload[0].toInt() and 0xFF
                    val kind = payload[1].toInt() and 0xFF
                    val replyJson = when (kind) {
                        TreddyBleProtocol.BulkKind.PROG_JSON.code ->
                            """{"name":"Board Sync","manual":false,"intervals":[{"name":"Run","duration":600,"speed":5.0,"incline":2.0}]}"""
                        TreddyBleProtocol.BulkKind.LAST_RUN_JSON.code ->
                            """{"run_seq":77,"end_reason":"user_stop","program_crc32":1234,"cur_iv":0,"iv_elapsed_s":120,"total_elapsed_s":120,"distance_m":320.0,"vert_tenths_ft":50,"calories_tenths":250,"program_name":"Board Sync","program_completed":false,"is_manual":false}"""
                        else -> "{}"
                    }
                    val chunk = TreddyBleProtocol.BulkNotifyChunk(
                        reqId = reqId,
                        chunkIndex = 0,
                        flags = TreddyBleProtocol.BULK_FLAG_EOF,
                        payload = replyJson.toByteArray(Charsets.UTF_8),
                    )
                    port.emitNotification(TreddyBleProtocol.CHAR_ID_BULK_STREAM, TreddyBleProtocol.encodeBulkNotify(chunk))
                } else if (charId == TreddyBleProtocol.CHAR_ID_CMD_CONTROL) {
                    val op = payload[1].toInt() and 0xFF
                    if (op == TreddyBleProtocol.ControlOp.ACK_RUN.code) {
                        val seq = ((payload[2].toInt() and 0xFF).toLong()) or
                            ((payload[3].toInt() and 0xFF).toLong() shl 8) or
                            ((payload[4].toInt() and 0xFF).toLong() shl 16) or
                            ((payload[5].toInt() and 0xFF).toLong() shl 24)
                        ackedRunSeq.complete(seq)
                    }
                }
            }
            val engine = BleTreadmillEngine(port, store, scope = scope, heartbeatIntervalMs = 60_000L)
            delay(50L) // allow engine notification collector to subscribe

            val state = TreddyBleProtocol.StateNotifyFrame(
                version = 1,
                mode = TreddyBleProtocol.MODE_EMULATE,
                flags = TreddyBleProtocol.FLAG_TREAD_OK or TreddyBleProtocol.FLAG_RUNNING or TreddyBleProtocol.FLAG_LAST_RUN_PENDING,
                stateSeq = 2,
                lastCmdSeqAck = 0,
                motorErr = 0,
                emuSpeedTenths = 50,
                emuInclineHalfPct = 4,
                busSpeedTenths = 50,
                busInclineHalfPct = 4,
                hrBpm = 140,
                curIv = 0,
                ivElapsedSec = 10,
                totalElapsedSec = 10,
                totalDurSec = 600,
                sessElapsedSec = 10,
                distMm = 20_000,
                vertTenthsFt = 10,
                calories = 2,
                progCrc16 = 0x4321,
            )
            port.emitNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, TreddyBleProtocol.encodeStateNotify(state))

            val runSeq = withTimeout(2_000L) { ackedRunSeq.await() }
            assertEquals(77L, runSeq)
            delay(50L)
            assertEquals("Board Sync", engine.currentProgram().program?.name)
            assertEquals(1, store.getHistory().size)
            assertEquals("Board Sync", store.getHistory()[0].program?.name)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun bridgeGattPort_roundTripsWriteReadAndAsyncNotifyOverMockWebServer() = runBlocking {
        val server = MockWebServer()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val serverNotifReady = CompletableDeferred<Unit>()
        server.enqueue(
            MockResponse().withWebSocketUpgrade(object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    webSocket.send(TreddyBleProtocol.encodeBridgeBleState(true).toByteString())
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    webSocket.close(1000, null)
                }

                override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                    val raw = bytes.toByteArray()
                    val msgType = raw[0].toInt() and 0xFF
                    val reqId = (raw[1].toInt() and 0xFF) or ((raw[2].toInt() and 0xFF) shl 8)
                    val charId = raw[3].toInt() and 0xFF
                    when (msgType) {
                        TreddyBleProtocol.BRIDGE_REQ_PING -> {
                            webSocket.send(
                                TreddyBleProtocol.encodeBridgeReply(
                                    TreddyBleProtocol.BRIDGE_RSP_PING, reqId, status = 1,
                                ).toByteString(),
                            )
                        }
                        TreddyBleProtocol.BRIDGE_REQ_WRITE_RSP -> {
                            webSocket.send(
                                TreddyBleProtocol.encodeBridgeReply(
                                    TreddyBleProtocol.BRIDGE_RSP_WRITE_RSP, reqId, status = 0,
                                ).toByteString(),
                            )
                            // Also emit an async notify back
                            webSocket.send(
                                TreddyBleProtocol.encodeBridgeNotify(
                                    TreddyBleProtocol.CHAR_ID_STATE_NOTIFY,
                                    byteArrayOf('T'.code.toByte(), 'S'.code.toByte(), 1, charId.toByte()),
                                ).toByteString(),
                            )
                        }
                        TreddyBleProtocol.BRIDGE_REQ_READ -> {
                            webSocket.send(
                                TreddyBleProtocol.encodeBridgeReply(
                                    TreddyBleProtocol.BRIDGE_RSP_READ, reqId, status = 0,
                                    data = byteArrayOf(0xDE.toByte(), 0xAD.toByte()),
                                ).toByteString(),
                            )
                        }
                    }
                }
            }),
        )
        server.start()
        val client = OkHttpClient()
        try {
            val hostPort = "${server.hostName}:${server.port}"
            val bridge = BridgeGattPort(
                client = client,
                bridgeHostProvider = { hostPort },
                scope = scope,
            )
            val receivedNotif = CompletableDeferred<GattNotification>()
            val collector = launch {
                bridge.notifications.collect { n ->
                    if (!receivedNotif.isCompleted) receivedNotif.complete(n)
                }
            }
            bridge.connect()
            withTimeout(3_000L) {
                while (!bridge.connected.value) delay(20L)
            }
            assertTrue(bridge.connected.value)

            bridge.write(
                charId = TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE,
                payload = TreddyBleProtocol.encodeStopPause(1, TreddyBleProtocol.StopOp.STOP),
                priority = GattPriority.P0_STOP_PAUSE,
            )
            val notif = withTimeout(2_000L) { receivedNotif.await() }
            assertEquals(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, notif.charId)

            val readBytes = bridge.read(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY)
            assertEquals(2, readBytes.size)
            assertEquals(0xDE.toByte(), readBytes[0])

            collector.cancel()
            bridge.disconnect()
            assertFalse(bridge.connected.value)
        } finally {
            client.dispatcher.executorService.shutdown()
            client.connectionPool.evictAll()
            runCatching { server.shutdown() }
            scope.cancel()
        }
    }
}
