package com.precor.treadmill.data.preferences

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import com.precor.treadmill.WakeWordSensitivity
import com.precor.treadmill.ui.screens.running.TrailThicknessPreset
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.map

private val Context.dataStore: DataStore<Preferences> by preferencesDataStore(name = "server_prefs")

class ServerPreferences internal constructor(
    private val dataStore: DataStore<Preferences>,
) {
    constructor(context: Context) : this(context.dataStore)

    companion object {
        private val KEY_SERVER_URL = stringPreferencesKey("server_url")
        private val KEY_SMARTASS_MODE = booleanPreferencesKey("smartass_mode")
        private val KEY_VOICE_INPUT_ENABLED = booleanPreferencesKey("voice_input_enabled")
        private val KEY_WAKE_WORD_SENSITIVITY = stringPreferencesKey("wake_word_sensitivity")
        private val KEY_HANDS_FREE_WORKOUT_COMMANDS =
            booleanPreferencesKey("hands_free_workout_commands_v2")
        private val KEY_MICROPHONE_PERMISSION_REQUESTED =
            booleanPreferencesKey("microphone_permission_requested")
        private val KEY_BACKGROUND = stringPreferencesKey("background_image")
        private val KEY_TRAIL_THICKNESS = stringPreferencesKey("trail_thickness_v2")
        private val KEY_GEMINI_API_KEY = stringPreferencesKey("gemini_api_key")
        private val KEY_GEMINI_LIVE_MODEL = stringPreferencesKey("gemini_live_model")
        private val KEY_GEMINI_CHAT_MODEL = stringPreferencesKey("gemini_chat_model")
        private val KEY_TRANSPORT_MODE = stringPreferencesKey("transport_mode")
        private val KEY_TORTURE_SAVED_MODE = stringPreferencesKey("torture_saved_mode")
        private val KEY_BLE_BRIDGE_URL = stringPreferencesKey("ble_bridge_url")

        const val DEFAULT_TRANSPORT_MODE = "ble_auto"
        const val DEFAULT_BLE_BRIDGE_URL = "192.168.1.155:8765"
    }

    val serverUrl: Flow<String> = dataStore.data.map { prefs ->
        prefs[KEY_SERVER_URL] ?: ""
    }

    val smartassMode: Flow<Boolean> = dataStore.data.map { prefs ->
        prefs[KEY_SMARTASS_MODE] ?: false
    }

    val voiceInputEnabled: Flow<Boolean> = dataStore.data.map { prefs ->
        prefs[KEY_VOICE_INPUT_ENABLED] ?: true
    }

    val wakeWordSensitivity: Flow<String> = dataStore.data.map { prefs ->
        WakeWordSensitivity.fromKey(prefs[KEY_WAKE_WORD_SENSITIVITY]).key
    }

    /** Wake-word-free direct commands strictly while a workout/belt is moving (off by default). */
    val handsFreeWorkoutCommands: Flow<Boolean> = dataStore.data.map { prefs ->
        prefs[KEY_HANDS_FREE_WORKOUT_COMMANDS] ?: false
    }

    val microphonePermissionRequested: Flow<Boolean> = dataStore.data.map { prefs ->
        prefs[KEY_MICROPHONE_PERMISSION_REQUESTED] ?: false
    }

    /** Running-screen background photo key (see Backgrounds registry). */
    val backgroundImage: Flow<String> = dataStore.data.map { prefs ->
        prefs[KEY_BACKGROUND] ?: "ridge"
    }

    /** Center switchback trail thickness preset key (see [TrailThicknessPreset]). */
    val trailThickness: Flow<String> = dataStore.data.map { prefs ->
        TrailThicknessPreset.fromKey(prefs[KEY_TRAIL_THICKNESS]).key
    }

    /** Optional local Gemini API key for direct Android-to-Gemini calls (Esp32Tap offboard). Never logged. */
    val geminiApiKey: Flow<String> = dataStore.data.map { prefs ->
        prefs[KEY_GEMINI_API_KEY] ?: ""
    }

    /** Optional local override for the Gemini Live model ID (blank = server config / default). */
    val geminiLiveModel: Flow<String> = dataStore.data.map { prefs ->
        prefs[KEY_GEMINI_LIVE_MODEL] ?: ""
    }

    /** Optional local override for the Gemini chat/coach model ID (blank = server config / default). */
    val geminiChatModel: Flow<String> = dataStore.data.map { prefs ->
        prefs[KEY_GEMINI_CHAT_MODEL] ?: ""
    }

    /** Active transport mode: `ble_auto` (default), `ble_direct`, `ble_bridge`, or `wifi_legacy`. */
    val transportMode: Flow<String> = dataStore.data.map { prefs ->
        prefs[KEY_TRANSPORT_MODE] ?: DEFAULT_TRANSPORT_MODE
    }

    /** Raspberry Pi Wi-Fi-to-BLE bridge host:port (default `192.168.1.155:8765`). */
    val bleBridgeUrl: Flow<String> = dataStore.data.map { prefs ->
        prefs[KEY_BLE_BRIDGE_URL] ?: DEFAULT_BLE_BRIDGE_URL
    }

    suspend fun setBackgroundImage(key: String) {
        dataStore.edit { prefs ->
            prefs[KEY_BACKGROUND] = key
        }
    }

    suspend fun setTrailThickness(key: String) {
        val normalized = TrailThicknessPreset.fromKey(key).key
        dataStore.edit { prefs ->
            prefs[KEY_TRAIL_THICKNESS] = normalized
        }
    }

    suspend fun setServerUrl(url: String) {
        dataStore.edit { prefs ->
            prefs[KEY_SERVER_URL] = url
        }
    }

    suspend fun setSmartassMode(enabled: Boolean) {
        dataStore.edit { prefs ->
            prefs[KEY_SMARTASS_MODE] = enabled
        }
    }

    suspend fun setVoiceInputEnabled(enabled: Boolean) {
        dataStore.edit { prefs ->
            prefs[KEY_VOICE_INPUT_ENABLED] = enabled
        }
    }

    suspend fun setWakeWordSensitivity(sensitivity: String) {
        val normalized = WakeWordSensitivity.fromKey(sensitivity).key
        dataStore.edit { prefs ->
            prefs[KEY_WAKE_WORD_SENSITIVITY] = normalized
        }
    }

    suspend fun setHandsFreeWorkoutCommands(enabled: Boolean) {
        dataStore.edit { prefs ->
            prefs[KEY_HANDS_FREE_WORKOUT_COMMANDS] = enabled
        }
    }

    suspend fun setMicrophonePermissionRequested(requested: Boolean) {
        dataStore.edit { prefs ->
            prefs[KEY_MICROPHONE_PERMISSION_REQUESTED] = requested
        }
    }

    suspend fun setGeminiApiKey(key: String) {
        val trimmed = key.trim()
        if (trimmed.isNotEmpty() && !isValidApiKeyFormat(trimmed)) {
            throw IllegalArgumentException("API key contains invalid characters")
        }
        dataStore.edit { prefs ->
            if (trimmed.isEmpty()) prefs.remove(KEY_GEMINI_API_KEY)
            else prefs[KEY_GEMINI_API_KEY] = trimmed
        }
    }

    suspend fun setGeminiLiveModel(model: String) {
        val trimmed = model.trim()
        dataStore.edit { prefs ->
            if (trimmed.isEmpty()) prefs.remove(KEY_GEMINI_LIVE_MODEL)
            else prefs[KEY_GEMINI_LIVE_MODEL] = trimmed
        }
    }

    suspend fun setGeminiChatModel(model: String) {
        val trimmed = model.trim()
        dataStore.edit { prefs ->
            if (trimmed.isEmpty()) prefs.remove(KEY_GEMINI_CHAT_MODEL)
            else prefs[KEY_GEMINI_CHAT_MODEL] = trimmed
        }
    }

    /** The owner's transport mode while a torture test runs; null when none is running. */
    val tortureSavedMode: Flow<String?> = dataStore.data.map { prefs -> prefs[KEY_TORTURE_SAVED_MODE] }

    suspend fun setTortureSavedMode(mode: String?) {
        dataStore.edit { prefs ->
            if (mode == null) prefs.remove(KEY_TORTURE_SAVED_MODE) else prefs[KEY_TORTURE_SAVED_MODE] = mode
        }
    }

    suspend fun setTransportMode(mode: String) {
        val normalized = when (mode.trim().lowercase()) {
            "ble_auto", "ble_direct", "ble_bridge", "wifi_legacy" -> mode.trim().lowercase()
            else -> DEFAULT_TRANSPORT_MODE
        }
        dataStore.edit { prefs ->
            prefs[KEY_TRANSPORT_MODE] = normalized
        }
    }

    suspend fun setBleBridgeUrl(url: String) {
        val trimmed = url.trim()
        dataStore.edit { prefs ->
            if (trimmed.isEmpty()) prefs.remove(KEY_BLE_BRIDGE_URL)
            else prefs[KEY_BLE_BRIDGE_URL] = trimmed
        }
    }
}

/** Validate printable ASCII non-whitespace (0x21..0x7E) so malformed keys never reach OkHttp headers. */
fun isValidApiKeyFormat(key: String): Boolean =
    key.isNotEmpty() && key.all { ch -> ch in '\u0021'..'\u007E' }

/** Mask an API key for display in Settings UI without exposing the secret. */
fun maskApiKey(key: String): String {
    val trimmed = key.trim()
    if (trimmed.isEmpty()) return ""
    if (trimmed.length <= 6) return "••••"
    return "••••${trimmed.takeLast(4)}"
}
