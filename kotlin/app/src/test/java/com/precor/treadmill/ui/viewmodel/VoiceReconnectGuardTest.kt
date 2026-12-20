package com.precor.treadmill.ui.viewmodel

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/** Guards the reconnect contract: each connection closes its predecessor first. */
class VoiceReconnectGuardTest {
    private val source = File(
        "src/main/java/com/precor/treadmill/ui/viewmodel/VoiceViewModel.kt",
    ).readText()
    private val connectBody = source
        .substringAfter("private fun connectBackground()")
        .substringBefore("/** Callbacks for the always-on background connection. */")

    @Test
    fun everyConnectionClosesItsPredecessorAndNeverAsksTheTreadmillForAKey() {
        val disconnect = connectBody.indexOf("geminiClient?.disconnect()")
        val create = connectBody.indexOf("GeminiLiveClient(")

        assertTrue("superseded Gemini client must be disconnected", disconnect >= 0)
        assertTrue("disconnect must happen before client creation", disconnect < create)
        assertFalse("the key comes from Settings, never the treadmill", connectBody.contains("api.getConfig()"))
        assertFalse("single-use tokens must never be guarded by a config cache", connectBody.contains("if (config == null)"))
    }
}
