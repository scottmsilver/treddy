package com.precor.treadmill.ble

import android.util.Log
import com.precor.treadmill.data.remote.FlightRecorder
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
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger

/**
 * Raspberry Pi Wi-Fi-to-BLE Bridge (`TRDY-BRIDGE v1`) implementation of [GattPort].
 *
 * Connects over an OkHttp binary WebSocket to `ws://<bridgeHost>/treddy-ble-bridge`
 * (default `192.168.1.155:8765`), forwarding GATT writes/reads and receiving async
 * `STATE_NOTIFY` / `BULK_STREAM` notifications and BLE connection-state frames.
 *
 * Pass-through deadman invariant: never synthesizes `HEARTBEAT` frames.
 */
class BridgeGattPort(
    private val client: OkHttpClient,
    private val bridgeHostProvider: () -> String = { DEFAULT_BRIDGE_HOST },
    private val flightRecorder: FlightRecorder? = null,
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
    private val webSocketFactory: (OkHttpClient, Request, WebSocketListener) -> WebSocket =
        { c, req, listener -> c.newWebSocket(req, listener) },
) : GattPort {

    companion object {
        private const val TAG = "BridgeGattPort"
        const val DEFAULT_BRIDGE_HOST = "192.168.1.155:8765"
        const val BRIDGE_PATH = "/treddy-ble-bridge"
        private val BACKOFF_MS = longArrayOf(500L, 1_000L, 2_000L, 5_000L)

        fun buildBridgeWsUrl(rawHost: String): String {
            val trimmed = rawHost.trim().ifEmpty { DEFAULT_BRIDGE_HOST }
            val withScheme = when {
                trimmed.startsWith("ws://") || trimmed.startsWith("wss://") -> trimmed
                trimmed.startsWith("http://") -> "ws://" + trimmed.removePrefix("http://")
                trimmed.startsWith("https://") -> "wss://" + trimmed.removePrefix("https://")
                else -> "ws://$trimmed"
            }.trimEnd('/')
            return if (withScheme.endsWith(BRIDGE_PATH)) withScheme else "$withScheme$BRIDGE_PATH"
        }
    }

    override val transportLabel: String = "ble_bridge"

    private val _connected = MutableStateFlow(false)
    override val connected: StateFlow<Boolean> = _connected.asStateFlow()

    private val _notifications = MutableSharedFlow<GattNotification>(extraBufferCapacity = 128)
    override val notifications: SharedFlow<GattNotification> = _notifications.asSharedFlow()

    private val stateLock = Any()
    private var webSocket: WebSocket? = null
    private var wsOpen = false
    private var bleConnected = false
    private var shouldConnect = false
    private var reconnectAttempt = 0
    private var reconnectJob: Job? = null

    private val nextReqId = AtomicInteger(1)
    private val pendingReplies = ConcurrentHashMap<Int, CompletableDeferred<TreddyBleProtocol.BridgeFrame.Reply>>()

    private val rawOps = object : RawGattOperations {
        override suspend fun executeWrite(charId: Int, payload: ByteArray, writeType: GattWriteType) {
            val ws = synchronized(stateLock) { webSocket }
                ?: throw GattException(GattException.STATUS_DISCONNECTED, "Bridge WebSocket not connected")
            val msgType = when (writeType) {
                GattWriteType.WITH_RESPONSE -> TreddyBleProtocol.BRIDGE_REQ_WRITE_RSP
                GattWriteType.NO_RESPONSE -> TreddyBleProtocol.BRIDGE_REQ_WRITE_NO_RSP
            }
            val reqId = nextReqId.getAndIncrement() and 0xFFFF
            val deferred = CompletableDeferred<TreddyBleProtocol.BridgeFrame.Reply>()
            pendingReplies[reqId] = deferred
            try {
                val frame = TreddyBleProtocol.encodeBridgeRequest(msgType, reqId, charId, payload)
                if (!ws.send(frame.toByteString())) {
                    throw GattException(GattException.STATUS_DISCONNECTED, "Bridge WebSocket send failed")
                }
                val reply = deferred.await()
                if (reply.status != GattException.STATUS_SUCCESS) {
                    throw GattException(
                        reply.status,
                        "Bridge write failed char=$charId status=0x${reply.status.toString(16)}",
                    )
                }
            } finally {
                pendingReplies.remove(reqId, deferred)
            }
        }

        override suspend fun executeRead(charId: Int): ByteArray {
            val ws = synchronized(stateLock) { webSocket }
                ?: throw GattException(GattException.STATUS_DISCONNECTED, "Bridge WebSocket not connected")
            val reqId = nextReqId.getAndIncrement() and 0xFFFF
            val deferred = CompletableDeferred<TreddyBleProtocol.BridgeFrame.Reply>()
            pendingReplies[reqId] = deferred
            try {
                val frame = TreddyBleProtocol.encodeBridgeRequest(
                    TreddyBleProtocol.BRIDGE_REQ_READ,
                    reqId,
                    charId,
                )
                if (!ws.send(frame.toByteString())) {
                    throw GattException(GattException.STATUS_DISCONNECTED, "Bridge WebSocket send failed")
                }
                val reply = deferred.await()
                if (reply.status != GattException.STATUS_SUCCESS) {
                    throw GattException(
                        reply.status,
                        "Bridge read failed char=$charId status=0x${reply.status.toString(16)}",
                    )
                }
                return reply.data
            } finally {
                pendingReplies.remove(reqId, deferred)
            }
        }
    }

    private val actor = SerializedGattActor(
        ops = rawOps,
        scope = scope,
        onPreempt = { reason -> flightRecorder?.recordBle("bridge_preempt", mapOf("reason" to reason)) },
    )

    override fun connect() {
        val oldWs: WebSocket?
        synchronized(stateLock) {
            if (shouldConnect && webSocket != null) return
            shouldConnect = true
            reconnectAttempt = 0
            reconnectJob?.cancel()
            reconnectJob = null
            oldWs = webSocket
            webSocket = null
            openSocketLocked()
        }
        oldWs?.close(1000, "reconnect")
    }

    override fun dropLinkForTest() {
        // An abrupt socket loss, as when Wi-Fi drops: no close handshake. The listener's failure
        // path and the reconnect logic take it from there.
        synchronized(stateLock) { webSocket }?.cancel()
    }

    override fun disconnect() {
        val oldWs: WebSocket?
        synchronized(stateLock) {
            shouldConnect = false
            reconnectAttempt = 0
            reconnectJob?.cancel()
            reconnectJob = null
            oldWs = webSocket
            webSocket = null
            wsOpen = false
            bleConnected = false
        }
        oldWs?.close(1000, "client_disconnect")
        failPendingReplies("client_disconnect")
        actor.cancelAll("client_disconnect")
        _connected.value = false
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

    private fun openSocketLocked() {
        val url = buildBridgeWsUrl(bridgeHostProvider())
        val req = Request.Builder().url(url).build()
        flightRecorder?.recordBle("bridge_connecting", mapOf("url" to url))
        webSocket = webSocketFactory(client, req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val active = synchronized(stateLock) {
                    if (this@BridgeGattPort.webSocket !== webSocket) return@synchronized false
                    wsOpen = true
                    reconnectAttempt = 0
                    true
                }
                if (!active) {
                    webSocket.close(1000, "stale")
                    return
                }
                flightRecorder?.recordBle("bridge_ws_open", mapOf("url" to url))
                // Probe BLE link state via Ping (msg_type=4)
                val pingReqId = nextReqId.getAndIncrement() and 0xFFFF
                val pingFrame = TreddyBleProtocol.encodeBridgeRequest(
                    TreddyBleProtocol.BRIDGE_REQ_PING,
                    pingReqId,
                    0,
                )
                webSocket.send(pingFrame.toByteString())
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                val active = synchronized(stateLock) { this@BridgeGattPort.webSocket === webSocket }
                if (!active) return
                when (val frame = TreddyBleProtocol.decodeBridgeServerFrame(bytes.toByteArray())) {
                    is TreddyBleProtocol.BridgeFrame.Reply -> {
                        if (frame.msgType == TreddyBleProtocol.BRIDGE_RSP_PING) {
                            updateBleConnected(frame.status != 0)
                        }
                        pendingReplies.remove(frame.reqId)?.complete(frame)
                    }
                    is TreddyBleProtocol.BridgeFrame.Notify -> {
                        _notifications.tryEmit(GattNotification(frame.charId, frame.payload))
                    }
                    is TreddyBleProtocol.BridgeFrame.BleState -> {
                        updateBleConnected(frame.connected)
                    }
                    null -> {
                        runCatching { Log.w(TAG, "Ignoring malformed bridge frame (${bytes.size} B)") }
                    }
                }
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                handleSocketDrop(webSocket, "closed_$code")
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                handleSocketDrop(webSocket, t.message ?: t.javaClass.simpleName)
            }
        })
    }

    private fun updateBleConnected(isBleUp: Boolean) {
        val nowConnected = synchronized(stateLock) {
            bleConnected = isBleUp
            wsOpen && bleConnected
        }
        val prev = _connected.value
        _connected.value = nowConnected
        if (prev != nowConnected) {
            flightRecorder?.recordBle("bridge_ble_state", mapOf("connected" to nowConnected))
        }
    }

    private fun handleSocketDrop(sock: WebSocket, reason: String) {
        val retry = synchronized(stateLock) {
            if (this@BridgeGattPort.webSocket !== sock) return
            this@BridgeGattPort.webSocket = null
            wsOpen = false
            bleConnected = false
            shouldConnect
        }
        _connected.value = false
        failPendingReplies(reason)
        actor.cancelAll(reason)
        flightRecorder?.recordBle("bridge_drop", mapOf("reason" to reason))
        if (retry) scheduleReconnect()
    }

    private fun scheduleReconnect() {
        val delayMs: Long
        synchronized(stateLock) {
            if (!shouldConnect) return
            delayMs = BACKOFF_MS[minOf(reconnectAttempt, BACKOFF_MS.lastIndex)]
            reconnectAttempt++
            reconnectJob?.cancel()
            reconnectJob = scope.launch {
                delay(delayMs)
                synchronized(stateLock) {
                    if (shouldConnect && webSocket == null) {
                        openSocketLocked()
                    }
                }
            }
        }
    }

    private fun failPendingReplies(reason: String) {
        val err = GattException(GattException.STATUS_DISCONNECTED, reason)
        val keys = pendingReplies.keys.toList()
        for (k in keys) {
            pendingReplies.remove(k)?.completeExceptionally(err)
        }
    }
}
