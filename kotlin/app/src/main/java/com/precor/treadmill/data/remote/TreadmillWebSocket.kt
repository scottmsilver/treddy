package com.precor.treadmill.data.remote

import android.util.Log
import com.precor.treadmill.data.remote.models.ServerMessage
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.*
import kotlinx.serialization.json.Json
import okhttp3.*

class TreadmillWebSocket(
    private val client: OkHttpClient,
    private val json: Json,
    private val reconnectDelaysMs: LongArray = BACKOFF_STEPS_MS,
    private val webSocketFactory: (OkHttpClient, Request, WebSocketListener) -> WebSocket =
        { c, req, listener -> c.newWebSocket(req, listener) },
    private val flightRecorder: FlightRecorder? = null,
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    companion object {
        private const val TAG = "TreadmillWS"
        private const val WS_GAP_THRESHOLD_MS = 2_000L
        internal val BACKOFF_STEPS_MS = longArrayOf(2_000L, 4_000L, 8_000L, 15_000L, 30_000L)
    }

    private val _messages = MutableSharedFlow<ServerMessage>(extraBufferCapacity = 64)
    val messages: SharedFlow<ServerMessage> = _messages.asSharedFlow()

    private val _connected = MutableStateFlow(false)
    val connected: StateFlow<Boolean> = _connected.asStateFlow()

    private val stateLock = Any()
    private var webSocket: WebSocket? = null
    private var scope: CoroutineScope? = null
    private var serverUrl: String = ""
    private var shouldReconnect = false
    private var reconnectAttempt = 0
    private var lastFrameAtMs: Long = 0L

    internal fun nextReconnectDelayMs(): Long = synchronized(stateLock) {
        nextReconnectDelayMsLocked()
    }

    private fun nextReconnectDelayMsLocked(): Long {
        val steps = if (reconnectDelaysMs.isNotEmpty()) reconnectDelaysMs else BACKOFF_STEPS_MS
        val idx = minOf(reconnectAttempt, steps.lastIndex)
        reconnectAttempt++
        return steps[idx]
    }

    fun connect(baseUrl: String) {
        val oldWs: WebSocket?
        val oldScope: CoroutineScope?
        synchronized(stateLock) {
            // Skip if already connecting/connected to same URL
            if (baseUrl == serverUrl && shouldReconnect) return
            oldWs = webSocket
            webSocket = null
            oldScope = scope
            serverUrl = baseUrl
            shouldReconnect = true
            reconnectAttempt = 0
            scope = CoroutineScope(Dispatchers.IO + SupervisorJob())
            doConnectLocked()
        }
        oldWs?.close(1000, "Client reconnect")
        oldScope?.cancel()
    }

    fun disconnect() {
        val oldWs: WebSocket?
        val oldScope: CoroutineScope?
        synchronized(stateLock) {
            shouldReconnect = false
            reconnectAttempt = 0
            oldWs = webSocket
            webSocket = null
            oldScope = scope
            scope = null
        }
        oldWs?.close(1000, "Client disconnect")
        oldScope?.cancel()
        _connected.value = false
    }

    private fun doConnectLocked() {
        val wsUrl = serverUrl
            .replace("https://", "wss://")
            .replace("http://", "ws://")
            .trimEnd('/') + "/ws"

        val request = Request.Builder().url(wsUrl).build()
        webSocket = webSocketFactory(client, request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val isCurrent = synchronized(stateLock) {
                    if (this@TreadmillWebSocket.webSocket === webSocket) {
                        reconnectAttempt = 0
                        lastFrameAtMs = clockMs()
                        true
                    } else {
                        false
                    }
                }
                if (!isCurrent) {
                    webSocket.close(1000, "Stale socket")
                    return
                }
                runCatching { Log.d(TAG, "Connected to $wsUrl") }
                flightRecorder?.recordWsLifecycle("ws_open", mapOf("url" to wsUrl))
                _connected.value = true
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                val now = clockMs()
                var gapMs: Long? = null
                val isCurrent = synchronized(stateLock) {
                    if (this@TreadmillWebSocket.webSocket !== webSocket) return@synchronized false
                    val prev = lastFrameAtMs
                    lastFrameAtMs = now
                    if (prev > 0L && (now - prev) > WS_GAP_THRESHOLD_MS) {
                        gapMs = now - prev
                    }
                    true
                }
                if (!isCurrent) return
                gapMs?.let { gap ->
                    flightRecorder?.recordWsLifecycle("ws_gap", mapOf("gap_ms" to gap))
                }
                try {
                    val message = json.decodeFromString(ServerMessage.serializer(), text)
                    _messages.tryEmit(message)
                } catch (e: Exception) {
                    runCatching { Log.w(TAG, "Failed to parse message: ${text.take(200)}", e) }
                }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                val shouldRetry = synchronized(stateLock) {
                    if (this@TreadmillWebSocket.webSocket !== webSocket) return
                    this@TreadmillWebSocket.webSocket = null
                    lastFrameAtMs = 0L
                    shouldReconnect
                }
                runCatching { Log.d(TAG, "Closed: $code $reason") }
                flightRecorder?.recordWsLifecycle("ws_closed", mapOf("code" to code, "reason" to reason))
                _connected.value = false
                if (shouldRetry) scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                val shouldRetry = synchronized(stateLock) {
                    if (this@TreadmillWebSocket.webSocket !== webSocket) return
                    this@TreadmillWebSocket.webSocket = null
                    lastFrameAtMs = 0L
                    shouldReconnect
                }
                runCatching { Log.w(TAG, "WebSocket failure: ${t.message}") }
                flightRecorder?.recordWsLifecycle(
                    "ws_failure",
                    mapOf("err" to (t.message ?: t.javaClass.simpleName), "code" to response?.code),
                )
                _connected.value = false
                if (shouldRetry) scheduleReconnect()
            }
        })
    }

    private fun scheduleReconnect() {
        val activeScope: CoroutineScope
        val delayMs: Long
        synchronized(stateLock) {
            if (!shouldReconnect) return
            activeScope = scope ?: return
            delayMs = nextReconnectDelayMsLocked()
        }
        activeScope.launch {
            delay(delayMs)
            synchronized(stateLock) {
                if (shouldReconnect && scope === activeScope && webSocket == null) {
                    runCatching { Log.d(TAG, "Reconnecting (backoff=${delayMs}ms)...") }
                    doConnectLocked()
                }
            }
        }
    }
}
