package com.precor.treadmill.data.preferences

import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/** The app has no Wi-Fi link any more: a stored mode it doesn't know must read as BLE Auto. */
class ServerPreferencesTest {
    @get:Rule
    val tempFolder = TemporaryFolder()

    private val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())

    @After
    fun tearDown() = scope.cancel()

    private fun store(): DataStore<Preferences> = PreferenceDataStoreFactory.create(
        scope = scope,
        produceFile = { File(tempFolder.root, "prefs.preferences_pb") },
    )

    private suspend fun storedRaw(dataStore: DataStore<Preferences>, mode: String) {
        dataStore.edit { it[stringPreferencesKey("transport_mode")] = mode }
    }

    @Test
    fun aStoredWifiLegacyModeReadsAsBleAuto() = runBlocking {
        val ds = store()
        storedRaw(ds, "wifi_legacy")
        assertEquals("ble_auto", ServerPreferences(ds).transportMode.first())
    }

    @Test
    fun anUnknownStoredModeReadsAsBleAuto() = runBlocking {
        val ds = store()
        for (raw in listOf("carrier_pigeon", "", "  ", "WIFI_LEGACY")) {
            storedRaw(ds, raw)
            assertEquals("stored '$raw'", "ble_auto", ServerPreferences(ds).transportMode.first())
        }
    }

    @Test
    fun theBluetoothModesReadBackAsStored() = runBlocking {
        val ds = store()
        for (mode in listOf("ble_auto", "ble_direct", "ble_bridge")) {
            storedRaw(ds, mode)
            assertEquals(mode, ServerPreferences(ds).transportMode.first())
        }
    }

    @Test
    fun settingWifiLegacyStoresBleAuto() = runBlocking {
        val prefs = ServerPreferences(store())
        prefs.setTransportMode("ble_bridge")
        prefs.setTransportMode("wifi_legacy")
        assertEquals("ble_auto", prefs.transportMode.first())
    }
}
