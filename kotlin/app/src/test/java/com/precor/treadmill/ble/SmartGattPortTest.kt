package com.precor.treadmill.ble

import com.precor.treadmill.data.remote.FlightRecorder
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeoutOrNull
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Test
import java.util.concurrent.CopyOnWriteArrayList

/** BLE Auto: pick a link the tablet can actually use, and revisit the choice only when it is safe. */
class SmartGattPortTest {

    private class Port(override val transportLabel: String, @Volatile var reachable: Boolean) : GattPort {
        private val _connected = MutableStateFlow(false)
        override val connected: StateFlow<Boolean> = _connected
        val frames = MutableSharedFlow<GattNotification>(extraBufferCapacity = 16)
        override val notifications: SharedFlow<GattNotification> = frames
        override fun connect() { if (reachable) _connected.value = true }
        override fun disconnect() { _connected.value = false }
        @Volatile var drops = 0
        override fun dropLinkForTest() { drops++; _connected.value = false }
        override suspend fun write(charId: Int, payload: ByteArray, writeType: GattWriteType, priority: GattPriority, coalesceKey: String?) {}
        override suspend fun read(charId: Int, priority: GattPriority): ByteArray = ByteArray(0)

        fun sendState(running: Boolean, speedTenths: Int, busSpeedTenths: Int = speedTenths) {
            val flags = TreddyBleProtocol.FLAG_TREAD_OK or (if (running) TreddyBleProtocol.FLAG_RUNNING else 0)
            val frame = TreddyBleProtocol.StateNotifyFrame(
                version = 1, mode = TreddyBleProtocol.MODE_EMULATE, flags = flags, stateSeq = 1,
                lastCmdSeqAck = 0, motorErr = 0, emuSpeedTenths = speedTenths, emuInclineHalfPct = 0,
                busSpeedTenths = busSpeedTenths, busInclineHalfPct = 0, hrBpm = 0, curIv = 0, ivElapsedSec = 0,
                totalElapsedSec = 0, totalDurSec = 0, sessElapsedSec = 0, distMm = 0,
                vertTenthsFt = 0, calories = 0, progCrc16 = 0,
            )
            frames.tryEmit(GattNotification(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY, TreddyBleProtocol.encodeStateNotify(frame)))
        }
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private val lines = CopyOnWriteArrayList<String>()
    private val recorder = FlightRecorder(logDir = null, logSink = { lines += it }, scope = scope)
    private val fast = SmartGattPort.AutoTiming(directFallbackMs = 300L, recheckMs = 100L, recheckAfterFailMs = 100L)

    @After
    fun tearDown() = scope.cancel()

    private fun smart(direct: Port, bridge: Port, rssi: () -> Int?) = SmartGattPort(
        directPort = direct,
        bridgePort = bridge,
        transportMode = { SmartGattPort.MODE_BLE_AUTO },
        probeDirect = { rssi() },
        flightRecorder = recorder,
        scope = scope,
        timing = fast,
    )

    /** Keep-alives every 100 ms while the link is up, as the engine sends them; failures ignored. */
    private fun SmartGattPort.keepAlive() = scope.launch {
        while (true) {
            if (connected.value) runCatching {
                write(TreddyBleProtocol.CHAR_ID_CMD_CONTROL, byteArrayOf(0, 1), GattWriteType.WITH_RESPONSE, GattPriority.P1_MOTION_CONTROL, "heartbeat")
            }
            delay(100L)
        }
    }

    private suspend fun SmartGattPort.awaitTransport(label: String, ms: Long = 3_000L) =
        withTimeoutOrNull(ms) { while (activeTransportFlow.value != label || !connected.value) delay(10L) }

    @Test
    fun aBoardHeardOnlyAtTheEdgeOfRangeIsNotUsedDirectly() = runBlocking {
        val direct = Port("ble_direct", reachable = false)
        val bridge = Port("ble_bridge", reachable = true)
        val port = smart(direct, bridge) { -99 }
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        // The recorder writes on its own queue.
        val logged = withTimeoutOrNull(2_000L) {
            while (lines.none { "smart_select" in it && "\"rssi\":-99" in it }) delay(10L)
        }
        assertNotNull("choice not recorded with its signal strength: $lines", logged)
    }

    @Test
    fun directThatNeverConnectsFallsBackToTheBridge() = runBlocking {
        val direct = Port("ble_direct", reachable = false) // 2026-12-18: GATT 133, over and over
        val bridge = Port("ble_bridge", reachable = true)
        val port = smart(direct, bridge) { -60 }
        port.connect()
        assertNotNull("stuck on a direct link that never connects", port.awaitTransport("ble_bridge"))
    }

