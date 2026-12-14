package com.precor.treadmill.di

import com.jakewharton.retrofit2.converter.kotlinx.serialization.asConverterFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.DeviceConnectionActivityTracker
import com.precor.treadmill.data.remote.FlightRecorder
import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.MOTION_LANE
import com.precor.treadmill.data.remote.PauseCommandGate
import com.precor.treadmill.data.remote.REST_BASE_URL
import com.precor.treadmill.data.remote.STOP_LANE
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.TreadmillWebSocket
import com.precor.treadmill.data.remote.WorkoutSessionNotes
import com.precor.treadmill.discovery.BleTreadmillDiscovery
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import okhttp3.Call
import okhttp3.Connection
import okhttp3.ConnectionPool
import okhttp3.Dispatcher
import okhttp3.EventListener
import okhttp3.Handshake
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import org.koin.android.ext.koin.androidContext
import org.koin.core.module.dsl.viewModel
import org.koin.core.qualifier.named
import org.koin.dsl.module
import retrofit2.Retrofit
import java.io.IOException
import java.net.InetSocketAddress
import java.net.Proxy
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/** The one lenient decoder for every server payload (Postel's law); tests decode with it too. */
val AppJson: Json = Json {
    ignoreUnknownKeys = true   // don't crash on new server fields
    isLenient = true           // tolerate unquoted strings, trailing commas
    coerceInputValues = true   // null → default value for non-nullable fields
    explicitNulls = false      // omit nulls in output, tolerate missing fields
}

val appModule = module {

    single { ServerPreferences(androidContext()) }

    single { AppJson }

    single { DeviceConnectionActivityTracker() }

    single { FlightRecorder(androidContext().filesDir) }

    single { PauseCommandGate() }

    single {
        // The treadmill is a personal LAN appliance serving a per-device
        // self-signed cert (generated on the Pi at setup time). There is no CA
        // to anchor to, and the cert SAN won't match an arbitrary IP/host, so
        // we trust the cert unconditionally and skip hostname verification.
        // Mirrors the iOS client (TrustAllDelegate) and the app's
        // cleartext-allowed posture; acceptable for a non-internet-facing box.
        val (sslSocketFactory, trustManager) = trustAllTls()
        val callTimings = ConcurrentHashMap<Call, HttpCallTiming>()
        val flightRecorder: FlightRecorder = get()
        val activityTracker: DeviceConnectionActivityTracker = get()
        OkHttpClient.Builder()
            .sslSocketFactory(sslSocketFactory, trustManager)
            .hostnameVerifier { _, _ -> true }
            .eventListenerFactory { call ->
                val timing = HttpCallTiming()
                callTimings[call] = timing
                FlightRecorderEventListener(timing) {
                    callTimings.remove(call)
                    if (timing.trackedDeviceCall.compareAndSet(true, false)) {
                        activityTracker.onCallEnd()
                    }
                }
            }
            .addInterceptor(DynamicBaseUrlInterceptor(get(), activityTracker, flightRecorder, callTimings))
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(30, TimeUnit.SECONDS)
            .writeTimeout(30, TimeUnit.SECONDS)
            .withinDeviceSocketBudget()
            .build()
    }

    single(named("gemini")) {
        // Standard system-CA TLS client for outbound Google Gemini API & Live WebSocket.
        // Never disables certificate verification and never shares the ESP32 1-socket pool.
        OkHttpClient.Builder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(30, TimeUnit.SECONDS)
            .writeTimeout(30, TimeUnit.SECONDS)
            .pingInterval(20, TimeUnit.SECONDS)
            .build()
    }

    single { GeminiDirectClient(get(named("gemini")), get()) }

    single {
        val json: Json = get()
        Retrofit.Builder()
            .baseUrl(REST_BASE_URL)
            .client(get())
            .addConverterFactory(json.asConverterFactory("application/json".toMediaType()))
            .build()
    }

    single { get<Retrofit>().create(TreadmillApi::class.java) }

    single { TreadmillWebSocket(get(), get(), flightRecorder = get()) }

    single { BleTreadmillDiscovery(androidContext()) }

    single { StopFence() }

    single { ActiveRunTimelineState() }

    single { WorkoutSessionNotes() }

    viewModel { TreadmillViewModel(get(), get(), get(), get(), get(), get(), get(), get(), get(), get(), get()) }
    viewModel {
        VoiceViewModel(
            get(),
            get(named("gemini")),
            get(),
            get(),
            get(),
            timelineState = get(),
            workoutSessionNotes = get(),
            pauseCommandGate = get(),
            flightRecorder = get(),
        )
    }
}

