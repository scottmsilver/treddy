package com.precor.treadmill.voice.system1

import android.speech.tts.TextToSpeech
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class LocalVoiceFeedbackTest {

    private class FakeTtsHandle(
        override val defaultEnginePackage: String? = "com.google.android.tts",
        var speakResult: Int = TextToSpeech.SUCCESS,
    ) : TtsEngineHandle {
        var onStartCb: ((String?) -> Unit)? = null
        var onFinishedCb: ((String?) -> Unit)? = null
        var stopped = 0
        var shutdowns = 0
        val spoken = mutableListOf<Pair<String, String>>()

        override fun configure(onStart: (String?) -> Unit, onFinished: (String?) -> Unit) {
            onStartCb = onStart
            onFinishedCb = onFinished
        }

        override fun speak(phrase: String, utteranceId: String): Int {
            spoken += phrase to utteranceId
            return speakResult
        }

        override fun stop() {
            stopped++
        }

        override fun shutdown() {
            shutdowns++
        }
    }

    @Test
    fun packageUpdate_rebindsTtsEngineAndClearsStuckSpeakingState() {
        val handles = mutableListOf<FakeTtsHandle>()
        val initCallbacks = mutableListOf<(Int) -> Unit>()
        var onPackageChanged: ((String) -> Unit)? = null
        var observerClosed = false
        val playbackEvents = mutableListOf<Boolean>()
        val pendingDelayed = mutableListOf<Pair<Long, () -> Unit>>()

        val feedback = LocalVoiceFeedback(
            onSpeechPlaybackChanged = { playbackEvents += it },
            ttsFactory = { onInit ->
                initCallbacks += onInit
                FakeTtsHandle().also { handles += it }
            },
            scheduleDelayed = { delayMs, action -> pendingDelayed += delayMs to action },
            registerPackageObserver = { cb ->
                onPackageChanged = cb
                AutoCloseable { observerClosed = true }
            },
        )

        // Complete initial bind
        assertEquals(1, handles.size)
        initCallbacks[0].invoke(TextToSpeech.SUCCESS)
        assertTrue(feedback.isTtsReady)

        // Start speaking an utterance, then Play Store updates com.google.android.tts mid-utterance!
        assertTrue(feedback.speakConfirmation("Paused"))
        assertTrue(feedback.isSpeakingNow)
        assertEquals(listOf(true), playbackEvents)

        onPackageChanged!!.invoke("com.google.android.tts")
        assertFalse("TTS must mark not-ready immediately on package update", feedback.isTtsReady)
        assertEquals(1, pendingDelayed.size)
        assertEquals(LocalVoiceFeedback.PACKAGE_REBIND_DELAY_MS, pendingDelayed[0].first)

        // Fire debounced rebind -> old engine shut down, stuck speaking flag cleared to false!
        pendingDelayed[0].second.invoke()
        assertEquals(2, handles.size)
        assertEquals(1, handles[0].shutdowns)
        assertFalse("Mid-utterance rebind must clear isSpeakingNow", feedback.isSpeakingNow)
        assertEquals(listOf(true, false), playbackEvents)

        // Stale init callback from old handle[0] must be ignored
        initCallbacks[0].invoke(TextToSpeech.SUCCESS)
        assertFalse(feedback.isTtsReady)

        // New handle[1] completes init -> ready again and speaks cleanly!
        initCallbacks[1].invoke(TextToSpeech.SUCCESS)
        assertTrue(feedback.isTtsReady)
        assertTrue(feedback.speakConfirmation("Stopped"))
        assertEquals("Stopped", handles[1].spoken.single().first)

        feedback.close()
        assertTrue(observerClosed)
        assertEquals(1, handles[1].shutdowns)
    }

    @Test
    fun speakError_fallsBackToEarconAndSelfHealsOnNextCommand() {
        val handles = mutableListOf<FakeTtsHandle>()
        val playbackEvents = mutableListOf<Boolean>()
        var earcons = 0

        val feedback = LocalVoiceFeedback(
            onSpeechPlaybackChanged = { playbackEvents += it },
            ttsFactory = { onInit ->
                val handle = FakeTtsHandle(
                    speakResult = if (handles.isEmpty()) TextToSpeech.ERROR else TextToSpeech.SUCCESS,
                )
                handles += handle
                onInit(TextToSpeech.SUCCESS)
                handle
            },
            playEarconAction = { earcons++ },
            scheduleDelayed = { _, action -> action() },
        )

        // First handle's Binder is dead (returns ERROR) -> falls back to earcon, emits false, immediately rebinds
        assertFalse(feedback.speakConfirmation("4.5"))
        assertEquals(1, earcons)
        assertEquals(listOf(true, false), playbackEvents)
        assertEquals(2, handles.size)
        assertEquals(1, handles[0].shutdowns)
        assertTrue("Rebound engine should now be ready", feedback.isTtsReady)

        // Next command succeeds on fresh engine!
        assertTrue(feedback.speakConfirmation("5.0"))
        assertEquals(2, earcons)
        assertEquals("5.0", handles[1].spoken.single().first)
        feedback.close()
    }

    @Test
    fun irrelevantPackageUpdates_doNotRebindTts() {
        var bindCount = 0
        var onPackageChanged: ((String) -> Unit)? = null
        val feedback = LocalVoiceFeedback(
            ttsFactory = { onInit ->
                bindCount++
                FakeTtsHandle().also { onInit(TextToSpeech.SUCCESS) }
            },
            registerPackageObserver = { cb ->
                onPackageChanged = cb
                AutoCloseable {}
            },
        )
        assertEquals(1, bindCount)
        onPackageChanged!!.invoke("com.android.chrome")
        onPackageChanged!!.invoke("com.google.android.gms")
        assertEquals(1, bindCount)
        assertTrue(feedback.isTtsReady)
        feedback.close()
    }

    @Test
    fun synchronousInitInsideFactory_setsReadyWithZeroLostWakeup_andUtteranceTimeoutRecoversStuckBinder() {
        val handles = mutableListOf<FakeTtsHandle>()
        val playbackEvents = mutableListOf<Boolean>()
        var scheduledTimeout: (() -> Unit)? = null

        val feedback = LocalVoiceFeedback(
            onSpeechPlaybackChanged = { playbackEvents += it },
            ttsFactory = { onInit ->
                val h = FakeTtsHandle()
                handles += h
                // Fire onInit synchronously BEFORE ttsFactory returns (exercises BindSlot.pendingStatus)
                onInit(TextToSpeech.SUCCESS)
                h
            },
            scheduleUtteranceTimeout = { delayMs, action ->
                assertEquals(LocalVoiceFeedback.UTTERANCE_TIMEOUT_MS, delayMs)
                scheduledTimeout = action
            },
        )

        assertTrue("Synchronous onInit(SUCCESS) must become ready immediately", feedback.isTtsReady)
        assertTrue(feedback.speakConfirmation("Paused"))
        assertTrue(feedback.isSpeakingNow)
        assertEquals(listOf(true), playbackEvents)

        // Simulate dead TTS Binder never firing onDone -> bounded timeout clears speaking & rebinds
        scheduledTimeout!!.invoke()
        assertFalse("Utterance timeout must clear stuck isSpeakingNow", feedback.isSpeakingNow)
        assertEquals(listOf(true, false), playbackEvents)
        assertEquals("Utterance timeout must rebind a fresh TTS engine", 2, handles.size)
        assertEquals(1, handles[0].shutdowns)
        assertTrue(feedback.isTtsReady)

        feedback.close()
    }
}
