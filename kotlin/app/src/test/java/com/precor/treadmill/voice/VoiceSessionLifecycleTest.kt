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

        // Gemini finishes speaking at t=20_000 -> enters LISTENING; 6.5s of post-turn silence triggers silent AUTO_SLEEP
        watchdog.onSpeakingEnded(nowMs = 20_000L)
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 26_499L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_500L, micSilenceStartMs = 3_000L),
        )
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            watchdog.evaluate(nowMs = 26_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_500L, micSilenceStartMs = 3_000L),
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
    fun fastGeminiReplyBetweenPollsDoesNotTriggerBogusTimeoutToast() {
        val watchdog = VoiceSessionWatchdog()
        watchdog.onConnecting(nowMs = 1_000L)
        watchdog.onListeningReady(nowMs = 1_500L)

        // SPEECH_END happens at t=2_000 and Gemini responds at t=2_150 BEFORE any 250ms poll runs
        watchdog.onServerResponse(nowMs = 2_150L)
        watchdog.onSpeakingActivity(nowMs = 2_150L)
        watchdog.onSpeakingEnded(nowMs = 4_000L)

        // Next poll still sees stale micSilenceStartMs=2_000 from the already-answered turn:
        // must NOT arm awaitingResponseSinceMs; after 6.5s post-turn silence it must AUTO_SLEEP, NOT TIMEOUT_TOAST.
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 4_250L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 1_900L, micSilenceStartMs = 2_000L),
        )
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 10_499L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 1_900L, micSilenceStartMs = 2_000L),
        )
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            watchdog.evaluate(nowMs = 10_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 1_900L, micSilenceStartMs = 2_000L),
        )
    }

    @Test
    fun slowToolCallSurvivesIdleSilenceAndStalledSpeakingRecoversCleanly() {
        // 1. Slow tool call (e.g. generate_workout taking 15s) must NOT auto-sleep at 10s,
        //    caps at TOOL_CALL_TIMEOUT_MS (45s), and re-arms NO_RESPONSE_TIMEOUT_MS on end.
        val toolWatchdog = VoiceSessionWatchdog()
        toolWatchdog.onConnecting(nowMs = 1_000L)
        toolWatchdog.onListeningReady(nowMs = 1_500L)
        toolWatchdog.onToolCallStart(nowMs = 3_000L)

        assertEquals(
            WatchdogAction.NONE,
            toolWatchdog.evaluate(nowMs = 18_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_000L, micSilenceStartMs = 2_500L),
        )
        assertEquals(
            WatchdogAction.NONE,
            toolWatchdog.evaluate(nowMs = 47_999L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_000L, micSilenceStartMs = 2_500L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            toolWatchdog.evaluate(nowMs = 48_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_000L, micSilenceStartMs = 2_500L),
        )

        // Tool completes at t=18_000 -> re-arms 10s no-response deadline for Gemini's spoken confirmation
        val toolDoneWatchdog = VoiceSessionWatchdog()
        toolDoneWatchdog.onConnecting(nowMs = 1_000L)
        toolDoneWatchdog.onListeningReady(nowMs = 1_500L)
        toolDoneWatchdog.onToolCallStart(nowMs = 3_000L)
        toolDoneWatchdog.onToolCallEnd(nowMs = 18_000L)
        assertEquals(
            WatchdogAction.NONE,
            toolDoneWatchdog.evaluate(nowMs = 27_999L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_000L, micSilenceStartMs = 2_500L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            toolDoneWatchdog.evaluate(nowMs = 28_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 2_000L, micSilenceStartMs = 2_500L),
        )

        // 2. Stalled SPEAKING (1 audio chunk then silence forever) recovers at SPEAKING_STALL_TIMEOUT_MS (20s),
        //    while active streaming audio chunks keep refreshing the deadline cleanly.
        val speakWatchdog = VoiceSessionWatchdog()
        speakWatchdog.onConnecting(nowMs = 1_000L)
        speakWatchdog.onListeningReady(nowMs = 1_500L)
        speakWatchdog.onSpeakingActivity(nowMs = 4_000L)
        // Fresh chunk at t=18_000 refreshes speaking liveness past 24_000
        speakWatchdog.onSpeakingActivity(nowMs = 18_000L)
        assertEquals(
            WatchdogAction.NONE,
            speakWatchdog.evaluate(nowMs = 37_999L, isConnecting = false, isSpeakingOut = true, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        // 20s after last chunk (18_000 + 20_000 = 38_000) -> recovers cleanly
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            speakWatchdog.evaluate(nowMs = 38_000L, isConnecting = false, isSpeakingOut = true, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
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
        assertTrue(
            "VoiceViewModel must buffer and drain PCM audio during on-demand handshake",
            voiceVm.contains("pendingAudioBuffer.enqueue(") && voiceVm.contains("drainPendingAudioLocked("),
        )
        val disconnectedBranch = voiceVm
            .substringAfter("ClientState.DISCONNECTED, ClientState.ERROR ->")
            .substringBefore("ClientState.CONNECTING ->")
        assertTrue(
            "DISCONNECTED/ERROR must invalidate generation and cancel fallbackJob via endSessionLocked()",
            disconnectedBranch.contains("endSessionLocked()"),
        )
        val resolvedNullBranch = voiceVm
            .substringAfter("if (resolved == null)")
            .substringBefore("if (audioPlayer == null)")
        assertTrue(
            "resolved == null must invalidate generation via endSessionLocked()",
            resolvedNullBranch.contains("endSessionLocked()"),
        )
        val endSessionLockedBody = voiceVm
            .substringAfter("private fun endSessionLocked()")
            .substringBefore("private fun teardownConnection()")
        assertFalse(
            "endSessionLocked() runs inside gate monitor and must NOT call stopMicCapture() directly (lock inversion)",
            endSessionLockedBody.contains("stopMicCapture()") || endSessionLockedBody.contains("teardownConnection()"),
        )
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

        // 5. Latency optimizations (#214): prefetch reusable static config & overlap WS connect with mic handoff
        val activity = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        assertTrue(
            "ensureConnected() must prefetch reusable static /api/config without opening a Gemini WS",
            ensureConnectedBody.contains("prefetchStaticConfig()"),
        )
        assertTrue(
            "VoiceViewModel must reuse cached static config only when isReusableVoiceConfig() and epoch match",
            voiceVm.contains("cachedReusableConfig") &&
                voiceVm.contains("isReusableVoiceConfig") &&
                voiceVm.contains("configCacheEpoch"),
        )
        assertTrue(
            "VoiceViewModel.activateAfterWakeWord must use shared AudioCapture atomic zero-handoff with pre-roll and pause cancellation",
            voiceVm.contains("fun activateAfterWakeWord(drainPreRollBase64:") &&
                voiceVm.contains("fun attachWakeWordTap(") &&
                voiceVm.contains("fun detachWakeWordTap(") &&
                voiceVm.contains("fun cancelPendingWakeHandoff()"),
        )
        assertFalse(
            "MainActivity must not block wake WS connect behind a 300ms sequential delay",
            activity.contains("delay(300)"),
        )
        val onPause = activity.substringAfter("override fun onPause()").substringBefore("override fun onDestroy()")
        assertTrue(
            "MainActivity.onPause must cancel any pending wake mic handoff so mic never opens in background",
            onPause.contains("voiceViewModel.cancelPendingWakeHandoff()"),
        )
    }

    @Test
    fun watchdogAutoSleepsSilentlyAfterCompletedTurnEvenOnTransientRmsNoiseOrLoudRoom() {
        val watchdog = VoiceSessionWatchdog()
        watchdog.onConnecting(nowMs = 1_000L)
        watchdog.onListeningReady(nowMs = 1_500L)

        // First turn completes cleanly (e.g. stop_treadmill + spoken confirmation)
        watchdog.onToolCallStart(nowMs = 2_000L)
        watchdog.onToolCallEnd(nowMs = 2_150L)
        watchdog.onServerResponse(nowMs = 2_400L)
        watchdog.onSpeakingActivity(nowMs = 2_400L)
        watchdog.onSpeakingEnded(nowMs = 4_000L)

        // Post-stop belt thump / footsteps trigger a transient RMS spike at t=5_000..5_400
        // which Gemini's neural VAD ignores (zero server reply).
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 5_100L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 5_100L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 5_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 5_300L, micSilenceStartMs = 5_400L),
        )
        assertEquals(
            WatchdogAction.NONE,
            watchdog.evaluate(nowMs = 11_899L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 5_300L, micSilenceStartMs = 5_400L),
        )
        // Must close silently as AUTO_SLEEP at 6.5s post-turn silence (NOT TIMEOUT_TOAST!)
        assertEquals(
            "Transient RMS noise after a completed turn must AUTO_SLEEP silently, never flash TIMEOUT_TOAST",
            WatchdogAction.AUTO_SLEEP,
            watchdog.evaluate(nowMs = 11_900L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 5_300L, micSilenceStartMs = 5_400L),
        )

        // Loud room keeping micSpeaking=true for 15s AFTER a completed turn AUTO_SLEEPs silently
        val loudAfterTurn = VoiceSessionWatchdog()
        loudAfterTurn.onConnecting(nowMs = 1_000L)
        loudAfterTurn.onListeningReady(nowMs = 1_500L)
        loudAfterTurn.onServerResponse(nowMs = 2_000L)
        loudAfterTurn.onSpeakingEnded(nowMs = 3_000L)
        assertEquals(
            WatchdogAction.NONE,
            loudAfterTurn.evaluate(nowMs = 17_999L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 17_999L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            loudAfterTurn.evaluate(nowMs = 18_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 18_000L, micSilenceStartMs = 0L),
        )

        // Flickering TV/belt noise alternating micSpeaking true -> false -> true after a completed turn
        // must STILL AUTO_SLEEP at POST_TURN_MAX_UNANSWERED_MS (15s) instead of staying open forever!
        val flickerWatchdog = VoiceSessionWatchdog()
        flickerWatchdog.onConnecting(nowMs = 1_000L)
        flickerWatchdog.onListeningReady(nowMs = 1_500L)
        flickerWatchdog.onServerResponse(nowMs = 2_000L)
        flickerWatchdog.onSpeakingEnded(nowMs = 10_000L)
        for (cycle in 0 until 4) {
            val base = 10_000L + cycle * 3_500L
            assertEquals(
                WatchdogAction.NONE,
                flickerWatchdog.evaluate(nowMs = base + 1_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = base + 1_000L, micSilenceStartMs = 0L),
            )
            assertEquals(
                WatchdogAction.NONE,
                flickerWatchdog.evaluate(nowMs = base + 3_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = base + 1_500L, micSilenceStartMs = base + 2_000L),
            )
        }
        assertEquals(
            WatchdogAction.NONE,
            flickerWatchdog.evaluate(nowMs = 24_999L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 24_999L, micSilenceStartMs = 0L),
        )
        assertEquals(
            "Flickering TV/belt micSpeaking after a completed turn must AUTO_SLEEP at 15s",
            WatchdogAction.AUTO_SLEEP,
            flickerWatchdog.evaluate(nowMs = 25_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 25_000L, micSilenceStartMs = 0L),
        )

        // Explicit prompt sent even AFTER a completed turn STILL triggers TIMEOUT_TOAST if unanswered
        val promptAfterTurn = VoiceSessionWatchdog()
        promptAfterTurn.onConnecting(nowMs = 1_000L)
        promptAfterTurn.onServerResponse(nowMs = 2_000L)
        promptAfterTurn.onSpeakingEnded(nowMs = 3_000L)
        promptAfterTurn.onPromptSent(nowMs = 4_000L)
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            promptAfterTurn.evaluate(nowMs = 14_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
    }

    @Test
    fun watchdogHoldsPostTurnTimerWhileAudioDrainsAndAutoSleepsSilentlyOnPostTurnUserSpeechEnd() {
        // (a) Queued AudioPlayer playback (isSpeakingOut=true) after onSpeakingEnded holds off
        //     the 6.5 s post-turn timer until playback actually drains (never cuts off mid-sentence!).
        val drainWatchdog = VoiceSessionWatchdog()
        drainWatchdog.onConnecting(nowMs = 1_000L)
        drainWatchdog.onListeningReady(nowMs = 1_500L)
        drainWatchdog.onServerResponse(nowMs = 2_000L)
        drainWatchdog.onSpeakingActivity(nowMs = 2_500L)
        drainWatchdog.onSpeakingEnded(nowMs = 3_000L)
        // AudioPlayer is still draining an 8.5 s workout reply until t=11_500 -> must NEVER auto-sleep!
        assertEquals(
            WatchdogAction.NONE,
            drainWatchdog.evaluate(nowMs = 9_500L, isConnecting = false, isSpeakingOut = true, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.NONE,
            drainWatchdog.evaluate(nowMs = 11_500L, isConnecting = false, isSpeakingOut = true, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        // Playback finishes right after t=11_500 -> 6.5 s post-turn timer counts from 11_500 (expires at 18_000)
        assertEquals(
            WatchdogAction.NONE,
            drainWatchdog.evaluate(nowMs = 17_999L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            drainWatchdog.evaluate(nowMs = 18_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )

        // (b) Post-turn server ACTIVITY_END (onUserSpeechEnd) on room/TV noise must silently AUTO_SLEEP
        //     (NEVER TIMEOUT_TOAST) and must NOT reset the 15 s POST_TURN_MAX_UNANSWERED_MS cap!
        val postTurnNoise = VoiceSessionWatchdog()
        postTurnNoise.onConnecting(nowMs = 1_000L)
        postTurnNoise.onListeningReady(nowMs = 1_500L)
        postTurnNoise.onServerResponse(nowMs = 2_000L)
        postTurnNoise.onSpeakingEnded(nowMs = 10_000L)
        postTurnNoise.onUserSpeechEnd(nowMs = 12_000L)
        assertEquals(
            WatchdogAction.NONE,
            postTurnNoise.evaluate(nowMs = 18_499L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        assertEquals(
            "Post-turn ACTIVITY_END without reply must AUTO_SLEEP silently at 6.5 s, not TIMEOUT_TOAST",
            WatchdogAction.AUTO_SLEEP,
            postTurnNoise.evaluate(nowMs = 18_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )

        // Repeated post-turn ACTIVITY_END noise bursts still hit the 15 s cap anchored at 10_000
        val repeatedNoise = VoiceSessionWatchdog()
        repeatedNoise.onConnecting(nowMs = 1_000L)
        repeatedNoise.onServerResponse(nowMs = 2_000L)
        repeatedNoise.onSpeakingEnded(nowMs = 10_000L)
        repeatedNoise.onUserSpeechEnd(nowMs = 15_000L)
        repeatedNoise.onUserSpeechEnd(nowMs = 20_000L)
        repeatedNoise.onUserSpeechEnd(nowMs = 24_000L)
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            repeatedNoise.evaluate(nowMs = 25_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )

        // Opening-turn ACTIVITY_END (before any turn completes) STILL fires TIMEOUT_TOAST at 10 s
        val openingWatchdog = VoiceSessionWatchdog()
        openingWatchdog.onConnecting(nowMs = 1_000L)
        openingWatchdog.onListeningReady(nowMs = 1_500L)
        openingWatchdog.onUserSpeechEnd(nowMs = 3_000L)
        assertEquals(
            WatchdogAction.NONE,
            openingWatchdog.evaluate(nowMs = 12_999L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
        assertEquals(
            WatchdogAction.TIMEOUT_TOAST,
            openingWatchdog.evaluate(nowMs = 13_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )
    }

    @Test
    fun watchdogSilentTurnIgnored_preservesPostTurnAutoSleepAndAvoidsOpeningTimeoutToast() {
        // 1. Post-turn proactive_audio ignored TV turns must NOT reset 6.5 s / 15 s post-turn auto-sleep
        val postTurn = VoiceSessionWatchdog()
        postTurn.onConnecting(nowMs = 1_000L)
        postTurn.onListeningReady(nowMs = 1_500L)
        postTurn.onServerResponse(nowMs = 2_000L)
        postTurn.onSpeakingEnded(nowMs = 10_000L)

        // Ignored TV turn at t=14_000 must NOT reset idleSilenceSinceMs (10_000) or listeningSinceMs (10_000)
        postTurn.onSilentTurnIgnored(nowMs = 14_000L)
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            postTurn.evaluate(nowMs = 16_500L, isConnecting = false, isSpeakingOut = false, micSpeaking = false, micLastSpeechMs = 0L, micSilenceStartMs = 0L),
        )

        // 2. Opening-turn proactive_audio ignored noise must silently AUTO_SLEEP instead of TIMEOUT_TOAST
        val openingIgnored = VoiceSessionWatchdog()
        openingIgnored.onConnecting(nowMs = 1_000L)
        openingIgnored.onListeningReady(nowMs = 1_500L)
        openingIgnored.onUserSpeechEnd(nowMs = 3_000L)
        openingIgnored.onSilentTurnIgnored(nowMs = 3_500L)
        assertEquals(
            WatchdogAction.AUTO_SLEEP,
            openingIgnored.evaluate(nowMs = 33_000L, isConnecting = false, isSpeakingOut = false, micSpeaking = true, micLastSpeechMs = 33_000L, micSilenceStartMs = 0L),
        )
    }
}
