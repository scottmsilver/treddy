package com.precor.treadmill.di

import com.precor.treadmill.ble.AndroidBleGattPort
import com.precor.treadmill.ble.BridgeGattPort
import com.precor.treadmill.ble.GattPort
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.data.preferences.ServerPreferences
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import org.koin.android.ext.koin.androidContext
import org.koin.core.qualifier.named
import org.koin.dsl.module
import java.util.concurrent.TimeUnit

/**
 * The debug and release builds' link to the treadmill: Direct BLE and the Pi bridge, chosen by
 * [SmartGattPort]. This source set is compiled into debug and release only; the uiTest build
 * binds a fake board instead (`src/uiTest`), so an emulator never reaches a real belt.
 */
val gattPortModule = module {
    single(named("bleBridgeHttp")) {
        OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.SECONDS)
            .writeTimeout(10, TimeUnit.SECONDS)
            .pingInterval(15, TimeUnit.SECONDS)
            .build()
    }

    single { AndroidBleGattPort(androidContext(), bleDiscovery = get(), flightRecorder = get()) }

    single {
        val prefs: ServerPreferences = get()
        val cachedHost = java.util.concurrent.atomic.AtomicReference(ServerPreferences.DEFAULT_BLE_BRIDGE_URL)
        CoroutineScope(SupervisorJob() + Dispatchers.IO).launch {
            prefs.bleBridgeUrl.collect { cachedHost.set(it) }
        }
        BridgeGattPort(
            client = get(named("bleBridgeHttp")),
            bridgeHostProvider = { cachedHost.get() },
            flightRecorder = get(),
        )
    }

    single<GattPort> { SmartGattPort(get<AndroidBleGattPort>(), get<BridgeGattPort>(), get(), flightRecorder = get()) }
}
