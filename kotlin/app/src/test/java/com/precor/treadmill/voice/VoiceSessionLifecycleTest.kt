package com.precor.treadmill.voice

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class VoiceSessionLifecycleTest {

    @Test
    fun pendingAudioBufferPreservesFifoOrderAndBoundsCapacityDroppingOldest() {
        val buffer = PendingAudioBuffer(maxChunks = 3)
        assertEquals(0, buffer.size())

        buffer.enqueue("c1")
        buffer.enqueue("c2")
        buffer.enqueue("c3")
        assertEquals(3, buffer.size())

        // Overflow drops oldest ("c1") so the most recent speech is preserved in FIFO order
        buffer.enqueue("c4")
        buffer.enqueue("c5")
        assertEquals(3, buffer.size())
        assertEquals(listOf("c3", "c4", "c5"), buffer.drainAll())
        assertEquals(0, buffer.size())
        assertEquals(emptyList<String>(), buffer.drainAll())

        buffer.enqueue("c6")
        buffer.clear()
        assertEquals(0, buffer.size())
    }

    @Test
    fun watchdogTimesOutWedgedConnectingSession() {
        val watchdog = VoiceSessionWatchdog()
        watchdog.onConnecting(nowMs = 1_000L)

        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 10_999L, isConnecting = true, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            watchdog.evaluate(nowMs = 11_000L, isConnecting = true, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
    }

    @Test
    fun watchdogTriggersTimeoutAfterSpeechEndWithNoServerReply() {
        val watchdog = VoiceSessionWatchdog()
        watchdog.onConnecting(nowMs = 1_000L)
        watchdog.onListeningReady(nowMs = 1_600L)

        // User speaks from t=2_000 to t=4_000
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 2_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 2_500L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 4_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 4_000L, micSilenceStartMs = 0L),
        )

        // User finishes speaking at t=4_200; server never responds (zombie WS scenario)
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 14_199L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 4_000L, micSilenceStartMs = 4_200L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            watchdog.evaluate(nowMs = 14_200L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 4_000L, micSilenceStartMs = 4_200L),
        )
    }

    @Test
    fun watchdogClearsNoResponseTimerOnServerReplyAndAutoSleepsAfterPostReplySilence() {
        val watchdog = VoiceSessionWatchdog()
        watchdog.onConnecting(nowMs = 1_000L)
        watchdog.onListeningReady(nowMs = 1_500L)

        // User speaks and stops at t=3_000
        watchdog.evaluate(nowMs = 2_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 2_500L, micSilenceStartMs = 0L)
        watchdog.evaluate(nowMs = 3_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_500L, micSilenceStartMs = 3_000L)

        // Gemini responds at t=4_000 and speaks for 15 seconds (never timed out while SPEAKING)
        watchdog.onServerResponse(nowMs = 4_000L)
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 19_000L, isConnecting = false, isSpeakingOut = true, micSpeaking = false, micLastSpeechMs = 2_500L, micSilenceStartMs = 3_000L),
        )

        // Gemini finishes speaking at t=20_000 -> enters LISTENING; 10s of silence triggers silent AUTO_SLEEP
        watchdog.onSpeakingEnded(nowMs = 20_000L)
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 29_999L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_500L, micSilenceStartMs = 3_000L),
        )
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            watchdog.evaluate(nowMs = 30_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_500L, micSilenceStartMs = 3_000L),
        )
    }

    @Test
    fun watchdogHandlesPromptTimeoutAndContinuousLoudRoomCap() {
        // VOICE_TEST / text prompt with no server response times out cleanly
        val promptWatchdog = VoiceSessionWatchdog()
        promptWatchdog.onConnecting(nowMs = 1_000L)
        promptWatchdog.onPromptSent(nowMs = 1_600L)
        assertEquals(
            WatchdogAction.NONE,
            promptWatchdog.evaluate(nowMs = 11_599L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            promptWatchdog.evaluate(nowMs = 11_600L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )

        // Loud room keeping micSpeaking=true continuously with zero server reply still caps at 30s
        val loudWatchdog = VoiceSessionWatchdog()
        loudWatchdog.onConnecting(nowMs = 1_000L)
        loudWatchdog.onListeningReady(nowMs = 1_600L)
        assertEquals(
            WatchdogAction.NONE,
            loudWatchdog.evaluate(nowMs = 31_599L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 31_599L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            loudWatchdog.evaluate(nowMs = 31_600L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 31_600L, micSilenceStartMs = 0L),
        )

        // Speech that finished during the ~600 ms handshake (before setupComplete) still triggers
        // the 10 s no-response watchdog measured from listeningReady when buffered audio flushed.
        val preRollWatchdog = VoiceSessionWatchdog()
        preRollWatchdog.onConnecting(nowMs = 1_000L)
        preRollWatchdog.onListeningReady(nowMs = 1_600L)
        assertEquals(
            WatchdogAction.NONE,
            preRollWatchdog.evaluate(nowMs = 11_599L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 1_400L, micSilenceStartMs = 1_500L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            preRollWatchdog.evaluate(nowMs = 11_600L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 1_400L, micSilenceStartMs = 1_500L),
        )
    }

    @Test
    fun onDemandVoiceWsPingAudioCaptureStopOrderAndScopedStorageGuards() {
        val appModule = File("src/main/java/com/precor/treadmill/di/AppModule.kt").readText()
        val voiceVm = File("src/main/java/com/precor/treadmill/ui/viewmodel/VoiceViewModel.kt").readText()
        val audioCapture = File("src/main/java/com/precor/treadmill/voice/AudioCapture.kt").readText()
        val geminiClient = File("src/main/java/com/precor/treadmill/voice/GeminiLiveClient.kt").readText()
        val nav = File("src/main/java/com/precor/treadmill/ui/navigation/AppNavigation.kt").readText()

        // 1. Gemini OkHttpClient enables pingInterval to detect dead sockets promptly
        val geminiClientBlock = appModule
            .substringAfter("single(named(\"gemini\"))")
            .substringBefore("single { GeminiDirectClient")
        assertTrue(
            "named(\"gemini\") OkHttpClient must configure pingInterval",
            geminiClientBlock.contains(".pingInterval("),
        )

        // 2. VoiceViewModel connects on demand — NEVER opens a zombie background WS in ensureConnected()
        val ensureConnectedBody = voiceVm
            .substringAfter("fun ensureConnected()")
            .substringBefore("fun onServerDisconnected()")
        assertFalse(
            "ensureConnected() must not pre-open an idle background Gemini Live WS",
            ensureConnectedBody.contains("connectBackground()"),
        )
        val setEnabledBody = voiceVm
            .substringAfter("fun setVoiceInputEnabled(")
            .substringBefore("fun sendTestCommand(")
        assertFalse(
            "setVoiceInputEnabled(true) must not pre-open an idle background Gemini Live WS",
            setEnabledBody.contains("connectBackground()"),
        )
        assertTrue("VoiceViewModel must buffer PCM audio during on-demand handshake", voiceVm.contains("pendingAudioBuffer"))
        assertTrue("VoiceViewModel must expose toast flow for timeout notifications", voiceVm.contains("val toast: SharedFlow<String>"))
        assertTrue("AppNavigation must collect voiceViewModel.toast", nav.contains("voiceViewModel.toast.collect"))
        assertFalse(
            "VoiceViewModel must not hardcode scoped-storage-violating /sdcard/Download path",
            voiceVm.contains("/sdcard/Download/voice_recording.pcm"),
        )
        val sendTestBody = voiceVm
            .substringAfter("fun sendTestCommand(")
            .substringBefore("fun toggle(")
        assertTrue("sendTestCommand must set userActivated = true for on-demand playback", sendTestBody.contains("userActivated = true"))

        // 3. GeminiLiveClient notifies onServerResponse for watchdog liveness
        assertTrue("GeminiLiveCallbacks must declare onServerResponse()", geminiClient.contains("fun onServerResponse()"))
        assertTrue("GeminiLiveClient must invoke callbacks.onServerResponse()", geminiClient.contains("callbacks.onServerResponse()"))

        // 4. AudioCapture.stop() must call audioRecord?.stop() BEFORE captureThread.join()
        val stopBody = audioCapture
            .substringAfter("fun stop()")
            .substringBefore("private fun computeRms")
        val recordStopIdx = stopBody.indexOf("audioRecord?.stop()")
        val threadJoinIdx = stopBody.indexOf("thread.join(")
        assertTrue("AudioCapture.stop() must call audioRecord?.stop()", recordStopIdx >= 0)
        assertTrue("AudioCapture.stop() must join captureThread", threadJoinIdx >= 0)
        assertTrue(
            "AudioCapture.stop() must stop AudioRecord BEFORE joining captureThread to avoid 2s hang",
            recordStopIdx < threadJoinIdx,
        )
    }
}
