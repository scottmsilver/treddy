package com.precor.treadmill.voice

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.preferences.maskApiKey
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.models.AppConfig
import com.precor.treadmill.di.AppJson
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
    fun `esp32 offboarded config with empty key falls back to local android api key`() {
        val espConfig = AppJson.decodeFromString(
            AppConfig.serializer(),
            """{"gemini_api_key":"","has_token":false,"token_pending":false,"coach_offboarded":true}""",
        )
        assertTrue(espConfig.coachOffboarded)
        assertEquals("", espConfig.geminiApiKey)

        val resolved = resolveGeminiVoiceConfig(
            serverConfig = espConfig,
            localApiKey = "AIzaSyLocalAndroidKey",
        )

        assertNotNull(resolved)
        resolved!!
        assertEquals("AIzaSyLocalAndroidKey", resolved.credential)
        assertEquals(GeminiLiveAuthMode.DIRECT_API_KEY, resolved.authMode)
        assertTrue("esp32 fallback must run in offboarded mode", resolved.offboarded)
        assertEquals(GeminiDefaults.LIVE_MODEL, resolved.liveModel)
        assertEquals(GeminiDefaults.CHAT_MODEL, resolved.chatModel)
        assertEquals(GeminiDefaults.VOICE, resolved.voice)
    }

    @Test
    fun `null server config when api config fails or 501s still falls back to local android key`() {
        val resolved = resolveGeminiVoiceConfig(
            serverConfig = null,
            localApiKey = "AIzaSyLocalAndroidKey",
            localLiveModel = "override-live",
            localChatModel = "override-chat",
        )

        assertNotNull(resolved)
        resolved!!
        assertEquals("AIzaSyLocalAndroidKey", resolved.credential)
        assertEquals(GeminiLiveAuthMode.DIRECT_API_KEY, resolved.authMode)
        assertTrue(resolved.offboarded)
        assertEquals("override-live", resolved.liveModel)
        assertEquals("override-chat", resolved.chatModel)
    }

    @Test
    fun `pi server ephemeral token takes precedence over local android key`() {
        val piConfig = AppJson.decodeFromString(
            AppConfig.serializer(),
            """{
                "gemini_api_key":"auth_tokens/pi-ephemeral-123",
                "gemini_model":"gemini-3.5-flash-lite",
                "gemini_live_model":"gemini-3.1-flash-live-preview",
                "gemini_voice":"Kore"
            }""",
        )

        val resolved = resolveGeminiVoiceConfig(
            serverConfig = piConfig,
            localApiKey = "AIzaSyLocalAndroidKey",
        )

        assertNotNull(resolved)
        resolved!!
        assertEquals("auth_tokens/pi-ephemeral-123", resolved.credential)
        assertEquals(GeminiLiveAuthMode.EPHEMERAL_TOKEN, resolved.authMode)
        assertFalse("Pi mode must not be marked offboarded", resolved.offboarded)
        assertEquals("gemini-3.1-flash-live-preview", resolved.liveModel)
        assertEquals("gemini-3.5-flash-lite", resolved.chatModel)
    }

    @Test
    fun `server config ephemeral_token and live_model aliases are accepted leniently`() {
        val config = AppJson.decodeFromString(
            AppConfig.serializer(),
            """{"ephemeral_token":"auth_tokens/alt-token","live_model":"alt-live-model"}""",
        )

        val resolved = resolveGeminiVoiceConfig(
            serverConfig = config,
            localApiKey = "AIzaSyUnused",
        )

        assertNotNull(resolved)
        resolved!!
        assertEquals("auth_tokens/alt-token", resolved.credential)
        assertEquals(GeminiLiveAuthMode.EPHEMERAL_TOKEN, resolved.authMode)
        assertEquals("alt-live-model", resolved.liveModel)
        assertFalse(resolved.offboarded)
    }

    @Test
    fun `returns null when neither server nor local key is present`() {
        val espConfig = AppConfig(geminiApiKey = "", coachOffboarded = true)
        assertNull(resolveGeminiVoiceConfig(espConfig, localApiKey = ""))
        assertNull(resolveGeminiVoiceConfig(null, localApiKey = "   "))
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
            functionBridge = FunctionBridge(dummyApi),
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

        assertTrue("Settings UI must mask key input", settingsSource.contains("PasswordVisualTransformation()"))
        assertTrue("Settings UI must mask saved key display", settingsSource.contains("maskApiKey("))
        assertTrue("Debug provisioning must check FLAG_DEBUGGABLE", activitySource.contains("FLAG_DEBUGGABLE"))
        assertTrue("AppModule must provide dedicated standard-TLS Gemini OkHttpClient", moduleSource.contains("single(named(\"gemini\"))"))
        assertFalse("Gemini HTTP client must not use trustAllTls", moduleSource.substringAfter("single(named(\"gemini\"))").substringBefore("single { GeminiDirectClient").contains("trustAllTls"))
    }
}
