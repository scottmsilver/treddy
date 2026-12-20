package com.precor.treadmill.di

import com.precor.treadmill.ble.AndroidBleGattPort
import com.precor.treadmill.ble.BridgeGattPort
import com.precor.treadmill.fakeboard.FakeBoardGattPort
import com.precor.treadmill.ble.GattPort
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.ble.TreddyBleProtocol
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.OkHttpClient
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.koin.core.qualifier.named
import org.koin.dsl.koinApplication

/**
 * The uiTest build reaches the treadmill only through the fake board: whatever transport mode is
 * saved, neither the Android BLE port nor the Pi bridge's WebSocket port can be had.
 */
class FakeBoardWiringTest {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    @After
    fun tearDown() = scope.cancel()

    @Test
    fun `the uiTest transport module binds no real port and no bridge client`() {
        val koin = koinApplication { modules(gattPortModule) }.koin
        assertNull(koin.getOrNull<AndroidBleGattPort>())
        assertNull(koin.getOrNull<BridgeGattPort>())
        assertNull(koin.getOrNull<OkHttpClient>(named("bleBridgeHttp")))
        assertNotNull(koin.getOrNull<FakeBoardGattPort>())
    }

    @Test
    fun `every BLE mode lands on the fake board`() = runBlocking<Unit> {
        for (mode in listOf(SmartGattPort.MODE_BLE_AUTO, SmartGattPort.MODE_BLE_DIRECT, SmartGattPort.MODE_BLE_BRIDGE, "nonsense")) {
            val fake = FakeBoardGattPort(scope)
            val port: GattPort = fakeBoardTransport(fake, scope) { mode }
            port.connect()
            val up = withTimeoutOrNull(3_000L) { while (!port.connected.value) delay(10) }
            assertNotNull("mode $mode never connected", up)
            assertEquals(mode, FakeBoardGattPort.TRANSPORT_LABEL, port.activeTransportFlow?.value)

            // A command written through the app's port reaches the fake board.
            port.write(TreddyBleProtocol.CHAR_ID_CMD_CONTROL, TreddyBleProtocol.encodeSetSpeed(1, 22))
            val frame = TreddyBleProtocol.decodeStateNotify(fake.read(TreddyBleProtocol.CHAR_ID_STATE_NOTIFY))
            assertEquals(mode, 22, frame?.emuSpeedTenths)
            port.disconnect()
        }
    }

    @Test
    fun `wifi_legacy gets no link at all, never a real one`() = runBlocking<Unit> {
        val fake = FakeBoardGattPort(scope)
        val port = fakeBoardTransport(fake, scope) { SmartGattPort.MODE_WIFI_LEGACY }
        port.connect()
        delay(200)
        assertFalse(port.connected.value)
        assertFalse(fake.connected.value)
        assertTrue(port.activeTransportFlow?.value == SmartGattPort.MODE_WIFI_LEGACY)
    }
}
