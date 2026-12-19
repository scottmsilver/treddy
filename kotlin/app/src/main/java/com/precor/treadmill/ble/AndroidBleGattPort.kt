package com.precor.treadmill.ble

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGatt
import android.bluetooth.BluetoothGattCallback
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothGattDescriptor
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.os.ParcelUuid
import android.util.Log
import androidx.core.content.ContextCompat
import com.precor.treadmill.data.remote.FlightRecorder
import com.precor.treadmill.discovery.BleTreadmillDiscovery
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/**
 * Direct Android `BluetoothGatt` implementation of [GattPort].
 *
 * Implements all v2 reliability invariants:
 * - Stops any active BLE scan (`BleTreadmillDiscovery` + local scanner) BEFORE `connectGatt(autoConnect=false, TRANSPORT_LE)`
 * - Single-actor serialized GATT operations via [SerializedGattActor] with P0 Stop/Pause preemption
 * - MTU 247 + `CONNECTION_PRIORITY_HIGH` + CCCD subscriptions (`STATE_NOTIFY`, `BULK_STREAM`, `OTA_CTRL`, `0x2A05`)
 * - Android 13+ `onCharacteristicWrite()` pacing even for `WRITE_TYPE_NO_RESPONSE`
 * - Strict teardown: `gatt.disconnect()` -> await `STATE_DISCONNECTED` (500 ms cap) -> `gatt.close()`
 * - Service Changed (`0x2A05`) + `gatt.refresh()` cache hygiene
 * - Capped reconnect backoff (`250 ms -> 500 ms -> 1 s -> 2 s`)
 */
