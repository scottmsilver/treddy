package com.precor.treadmill.data.remote

import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class TreadmillForegroundLifecycleTest {

    private class FakeWebSocket(private val req: Request) : WebSocket {
        var closedCount = 0
        override fun request(): Request = req
        override fun queueSize(): Long = 0L
        override fun send(text: String): Boolean = true
        override fun send(bytes: ByteString): Boolean = true
        override fun close(code: Int, reason: String?): Boolean {
            closedCount++
            return true
        }
        override fun cancel() {
            closedCount++
        }
    }

    @Test
    fun websocketReconnectBackoff_rampsTo30sCap_andResetsOnDisconnect() {
        val ws = TreadmillWebSocket(
            client = OkHttpClient(),
            json = Json { ignoreUnknownKeys = true },
        )
        assertEquals(2_000L, ws.nextReconnectDelayMs())
        assertEquals(4_000L, ws.nextReconnectDelayMs())
        assertEquals(8_000L, ws.nextReconnectDelayMs())
        assertEquals(15_000L, ws.nextReconnectDelayMs())
        assertEquals(30_000L, ws.nextReconnectDelayMs())
        assertEquals(30_000L, ws.nextReconnectDelayMs())

        ws.disconnect()
        assertEquals("disconnect() must reset reconnect backoff", 2_000L, ws.nextReconnectDelayMs())
    }

    @Test
    fun staleSocketCallbacks_afterDisconnectAndReconnect_doNotCorruptReplacementSocket() {
        val created = mutableListOf<Pair<FakeWebSocket, WebSocketListener>>()
        val ws = TreadmillWebSocket(
            client = OkHttpClient(),
            json = Json { ignoreUnknownKeys = true },
            webSocketFactory = { _, req, listener ->
                FakeWebSocket(req).also { created += it to listener }
            },
        )

        ws.connect("https://192.168.1.194:8000")
        assertEquals(1, created.size)
        val (sockA, listenerA) = created[0]
        val okRespA = Response.Builder()
            .request(sockA.request())
            .protocol(Protocol.HTTP_1_1)
            .code(101)
            .message("Switching Protocols")
            .build()
        listenerA.onOpen(sockA, okRespA)
        assertTrue(ws.connected.value)

        // Simulate Activity onStop -> onStart replacing socket A with socket B
        ws.disconnect()
        assertFalse(ws.connected.value)
        ws.connect("https://192.168.1.194:8000")
        assertEquals(2, created.size)
        val (sockB, listenerB) = created[1]
        val okRespB = Response.Builder()
            .request(sockB.request())
            .protocol(Protocol.HTTP_1_1)
            .code(101)
            .message("Switching Protocols")
            .build()
        listenerB.onOpen(sockB, okRespB)
        assertTrue(ws.connected.value)

        // Late onFailure & onClosed from old socket A must be completely ignored
        listenerA.onFailure(sockA, RuntimeException("stale abort"), null)
        listenerA.onClosed(sockA, 1006, "stale close")
        assertTrue("Stale socket A callbacks must not disconnect healthy socket B", ws.connected.value)
        assertEquals("Stale socket A must not spawn duplicate reconnect sockets", 2, created.size)

        // Subsequent disconnect() must still close socket B cleanly (handle was not nulled by sockA!)
        ws.disconnect()
        assertEquals(1, sockB.closedCount)
    }
}
