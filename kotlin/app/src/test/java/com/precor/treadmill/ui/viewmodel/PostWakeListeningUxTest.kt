package com.precor.treadmill.ui.viewmodel

import com.precor.treadmill.data.remote.StopFence
import com.precor.treadmill.data.remote.TreadmillApi
import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.voice.system1.LocalVoiceFeedback
import com.precor.treadmill.voice.system1.System1Intent
import com.precor.treadmill.voice.system1.System1ParsedSlot
import com.precor.treadmill.voice.system1.System1UtteranceEngine
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.lang.reflect.Proxy
import java.util.concurrent.atomic.AtomicInteger

class PostWakeListeningUxTest {

    private fun fakeApi(stopCalls: AtomicInteger = AtomicInteger(0)): TreadmillApi =
        Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "stopProgram" -> {
                    stopCalls.incrementAndGet()
                    ProgramMessage()
                }
                else -> error("Unexpected API call in test: ${method.name}")
            }
        } as TreadmillApi

    private fun newViewModel(
        stopCalls: AtomicInteger = AtomicInteger(0),
        stopFence: StopFence = StopFence(),
    ): VoiceViewModel {
        val vm = VoiceViewModel(
            api = fakeApi(stopCalls),
            okHttpClient = OkHttpClient(),
            prefs = null,
            geminiDirectClient = null,
            stopFence = stopFence,
            clockMs = { 10_000L },
        )
        vm.setVoiceInputEnabled(true)
        return vm
    }

    @Test
    fun `enterPostWakeListening lights up LISTENING immediately and exit returns to IDLE`() {
        val vm = newViewModel()
        assertEquals(VoiceState.IDLE, vm.voiceState.value)
        assertFalse(vm.isPostWakeListening)

        assertTrue(vm.enterPostWakeListening())
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)
        assertTrue(vm.isPostWakeListening)

        // Second enter while already listening is cleanly rejected
        assertFalse(vm.enterPostWakeListening())
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        assertTrue(vm.exitPostWakeListening())
        assertEquals(VoiceState.IDLE, vm.voiceState.value)
        assertFalse(vm.isPostWakeListening)

        // Idempotent no-op when already idle
        assertFalse(vm.exitPostWakeListening())
        assertEquals(VoiceState.IDLE, vm.voiceState.value)
    }

    @Test
    fun `tapping orb during post-wake listening immediately cancels back to IDLE`() {
        val vm = newViewModel()
        assertTrue(vm.enterPostWakeListening())
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        vm.toggle()

        assertEquals(VoiceState.IDLE, vm.voiceState.value)
        assertFalse(vm.isPostWakeListening)
    }

    @Test
    fun `dismiss and onActivityPaused reset post-wake LISTENING cleanly to IDLE`() {
        val vm = newViewModel()

        assertTrue(vm.enterPostWakeListening())
        vm.dismissVoiceSession()
        assertEquals(VoiceState.IDLE, vm.voiceState.value)
        assertFalse(vm.isPostWakeListening)

        assertTrue(vm.enterPostWakeListening())
        vm.onActivityPaused()
        assertEquals(VoiceState.IDLE, vm.voiceState.value)
        assertFalse(vm.isPostWakeListening)
    }

    @Test
    fun `local STOP during post-wake listening clears orb, trips StopFence, and stops treadmill`() = runBlocking {
        val stopCalls = AtomicInteger(0)
        val stopFence = StopFence()
        val vm = newViewModel(stopCalls = stopCalls, stopFence = stopFence)
        val beforeGen = stopFence.current()

        assertTrue(vm.enterPostWakeListening())
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        val spoken = vm.executeLocalSystem1Command(System1Intent.STOP, System1ParsedSlot.None)

        assertEquals("Stopped", spoken)
        assertEquals(1, stopCalls.get())
        assertTrue(stopFence.isStale(beforeGen))
        assertEquals(VoiceState.IDLE, vm.voiceState.value)
        assertFalse(vm.isPostWakeListening)
    }

    @Test
    fun `escalate handoff atomically transfers ownership from post-wake to Gemini Live`() {
        val vm = newViewModel()
        assertTrue(vm.enterPostWakeListening())
        assertTrue(vm.isPostWakeListening)
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        // Atomic handoff accepts postWakeListening even though voiceState == LISTENING
        assertTrue(vm.claimWakeActivationLocked(initialStopGeneration = 7L))
        assertFalse(vm.isPostWakeListening)

        // Once Gemini Live owns the session (userActivated == true), a late exitPostWakeListening
        // must NOT clobber the active session or drop voiceState back to IDLE.
        assertFalse(vm.exitPostWakeListening())
        assertEquals(VoiceState.LISTENING, vm.voiceState.value)

        // Duplicate wake claim while already active is rejected
        assertFalse(vm.claimWakeActivationLocked(initialStopGeneration = 8L))
    }

    @Test
    fun `earcon volume, post-wake timeout, and MainActivity post-wake wiring match spec`() {
        assertTrue(
            "Wake ack earcon must be clearly audible on ToneGenerator's logarithmic scale (>= 75)",
            LocalVoiceFeedback.EARCON_VOLUME >= 75,
        )
        assertTrue(
            "Wake ack earcon blanking must cover 128 ms AudioCapture chunk-end timestamp + tone + tail (>= 260 ms)",
            System1UtteranceEngine.POST_WAKE_EARCON_BLANK_MS >= 260L &&
                LocalVoiceFeedback.EARCON_DURATION_MS + 128L < System1UtteranceEngine.POST_WAKE_EARCON_BLANK_MS,
        )
        assertEquals(5_000L, System1UtteranceEngine.POST_WAKE_NO_SPEECH_TIMEOUT_MS)

        val activity = File("src/main/java/com/precor/treadmill/MainActivity.kt").readText()
        assertTrue(
            "MainActivity must enter post-wake LISTENING before starting System 1 post-wake capture",
            activity.indexOf("voiceViewModel.enterPostWakeListening()") in 0 until activity.indexOf("activeSys1.beginPostWakeCapture("),
        )
        assertTrue(
            "MainActivity must handle DismissSession silently on post_wake_silence_timeout without chiming",
            activity.contains("if (decision.reason != \"post_wake_silence_timeout\")"),
        )
        assertTrue(
            "MainActivity must bypass Stage 2 at >= 0.96 and verify borderline spikes with WakeWordSecondStageVerifier",
            activity.contains("WakeWordSecondStageVerifier.BYPASS_SCORE_THRESHOLD") &&
                activity.contains("WakeWordSecondStageVerifier.verify(") &&
                activity.contains("WAKE_WORD_STAGE2_REJECTED"),
        )
        assertTrue(
            "MainActivity must guard against overlapping Stage 2 verifications and check StopFence before lighting orb",
            activity.contains("if (wakeWordStage2InFlight) return@collect") &&
                activity.contains("stopFence.isStale(wakeStopGen)"),
        )
        assertTrue(
            "MainActivity must preserve audio tap during local post-wake LISTENING state",
            activity.contains("else if (isPostWakeNow)"),
        )
        assertTrue(
            "MainActivity must drop stale post-wake results if user cancelled post-wake listening",
            activity.contains("if (!inPostWakeUi) return@collect"),
        )
        assertTrue(
            "MainActivity must never drop hands-free safety STOP/PAUSE racing enterPostWakeListening()",
            activity.contains("val allowHandsFreeDuringPostWake = inPostWakeUi && isSafetyStopOrPause"),
        )
        assertTrue(
            "MainActivity must deduplicate wakeWordSensitivity emissions to avoid resetting hands-free System 1",
            activity.contains("store.prefs.map { it.wakeWordSensitivity }.distinctUntilChanged().collect"),
        )
        assertTrue(
            "MainActivity must exit post-wake LISTENING on dead AudioRecord",
            activity.substringAfter("onDeadAudioCapture = {").substringBefore(") { pcmBytes")
                .contains("voiceViewModel.exitPostWakeListening()"),
        )
        val voiceVm = File("src/main/java/com/precor/treadmill/ui/viewmodel/VoiceViewModel.kt").readText()
        val enterBody = voiceVm
            .substringAfter("fun enterPostWakeListening()")
            .substringBefore("fun exitPostWakeListening()")
        assertTrue(
            "enterPostWakeListening must emit _voiceState.value strictly outside gate.runIfActive",
            enterBody.lastIndexOf("_voiceState.value = VoiceState.LISTENING") > enterBody.lastIndexOf("gate.runIfActive"),
        )
    }

    @Test
    fun `updateTreadmillState enriches stateContext with calories, distance, elapsed, remaining, HR, and user weight`() {
        val vm = newViewModel()
        val status = com.precor.treadmill.data.remote.models.StatusMessage(
            proxy = false,
            emulate = true,
            emuSpeed = 60,
            emuSpeedMph = 6.0,
            emuIncline = 4.0,
            treadmillConnected = true,
        )
        val prog = com.precor.treadmill.data.remote.models.Program(
            name = "Hill Builder",
            intervals = listOf(
                com.precor.treadmill.data.remote.models.Interval("Climb", 600.0, 6.0, 4.0),
                com.precor.treadmill.data.remote.models.Interval("Cool Down", 300.0, 3.0, 0.0),
            ),
        )
        val programMsg = ProgramMessage(
            program = prog,
            running = true,
            paused = false,
            currentInterval = 0,
            intervalElapsed = 180.0,
            totalElapsed = 180.0,
            totalDuration = 900.0,
        )

        vm.updateTreadmillState(
            status = status,
            program = programMsg,
            sessionActive = true,
            sessionElapsed = 180.0,
            sessionDistance = 0.30,
            sessionVertFeet = 64.0,
            sessionCalories = 48.0,
            heartRate = 148,
            userWeightLbs = 175.0,
            vestWeightLbs = 0.0,
        )

        val ctx = vm.currentStateContext
        assertTrue("Context must include speed: $ctx", "Speed: 6.0 mph" in ctx)
        assertTrue("Context must include incline: $ctx", "Incline: 4.0%" in ctx)
        assertTrue("Context must include program remaining/elapsed: $ctx", "Program remaining: 12:00 (elapsed 3:00 of 15:00)" in ctx)
        assertTrue("Context must include session elapsed: $ctx", "Session elapsed: 3:00" in ctx)
        assertTrue("Context must include session distance: $ctx", "Session distance: 0.30 mi" in ctx)
        assertTrue("Context must include session elevation: $ctx", "Session elevation: 64 ft" in ctx)
        assertTrue("Context must include session calories: $ctx", "Session calories: 48 kcal" in ctx)
        assertTrue("Context must include heart rate when > 0: $ctx", "Heart rate: 148 bpm" in ctx)
        assertTrue("Context must include user weight: $ctx", "User weight: 175 lbs" in ctx)

        // When weight is unset and HR is 0, fallback guidance is included and HR is omitted
        vm.updateTreadmillState(
            status = status,
            program = ProgramMessage(),
            sessionActive = false,
            heartRate = 0,
            userWeightLbs = null,
        )
        val unsetCtx = vm.currentStateContext
        assertTrue("Unset weight must instruct ~170 lbs estimate: $unsetCtx", "User weight: unset (use ~170 lbs estimate)" in unsetCtx)
        assertFalse("Heart rate 0 must be omitted: $unsetCtx", "Heart rate:" in unsetCtx)

        val navSource = File("src/main/java/com/precor/treadmill/ui/navigation/AppNavigation.kt").readText()
        assertTrue(
            "AppNavigation must forward session calories/distance/elapsed/HR and activeProfile weight to VoiceViewModel",
            navSource.contains("sessionCalories = sessionState.calories") &&
                navSource.contains("userWeightLbs = activeProfile?.weightLbs"),
        )
    }
}