class AndroidBleGattPort(
    private val context: Context,
    private val bleDiscovery: BleTreadmillDiscovery? = null,
    private val flightRecorder: FlightRecorder? = null,
    private val targetDeviceNamePrefix: String = "Treddy",
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
) : GattPort {

    companion object {
        private const val TAG = "AndroidBleGatt"
        private const val DISCONNECT_AWAIT_MS = 500L
        private const val SCAN_TIMEOUT_MS = 3_000L
        private const val SETUP_STEP_TIMEOUT_MS = 2_000L
        private val RECONNECT_BACKOFF_MS = longArrayOf(250L, 500L, 1_000L, 2_000L)
    }

    override val transportLabel: String = "ble_direct"

    private val _connected = MutableStateFlow(false)
    override val connected: StateFlow<Boolean> = _connected.asStateFlow()

    private val _notifications = MutableSharedFlow<GattNotification>(extraBufferCapacity = 128)
    override val notifications: SharedFlow<GattNotification> = _notifications.asSharedFlow()

    private val shouldConnect = AtomicBoolean(false)
    private var connectLoopJob: Job? = null
    private val gattRef = AtomicReference<BluetoothGatt?>(null)
    private val charsById = mutableMapOf<Int, BluetoothGattCharacteristic>()

    // Pending single-flight GATT callbacks
    private val pendingConnect = AtomicReference<CompletableDeferred<Int>?>(null)
    private val pendingDisconnect = AtomicReference<CompletableDeferred<Unit>?>(null)
    private val pendingServices = AtomicReference<CompletableDeferred<Int>?>(null)
    private val pendingMtu = AtomicReference<CompletableDeferred<Pair<Int, Int>>?>(null)
    private val pendingWrite = AtomicReference<CompletableDeferred<Int>?>(null)
    private val pendingRead = AtomicReference<CompletableDeferred<Pair<Int, ByteArray>>?>(null)
    private val pendingDescriptorWrite = AtomicReference<CompletableDeferred<Int>?>(null)

    private val rawOps = object : RawGattOperations {
        @SuppressLint("MissingPermission")
        override suspend fun executeWrite(charId: Int, payload: ByteArray, writeType: GattWriteType) {
            val gatt = gattRef.get()
                ?: throw GattException(GattException.STATUS_DISCONNECTED, "BLE GATT not connected")
            val ch = charsById[charId]
                ?: throw GattException(GattException.STATUS_DISCONNECTED, "Characteristic $charId missing")
            if (!hasConnectPermission()) {
                throw GattException(GattException.STATUS_DISCONNECTED, "BLUETOOTH_CONNECT not granted")
            }

            val androidWriteType = when (writeType) {
                GattWriteType.WITH_RESPONSE -> BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT
                GattWriteType.NO_RESPONSE -> BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE
            }

            val waiter = CompletableDeferred<Int>()
            pendingWrite.set(waiter)
            val startMs = System.nanoTime() / 1_000_000L
            try {
                val started = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    val rc = gatt.writeCharacteristic(ch, payload, androidWriteType)
                    if (rc == 201) { // BluetoothStatusCodes.ERROR_GATT_WRITE_REQUEST_BUSY
                        throw GattException(GattException.STATUS_WRITE_BUSY_201, "GATT write busy (201)")
                    }
                    rc == 0 // BluetoothStatusCodes.SUCCESS
                } else {
                    @Suppress("DEPRECATION")
                    run {
                        ch.writeType = androidWriteType
                        ch.value = payload
                        gatt.writeCharacteristic(ch)
                    }
                }
                if (!started) {
                    throw GattException(GattException.STATUS_WRITE_BUSY_201, "writeCharacteristic returned false")
                }
                val status = waiter.await()
                val elapsedMs = ((System.nanoTime() / 1_000_000L) - startMs).coerceAtLeast(0L)
                if (charId == TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE || status != 0 || elapsedMs > 100L) {
                    flightRecorder?.recordBle(
                        "write",
                        mapOf("ch" to charId, "st" to status, "ms" to elapsedMs, "len" to payload.size),
                    )
                }
                if (status != BluetoothGatt.GATT_SUCCESS) {
                    throw GattException(status, "GATT write failed char=$charId status=0x${status.toString(16)}")
                }
            } finally {
                pendingWrite.compareAndSet(waiter, null)
            }
        }

        @SuppressLint("MissingPermission")
        override suspend fun executeRead(charId: Int): ByteArray {
            val gatt = gattRef.get()
                ?: throw GattException(GattException.STATUS_DISCONNECTED, "BLE GATT not connected")
            val ch = charsById[charId]
                ?: throw GattException(GattException.STATUS_DISCONNECTED, "Characteristic $charId missing")
            if (!hasConnectPermission()) {
                throw GattException(GattException.STATUS_DISCONNECTED, "BLUETOOTH_CONNECT not granted")
            }

            val waiter = CompletableDeferred<Pair<Int, ByteArray>>()
            pendingRead.set(waiter)
            try {
                if (!gatt.readCharacteristic(ch)) {
                    throw GattException(GattException.STATUS_WRITE_BUSY_201, "readCharacteristic returned false")
                }
                val (status, bytes) = waiter.await()
                if (status != BluetoothGatt.GATT_SUCCESS) {
                    throw GattException(status, "GATT read failed char=$charId status=0x${status.toString(16)}")
                }
                return bytes
            } finally {
                pendingRead.compareAndSet(waiter, null)
            }
        }
    }

    private val actor = SerializedGattActor(
        ops = rawOps,
        scope = scope,
        onPreempt = { reason -> flightRecorder?.recordBle("preempt", mapOf("reason" to reason)) },
    )

    fun hasConnectPermission(): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_CONNECT) ==
                PackageManager.PERMISSION_GRANTED
        } else {
            true
        }
    }

    fun hasScanPermission(): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_SCAN) ==
                PackageManager.PERMISSION_GRANTED
        } else {
            ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) ==
                PackageManager.PERMISSION_GRANTED
        }
    }

    fun isBluetoothReady(): Boolean {
        val adapter = bluetoothAdapter() ?: return false
        return adapter.isEnabled && hasConnectPermission()
    }

    /**
     * Quick bounded scan (default `1500 ms`) used by [SmartGattPort] to test whether `"Treddy"` is
     * in direct BLE radio range before deciding between Direct BLE and Pi Bridge.
     */
    @SuppressLint("MissingPermission")
    suspend fun scanForTreddyDevice(timeoutMs: Long = SCAN_TIMEOUT_MS): BluetoothDevice? =
        scanForTreddy(timeoutMs)?.first

    /** Signal strength (dBm) of the board if it is heard within [timeoutMs], else null. */
    suspend fun scanForTreddyRssi(timeoutMs: Long): Int? = scanForTreddy(timeoutMs)?.second

    @SuppressLint("MissingPermission")
    private suspend fun scanForTreddy(timeoutMs: Long): Pair<BluetoothDevice, Int>? {
        val adapter = bluetoothAdapter() ?: return null
        if (!adapter.isEnabled || !hasConnectPermission() || !hasScanPermission()) return null
        val scanner = adapter.bluetoothLeScanner ?: return null

        // Stop any competing discovery scan first
        bleDiscovery?.stop(clearResults = false)

        val found = CompletableDeferred<Pair<BluetoothDevice, Int>?>()
        val callback = object : ScanCallback() {
            override fun onScanResult(callbackType: Int, result: ScanResult) {
                val dev = result.device ?: return
                val name = runCatching { result.scanRecord?.deviceName ?: dev.name }.getOrNull().orEmpty()
                val hasService = result.scanRecord?.serviceUuids?.any {
                    it.uuid == TreddyBleProtocol.SERVICE_UUID
                } == true
                if (hasService || name.startsWith(targetDeviceNamePrefix, ignoreCase = true)) {
                    found.complete(dev to result.rssi)
                }
            }

            override fun onScanFailed(errorCode: Int) {
                flightRecorder?.recordBle("scan_failed", mapOf("code" to errorCode))
                found.complete(null)
            }
        }

        val filters = listOf(
            ScanFilter.Builder().setServiceUuid(ParcelUuid(TreddyBleProtocol.SERVICE_UUID)).build(),
            ScanFilter.Builder().setDeviceName(targetDeviceNamePrefix).build(),
        )
        val settings = ScanSettings.Builder()
            .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
            .build()

        return try {
            scanner.startScan(filters, settings, callback)
            withTimeoutOrNull(timeoutMs) { found.await() }
        } catch (e: CancellationException) {
            throw e
        } catch (t: Throwable) {
            Log.w(TAG, "BLE scan failed", t)
            null
        } finally {
            runCatching { scanner.stopScan(callback) }
        }
    }

    override fun connect() {
        if (!shouldConnect.compareAndSet(false, true)) return
        connectLoopJob?.cancel()
        connectLoopJob = scope.launch {
            var attempt = 0
            while (isActive && shouldConnect.get()) {
                val ok = connectOnce()
                if (ok) {
                    attempt = 0
                    // Wait until disconnected
                    while (isActive && shouldConnect.get() && _connected.value) {
                        delay(250L)
                    }
                }
                if (!shouldConnect.get()) break
                val backoff = RECONNECT_BACKOFF_MS[minOf(attempt, RECONNECT_BACKOFF_MS.lastIndex)]
                attempt++
                flightRecorder?.recordBle("reconnect_wait", mapOf("ms" to backoff, "attempt" to attempt))
                delay(backoff)
            }
        }
    }

    override fun disconnect() {
        shouldConnect.set(false)
        connectLoopJob?.cancel()
        connectLoopJob = null
        actor.cancelAll("client_disconnect")
        scope.launch {
            teardownGatt("client_disconnect", refreshCache = false)
        }
    }

    override suspend fun write(
        charId: Int,
        payload: ByteArray,
        writeType: GattWriteType,
        priority: GattPriority,
        coalesceKey: String?,
    ) {
        actor.enqueueWrite(charId, payload, writeType, priority, coalesceKey)
    }

    override suspend fun read(charId: Int, priority: GattPriority): ByteArray =
        actor.enqueueRead(charId, priority)

    @SuppressLint("MissingPermission")
    private suspend fun connectOnce(): Boolean {
        if (!isBluetoothReady()) {
            flightRecorder?.recordBle("bt_not_ready")
            return false
        }
        val device = scanForTreddyDevice(SCAN_TIMEOUT_MS) ?: return false

        // Ensure all active BLE scans are stopped before connectGatt (GATT 133 mitigation)
        bleDiscovery?.stop(clearResults = false)
        delay(50L)

        val connectWaiter = CompletableDeferred<Int>()
        pendingConnect.set(connectWaiter)

        val callback = createGattCallback()
        flightRecorder?.recordBle("connecting", mapOf("addr" to device.address))
        val gatt = try {
            device.connectGatt(context, false, callback, BluetoothDevice.TRANSPORT_LE)
        } catch (t: Throwable) {
            Log.w(TAG, "connectGatt threw", t)
            flightRecorder?.recordBle("connect_throw", mapOf("err" to (t.message ?: t.javaClass.simpleName)))
            return false
        }
        if (gatt == null) return false
        gattRef.set(gatt)
        return try {
            setUpGatt(gatt, device, connectWaiter)
        } catch (e: CancellationException) {
            // disconnect() cancels this and tears down on its own coroutine, which may have run
            // before this connection was published above. Close it here if nothing else has.
            if (gattRef.compareAndSet(gatt, null)) {
                runCatching { gatt.disconnect() }
                runCatching { gatt.close() }
                flightRecorder?.recordBle("closed", mapOf("reason" to "connect_cancelled", "refreshed" to false))
            }
            throw e
        }
    }

    /** MTU, services, characteristics and subscriptions on a fresh connection. */
    @SuppressLint("MissingPermission")
    private suspend fun setUpGatt(
        gatt: BluetoothGatt,
        device: BluetoothDevice,
        connectWaiter: CompletableDeferred<Int>,
    ): Boolean {
        val connStatus = withTimeoutOrNull(5_000L) { connectWaiter.await() }
        pendingConnect.compareAndSet(connectWaiter, null)
        if (connStatus != BluetoothGatt.GATT_SUCCESS) {
            val needRefresh = connStatus == GattException.STATUS_GATT_ERROR_133
            flightRecorder?.recordBle("connect_fail", mapOf("st" to connStatus, "refresh" to needRefresh))
            teardownGatt("connect_fail_$connStatus", refreshCache = needRefresh)
            return false
        }

        // Request high connection priority and MTU 247
        runCatching { gatt.requestConnectionPriority(BluetoothGatt.CONNECTION_PRIORITY_HIGH) }
        val mtuWaiter = CompletableDeferred<Pair<Int, Int>>()
        pendingMtu.set(mtuWaiter)
        if (gatt.requestMtu(TreddyBleProtocol.PREFERRED_MTU)) {
            val mtuRes = withTimeoutOrNull(SETUP_STEP_TIMEOUT_MS) { mtuWaiter.await() }
            flightRecorder?.recordBle("mtu", mapOf("mtu" to mtuRes?.first, "st" to mtuRes?.second))
        }
        pendingMtu.compareAndSet(mtuWaiter, null)

        // Discover services
        val svcWaiter = CompletableDeferred<Int>()
        pendingServices.set(svcWaiter)
        if (!gatt.discoverServices()) {
            teardownGatt("discover_start_fail", refreshCache = true)
            return false
        }
        val svcStatus = withTimeoutOrNull(SETUP_STEP_TIMEOUT_MS) { svcWaiter.await() }
        pendingServices.compareAndSet(svcWaiter, null)
        if (svcStatus != BluetoothGatt.GATT_SUCCESS) {
            flightRecorder?.recordBle("discover_fail", mapOf("st" to svcStatus))
            teardownGatt("discover_fail_$svcStatus", refreshCache = true)
            return false
        }

        val treddySvc = gatt.getService(TreddyBleProtocol.SERVICE_UUID)
        if (treddySvc == null) {
            flightRecorder?.recordBle("service_missing")
            teardownGatt("service_missing", refreshCache = true)
            return false
        }

        charsById.clear()
        for (id in 1..6) {
            val uuid = TreddyBleProtocol.uuidForCharId(id)
            treddySvc.getCharacteristic(uuid)?.let { charsById[id] = it }
        }
        if (charsById[TreddyBleProtocol.CHAR_ID_CMD_STOP_PAUSE] == null ||
            charsById[TreddyBleProtocol.CHAR_ID_STATE_NOTIFY] == null
        ) {
            flightRecorder?.recordBle("chars_missing", mapOf("found" to charsById.keys.toList()))
            teardownGatt("chars_missing", refreshCache = true)
            return false
        }

        // Subscribe to STATE_NOTIFY, BULK_STREAM, OTA_CTRL, and Service Changed (0x2A05)
        subscribeCharacteristic(gatt, charsById[TreddyBleProtocol.CHAR_ID_STATE_NOTIFY], indicate = false)
        subscribeCharacteristic(gatt, charsById[TreddyBleProtocol.CHAR_ID_BULK_STREAM], indicate = false)
        subscribeCharacteristic(gatt, charsById[TreddyBleProtocol.CHAR_ID_OTA_CTRL], indicate = true)
        gatt.getService(TreddyBleProtocol.GENERIC_ATTRIBUTE_SERVICE_UUID)
            ?.getCharacteristic(TreddyBleProtocol.SERVICE_CHANGED_UUID)
            ?.let { subscribeCharacteristic(gatt, it, indicate = true) }

        _connected.value = true
        flightRecorder?.recordBle("connected", mapOf("addr" to device.address, "chars" to charsById.size))
        return true
    }

    @SuppressLint("MissingPermission")
    private suspend fun subscribeCharacteristic(
        gatt: BluetoothGatt,
        ch: BluetoothGattCharacteristic?,
        indicate: Boolean,
    ) {
        if (ch == null) return
        gatt.setCharacteristicNotification(ch, true)
        val cccd = ch.getDescriptor(TreddyBleProtocol.CCCD_UUID) ?: return
        val value = if (indicate) {
            BluetoothGattDescriptor.ENABLE_INDICATION_VALUE
        } else {
            BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
        }
        val waiter = CompletableDeferred<Int>()
        pendingDescriptorWrite.set(waiter)
        try {
            val started = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                gatt.writeDescriptor(cccd, value) == 0
            } else {
                @Suppress("DEPRECATION")
                run {
                    cccd.value = value
                    gatt.writeDescriptor(cccd)
                }
            }
            if (started) {
                withTimeoutOrNull(SETUP_STEP_TIMEOUT_MS) { waiter.await() }
            }
        } finally {
            pendingDescriptorWrite.compareAndSet(waiter, null)
        }
    }

    @SuppressLint("MissingPermission")
    private suspend fun teardownGatt(reason: String, refreshCache: Boolean) {
        _connected.value = false
        val gatt = gattRef.getAndSet(null) ?: return
        charsById.clear()
        actor.cancelAll(reason)
        if (refreshCache) {
            refreshGattCache(gatt)
        }
        val discWaiter = CompletableDeferred<Unit>()
        pendingDisconnect.set(discWaiter)
        runCatching { gatt.disconnect() }
        try {
            withTimeoutOrNull(DISCONNECT_AWAIT_MS) { discWaiter.await() }
        } finally {
            // Nothing else holds this connection any more: close it even if this wait is cancelled.
            pendingDisconnect.compareAndSet(discWaiter, null)
            runCatching { gatt.close() }
            flightRecorder?.recordBle("closed", mapOf("reason" to reason, "refreshed" to refreshCache))
        }
    }

    /** Post-OTA / Service Changed / GATT-133 Samsung One UI GATT handle cache refresh. */
    private fun refreshGattCache(gatt: BluetoothGatt): Boolean = runCatching {
        val method = gatt.javaClass.getMethod("refresh")
        (method.invoke(gatt) as? Boolean) ?: false
    }.getOrDefault(false)

    private fun bluetoothAdapter(): BluetoothAdapter? {
        val mgr = context.getSystemService(Context.BLUETOOTH_SERVICE) as? BluetoothManager
        return mgr?.adapter
    }

    private fun createGattCallback(): BluetoothGattCallback = object : BluetoothGattCallback() {
        override fun onConnectionStateChange(gatt: BluetoothGatt, status: Int, newState: Int) {
            if (newState == BluetoothProfile.STATE_CONNECTED && status == BluetoothGatt.GATT_SUCCESS) {
                pendingConnect.get()?.complete(status)
            } else if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                pendingConnect.get()?.complete(if (status == 0) GattException.STATUS_DISCONNECTED else status)
                pendingDisconnect.get()?.complete(Unit)
                if (_connected.compareAndSet(true, false)) {
                    flightRecorder?.recordBle("disconnected", mapOf("st" to status))
                    actor.cancelAll("ble_disconnected_status_$status")
                    val needRefresh = status == GattException.STATUS_GATT_ERROR_133
                    scope.launch { teardownGatt("link_drop_$status", refreshCache = needRefresh) }
                }
            }
        }

        override fun onMtuChanged(gatt: BluetoothGatt, mtu: Int, status: Int) {
            pendingMtu.get()?.complete(mtu to status)
        }

        override fun onServicesDiscovered(gatt: BluetoothGatt, status: Int) {
            pendingServices.get()?.complete(status)
        }

        override fun onCharacteristicWrite(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            status: Int,
        ) {
            pendingWrite.get()?.complete(status)
        }

        override fun onCharacteristicRead(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            value: ByteArray,
            status: Int,
        ) {
            pendingRead.get()?.complete(status to value)
        }

        @Deprecated("Deprecated in API 33")
        override fun onCharacteristicRead(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            status: Int,
        ) {
            @Suppress("DEPRECATION")
            val bytes = characteristic.value ?: ByteArray(0)
            pendingRead.get()?.complete(status to bytes)
        }

        override fun onCharacteristicChanged(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            value: ByteArray,
        ) {
            dispatchNotification(gatt, characteristic, value)
        }

        @Deprecated("Deprecated in API 33")
        override fun onCharacteristicChanged(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
        ) {
            @Suppress("DEPRECATION")
            val bytes = characteristic.value ?: return
            dispatchNotification(gatt, characteristic, bytes)
        }

        override fun onDescriptorWrite(
            gatt: BluetoothGatt,
            descriptor: BluetoothGattDescriptor,
            status: Int,
        ) {
            pendingDescriptorWrite.get()?.complete(status)
        }

        override fun onServiceChanged(gatt: BluetoothGatt) {
            flightRecorder?.recordBle("service_changed_cb")
            scope.launch { teardownGatt("service_changed", refreshCache = true) }
        }
    }

    private fun dispatchNotification(
        gatt: BluetoothGatt,
        characteristic: BluetoothGattCharacteristic,
        value: ByteArray,
    ) {
        if (characteristic.uuid == TreddyBleProtocol.SERVICE_CHANGED_UUID) {
            flightRecorder?.recordBle("service_changed_indication")
            scope.launch { teardownGatt("service_changed_0x2a05", refreshCache = true) }
            return
        }
        val charId = TreddyBleProtocol.charIdForUuid(characteristic.uuid) ?: return
        _notifications.tryEmit(GattNotification(charId = charId, payload = value.copyOf()))
    }
}
