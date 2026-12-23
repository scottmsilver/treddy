package com.precor.treadmill.di

import com.precor.treadmill.ble.BleSafetyDiagnosticRunner
import com.precor.treadmill.ble.BleTreadmillApi
import com.precor.treadmill.ble.BleTreadmillEngine
import com.precor.treadmill.ble.GattPort
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.data.local.LocalTreadmillStore
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.ActiveRunTimelineState
import com.precor.treadmill.data.remote.FlightRecorder
import com.precor.treadmill.data.remote.GeminiDirectClient
import com.precor.treadmill.data.remote.PauseCommandGate
import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.WorkoutSessionNotes
import com.precor.treadmill.data.sync.KeystoreKeyBox
import com.precor.treadmill.data.sync.SyncEngine
import com.precor.treadmill.data.sync.networkReturns
import com.precor.treadmill.BuildConfig
import kotlinx.coroutines.CoroutineExceptionHandler
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import com.precor.treadmill.ui.viewmodel.VoiceViewModel
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import org.koin.android.ext.koin.androidContext
import org.koin.core.module.dsl.viewModel
import org.koin.core.qualifier.named
import org.koin.dsl.module
import java.util.concurrent.TimeUnit

/** The one lenient decoder for every stored or board payload (Postel's law); tests decode with it too. */
val AppJson: Json = Json {
    ignoreUnknownKeys = true   // don't crash on new fields
    isLenient = true           // tolerate unquoted strings, trailing commas
    coerceInputValues = true   // null → default value for non-nullable fields
    explicitNulls = false      // omit nulls in output, tolerate missing fields
}

val appModule = module {

    single { ServerPreferences(androidContext()) }

    single { AppJson }

    single { FlightRecorder(androidContext().filesDir) }

    single { PauseCommandGate() }

    single(named("gemini")) {
        // Standard system-CA TLS client for the Gemini API and the Live WebSocket.
        OkHttpClient.Builder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(30, TimeUnit.SECONDS)
            .writeTimeout(30, TimeUnit.SECONDS)
            .pingInterval(20, TimeUnit.SECONDS)
            .build()
    }

    single { GeminiDirectClient(get(named("gemini")), get()) }

    single { LocalTreadmillStore(androidContext().filesDir, get()) }

    // Lives as long as the app. Whatever goes wrong in it, the treadmill carries on.
    single {
        SyncEngine(
            store = get(),
            filesDir = androidContext().filesDir,
            keyBox = KeystoreKeyBox(),
            baseUrl = BuildConfig.SYNC_BASE_URL,
            client = OkHttpClient.Builder()
                .connectTimeout(15, TimeUnit.SECONDS)
                .readTimeout(30, TimeUnit.SECONDS)
                .writeTimeout(30, TimeUnit.SECONDS)
                .build(),
            scope = CoroutineScope(SupervisorJob() + Dispatchers.IO + CoroutineExceptionHandler { _, e ->
                android.util.Log.w("SyncEngine", e.javaClass.simpleName)
            }),
            network = androidContext().networkReturns(),
        )
    }

    // GattPort (and the real BLE and bridge ports behind it) is bound per build type in gattPortModule.

    single { BleTreadmillEngine(port = get(), localStore = get(), flightRecorder = get(), json = get()) }

    single { BleSafetyDiagnosticRunner(engine = get(), port = get(), flightRecorder = get()) }

    // Debug builds' torture test (Debug Console → TORTURE, or adb). Inert until started.
    single {
        val ctx = androidContext()
        val info = runCatching { ctx.packageManager.getPackageInfo(ctx.packageName, 0) }.getOrNull()
        val build = "${info?.versionName ?: "?"} installed ${info?.let { java.time.Instant.ofEpochMilli(it.lastUpdateTime) } ?: "?"}"
        val link = com.precor.treadmill.torture.EngineTortureLink(engine = get(), smart = get<GattPort>() as SmartGattPort, prefs = get(), stopFence = get())
        val writer = com.precor.treadmill.torture.ReportWriter(ctx.filesDir)
        com.precor.treadmill.torture.TortureRunner(
            link = link,
            belt = com.precor.treadmill.torture.BeltGuard(link),
            modes = com.precor.treadmill.torture.ModeRestore(com.precor.treadmill.torture.PrefsModeStore(get())),
            safety = com.precor.treadmill.torture.DiagnosticSafetySuites(get()),
            scope = CoroutineScope(SupervisorJob() + Dispatchers.Default),
            build = build,
            writeReport = writer::write,
        )
    }

    single { BleTreadmillApi(engine = get(), store = get(), timelineState = get()) }

    single<TreadmillApi> { get<BleTreadmillApi>() }

    single { StopFence() }

    single { ActiveRunTimelineState() }

    single { WorkoutSessionNotes() }

    viewModel {
        TreadmillViewModel(
            api = get(),
            prefs = get(),
            geminiDirectClient = get(),
            stopFence = get(),
            timelineState = get(),
            workoutSessionNotes = get(),
            pauseCommandGate = get(),
            flightRecorder = get(),
            personPrefs = get<LocalTreadmillStore>().prefs,
            bleEngine = get(),
        )
    }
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
            personPrefs = get<LocalTreadmillStore>().prefs,
        )
    }
}
