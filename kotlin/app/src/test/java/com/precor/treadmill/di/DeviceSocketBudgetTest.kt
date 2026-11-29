package com.precor.treadmill.di

import okhttp3.Call
import okhttp3.Callback
import okhttp3.EventListener
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Interceptor
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.IOException
import java.net.InetSocketAddress
import java.net.Proxy
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * The ESP32 device serves at most 4 TLS sockets and refuses the rest rather
 * than dropping its live /ws (esp32tap net/http.rs). Against Rev E board 1 the
 * app held all 4 (the /ws plus three pooled keep-alives), so every other
 * client hung at accept. The client must stay inside the budget with room to
 * spare, and the /ws, which holds a dispatcher slot for as long as it is open,
 * must not starve REST.
 */
class DeviceSocketBudgetTest {

    private companion object {
        // Retrofit's base URL in AppModule; DynamicBaseUrlInterceptor rewrites it.
        const val PLACEHOLDER = "http://placeholder.invalid/"
    }

    private lateinit var server: MockWebServer
    private var client: OkHttpClient? = null
    private var ws: WebSocket? = null

    @Before
    fun setUp() {
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse =
                if (request.path == "/ws") {
                    MockResponse().withWebSocketUpgrade(object : WebSocketListener() {})
                } else {
                    MockResponse().setBody("{}").setBodyDelay(300, TimeUnit.MILLISECONDS)
                }
        }
        server.start()
    }

    @After
    fun tearDown() {
        // Deterministic, and on every path. A graceful ws.close() only STARTS
        // the close handshake, and server.shutdown() then waits on a server
        // thread still inside it: "Gave up waiting for queue to shut down",
        // 1 run in 5. Cancel the socket and release the client first.
        ws?.cancel()
        client?.dispatcher?.executorService?.shutdown()
        client?.connectionPool?.evictAll()
        server.shutdown()
    }

    @Test
    fun aBurstOfRequestsBesideALiveWebSocketStaysWithinTheDeviceBudget() {
        // Every TCP connect REST makes. The /ws is not seen here (OkHttp builds
        // its WebSocket call without the listener), so it is added below.
        val connects = AtomicInteger()
        // As in production: Retrofit's calls start at the placeholder base URL
        // and an interceptor rewrites them to the device. OkHttp keys its
        // per-host lanes on the ORIGINAL host, so REST and the /ws (which goes
        // to the device address directly) are counted separately. A test that
        // sent everything to one host passed while the app could still open 4.
        val device = server.url("/")
        val client = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                val url = chain.request().url.toString().replace(PLACEHOLDER, device.toString())
                chain.proceed(chain.request().newBuilder().url(url.toHttpUrl()).build())
            })
            .withinDeviceSocketBudget()
            .eventListener(object : EventListener() {
                override fun connectStart(call: Call, inetSocketAddress: InetSocketAddress, proxy: Proxy) {
                    connects.incrementAndGet()
                }
            })
            .build()
        this.client = client

        val opened = CountDownLatch(1)
        ws = client.newWebSocket(
            Request.Builder().url(server.url("/ws")).build(),
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) = opened.countDown()
            },
        )
        assertTrue("the /ws never opened", opened.await(5, TimeUnit.SECONDS))

        val burst = 6
        val done = CountDownLatch(burst)
        repeat(burst) { i ->
            client.newCall(Request.Builder().url("${PLACEHOLDER}api/r$i").build()).enqueue(object : Callback {
                override fun onFailure(call: Call, e: IOException) = done.countDown()
                override fun onResponse(call: Call, response: Response) {
                    // Read to the end, as Retrofit does: OkHttp discards a
                    // connection whose body was abandoned, so closing early
                    // would force a reconnect the app never makes.
                    response.use { it.body?.string() }
                    done.countDown()
                }
            })
        }
        assertTrue("REST calls starved behind the /ws", done.await(10, TimeUnit.SECONDS))

        val requests = (0 until server.requestCount).map { server.takeRequest() }
        assertEquals(burst, requests.count { it.path != "/ws" })
        assertTrue(
            "REST opened ${connects.get()} connections beside the /ws; the device serves 4",
            connects.get() + 1 <= MAX_CONNECTIONS_PER_DEVICE,
        )
    }
}