/**
 * Builds an [SSLSocketFactory] + [X509TrustManager] pair that accept any
 * server certificate. The treadmill serves a per-device self-signed cert with
 * no CA to anchor to; see the OkHttpClient provider for the threat-model
 * rationale. Extracted as a named unit so the trust behavior can be
 * unit-tested against a self-signed MockWebServer.
 */
internal fun trustAllTls(): Pair<SSLSocketFactory, X509TrustManager> {
    val trustManager = object : X509TrustManager {
        override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) {}
        override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {}
        override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
    }
    val sslContext = SSLContext.getInstance("TLS")
    sslContext.init(null, arrayOf<TrustManager>(trustManager), SecureRandom())
    return sslContext.socketFactory to trustManager
}

/**
 * Interceptor that replaces the placeholder base URL with the actual server URL
 * from DataStore preferences on each request.
 *
 * Uses a cached @Volatile field updated by a coroutine collector instead of
 * runBlocking on every request, which would block OkHttp dispatcher threads.
 */
private class HttpCallTiming {
    @Volatile var connectStartMs: Long = -1L
    @Volatile var connectMs: Long = -1L
    @Volatile var tlsStartMs: Long = -1L
    @Volatile var tlsMs: Long = -1L
    @Volatile var connReused: Boolean = true
    val trackedDeviceCall = AtomicBoolean(false)
}

private class FlightRecorderEventListener(
    private val timing: HttpCallTiming,
    private val onDone: () -> Unit,
) : EventListener() {
    private fun monoMs(): Long = System.nanoTime() / 1_000_000L

    override fun connectStart(call: Call, inetSocketAddress: InetSocketAddress, proxy: Proxy) {
        timing.connReused = false
        timing.connectStartMs = monoMs()
    }

    override fun secureConnectStart(call: Call) {
        timing.tlsStartMs = monoMs()
    }

    override fun secureConnectEnd(call: Call, handshake: Handshake?) {
        val start = timing.tlsStartMs
        if (start >= 0L) timing.tlsMs = (monoMs() - start).coerceAtLeast(0L)
    }

    override fun connectEnd(call: Call, inetSocketAddress: InetSocketAddress, proxy: Proxy, protocol: Protocol?) {
        val start = timing.connectStartMs
        if (start >= 0L) timing.connectMs = (monoMs() - start).coerceAtLeast(0L)
    }

    override fun connectFailed(
        call: Call,
        inetSocketAddress: InetSocketAddress,
        proxy: Proxy,
        protocol: Protocol?,
        ioe: IOException,
    ) {
        val start = timing.connectStartMs
        if (start >= 0L) timing.connectMs = (monoMs() - start).coerceAtLeast(0L)
    }

    override fun connectionAcquired(call: Call, connection: Connection) {
        if (timing.connectStartMs < 0L) {
            timing.connReused = true
        }
    }

    override fun callEnd(call: Call) = onDone()

    override fun callFailed(call: Call, ioe: IOException) = onDone()
}

