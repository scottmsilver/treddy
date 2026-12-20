package com.precor.treadmill.discovery

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothManager
import android.bluetooth.le.BluetoothLeScanner
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.os.SystemClock
import com.precor.treadmill.ble.ScanBudget
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Returns the single runtime permission required for passive BLE scanning on [sdkInt].
 * Android 12+ (API 31+) uses `BLUETOOTH_SCAN` with `neverForLocation` (no location, no pairing).
 * Android 9-11 (API 28-30) uses `ACCESS_FINE_LOCATION`.
 */
fun requiredBleScanPermission(sdkInt: Int = Build.VERSION.SDK_INT): String =
    if (sdkInt >= Build.VERSION_CODES.S) Manifest.permission.BLUETOOTH_SCAN
    else Manifest.permission.ACCESS_FINE_LOCATION

fun hasBleScanPermission(context: Context): Boolean =
    ContextCompat.checkSelfPermission(context, requiredBleScanPermission()) ==
        PackageManager.PERMISSION_GRANTED

/**
 * Passive BLE scanner for Esp32Tap's `"TRDY"` Manufacturer Specific Data beacon.
 *
 * Zero pairing, zero GATT connect, zero `BLUETOOTH_CONNECT` permission.
 * Gracefully no-ops if Bluetooth is off, hardware is absent, or permission is denied.
 */
class BleTreadmillDiscovery(context: Context) {

    companion object {
        private const val TAG = "BleDiscovery"
        private const val MULTI_BEACON_GRACE_MS = 800L
    }

    private val appContext = context.applicationContext

    private val _found = MutableStateFlow<List<DiscoveredTreadmill>>(emptyList())
    val found: StateFlow<List<DiscoveredTreadmill>> = _found

    private val scanLock = Any()
    private var activeScanner: BluetoothLeScanner? = null
    private var activeCallback: ScanCallback? = null

    private fun currentScanner(): BluetoothLeScanner? {
        if (!hasBleScanPermission(appContext)) return null
        val manager = appContext.getSystemService(Context.BLUETOOTH_SERVICE) as? BluetoothManager
            ?: return null
        val adapter = manager.adapter ?: return null
        if (!adapter.isEnabled) return null
        return adapter.bluetoothLeScanner
    }

    private fun buildFilters(): List<ScanFilter> = listOf(
        ScanFilter.Builder()
            .setManufacturerData(BLE_COMPANY_ID, BLE_MAGIC, BLE_MAGIC_MASK)
            .build(),
    )

    private fun buildSettings(): ScanSettings =
        ScanSettings.Builder()
            .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
            .setCallbackType(ScanSettings.CALLBACK_TYPE_ALL_MATCHES)
            .build()

    private fun parseResult(result: ScanResult): DiscoveredTreadmill? {
        val record = result.scanRecord ?: return null
        val mfgData = record.getManufacturerSpecificData(BLE_COMPANY_ID) ?: return null
        // IMPORTANT: Read advertised local name from ScanRecord, never BluetoothDevice.getName()
        // (calling getName on BluetoothDevice throws SecurityException on API 31+ without BLUETOOTH_CONNECT).
        return BleTreadmillBeacon.parse(mfgData, deviceName = record.deviceName)
    }

    @SuppressLint("MissingPermission")
    fun start() {
        val scanner = currentScanner() ?: return
        val callback = object : ScanCallback() {
            override fun onScanResult(callbackType: Int, result: ScanResult) {
                val item = parseResult(result) ?: return
                _found.update { existing -> mergeDiscoveredTreadmills(existing, listOf(item)) }
            }

            override fun onBatchScanResults(results: MutableList<ScanResult>) {
                val parsed = results.mapNotNull(::parseResult)
                if (parsed.isNotEmpty()) {
                    _found.update { existing -> mergeDiscoveredTreadmills(existing, parsed) }
                }
            }

            override fun onScanFailed(errorCode: Int) {
                Log.w(TAG, "Passive BLE scan failed: code=$errorCode")
            }
        }
        synchronized(scanLock) {
            if (activeCallback != null) return
            try {
                ScanBudget.app.note(SystemClock.elapsedRealtime())
                scanner.startScan(buildFilters(), buildSettings(), callback)
                activeScanner = scanner
                activeCallback = callback
            } catch (e: SecurityException) {
                Log.w(TAG, "BLE scan permission unavailable", e)
            } catch (e: Exception) {
                Log.w(TAG, "Unable to start passive BLE scan", e)
            }
        }
    }

    @SuppressLint("MissingPermission")
    fun stop(clearResults: Boolean = true) {
        val (scanner, cb) = synchronized(scanLock) {
            val pair = activeScanner to activeCallback
            activeScanner = null
            activeCallback = null
            pair
        }
        if (cb != null && scanner != null) {
            runCatching { scanner.stopScan(cb) }
        }
        if (clearResults) {
            _found.value = emptyList()
        }
    }

    /**
     * Runs a bounded passive BLE scan (default 5s) for silent DHCP IP recovery.
     * Binder `startScan`/`stopScan` calls run on [Dispatchers.IO], the multi-beacon grace
     * window is capped to remaining [durationMs], and cleanup always runs in `finally`.
     */
    @SuppressLint("MissingPermission")
    suspend fun scanOnce(durationMs: Long = 5_000L): List<DiscoveredTreadmill> {
        if (durationMs <= 0L) return emptyList()
        val scanner = withContext(Dispatchers.IO) { currentScanner() } ?: return emptyList()
        val seenLock = Any()
        var seen = emptyList<DiscoveredTreadmill>()
        val firstHit = CompletableDeferred<Unit>()

        val callback = object : ScanCallback() {
            private fun record(item: DiscoveredTreadmill) {
                synchronized(seenLock) {
                    seen = mergeDiscoveredTreadmills(seen, listOf(item))
                }
                firstHit.complete(Unit)
            }

            override fun onScanResult(callbackType: Int, result: ScanResult) {
                parseResult(result)?.let(::record)
            }

            override fun onBatchScanResults(results: MutableList<ScanResult>) {
                results.mapNotNull(::parseResult).forEach(::record)
            }
        }

        val startNs = System.nanoTime()
        var started = false
        try {
            started = withContext(NonCancellable + Dispatchers.IO) {
                try {
                    ScanBudget.app.note(SystemClock.elapsedRealtime())
                    scanner.startScan(buildFilters(), buildSettings(), callback)
                    true
                } catch (_: SecurityException) {
                    false
                } catch (_: Exception) {
                    false
                }
            }
            if (!started) return emptyList()

            val gotHit = withTimeoutOrNull(durationMs) { firstHit.await() } != null
            if (gotHit) {
                val elapsedMs = ((System.nanoTime() - startNs) / 1_000_000L).coerceAtLeast(0L)
                val remainingMs = (durationMs - elapsedMs).coerceAtLeast(0L)
                val graceMs = minOf(MULTI_BEACON_GRACE_MS, remainingMs)
                // Brief grace window (capped to remaining budget) so a second treadmill
                // advertising nearby is also seen before DHCP recovery decides.
                if (graceMs > 0L) delay(graceMs)
            }
        } finally {
            if (started) {
                withContext(NonCancellable + Dispatchers.IO) {
                    runCatching { scanner.stopScan(callback) }
                }
            }
        }

        return synchronized(seenLock) { seen }
    }
}
