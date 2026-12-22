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
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger

class BleSafetyDiagnosticRunnerTest {

    @get:Rule
    val tmpDir = TemporaryFolder()

    /**
     * Stateful fake ESP32 GATT server backed by [SerializedGattActor] so P0 preemption,
     * `STATE_NOTIFY`, `BULK_STREAM(LogJson)`, fail-closed ATT rejects, and fault injection
     * are exercised end-to-end.
     */
    private class FakeTreadmillGattPort(
        private val scope: CoroutineScope,
        private val bulkDelayMs: Long = 0L,
        private val notifyDelayMs: Long = 5L,
        private val injectFailOnControlOp: Int? = null,
        private val injectFailOnIntervalSubOp: Int? = null,
        /** Write flight entries as the real board does ("8#1040:m:em>px:0"), not as words. */
        private val realBoardFlightCodes: Boolean = false,
        /** After Stop/E-stop the belt still reads 0.1 mph this long, as a real belt winds down. */
        private val spinDownMs: Long = 0L,
        /** After an E-stop the motor stops reporting its speed (the board sends -1). */
        private val busSpeedUnknownAfterEstop: Boolean = false,
    ) : GattPort {
        override val transportLabel: String = "fake_ble"

        private val _connected = MutableStateFlow(true)
        override val connected: StateFlow<Boolean> = _connected.asStateFlow()

        private val _notifications = MutableSharedFlow<GattNotification>(extraBufferCapacity = 128)
        override val notifications: SharedFlow<GattNotification> = _notifications.asSharedFlow()

        val writes = CopyOnWriteArrayList<Pair<Int, ByteArray>>()
        val stopOps = CopyOnWriteArrayList<Int>()
        val committedSpeedsTenths = CopyOnWriteArrayList<Int>()
        val flightRing = CopyOnWriteArrayList<String>()

        private val stateSeq = AtomicInteger(1)

        @Volatile var mode: Int = TreddyBleProtocol.MODE_PROXY
        @Volatile var treadOk: Boolean = true
        @Volatile var fault: Boolean = false
        @Volatile var running: Boolean = false
        @Volatile var paused: Boolean = false
        @Volatile var curIv: Int = 0
        @Volatile var totalDurSec: Long = 0L
        @Volatile var emuSpeedTenths: Int = 0
        @Volatile var busSpeedTenths: Int = 0

        private val stagedSpeeds = mutableListOf<Int>()
        private val stagedDurations = mutableListOf<Int>()

        private val actor = SerializedGattActor(
            ops = object : RawGattOperations {
                override suspend fun executeWrite(charId: Int, payload: ByteArray, writeType: GattWriteType) {
                    writes += charId to payload.copyOf()
                    handleWrite(charId, payload)
                }

                override suspend fun executeRead(charId: Int): ByteArray = ByteArray(0)
            },
            scope = scope,
            p0PreemptTimeoutMs = 80L,
            busyRetryDelayMs = 5L,
        )

        fun setConnected(up: Boolean) {
            _connected.value = up
        }

        fun emitCurrentState() {
            val flags = (if (treadOk) TreddyBleProtocol.FLAG_TREAD_OK else 0) or
                (if (mode == TreddyBleProtocol.MODE_EMULATE) TreddyBleProtocol.FLAG_RELAY else 0) or
                (if (fault) TreddyBleProtocol.FLAG_FAULT else 0) or
                (if (running) TreddyBleProtocol.FLAG_RUNNING else 0) or
                (if (paused) TreddyBleProtocol.FLAG_PAUSED else 0)
            val frame = TreddyBleProtocol.StateNotifyFrame(
                version = 1,
                mode = mode,
                flags = flags,
                stateSeq = stateSeq.getAndIncrement(),
                lastCmdSeqAck = 0,
                motorErr = 0,
                emuSpeedTenths = emuSpeedTenths,
                emuInclineHalfPct = 0,
                busSpeedTenths = busSpeedTenths,
                busInclineHalfPct = 0,
                hrBpm = 0,
                curIv = curIv,
                ivElapsedSec = 0,
                totalElapsedSec = 0,
                totalDurSec = totalDurSec,
                sessElapsedSec = 0,
                distMm = 0,
                vertTenthsFt = 0,
                calories = 0,
                progCrc16 = 0,
            )
            _notifications.tryEmit(
                GattNotification(
                    charId = TreddyBleProtocol.CHAR_ID_STATE_NOTIFY,
                    payload = TreddyBleProtocol.encodeStateNotify(frame),
                ),
            )
        }

        private fun flight(words: String) {
            if (!realBoardFlightCodes) { flightRing += words; return }
            val code = when {
                words.startsWith("mode:proxy(") -> "m:em>px:0"
                words == "mode:proxy->emulate" -> "m:eg>em:10"
                words.startsWith("pgm:pause") -> "sp:1:15"
                else -> "dm:1"
            }
            flightRing += "${flightRing.size}#${flightRing.size * 100}:$code"
        }

        /** Speed zero commanded; the belt itself reads zero once it has wound down. */
        private fun beltWindsDown() {
            if (spinDownMs <= 0L) { busSpeedTenths = 0; return }
            busSpeedTenths = 1
            scope.launch { delay(spinDownMs); busSpeedTenths = 0; emitCurrentState() }
        }

        private fun scheduleStateNotify() {
            scope.launch {
                if (notifyDelayMs > 0L) delay(notifyDelayMs)
                emitCurrentState()
            }
        }

        private suspend fun handleWrite(charId: Int, payload: ByteArray) {
            when (charId) {
                TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE -> handleStopPause(payload)
                TreddyBleProtocol.CHAR_ID_CMD_CONTROL -> handleControl(payload)
                TreddyBleProtocol.CHAR_ID_BULK_STREAM -> handleBulk(payload)
            }
        }

        private fun handleStopPause(payload: ByteArray) {
            val op = payload[1].toInt() and 0xFF
            stopOps += op
            when (op) {
                TreddyBleProtocol.StopOp.STOP.code -> {
                    mode = TreddyBleProtocol.MODE_PROXY
                    running = false
                    paused = false
                    emuSpeedTenths = 0
                    beltWindsDown()
                    flight("mode:proxy(stop)")
                    scheduleStateNotify()
                }
                TreddyBleProtocol.StopOp.EMERGENCY_STOP.code -> {
                    mode = TreddyBleProtocol.MODE_PROXY
                    running = false
                    paused = false
                    emuSpeedTenths = 0
                    if (busSpeedUnknownAfterEstop) busSpeedTenths = -1 else beltWindsDown()
                    flight("mode:proxy(estop)")
                    scheduleStateNotify()
                }
                TreddyBleProtocol.StopOp.PAUSE.code -> {
                    if (running) {
                        paused = true
                        emuSpeedTenths = 0
                        busSpeedTenths = 0
                        flight("pgm:pause")
                        scheduleStateNotify()
                    }
                }
                TreddyBleProtocol.StopOp.RESUME.code -> {
                    if (!running || !paused) {
                        throw GattException(TreddyBleProtocol.AttError.NO_PAUSED_PROG.code)
                    }
                    paused = false
                    mode = TreddyBleProtocol.MODE_EMULATE
                    emuSpeedTenths = stagedSpeeds.getOrElse(curIv) { 10 }
                    busSpeedTenths = emuSpeedTenths
                    flight("pgm:resume->emu")
                    scheduleStateNotify()
                }
            }
        }

        private fun handleControl(payload: ByteArray) {
            val op = payload[1].toInt() and 0xFF
            if (injectFailOnControlOp != null && op == injectFailOnControlOp) {
                throw GattException(GattException.STATUS_GATT_ERROR_133, "Injected mid-run GATT 133")
            }
            when (op) {
                TreddyBleProtocol.ControlOp.SET_SPEED.code -> {
                    val buf = ByteBuffer.wrap(payload).order(ByteOrder.LITTLE_ENDIAN)
                    val speedTenths = buf.getShort(2).toInt() and 0xFFFF
                    if (speedTenths > 120) {
                        throw GattException(TreddyBleProtocol.AttError.BAD_FORMAT.code)
                    }
                    if (mode != TreddyBleProtocol.MODE_EMULATE) {
                        throw GattException(TreddyBleProtocol.AttError.REFUSED.code)
                    }
                    emuSpeedTenths = speedTenths
                    busSpeedTenths = speedTenths
                    scheduleStateNotify()
                }
                TreddyBleProtocol.ControlOp.PROG_BEGIN.code -> {
                    stagedSpeeds.clear()
                    stagedDurations.clear()
                }
                TreddyBleProtocol.ControlOp.PROG_CHUNK.code -> {
                    val buf = ByteBuffer.wrap(payload).order(ByteOrder.LITTLE_ENDIAN)
                    val count = payload[3].toInt() and 0xFF
                    var off = 4
                    repeat(count) {
                        val dur = buf.getShort(off).toInt() and 0xFFFF
                        val spd = payload[off + 2].toInt() and 0xFF
                        val nameLen = payload[off + 4].toInt() and 0xFF
                        stagedDurations += dur
                        stagedSpeeds += spd
                        off += 5 + nameLen
                    }
                }
                TreddyBleProtocol.ControlOp.PROG_COMMIT.code -> {
                    val action = payload[2].toInt() and 0xFF
                    committedSpeedsTenths.clear()
                    committedSpeedsTenths.addAll(stagedSpeeds)
                    totalDurSec = stagedDurations.sum().toLong()
                    curIv = 0
                    if (action != TreddyBleProtocol.ProgCommitAction.LOAD.code) {
                        mode = TreddyBleProtocol.MODE_EMULATE
                        running = true
                        paused = false
                        emuSpeedTenths = stagedSpeeds.firstOrNull() ?: 10
                        busSpeedTenths = emuSpeedTenths
                        flight("mode:proxy->emulate")
                    }
                    scheduleStateNotify()
                }
                TreddyBleProtocol.ControlOp.INTERVAL_OP.code -> {
                    val sub = payload[2].toInt() and 0xFF
                    if (injectFailOnIntervalSubOp != null && sub == injectFailOnIntervalSubOp) {
                        throw GattException(GattException.STATUS_GATT_ERROR_133, "Injected mid-run interval fault")
                    }
                    val buf = ByteBuffer.wrap(payload).order(ByteOrder.LITTLE_ENDIAN)
                    val delta = buf.getInt(3)
                    when (sub) {
                        TreddyBleProtocol.IntervalSubOp.SKIP.code -> {
                            curIv = (curIv + 1).coerceAtMost((stagedSpeeds.size - 1).coerceAtLeast(0))
                            emuSpeedTenths = stagedSpeeds.getOrElse(curIv) { emuSpeedTenths }
                            busSpeedTenths = emuSpeedTenths
                            flight("iv:skip->$curIv")
                        }
                        TreddyBleProtocol.IntervalSubOp.PREV.code -> {
                            curIv = (curIv - 1).coerceAtLeast(0)
                            emuSpeedTenths = stagedSpeeds.getOrElse(curIv) { emuSpeedTenths }
                            busSpeedTenths = emuSpeedTenths
                            flight("iv:prev->$curIv")
                        }
                        TreddyBleProtocol.IntervalSubOp.EXTEND.code -> {
                            totalDurSec += delta.toLong()
                            flight("iv:extend+$delta")
                        }
                    }
                    scheduleStateNotify()
                }
            }
        }

        private suspend fun handleBulk(payload: ByteArray) {
            val reqId = payload[0].toInt() and 0xFF
            val kind = payload[1].toInt() and 0xFF
            if (bulkDelayMs > 0L) delay(bulkDelayMs)
            val json = if (kind == TreddyBleProtocol.BulkKind.LOG_JSON.code) {
                val modeName = when (mode) {
                    TreddyBleProtocol.MODE_EMULATE -> "emulate"
                    TreddyBleProtocol.MODE_FAULT -> "fault"
                    else -> "proxy"
                }
                val flightJson = flightRing.joinToString(",") { "\"$it\"" }
                """{"lines":[],"dropped":0,"safety":{"mode":"$modeName","spd_tenths":$emuSpeedTenths,"inc_half":0,"fault":$fault,"inhibited":false,"running":$running,"paused":$paused,"tread_ok":$treadOk,"deadman_expiries":0,"critical_total":0,"event_total":${flightRing.size}},"critical_events":[],"recent_events":[],"flight_dropped":0,"flight":[$flightJson]}"""
            } else {
                "{}"
            }
            val chunk = TreddyBleProtocol.BulkNotifyChunk(
                reqId = reqId,
                chunkIndex = 0,
                flags = TreddyBleProtocol.BULK_FLAG_EOF,
                payload = json.toByteArray(Charsets.UTF_8),
            )
            _notifications.tryEmit(
                GattNotification(
                    charId = TreddyBleProtocol.CHAR_ID_BULK_STREAM,
                    payload = TreddyBleProtocol.encodeBulkNotify(chunk),
                ),
            )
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
    fun noBeltSuite_passesAndLogsFlightRecorderSummary() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_nobelt"))
            val logDir = tmpDir.newFolder("flight_nobelt")
            val flightLines = CopyOnWriteArrayList<String>()
            val recorder = FlightRecorder(
                logDir = logDir,
                logSink = { flightLines += it },
                scope = scope,
            )
            val port = FakeTreadmillGattPort(scope, bulkDelayMs = 25L, notifyDelayMs = 2L)
            val engine = BleTreadmillEngine(port, store, flightRecorder = recorder, scope = scope, heartbeatIntervalMs = 60_000L)
            delay(40L) // allow engine collector to subscribe
            port.emitCurrentState()
            delay(20L)

            val runner = BleSafetyDiagnosticRunner(
                engine = engine,
                port = port,
                flightRecorder = recorder,
                stopBenchmarkIterations = 30,
                stateWaitTimeoutMs = 2_000L,
                stageDwellMs = 0L,
            )

            val result = runner.runNoBeltSuite()
            recorder.flushForTest()

            assertEquals(SafetySuiteStatus.COMPLETED, result.status)
            assertEquals(SafetySuiteKind.NO_BELT, result.suiteKind)
            assertTrue("Expected all checks to pass: ${result.checks}", result.checks.all { it.passed })
            assertNotNull(result.latencySummary)
            assertEquals(30, result.latencySummary!!.sampleCount)
            assertTrue(result.latencySummary!!.p50Ms <= result.latencySummary!!.p95Ms)
            assertTrue(result.latencySummary!!.p95Ms <= result.latencySummary!!.maxMs)
            assertNotNull(result.latencySummary!!.preemptMs)
            assertEquals("false", result.serverSafety["fault"])
            // Verify belt was never started
            assertTrue(port.committedSpeedsTenths.isEmpty())
            assertEquals(0, port.emuSpeedTenths)
            // Verify FlightRecorder logged safety_suite_nobelt
            assertTrue(
                "Expected safety_suite_nobelt in FlightRecorder, got: $flightLines",
                flightLines.any { it.contains("\"safety_suite_nobelt\"") && it.contains("\"ok\":true") },
            )
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun beltSafetySuite_refusesWhenBeltClearNotConfirmed() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_refuse"))
            val port = FakeTreadmillGattPort(scope)
            val engine = BleTreadmillEngine(port, store, scope = scope, heartbeatIntervalMs = 60_000L)
            val runner = BleSafetyDiagnosticRunner(engine = engine, port = port)

            val result = runner.runBeltSafetySuite(confirmedBeltClear = false)

            assertEquals(SafetySuiteStatus.FAILED, result.status)
            assertEquals(SafetySuiteKind.BELT, result.suiteKind)
            // The engine sends its own heartbeat as soon as the port is up, on another thread, so
            // it can land at any moment; only the runner's writes count (precor-9_3x-0v0p).
            val runnerWrites = port.writes.filterNot { (charId, payload) ->
                charId == TreddyBleProtocol.CHAR_ID_CMD_CONTROL &&
                    payload.getOrNull(1)?.toInt() == TreddyBleProtocol.ControlOp.HEARTBEAT.code
            }
            assertTrue("Must perform zero GATT writes when refused, got ${runnerWrites.size}", runnerWrites.isEmpty())
            assertEquals(0, port.emuSpeedTenths)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun beltSafetySuite_passesFull4StageSequenceAndLogsFlightRecorderSummary() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_belt"))
            val logDir = tmpDir.newFolder("flight_belt")
            val flightLines = CopyOnWriteArrayList<String>()
            val recorder = FlightRecorder(
                logDir = logDir,
                logSink = { flightLines += it },
                scope = scope,
            )
            val port = FakeTreadmillGattPort(scope, bulkDelayMs = 20L, notifyDelayMs = 5L)
            val engine = BleTreadmillEngine(port, store, flightRecorder = recorder, scope = scope, heartbeatIntervalMs = 60_000L)
            delay(40L)
            port.emitCurrentState()
            delay(20L)

            val runner = BleSafetyDiagnosticRunner(
                engine = engine,
                port = port,
                flightRecorder = recorder,
                stateWaitTimeoutMs = 2_000L,
                stageDwellMs = 10L,
            )

            val result = runner.runBeltSafetySuite(confirmedBeltClear = true)
            recorder.flushForTest()

            assertEquals("Checks: ${result.checks}", SafetySuiteStatus.COMPLETED, result.status)
            assertEquals(SafetySuiteKind.BELT, result.suiteKind)
            assertTrue("Expected all belt checks to pass: ${result.checks}", result.checks.all { it.passed })
            // Verify 4-stage speeds (1.0 -> 1.4 -> 1.2 -> 1.0 mph) and <= 1.5 mph clamp
            assertEquals(listOf(10, 14, 12, 10), port.committedSpeedsTenths.toList())
            assertTrue(port.committedSpeedsTenths.all { it <= 15 })
            // Verify pause & estop latency metrics captured
            val latency = result.latencySummary
            assertNotNull(latency)
            assertNotNull(latency!!.startToEmulateMs)
            assertNotNull(latency.pauseAttMs)
            assertNotNull(latency.pauseNotifyMs)
            assertNotNull(latency.estopUnderBulkMs)
            assertTrue(latency.pauseNotifyMs!! >= latency.pauseAttMs!!)
            // Verify belt ended at rest and finally sent EMERGENCY_STOP
            assertEquals(0, port.emuSpeedTenths)
            assertEquals(0, port.busSpeedTenths)
            assertTrue(port.stopOps.contains(TreddyBleProtocol.StopOp.EMERGENCY_STOP.code))
            assertTrue(result.flightRingTail.isNotEmpty())
            // Verify FlightRecorder logged safety_suite_belt
            assertTrue(
                "Expected safety_suite_belt in FlightRecorder, got: $flightLines",
                flightLines.any { it.contains("\"safety_suite_belt\"") && it.contains("\"ok\":true") },
            )
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun beltSafetySuite_injectedMidRunFault_alwaysCallsEmergencyStopInFinally() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_fault"))
            val port = FakeTreadmillGattPort(
                scope = scope,
                notifyDelayMs = 5L,
                injectFailOnIntervalSubOp = TreddyBleProtocol.IntervalSubOp.SKIP.code,
            )
            val engine = BleTreadmillEngine(port, store, scope = scope, heartbeatIntervalMs = 60_000L)
            delay(40L)
            port.emitCurrentState()
            delay(20L)

            val runner = BleSafetyDiagnosticRunner(
                engine = engine,
                port = port,
                stateWaitTimeoutMs = 2_000L,
                stageDwellMs = 5L,
            )

            val result = runner.runBeltSafetySuite(confirmedBeltClear = true)

            assertEquals(SafetySuiteStatus.FAILED, result.status)
            // Crucial safety invariant: unconditional finally MUST send EMERGENCY_STOP and bring belt to rest!
            assertTrue(
                "finally block must send EMERGENCY_STOP on mid-run fault",
                port.stopOps.contains(TreddyBleProtocol.StopOp.EMERGENCY_STOP.code),
            )
            assertEquals("emuSpeed must be 0 after finally", 0, port.emuSpeedTenths)
            assertEquals("busSpeed must be 0 after finally", 0, port.busSpeedTenths)
            val finallyCheck = result.checks.firstOrNull { it.id == "finally_estop" }
            assertNotNull("Expected finally_estop check to be recorded", finallyCheck)
            assertTrue("Expected finally_estop to pass: $finallyCheck", finallyCheck!!.passed)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun noBeltSuite_whenDisconnected_failsCleanlyWithoutWrites() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_disc"))
            val port = FakeTreadmillGattPort(scope)
            port.setConnected(false)
            val engine = BleTreadmillEngine(port, store, scope = scope, heartbeatIntervalMs = 60_000L)
            val runner = BleSafetyDiagnosticRunner(engine = engine, port = port)

            val result = runner.runNoBeltSuite()

            assertEquals(SafetySuiteStatus.FAILED, result.status)
            assertFalse(result.checks.all { it.passed })
            assertTrue("Expected no GATT writes when disconnected", port.writes.isEmpty())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun formatConnectionUiStatus_reportsProbingDirectBridgeAndWifiAccurately() {
        val probing = com.precor.treadmill.ui.viewmodel.formatConnectionUiStatus(
            selectedMode = SmartGattPort.MODE_BLE_AUTO,
            resolvedTransport = SmartGattPort.TRANSPORT_PROBING,
            connected = false,
            bridgeUrl = "192.168.1.155:8765",
        )
        assertEquals("Direct BLE", probing.activeTransportLabel)
        assertEquals("Scanning", probing.badgeText)
        assertTrue(probing.isProbing)
        assertFalse(probing.connected)

        val autoDirect = com.precor.treadmill.ui.viewmodel.formatConnectionUiStatus(
            selectedMode = SmartGattPort.MODE_BLE_AUTO,
            resolvedTransport = "ble_direct",
            connected = true,
            bridgeUrl = "192.168.1.155:8765",
        )
        assertEquals("Direct BLE", autoDirect.activeTransportLabel)
        assertEquals("Connected", autoDirect.badgeText)
        assertTrue(autoDirect.connected)

        val autoBridge = com.precor.treadmill.ui.viewmodel.formatConnectionUiStatus(
            selectedMode = SmartGattPort.MODE_BLE_AUTO,
            resolvedTransport = "ble_bridge",
            connected = true,
            bridgeUrl = "192.168.1.155:8765",
        )
        assertEquals("Pi Bridge", autoBridge.activeTransportLabel)
        assertTrue(autoBridge.detailText.contains("192.168.1.155:8765"))
        assertEquals("Connected", autoBridge.badgeText)

        val wifiOffline = com.precor.treadmill.ui.viewmodel.formatConnectionUiStatus(
            selectedMode = SmartGattPort.MODE_WIFI_LEGACY,
            resolvedTransport = "ble_bridge",
            connected = false,
            bridgeUrl = "192.168.1.155:8765",
        )
        assertEquals("Wi-Fi", wifiOffline.activeTransportLabel)
        assertEquals("Offline", wifiOffline.badgeText)
        assertFalse(wifiOffline.connected)
    }

    /** The real board writes compact flight codes and its belt takes seconds to read zero after a stop. */
    @Test
    fun beltSafetySuite_passesAgainstARealBoardsFlightCodesAndWindDown() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_belt_real"))
            val port = FakeTreadmillGattPort(scope, bulkDelayMs = 20L, notifyDelayMs = 5L, realBoardFlightCodes = true, spinDownMs = 3_000L)
            val engine = BleTreadmillEngine(port, store, scope = scope, heartbeatIntervalMs = 60_000L)
            delay(40L)
            port.emitCurrentState()
            delay(20L)
            val runner = BleSafetyDiagnosticRunner(engine = engine, port = port, stateWaitTimeoutMs = 2_000L, stageDwellMs = 10L)

            val result = runner.runBeltSafetySuite(confirmedBeltClear = true)

            assertTrue("Expected all belt checks to pass: ${result.checks}", result.checks.all { it.passed })
            val estop = result.checks.single { it.id == "estop_under_bulk" }
            assertTrue(estop.detail, estop.detail.contains("wind_down_ms="))
        } finally {
            scope.cancel()
        }
    }

    /** An unknown belt speed after an E-stop is not proof the belt stopped. */
    @Test
    fun beltSafetySuite_failsTheEstopCheckWhenTheBeltSpeedIsUnknown() = runBlocking {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = LocalTreadmillStore(tmpDir.newFolder("store_belt_unknown"))
            val port = FakeTreadmillGattPort(scope, bulkDelayMs = 20L, notifyDelayMs = 5L, realBoardFlightCodes = true, busSpeedUnknownAfterEstop = true)
            val engine = BleTreadmillEngine(port, store, scope = scope, heartbeatIntervalMs = 60_000L)
            delay(40L)
            port.emitCurrentState()
            delay(20L)
            val runner = BleSafetyDiagnosticRunner(engine = engine, port = port, stateWaitTimeoutMs = 1_000L, stageDwellMs = 10L, windDownTimeoutMs = 1_500L)

            val result = runner.runBeltSafetySuite(confirmedBeltClear = true)

            val estop = result.checks.single { it.id == "estop_under_bulk" }
            assertFalse(estop.detail, estop.passed)
        } finally {
            scope.cancel()
        }
    }
}
