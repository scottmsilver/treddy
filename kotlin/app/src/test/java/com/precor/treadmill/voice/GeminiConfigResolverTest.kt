package com.precor.treadmill.voice

import com.precor.treadmill.data.remote.TreadmillToolExecutor
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.preferences.isValidApiKeyFormat
import com.precor.treadmill.data.preferences.maskApiKey
import com.precor.treadmill.data.remote.TreadmillApi
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.WebSocket
import okio.ByteString
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.lang.reflect.Proxy
import java.util.concurrent.CopyOnWriteArrayList

class GeminiConfigResolverTest {

    @get:Rule
    val tempFolder = TemporaryFolder()

    @Test
    fun `ServerPreferences persists trims and clears local gemini api key`() = runBlocking {
        val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())
        try {
            val dataStore = PreferenceDataStoreFactory.create(
                scope = scope,
                produceFile = { File(tempFolder.root, "test_prefs.preferences_pb") },
            )
            val prefs = ServerPreferences(dataStore)

            assertEquals("", prefs.geminiApiKey.first())

            prefs.setGeminiApiKey("  AIzaSyLocalTestKey1234  ")
            assertEquals("AIzaSyLocalTestKey1234", prefs.geminiApiKey.first())

            prefs.setGeminiLiveModel("  custom-live-model  ")
            prefs.setGeminiChatModel("  custom-chat-model  ")
            assertEquals("custom-live-model", prefs.geminiLiveModel.first())
            assertEquals("custom-chat-model", prefs.geminiChatModel.first())

            prefs.setGeminiApiKey("   ")
            assertEquals("", prefs.geminiApiKey.first())
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun `maskApiKey hides secret body and only shows trailing hint`() {
        assertEquals("", maskApiKey(""))
        assertEquals("", maskApiKey("   "))
        assertEquals("••••", maskApiKey("short"))
        val masked = maskApiKey("AIzaSyDummySecret9876")
        assertTrue("masked key should end with last 4 chars: $masked", masked.endsWith("9876"))
        assertFalse("masked key must never contain key prefix", masked.contains("AIza"))
    }

    @Test
    fun `key and model overrides from settings resolve, and blank ones fall back to defaults`() {
        val defaults = resolveGeminiVoiceConfig(localApiKey = "  AIzaSyLocalAndroidKey ")!!
        assertEquals("AIzaSyLocalAndroidKey", defaults.credential)
        assertEquals(GeminiLiveAuthMode.DIRECT_API_KEY, defaults.authMode)
        assertEquals(GeminiDefaults.LIVE_MODEL, defaults.liveModel)
        assertEquals(GeminiDefaults.CHAT_MODEL, defaults.chatModel)
        assertEquals(GeminiDefaults.VOICE, defaults.voice)

        val overridden = resolveGeminiVoiceConfig("AIzaSyKey", "override-live", "override-chat")!!
        assertEquals("override-live", overridden.liveModel)
        assertEquals("override-chat", overridden.chatModel)

        assertEquals(
            GeminiLiveAuthMode.EPHEMERAL_TOKEN,
            resolveGeminiVoiceConfig(localApiKey = "auth_tokens/abc")!!.authMode,
        )
        assertNull(resolveGeminiVoiceConfig(localApiKey = "   "))
    }

    @Test
    fun `GeminiLiveClient uses v1beta key url for direct api key and never logs key`() {
        val secret = "AIzaSyNeverLogThisKey42"
        val capturedRequests = CopyOnWriteArrayList<Request>()
        val logs = CopyOnWriteArrayList<String>()

        @Suppress("UNCHECKED_CAST")
        val dummyApi = Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, _, _ -> null } as TreadmillApi

        val client = GeminiLiveClient(
            apiKey = secret,
            authMode = GeminiLiveAuthMode.DIRECT_API_KEY,
            model = GeminiDefaults.LIVE_MODEL,
            voice = GeminiDefaults.VOICE,
            callbacks = object : GeminiLiveCallbacks {
                override fun onStateChange(state: ClientState) = Unit
                override fun onAudioChunk(pcmBase64: String) = Unit
                override fun onSpeakingStart() = Unit
                override fun onSpeakingEnd() = Unit
                override fun onInterrupted() = Unit
                override fun onError(msg: String) = Unit
            },
            functionBridge = FunctionBridge(TreadmillToolExecutor(api = dummyApi)),
            okHttpClient = OkHttpClient(),
            webSocketFactory = { _, request, listener ->
                capturedRequests += request
                val fakeWs = object : WebSocket {
                    override fun request(): Request = request
                    override fun queueSize(): Long = 0
                    override fun send(text: String): Boolean = true
                    override fun send(bytes: ByteString): Boolean = true
                    override fun close(code: Int, reason: String?): Boolean = true
                    override fun cancel() = Unit
                }
                listener.onFailure(fakeWs, RuntimeException("boom at wss://host?key=$secret"), null)
                fakeWs
            },
            debugLog = { logs += it },
            errorLog = { logs += it },
            elapsedRealtime = { 1L },
            terminalCallbackDispatch = { it() },
        )

        client.connect()

        assertEquals(1, capturedRequests.size)
        val url = capturedRequests.single().url.toString()
        assertTrue("Direct API key must use v1beta BidiGenerateContent: $url", "v1beta.GenerativeService.BidiGenerateContent" in url)
        assertTrue("Direct API key must pass key query parameter: $url", "key=$secret" in url)
        assertFalse("Direct API key must not use access_token: $url", "access_token=" in url)
        assertTrue("No log entry may ever contain the API key: $logs", logs.none { secret in it })
    }

