package com.precor.treadmill.di

import android.util.Log
import com.precor.treadmill.fakeboard.FakeBoardGattPort
import com.precor.treadmill.ble.GattPort
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.data.preferences.ServerPreferences
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.first
import org.koin.dsl.module

private const val TAG = "FakeBoardGattPort"

/** A fake board in range, heard strongly enough for BLE Auto to choose it. */
private const val FAKE_BOARD_RSSI = -40

/**
 * The uiTest build's link to the treadmill: the fake board, in place of BOTH the direct BLE port
 * and the Pi bridge port, whatever transport mode is saved. The real ports and the bridge's
 * WebSocket client are bound only in the debug and release builds (`src/realBoard`), so this
 * build has no way to construct them. `SmartGattPort` is kept so the app's code that expects it
 * (mode switching, the torture runner) runs unchanged.
 */
val gattPortModule = module {
    single {
        FakeBoardGattPort(
            scope = CoroutineScope(SupervisorJob() + Dispatchers.Default),
            log = { runCatching { Log.i(TAG, it) } },
        )
    }
    single<GattPort> {
        val prefs: ServerPreferences = get()
        fakeBoardTransport(get<FakeBoardGattPort>()) { prefs.transportMode.first() }
    }
}

internal fun fakeBoardTransport(
    fake: GattPort,
    scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
    transportMode: suspend () -> String,
): SmartGattPort = SmartGattPort(
    directPort = fake,
    bridgePort = fake,
    transportMode = transportMode,
    probeDirect = { FAKE_BOARD_RSSI },
    scope = scope,
)
