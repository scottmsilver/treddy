package com.precor.treadmill.ble

import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.FlightRecorder
import kotlinx.coroutines.CancellationException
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
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/**
 * Auto-selecting [GattPort] that chooses between Direct BLE ([AndroidBleGattPort]) and the
 * Raspberry Pi Wi-Fi-to-BLE Bridge ([BridgeGattPort]) based on [ServerPreferences.transportMode]:
 *
 * - `"ble_auto"` (default): uses Direct BLE when the board is heard well enough to use, else the
 *   bridge. Falls back to the bridge when direct will not connect, and while on the bridge with
 *   the belt idle, listens for the board now and then so a tablet carried to the treadmill moves
 *   to direct. It never changes links while a workout runs or the belt moves.
 * - `"ble_direct"`: forces [AndroidBleGattPort].
 * - `"ble_bridge"`: forces [BridgeGattPort].
 * - `"wifi_legacy"`: stays disconnected (legacy Retrofit + `/ws` path owns the link).
 */
class SmartGattPort(
    private val directPort: GattPort,
    private val bridgePort: GattPort,
    private val transportMode: suspend () -> String,
    private val probeDirect: DirectProbe,
    private val flightRecorder: FlightRecorder? = null,
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
    private val timing: AutoTiming = AutoTiming(),
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
) : GattPort {

    /** How BLE Auto weighs and revisits its choice. */
    data class AutoTiming(
        /** Weaker than this (dBm) and the board is heard but not usable directly. */
        val minDirectRssi: Int = -80,
        /** Direct down this long (never connected, or lost and not back): use the bridge. */
        val directFallbackMs: Long = 12_000L,
        /** On the bridge with the belt idle: listen for the board this often. */
        val recheckMs: Long = 60_000L,
        /** After direct failed, wait this long before trying it again. */
        val recheckAfterFailMs: Long = 10 * 60_000L,
        /** A state report older than this does not count as proof the belt is idle. */
        val stateFreshMs: Long = 3_000L,
        /** No switching for this long after the app sent the board a command (other than keep-alive). */
        val quietAfterCommandMs: Long = 10_000L,
        /**
         * Bridge down and its last keep-alive this long ago: longer than the board's 4s lease, so a
         * belt this tablet was running has been stopped by the board and there is nothing to interrupt.
         */
        val keepAliveLapseMs: Long = 6_000L,
    )

    constructor(
        directPort: AndroidBleGattPort,
        bridgePort: BridgeGattPort,
        prefs: ServerPreferences,
        flightRecorder: FlightRecorder? = null,
    ) : this(
        directPort = directPort,
        bridgePort = bridgePort,
        transportMode = { prefs.transportMode.first() },
        probeDirect = DirectProbe { timeoutMs ->
            if (directPort.isBluetoothReady() && directPort.hasScanPermission()) {
                directPort.scanForTreddyRssi(timeoutMs)
            } else {
                null
            }
        },
        flightRecorder = flightRecorder,
    )

    /** Listens for the board over the air; returns its signal strength (dBm) if heard, else null. */
    fun interface DirectProbe {
        suspend fun probe(timeoutMs: Long): Int?
    }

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

    /** Guards the fields below and every change of active port. */
    private val lock = Any()
    private val activePortRef = AtomicReference<GattPort?>(null)
    private val shouldConnect = AtomicBoolean(false)
    /** Bumped by every connect and disconnect: a chooser from an older one may not touch the link. */
    private var generation = 0L
    /** Bumped by every change of link: a relay from an older one may not speak for the current one. */
    private var activation = 0L
    private var selectJob: Job? = null
    private var relayConnJob: Job? = null
    private var relayNotifyJob: Job? = null

    /** Torture test only: Auto timing to use in place of [timing] while set. */
    @Volatile var autoTimingOverride: AutoTiming? = null
    /** Torture test only: Auto's first choice is the bridge, even with the board in range. */
    @Volatile var startAutoOnBridgeForTest: Boolean = false
    private val t: AutoTiming get() = autoTimingOverride ?: timing

    @Volatile private var lastState: TreddyBleProtocol.StateNotifyFrame? = null
    @Volatile private var lastStateAtMs = 0L
    @Volatile private var lastCommandAtMs: Long? = null
    /**
     * When this tablet last handed the bridge a keep-alive. The board's lease is
     * renewed only by keep-alives, so it can last no longer than this plus the lease.
     */
    @Volatile private var lastBridgeKeepAliveAtMs: Long? = null

    override val transportLabel: String
        get() = activePortRef.get()?.transportLabel ?: MODE_BLE_AUTO

    override fun connect() {
        synchronized(lock) {
            if (!shouldConnect.compareAndSet(false, true)) return
            val gen = ++generation
            selectJob?.cancel()
            selectJob = scope.launch {
                val mode = try {
                    transportMode()
                } catch (e: CancellationException) {
                    throw e
                } catch (_: Throwable) {
                    MODE_BLE_AUTO
                }
                when (mode) {
                    MODE_WIFI_LEGACY -> activatePort(null, gen)
                    MODE_BLE_DIRECT -> activatePort(directPort, gen)
                    MODE_BLE_BRIDGE -> activatePort(bridgePort, gen)
                    else -> runAuto(gen)
                }
            }
        }
    }

    private enum class Activation { DONE, DECLINED, SUPERSEDED }

    /** BLE Auto for as long as this connect stands: choose, then keep the choice honest. */
    private suspend fun runAuto(gen: Long) {
        var current = selectAutoPort(gen) ?: return
        if (activatePort(current, gen) == Activation.SUPERSEDED) return
        // Which interval applies, not its value: a test may change the timing while this runs.
        var afterFail = false
        while (true) {
            if (current === directPort) {
                awaitDirectDown(t.directFallbackMs)
                // Direct may have come back since the wait ended, and been given a command.
                when (activatePort(bridgePort, gen) { !directPort.connected.value }) {
                    Activation.SUPERSEDED -> return
                    Activation.DECLINED -> continue
                    Activation.DONE -> {}
                }
                current = bridgePort
                flightRecorder?.recordBle("smart_fallback", mapOf("from" to "ble_direct", "after_ms" to t.directFallbackMs))
                afterFail = true
            } else {
                delay(if (afterFail) t.recheckAfterFailMs else t.recheckMs)
                if (!safeToSwitch()) continue
                val rssi = probeDirect.probe(AUTO_DIRECT_PROBE_MS)
                if (!usable(rssi)) continue
                // A workout may have started during the listen. Checked under the lock that
                // write() takes, so no command can slip in between the check and the switch.
                when (activatePort(directPort, gen) { safeToSwitch() }) {
                    Activation.SUPERSEDED -> return
                    Activation.DECLINED -> continue
                    Activation.DONE -> {}
                }
                current = directPort
                flightRecorder?.recordBle("smart_switch", mapOf("to" to "ble_direct", "rssi" to rssi))
                afterFail = false
            }
        }
    }

    /** Returns once direct has been down for [ms] without a break: never came up, or lost and not back. */
    private suspend fun awaitDirectDown(ms: Long) {
        while (true) {
            directPort.connected.first { !it }
            withTimeoutOrNull(ms) { directPort.connected.first { it } } ?: return
        }
    }

    private fun usable(rssi: Int?): Boolean = rssi != null && rssi >= t.minDirectRssi

    /**
     * Dropping the bridge is safe only when there is nothing to interrupt: the app has sent no
     * command lately (one may be on its way, its effect not yet reported), and either a fresh
     * report says no workout runs and the belt is still, or the bridge is down and its last
     * keep-alive is older than the board's lease, so the board has stopped any belt this
     * tablet was running.
     */
    private fun safeToSwitch(): Boolean {
        val now = clockMs()
        lastCommandAtMs?.let { if (now - it < t.quietAfterCommandMs) return false }
        val f = lastState
        if (!bridgePort.connected.value) {
            // Reports can stall while keep-alives still renew the lease: only the keep-alives count.
            val keepAlive = lastBridgeKeepAliveAtMs ?: return true
            return now - keepAlive > t.keepAliveLapseMs
        }
        if (f == null || now - lastStateAtMs > t.stateFreshMs) return false
        return idle(f)
    }

    // The board reports -1 for a speed it has not seen.
    private fun idle(f: TreddyBleProtocol.StateNotifyFrame): Boolean =
        f.flags and TreddyBleProtocol.FLAG_RUNNING == 0 && f.emuSpeedTenths <= 0 && f.busSpeedTenths <= 0

    override fun dropLinkForTest() {
        activePortRef.get()?.dropLinkForTest()
    }

    override fun disconnect() {
        synchronized(lock) {
            shouldConnect.set(false)
            generation++
            selectJob?.cancel()
            selectJob = null
            relayConnJob?.cancel()
            relayConnJob = null
            relayNotifyJob?.cancel()
            relayNotifyJob = null
            activation++
            lastState = null
            activePortRef.getAndSet(null)?.disconnect()
            directPort.disconnect()
            bridgePort.disconnect()
            _connected.value = false
            _activeTransport.value = TRANSPORT_IDLE
        }
    }

    override suspend fun write(
        charId: Int,
        payload: ByteArray,
        writeType: GattWriteType,
        priority: GattPriority,
        coalesceKey: String?,
    ) {
        // A command is stamped under the lock a link switch checks it under: either the switch
        // sees it and holds off, or it goes to the link the switch put in place.
        val port = if (coalesceKey == "heartbeat") {
            // Even one handed over while the bridge is down: it may be queued and sent on reconnect.
            activePortRef.get()?.also { if (it === bridgePort) lastBridgeKeepAliveAtMs = clockMs() }
        } else {
            synchronized(lock) { activePortRef.get()?.also { lastCommandAtMs = clockMs() } }
        } ?: throw GattException(GattException.STATUS_DISCONNECTED, "No active BLE transport")
        port.write(charId, payload, writeType, priority, coalesceKey)
    }

    override suspend fun read(charId: Int, priority: GattPriority): ByteArray {
        val port = activePortRef.get()
            ?: throw GattException(GattException.STATUS_DISCONNECTED, "No active BLE transport")
        return port.read(charId, priority)
    }

    /** The first choice, or null if a later connect or disconnect has taken over. */
    private suspend fun selectAutoPort(gen: Long): GattPort? {
        synchronized(lock) {
            if (!shouldConnect.get() || gen != generation) return null
            if (directPort.connected.value) return directPort
            _activeTransport.value = TRANSPORT_PROBING
        }
        val rssi = probeDirect.probe(AUTO_DIRECT_PROBE_MS)
        val chosen = if (usable(rssi) && !startAutoOnBridgeForTest) directPort else bridgePort
        flightRecorder?.recordBle("smart_select", mapOf("chosen" to chosen.transportLabel, "rssi" to rssi))
        return chosen
    }

    /**
     * Makes [port] the link, unless a later connect or disconnect has taken over (SUPERSEDED) or
     * [allowed], asked under the lock, says no (DECLINED).
     */
    private fun activatePort(port: GattPort?, gen: Long, allowed: () -> Boolean = { true }): Activation {
        synchronized(lock) {
            if (!shouldConnect.get() || gen != generation) return Activation.SUPERSEDED
            if (!allowed()) return Activation.DECLINED
            val token = ++activation
            relayConnJob?.cancel()
            relayNotifyJob?.cancel()
            lastState = null
            val prev = activePortRef.getAndSet(port)
            if (prev !== port) {
                prev?.disconnect()
            }
            if (port == null) {
                _activeTransport.value = MODE_WIFI_LEGACY
                _connected.value = false
                return Activation.DONE
            }
            _activeTransport.value = port.transportLabel
            _connected.value = port.connected.value
            // A cancelled relay may still run once more: each one passes on what it hears only
            // under the lock and while its activation is the current one.
            relayConnJob = scope.launch {
                port.connected.collect { up -> synchronized(lock) { if (activation == token) _connected.value = up } }
            }
            relayNotifyJob = scope.launch {
                port.notifications.collect { n ->
                    synchronized(lock) {
                        if (activation != token) return@collect
                        if (n.charId == TreddyBleProtocol.CHAR_ID_STATE_NOTIFY) {
                            TreddyBleProtocol.decodeStateNotify(n.payload)?.let { f ->
                                lastState = f
                                lastStateAtMs = clockMs()
                            }
                        }
                        _notifications.tryEmit(n)
                    }
                }
            }
            port.connect()
            return Activation.DONE
        }
    }
}