private class DynamicBaseUrlInterceptor(
    serverPreferences: ServerPreferences,
    private val activityTracker: DeviceConnectionActivityTracker,
    private val flightRecorder: FlightRecorder? = null,
    private val callTimings: ConcurrentHashMap<Call, HttpCallTiming>? = null,
) : Interceptor {
    @Volatile
    private var cachedUrl: String = runBlocking { serverPreferences.serverUrl.first() }

    init {
        CoroutineScope(SupervisorJob() + Dispatchers.IO).launch {
            serverPreferences.serverUrl.collect { url ->
                cachedUrl = url
            }
        }
    }

    override fun intercept(chain: Interceptor.Chain): Response {
        val original = chain.request()
        val serverUrl = cachedUrl

        if (serverUrl.isBlank()) {
            return chain.proceed(original)
        }

        val originalUrl = original.url.toString()
        val rewrittenUrl = toDevice(originalUrl, serverUrl)
        if (rewrittenUrl == originalUrl) {
            return chain.proceed(original)
        }

        val lane = when {
            originalUrl.startsWith("$STOP_LANE/") -> "STOP"
            originalUrl.startsWith("$MOTION_LANE/") -> "MOTION"
            else -> "REST"
        }
        val path = original.url.encodedPath
        val query = original.url.query
        val method = original.method
        val startMs = System.nanoTime() / 1_000_000L

        val timing = callTimings?.get(chain.call())
        activityTracker.onCallStart()
        val endHandledByEventListener = timing?.trackedDeviceCall?.compareAndSet(false, true) == true
        return try {
            val response = chain.proceed(original.newBuilder().url(rewrittenUrl).build())
            val totalMs = ((System.nanoTime() / 1_000_000L) - startMs).coerceAtLeast(0L)
            val isWarmPing = method == "GET" && path == "/"
            val shouldLog = !isWarmPing || response.code >= 400 || totalMs >= 250L
            if (shouldLog && flightRecorder != null) {
                val finalPath = response.request.url.encodedPath
                val isConfigPath = path == "/api/config" || finalPath == "/api/config"
                val shouldPeekBody = !isConfigPath && (
                    response.code >= 400 ||
                        path == "/api/program/pause" ||
                        path == "/api/program/stop" ||
                        path == "/api/reset"
                    )
                val snippet = if (shouldPeekBody) {
                    runCatching { response.peekBody(384).string().take(384) }.getOrNull()
                } else {
                    null
                }
                flightRecorder.recordHttp(
                    lane = lane,
                    method = method,
                    path = path,
                    query = query,
                    code = response.code,
                    totalMs = totalMs,
                    connReused = timing?.connReused ?: true,
                    connectMs = timing?.connectMs ?: -1L,
                    tlsMs = timing?.tlsMs ?: -1L,
                    errorSnippet = snippet,
                )
            }
            response
        } catch (t: Throwable) {
            val totalMs = ((System.nanoTime() / 1_000_000L) - startMs).coerceAtLeast(0L)
            flightRecorder?.recordHttp(
                lane = lane,
                method = method,
                path = path,
                query = query,
                code = null,
                totalMs = totalMs,
                connReused = timing?.connReused ?: false,
                connectMs = timing?.connectMs ?: -1L,
                tlsMs = timing?.tlsMs ?: -1L,
                errorSnippet = "${t.javaClass.simpleName}: ${t.message}".take(384),
            )
            throw t
        } finally {
            if (!endHandledByEventListener) {
                activityTracker.onCallEnd()
            }
        }
    }
}

/**
 * Rewrites a call that starts at [REST_BASE_URL], the [MOTION_LANE] or the
 * [STOP_LANE] to the device at [serverUrl]. Any other URL is returned unchanged.
 */
internal fun toDevice(url: String, serverUrl: String): String {
    val baseUrl = serverUrl.trimEnd('/')
    for (placeholder in arrayOf(REST_BASE_URL, "$MOTION_LANE/", "$STOP_LANE/")) {
        if (url.startsWith(placeholder)) return "$baseUrl/" + url.removePrefix(placeholder)
    }
    return url
}

/**
 * Connections the app may hold to one treadmill at once, the /ws included:
 * the /ws, the REST lane, and briefly the motion and stop lanes while the
 * lanes ahead of them are busy. At rest it holds two (the /ws and one REST
 * session).
 */
internal const val MAX_CONNECTIONS_PER_DEVICE = 4

/**
 * REST calls in flight to the device at once, and REST sessions kept open
 * between them.
 *
 * ONE, because the ESP32 device runs out of HEAP before sockets (board 1, no
 * PSRAM; bead rjlb): each TLS session held open costs it ~3.7 KB, and a Stop
 * on a new connection needs ~24 KB more to get through its handshake. At two
 * lanes, two apps kept six sessions and left no room for that handshake; at
 * one they keep four. A Stop still never waits behind a slow request: it
 * takes the [STOP_LANE].
 */
internal const val REST_LANES = 1

/**
 * Keeps the client inside [MAX_CONNECTIONS_PER_DEVICE].
 *
 * OkHttp's per-host limit is keyed on a call's ORIGINAL host. Retrofit calls
 * start at [REST_BASE_URL], the [MOTION_LANE] or the [STOP_LANE] and are
 * rewritten to the device by [DynamicBaseUrlInterceptor], while the /ws goes
 * to the device address directly, so the four are counted apart: one REST
 * call in flight, one motion call (speed, incline, reset), one Stop or Pause,
 * and the /ws. The pool keeps one session idle, which every call reuses when
 * it is free; a call that finds it busy opens its own, and the pool closes
 * the spares once they are idle. Harmless against the Pi.
 */
internal fun OkHttpClient.Builder.withinDeviceSocketBudget(): OkHttpClient.Builder =
    dispatcher(Dispatcher().apply { maxRequestsPerHost = 1 })
        .connectionPool(ConnectionPool(REST_LANES, 30, TimeUnit.SECONDS))
