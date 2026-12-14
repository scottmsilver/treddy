package com.precor.treadmill.di

import com.jakewharton.retrofit2.converter.kotlinx.serialization.asConverterFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.MOTION_LANE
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
import okhttp3.ConnectionPool
import okhttp3.Dispatcher
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Response
import org.koin.android.ext.koin.androidContext
import org.koin.core.module.dsl.viewModel
import org.koin.core.qualifier.named
import org.koin.dsl.module
import retrofit2.Retrofit
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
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

    single {
        // The treadmill is a personal LAN appliance serving a per-device
        // self-signed cert (generated on the Pi at setup time). There is no CA
        // to anchor to, and the cert SAN won't match an arbitrary IP/host, so
        // we trust the cert unconditionally and skip hostname verification.
        // Mirrors the iOS client (TrustAllDelegate) and the app's
        // cleartext-allowed posture; acceptable for a non-internet-facing box.
        val (sslSocketFactory, trustManager) = trustAllTls()
        OkHttpClient.Builder()
            .sslSocketFactory(sslSocketFactory, trustManager)
            .hostnameVerifier { _, _ -> true }
            .addInterceptor(DynamicBaseUrlInterceptor(get()))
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

    single { TreadmillWebSocket(get(), get()) }

    single { BleTreadmillDiscovery(androidContext()) }

    single { StopFence() }

    single { ActiveRunTimelineState() }

    single { WorkoutSessionNotes() }

    viewModel { TreadmillViewModel(get(), get(), get(), get(), get(), get(), get(), get()) }
    viewModel { VoiceViewModel(get(), get(named("gemini")), get(), get(), get(), timelineState = get(), workoutSessionNotes = get()) }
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
private class DynamicBaseUrlInterceptor(
    serverPreferences: ServerPreferences,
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

        return chain.proceed(original.newBuilder().url(toDevice(original.url.toString(), serverUrl)).build())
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