    @Test
    fun movesToDirectOnceTheTabletIsBroughtToTheTreadmill() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = smart(direct, bridge) { if (inRange.get()) -60 else null }
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = false, speedTenths = 0, busSpeedTenths = -1) // -1: console speed not seen
        inRange.set(true)
        assertNotNull("never revisited the choice", port.awaitTransport("ble_direct"))
    }

    @Test
    fun neverChangesLinksWhileTheBeltIsMoving() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = smart(direct, bridge) { if (inRange.get()) -60 else null }
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = true, speedTenths = 30)
        inRange.set(true)
        delay(1_000L) // ten rechecks' worth
        assertEquals("ble_bridge", port.activeTransportFlow.value)
        assertFalse(direct.connected.value)
    }

    @Test
    fun aCommandJustSentHoldsTheLinkEvenIfTheBoardStillReportsIdle() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = SmartGattPort(
            directPort = direct, bridgePort = bridge,
            transportMode = { SmartGattPort.MODE_BLE_AUTO },
            probeDirect = { if (inRange.get()) -60 else null },
            flightRecorder = recorder, scope = scope,
            timing = fast.copy(quietAfterCommandMs = 5_000L),
        )
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = false, speedTenths = 0)
        // Start pressed: on its way to the board, which has not reported the change yet.
        port.write(TreddyBleProtocol.CHAR_ID_CMD_CONTROL, byteArrayOf(1, 6), GattWriteType.WITH_RESPONSE, GattPriority.P1_MOTION_CONTROL, null)
        inRange.set(true)
        delay(800L)
        assertEquals("ble_bridge", port.activeTransportFlow.value)
    }

    @Test
    fun aStaleIdleReportIsNotTrusted() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = SmartGattPort(
            directPort = direct, bridgePort = bridge,
            transportMode = { SmartGattPort.MODE_BLE_AUTO },
            probeDirect = { if (inRange.get()) -60 else null },
            flightRecorder = recorder, scope = scope,
            timing = fast.copy(stateFreshMs = 200L),
        )
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = false, speedTenths = 0)
        delay(400L) // the board has gone quiet since
        inRange.set(true)
        delay(600L)
        assertEquals("ble_bridge", port.activeTransportFlow.value)
    }

    @Test
    fun withTheBridgeDownAutoStillLooksForTheBoard() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = false) // Pi off: no state reports at all
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = smart(direct, bridge) { if (inRange.get()) -60 else null }
        port.connect()
        withTimeoutOrNull(1_000L) { while (port.activeTransportFlow.value != "ble_bridge") delay(10L) }
        inRange.set(true)
        assertNotNull(port.awaitTransport("ble_direct"))
    }

    @Test
    fun aDisconnectWhileChoosingLeavesNothingConnected() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val port = SmartGattPort(
            directPort = direct, bridgePort = bridge,
            transportMode = { SmartGattPort.MODE_BLE_AUTO },
            probeDirect = { delay(200L); -60 },
            flightRecorder = recorder, scope = scope, timing = fast,
        )
        port.connect()
        delay(50L) // mid-listen
        port.disconnect()
        delay(400L)
        assertFalse(direct.connected.value)
        assertFalse(bridge.connected.value)
        assertEquals(SmartGattPort.TRANSPORT_IDLE, port.activeTransportFlow.value)
    }

    @Test
    fun aBridgeThatBlinksMidWorkoutIsNotDroppedForDirect() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = smart(direct, bridge) { if (inRange.get()) -60 else null }
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = true, speedTenths = 30)
        port.keepAlive()
        delay(50L)
        // The tablet's link to the Pi blinks. The board's 4s keep-alive lease has not run out,
        // so the belt is still moving and the bridge will be back in a moment.
        bridge.disconnect()
        inRange.set(true)
        delay(800L)
        assertFalse("left a moving belt's link for direct", direct.connected.value)
    }

    @Test
    fun aBridgeGoneLongerThanTheKeepAliveLeaseIsLeftForDirect() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = SmartGattPort(
            directPort = direct, bridgePort = bridge,
            transportMode = { SmartGattPort.MODE_BLE_AUTO },
            probeDirect = { if (inRange.get()) -60 else null },
            flightRecorder = recorder, scope = scope,
            timing = fast.copy(keepAliveLapseMs = 300L),
        )
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = true, speedTenths = 30)
        port.keepAlive()
        delay(50L)
        bridge.disconnect() // and stays down: the board has stopped the belt by now
        inRange.set(true)
        assertNotNull(port.awaitTransport("ble_direct"))
    }

    @Test
    fun quietReportsDoNotMeanTheKeepAlivesStopped() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = SmartGattPort(
            directPort = direct, bridgePort = bridge,
            transportMode = { SmartGattPort.MODE_BLE_AUTO },
            probeDirect = { if (inRange.get()) -60 else null },
            flightRecorder = recorder, scope = scope,
            timing = fast.copy(keepAliveLapseMs = 600L),
        )
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = true, speedTenths = 30)
        port.keepAlive()
        // Reports stall while the bridge stays up: keep-alives still renew the board's lease.
        delay(800L)
        bridge.disconnect() // only now does the lease start to run out
        inRange.set(true)
        delay(300L)
        assertFalse("left a moving belt's link before its keep-alives lapsed", direct.connected.value)
    }

    @Test
    fun aTestLinkDropGoesToTheLinkInUse() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val port = smart(direct, bridge) { -60 }
        port.connect()
        assertNotNull(port.awaitTransport("ble_direct"))
        port.dropLinkForTest()
        assertEquals(1, direct.drops)
        assertEquals(0, bridge.drops)
    }

    @Test
    fun aTestCanStartAutoOnTheBridgeEvenWithTheBoardInRange() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val port = smart(direct, bridge) { -60 }
        port.startAutoOnBridgeForTest = true
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        assertFalse(direct.connected.value)
    }

    @Test
    fun aTestCanShortenAutosTiming() = runBlocking {
        val direct = Port("ble_direct", reachable = true)
        val bridge = Port("ble_bridge", reachable = true)
        val inRange = java.util.concurrent.atomic.AtomicBoolean(false)
        val port = SmartGattPort(
            directPort = direct, bridgePort = bridge,
            transportMode = { SmartGattPort.MODE_BLE_AUTO },
            probeDirect = { if (inRange.get()) -60 else null },
            flightRecorder = recorder, scope = scope,
            timing = fast.copy(recheckMs = 60_000L),
        )
        port.autoTimingOverride = fast.copy(recheckMs = 100L)
        port.connect()
        assertNotNull(port.awaitTransport("ble_bridge"))
        bridge.sendState(running = false, speedTenths = 0)
        inRange.set(true)
        assertNotNull("override not used", port.awaitTransport("ble_direct", ms = 2_000L))
    }
}
