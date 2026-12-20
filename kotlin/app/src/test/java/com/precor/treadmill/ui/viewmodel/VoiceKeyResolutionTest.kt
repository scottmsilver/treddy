package com.precor.treadmill.ui.viewmodel

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.data.remote.TreadmillApi
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.WebSocket
import okio.ByteString
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.lang.reflect.Proxy
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * With no treadmill server, a voice session takes its Gemini key from the app's own settings and
 * never asks the treadmill for one.
 */
class VoiceKeyResolutionTest {
    @get:Rule
    val tempFolder = TemporaryFolder()

    private val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())

    @After
    fun tearDown() = scope.cancel()

    private val apiCalls = CopyOnWriteArrayList<String>()
    private val api = Proxy.newProxyInstance(
        TreadmillApi::class.java.classLoader,
        arrayOf(TreadmillApi::class.java),
    ) { _, method, _ ->
        apiCalls += method.name
        error("Unexpected treadmill call: ${method.name}")
    } as TreadmillApi

    private fun prefs(key: String?): ServerPreferences {
        val prefs = ServerPreferences(
            PreferenceDataStoreFactory.create(
                scope = scope,
                produceFile = { File(tempFolder.root, "voice_prefs.preferences_pb") },
            ),
        )
        if (key != null) runBlocking { prefs.setGeminiApiKey(key) }
        return prefs
    }

    private fun socket(request: Request): WebSocket = object : WebSocket {
        override fun request() = request
        override fun queueSize() = 0L
        override fun send(text: String) = true
        override fun send(bytes: ByteString) = true
        override fun close(code: Int, reason: String?) = true
        override fun cancel() {}
    }

    private fun voiceVm(prefs: ServerPreferences, onOpen: (Request) -> Unit = {}) = VoiceViewModel(
        api = api,
        okHttpClient = OkHttpClient(),
        prefs = prefs,
        clockMs = { 1_000L },
        scopeOverride = scope,
    ).apply {
        disableWatchdogForTest = true
        micStarterForTest = { true }
        webSocketFactoryForTest = { _, req, _ -> onOpen(req); socket(req) }
        setVoiceInputEnabled(true)
    }

    @Test
    fun theSettingsKeyOpensTheLiveSessionWithoutAskingTheTreadmill() {
        val opened = CountDownLatch(1)
        var url = ""
        val vm = voiceVm(prefs("AIzaSyLocalVoiceKey1234567")) { req ->
            url = req.url.toString()
            opened.countDown()
        }
        vm.toggle()
        assertTrue("the Gemini Live socket never opened", opened.await(5, TimeUnit.SECONDS))
        assertTrue("direct key auth, got $url", url.contains("BidiGenerateContent?key=AIzaSyLocalVoiceKey1234567"))
        assertEquals("no treadmill call may stand in for the key", emptyList<String>(), apiCalls.toList())
    }

    @Test
    fun noSettingsKeyGivesTheAddAKeyMessage() {
        val vm = voiceVm(prefs(null)) { error("no key: the socket must not open") }
        val toasts = CopyOnWriteArrayList<String>()
        val got = CountDownLatch(1)
        scope.launch(start = CoroutineStart.UNDISPATCHED) { vm.toast.collect { toasts += it; got.countDown() } }
        vm.toggle()
        assertTrue("no toast", got.await(5, TimeUnit.SECONDS))
        assertEquals("Voice unavailable — check AI Coach API key", toasts.first())
        assertEquals(emptyList<String>(), apiCalls.toList())
    }
}
