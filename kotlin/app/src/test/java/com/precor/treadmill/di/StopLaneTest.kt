package com.precor.treadmill.di

import com.jakewharton.retrofit2.converter.kotlinx.serialization.asConverterFactory
import com.precor.treadmill.data.remote.MOTION_LANE
import com.precor.treadmill.data.remote.REST_BASE_URL
import com.precor.treadmill.data.remote.STOP_LANE
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.voice.FunctionBridge
import com.precor.treadmill.data.remote.models.ChatRequest
import com.precor.treadmill.data.remote.models.SpeedRequest
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.Call
import okhttp3.EventListener
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import retrofit2.Retrofit
import java.net.InetSocketAddress
import java.net.Proxy
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * The ESP32 device runs out of HEAP before it runs out of sockets: each TLS
 * session the app keeps open holds ~3.7 KB, and two apps at three sessions
 * each leave no room for the ~24 KB handshake a Stop on a new connection
 * needs (bead rjlb). So the app keeps ONE pooled REST lane at rest, and a
 * Stop (or Pause, or a speed/incline change) must still never queue behind a
 * slow request on that lane.
 *
 * Driven through the real [TreadmillApi] annotations, so a motion call that
 * loses its lane fails here.
 */
class StopLaneTest {

    private companion object {
        const val SLOW_MS = 3_000L
        // The REST calls this test holds open at once. More than the old two
        // lanes, so a Stop sharing their queue could not get through.
        const val SLOW_CALLS = 3
    }

    private lateinit var server: MockWebServer
    private var client: OkHttpClient? = null

    @Before
    fun setUp() {
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path) {
                "/api/chat", "/api/speed" ->
                    MockResponse().setBody("{}").setBodyDelay(SLOW_MS, TimeUnit.MILLISECONDS)
                "/api/program/stop", "/api/program/pause" ->
                    MockResponse().setBody(
                        """{"running":false,"paused":false,"completed":false,"current_interval":0,""" +
                            """"interval_elapsed":0,"total_elapsed":0,"total_duration":0}""",
                    )
                else -> MockResponse().setBody("{}")
            }
        }
        server.start()
    }

    @After
    fun tearDown() {
        client?.dispatcher?.executorService?.shutdownNow()
        client?.connectionPool?.evictAll()
        server.shutdown()
    }

    /** As in production: every call starts at a placeholder host and is rewritten to the device. */
    private fun api(connects: AtomicInteger): TreadmillApi {
        val device = server.url("/").toString().trimEnd('/')
        val client = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                // The production rewrite, so a lane it does not map fails here.
                val url = toDevice(chain.request().url.toString(), device)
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
        return Retrofit.Builder()
            .baseUrl(REST_BASE_URL)
            .client(client)
            .addConverterFactory(AppJson.asConverterFactory("application/json".toMediaType()))
            .build()
            .create(TreadmillApi::class.java)
    }

    @Test
    fun stopIsAnsweredWhileSlowRequestsHoldTheRestLane() = runBlocking {
        val connects = AtomicInteger()
        val api = api(connects)
        val slow = (0 until SLOW_CALLS).map { async { runCatching { api.sendChat(ChatRequest("hi")) } } }
        delay(300) // the slow calls are in flight (or queued) on the REST lane
        val t0 = System.nanoTime()
        withTimeout(SLOW_MS - 1_000) { api.stopProgram() }
        val stopMs = (System.nanoTime() - t0) / 1_000_000
        assertTrue("Stop waited ${stopMs} ms behind slow requests", stopMs < 1_000)
        withTimeout(10_000) { api.pauseProgram() }
        slow.awaitAll()
        assertTrue(
            "REST opened ${connects.get()} connections beside the /ws; the budget is " +
                "$MAX_CONNECTIONS_PER_DEVICE with the /ws",
            connects.get() + 1 <= MAX_CONNECTIONS_PER_DEVICE,
        )
    }

    @Test
    fun stopIsAnsweredWhileASlowSpeedChangeIsInFlight() = runBlocking {
        // codex review: speed and incline are motion calls too, so a Stop that
        // shared their lane would wait out a speed change the device was slow
        // to answer (up to the 30 s read timeout).
        val connects = AtomicInteger()
        val api = api(connects)
        val speed = async { runCatching { api.setSpeed(SpeedRequest(3.0)) } }
        delay(300)
        val t0 = System.nanoTime()
        withTimeout(SLOW_MS - 1_000) { api.stopProgram() }
        val stopMs = (System.nanoTime() - t0) / 1_000_000
        assertTrue("Stop waited ${stopMs} ms behind a speed change", stopMs < 1_000)
        withTimeout(SLOW_MS - 1_000) { api.pauseProgram() }
        speed.await()
        assertTrue(
            "the app opened ${connects.get()} REST connections beside the /ws; the budget is " +
                "$MAX_CONNECTIONS_PER_DEVICE with the /ws",
            connects.get() + 1 <= MAX_CONNECTIONS_PER_DEVICE,
        )
    }

    @Test
    fun atRestTheAppKeepsOneRestSessionBesideTheWs() = runBlocking {
        val api = api(AtomicInteger())
        // A lobby-style burst: several reads at once, plus a Stop.
        val burst = (0 until 6).map { async { runCatching { api.getStatus() } } } +
            listOf(async { runCatching { api.stopProgram() } })
        burst.awaitAll()
        // OkHttp trims the pool on its own task; give it a bounded moment.
        val pool = client!!.connectionPool
        val deadline = System.nanoTime() + 2_000_000_000L
        while (pool.idleConnectionCount() > 1 && System.nanoTime() < deadline) delay(20)
        val idle = pool.idleConnectionCount()
        assertTrue(
            "the app keeps $idle REST sessions open at rest; two apps' sessions must leave the " +
                "device heap for a new handshake, so it may keep 1",
            idle <= 1,
        )
    }

    @Test
    fun bothLanesAreRewrittenToTheDeviceAndNothingElseIs() {
        val dev = "https://192.168.1.9:8000/"
        assertEquals("https://192.168.1.9:8000/api/status", toDevice("${REST_BASE_URL}api/status", dev))
        assertEquals("https://192.168.1.9:8000/api/speed", toDevice("$MOTION_LANE/api/speed", dev))
        assertEquals("https://192.168.1.9:8000/api/program/stop", toDevice("$STOP_LANE/api/program/stop", dev))
        assertEquals("https://example.com/x", toDevice("https://example.com/x", dev))
    }

    @Test
    fun theVoiceToolsThatStopOrHoldTheBeltTakeTheMotionLane() {
        for (tool in listOf("stop_treadmill", "pause_program")) {
            assertTrue("$tool must not queue behind a slow request", tool in FunctionBridge.STOP_TOOLS)
        }
    }
}