    @Test
    fun `ephemeral token uses v1alpha BidiGenerateContentConstrained access_token url`() {
        val url = buildGeminiLiveWebSocketUrl("auth_tokens/abc", GeminiLiveAuthMode.EPHEMERAL_TOKEN)
        assertTrue("v1alpha.GenerativeService.BidiGenerateContentConstrained" in url)
        assertTrue("?access_token=auth_tokens/abc" in url)
    }

    @Test
    fun `security guards verify masked UI debug-only provisioning and standard TLS for Gemini`() {
        val settingsSource = File("src/main/java/com/precor/treadmill/ui/components/SettingsSheet.kt").readText()
        val activitySource = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        val moduleSource = File("src/main/java/com/precor/treadmill/di/AppModule.kt").readText()
        val voiceVmSource = File("src/main/java/com/precor/treadmill/ui/viewmodel/VoiceViewModel.kt").readText()
        val treadmillVmSource = File("src/main/java/com/precor/treadmill/ui/viewmodel/TreadmillViewModel.kt").readText()

        assertTrue("Settings UI must mask key input", settingsSource.contains("PasswordVisualTransformation()"))
        assertTrue("Settings UI must mask saved key display", settingsSource.contains("maskApiKey("))
        assertTrue("Settings UI must validate key format before save", settingsSource.contains("isValidApiKeyFormat("))
        assertTrue("Debug provisioning must check FLAG_DEBUGGABLE", activitySource.contains("FLAG_DEBUGGABLE"))
        assertTrue("AppModule must provide dedicated standard-TLS Gemini OkHttpClient", moduleSource.contains("single(named(\"gemini\"))"))
        assertFalse("Gemini HTTP client must not use trustAllTls", moduleSource.substringAfter("single(named(\"gemini\"))").substringBefore("single { GeminiDirectClient").contains("trustAllTls"))
        // Finding #6: clear direct coach history across profile switches & guest flows
        assertTrue("selectProfile must clear direct coach history", treadmillVmSource.substringAfter("fun selectProfile(").substringBefore("fun startGuest(").contains("forgetLastPerson()"))
        assertTrue("startGuest must clear direct coach history", treadmillVmSource.substringAfter("fun startGuest(").substringBefore("fun createProfile(").contains("forgetLastPerson()"))
        assertTrue("forgetLastPerson must clear direct coach history", treadmillVmSource.substringAfter("private fun forgetLastPerson()").substringBefore("fun selectProfile(").contains("directGeminiCoach?.clearHistory()"))
        assertTrue("convertGuest must clear direct coach history", treadmillVmSource.substringAfter("fun convertGuest(").substringBefore("override fun onCleared()").contains("directGeminiCoach?.clearHistory()"))
    }

    @Test
    fun `AQ and non-auth_tokens keys classify as DIRECT_API_KEY and malformed keys are rejected`() = runBlocking {
        // Finding #7: Google AQ.* keys must be DIRECT_API_KEY
        val localAq = resolveGeminiVoiceConfig(localApiKey = "AQ.Ab8RN6LocalKey99")
        assertNotNull(localAq)
        assertEquals(GeminiLiveAuthMode.DIRECT_API_KEY, localAq!!.authMode)

        // Finding #5: validate printable ASCII non-whitespace
        assertTrue(isValidApiKeyFormat("AIzaSyValid_Key-123"))
        assertTrue(isValidApiKeyFormat("AQ.Ab8RN6Valid"))
        assertFalse(isValidApiKeyFormat(""))
        assertFalse(isValidApiKeyFormat("bad\nkey"))
        assertFalse(isValidApiKeyFormat("bad key"))
        assertFalse(isValidApiKeyFormat("bad\u0007key"))
        assertFalse(isValidApiKeyFormat("bad\u00e9key"))

        val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())
        try {
            val dataStore = PreferenceDataStoreFactory.create(
                scope = scope,
                produceFile = { File(tempFolder.root, "bad_key_prefs.preferences_pb") },
            )
            val prefs = ServerPreferences(dataStore)
            val badSecret = "AIzaBad\nSecret99"
            val error = runCatching { prefs.setGeminiApiKey(badSecret) }.exceptionOrNull()
            assertNotNull("Malformed key must be rejected on save", error)
            assertFalse("Error message must never echo the raw key", error!!.message.orEmpty().contains("AIzaBad"))
            assertEquals("", prefs.geminiApiKey.first())
        } finally {
            scope.cancel()
        }
    }
}
