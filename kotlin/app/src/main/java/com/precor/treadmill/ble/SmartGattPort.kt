package com.precor.treadmill.ble

import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.FlightRecorder
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/**
 * Auto-selecting [GattPort] that chooses between Direct BLE ([AndroidBleGattPort]) and the
 * Raspberry Pi Wi-Fi-to-BLE Bridge ([BridgeGattPort]) based on [ServerPreferences.transportMode]:
 *
 * - `"ble_auto"` (default): uses Direct BLE when `"Treddy"` is in BLE range & `BLUETOOTH_CONNECT`
 *   is granted, and seamlessly falls back to [BridgeGattPort] when out of range.
 * - `"ble_direct"`: forces [AndroidBleGattPort].
 * - `"ble_bridge"`: forces [BridgeGattPort].
 * - `"wifi_legacy"`: stays disconnected (legacy Retrofit + `/ws` path owns the link).
 */
class SmartGattPort(
    private val directPort: AndroidBleGattPort,
    private val bridgePort: BridgeGattPort,
    private val prefs: ServerPreferences,
    private val flightRecorder: FlightRecorder? = null,
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
) : GattPort {

    companion object {
        const val MODE_BLE_AUTO = "ble_auto"
        const val MODE_BLE_DIRECT = "ble_direct"
        const val MODE_BLE_BRIDGE = "ble_bridge"
        const val MODE_WIFI_LEGACY = "wifi_legacy"
        const val TRANSPORT_PROBING = "ble_probing"
        const val TRANSPORT_IDLE = "idle"
        private const val AUTO_DIRECT_PROBE_MS = 1_500L
    }

    private val _connected = MutableStateFlow(false)
    override val connected: StateFlow<Boolean> = _connected.asStateFlow()

    private val _activeTransport = MutableStateFlow(TRANSPORT_IDLE)
    override val activeTransportFlow: StateFlow<String> = _activeTransport.asStateFlow()

    private val _notifications = MutableSharedFlow<GattNotification>(extraBufferCapacity = 128)
    override val notifications: SharedFlow<GattNotification> = _notifications.asSharedFlow()

    private val activePortRef = AtomicReference<GattPort?>(null)
    private val shouldConnect = AtomicBoolean(false)
    private var selectJob: Job? = null
    private var relayConnJob: Job? = null
    private var relayNotifyJob: Job? = null

    override val transportLabel: String
        get() = activePortRef.get()?.transportLabel ?: MODE_BLE_AUTO

    override fun connect() {
        if (!shouldConnect.compareAndSet(false, true)) return
        selectJob?.cancel()
        selectJob = scope.launch {
            val mode = runCatching { prefs.transportMode.first() }.getOrDefault(MODE_BLE_AUTO)
            val chosen: GattPort? = when (mode) {
                MODE_WIFI_LEGACY -> null
                MODE_BLE_DIRECT -> directPort
                MODE_BLE_BRIDGE -> bridgePort
                else -> selectAutoPort()
            }
            if (!shouldConnect.get()) return@launch
            activatePort(chosen)
        }
    }

    override fun disconnect() {
        shouldConnect.set(false)
        selectJob?.cancel()
        selectJob = null
        relayConnJob?.cancel()
        relayConnJob = null
        relayNotifyJob?.cancel()
        relayNotifyJob = null
        activePortRef.getAndSet(null)?.disconnect()
        directPort.disconnect()
        bridgePort.disconnect()
        _connected.value = false
        _activeTransport.value = TRANSPORT_IDLE
    }

    override suspend fun write(
        charId: Int,
        payload: ByteArray,
        writeType: GattWriteType,
        priority: GattPriority,
        coalesceKey: String?,
    ) {
        val port = activePortRef.get()
            ?: throw GattException(GattException.STATUS_DISCONNECTED, "No active BLE transport")
        port.write(charId, payload, writeType, priority, coalesceKey)
    }

    override suspend fun read(charId: Int, priority: GattPriority): ByteArray {
        val port = activePortRef.get()
            ?: throw GattException(GattException.STATUS_DISCONNECTED, "No active BLE transport")
        return port.read(charId, priority)
    }

    private suspend fun selectAutoPort(): GattPort {
        if (directPort.connected.value) return directPort
        _activeTransport.value = TRANSPORT_PROBING
        if (directPort.isBluetoothReady() && directPort.hasScanPermission()) {
            val found = directPort.scanForTreddyDevice(timeoutMs = AUTO_DIRECT_PROBE_MS)
            if (found != null) {
                flightRecorder?.recordBle("smart_select", mapOf("chosen" to "ble_direct"))
                return directPort
            }
        }
        flightRecorder?.recordBle("smart_select", mapOf("chosen" to "ble_bridge"))
        return bridgePort
    }

    private fun activatePort(port: GattPort?) {
        val prev = activePortRef.getAndSet(port)
        if (prev !== port) {
            prev?.disconnect()
        }
        relayConnJob?.cancel()
        relayNotifyJob?.cancel()
        if (port == null) {
            _activeTransport.value = MODE_WIFI_LEGACY
            _connected.value = false
            return
        }
        _activeTransport.value = port.transportLabel
        relayConnJob = scope.launch {
            port.connected.collect { _connected.value = it }
        }
        relayNotifyJob = scope.launch {
            port.notifications.collect { _notifications.tryEmit(it) }
        }
        port.connect()
    }
}
