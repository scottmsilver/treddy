package com.precor.treadmill.ui.viewmodel

import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.SessionMessage
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class SessionTransitionTrackerTest {

    private fun sessionMsg(active: Boolean, endReason: String? = null) = SessionMessage(
        active = active,
        elapsed = if (active) 42.0 else 120.0,
        distance = 0.5,
        vertFeet = 10.0,
        calories = 50.0,
        wallStartedAt = "2026-12-01T04:00:00Z",
        endReason = endReason,
    )

    private fun programMsg(running: Boolean, encouragement: String? = null) = ProgramMessage(
        program = null,
        running = running,
        paused = false,
        completed = !running,
        currentInterval = 0,
        intervalElapsed = 0.0,
        totalElapsed = 0.0,
        totalDuration = 600.0,
        encouragement = encouragement,
    )

    @Test
    fun `initial inactive snapshot with stale disconnect or safety_cut emits no toast`() {
        val tracker = SessionTransitionTracker()

        val disconnect = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "disconnect"))
        assertFalse("Initial idle snapshot must not mark sessionEnded", disconnect.sessionEnded)
        assertNull("Initial stale disconnect must not emit toast", disconnect.toastMessage)

        val safetyCut = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "safety_cut"))
        assertFalse(safetyCut.sessionEnded)
        assertNull("Initial stale safety_cut must not emit toast", safetyCut.toastMessage)
    }

    @Test
    fun `live active to inactive disconnect emits toast once and suppresses duplicate snapshots`() {
        val tracker = SessionTransitionTracker()

        // Walk starts
        val started = tracker.onSessionUpdate(sessionMsg(active = true, endReason = null))
        assertFalse(started.sessionEnded)
        assertNull(started.toastMessage)

        // Mid-walk disconnect
        val ended = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "disconnect"))
        assertTrue("Live active->inactive must mark sessionEnded", ended.sessionEnded)
        assertEquals("Belt stopped — treadmill disconnected", ended.toastMessage)

        // Duplicate heartbeats / reconnect snapshots after the transition must NOT re-emit
        val replay1 = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "disconnect"))
        val replay2 = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "disconnect"))
        assertFalse(replay1.sessionEnded)
        assertNull("Duplicate inactive snapshot must not re-emit toast", replay1.toastMessage)
        assertFalse(replay2.sessionEnded)
        assertNull("Reconnect replay must not re-emit toast", replay2.toastMessage)
    }

    @Test
    fun `live safety_cut emits safety cutoff toast and normal user_stop emits no toast`() {
        val tracker = SessionTransitionTracker()

        tracker.onSessionUpdate(sessionMsg(active = true))
        val safetyCut = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "safety_cut"))
        assertTrue(safetyCut.sessionEnded)
        assertEquals("Belt stopped — safety cutoff", safetyCut.toastMessage)

        // Second walk ends normally
        tracker.onSessionUpdate(sessionMsg(active = true))
        val userStop = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "user_stop"))
        assertTrue("Normal stop still marks sessionEnded for stop fence", userStop.sessionEnded)
        assertNull("Normal user_stop must not emit disconnect toast", userStop.toastMessage)

        // Third walk disconnects — alert fires again cleanly
        tracker.onSessionUpdate(sessionMsg(active = true))
        val secondDisconnect = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "disconnect"))
        assertTrue(secondDisconnect.sessionEnded)
        assertEquals("Belt stopped — treadmill disconnected", secondDisconnect.toastMessage)
    }

    @Test
    fun `reset prevents active session on prior server from firing toast on new idle server`() {
        val tracker = SessionTransitionTracker()

        tracker.onSessionUpdate(sessionMsg(active = true))
        tracker.reset()

        val initialOnNewServer = tracker.onSessionUpdate(sessionMsg(active = false, endReason = "disconnect"))
        assertFalse(initialOnNewServer.sessionEnded)
        assertNull(initialOnNewServer.toastMessage)
    }

    @Test
    fun `stale program encouragement on inactive snapshot is ignored and live duplicates are suppressed`() {
        val tracker = SessionTransitionTracker()

        assertNull(tracker.onProgramUpdate(programMsg(running = false, encouragement = "Halfway there!")))
        assertEquals("Halfway there!", tracker.onProgramUpdate(programMsg(running = true, encouragement = "Halfway there!")))
        assertNull("Consecutive duplicate encouragement replay must not re-fire", tracker.onProgramUpdate(programMsg(running = true, encouragement = "Halfway there!")))
        assertEquals("Almost there!", tracker.onProgramUpdate(programMsg(running = true, encouragement = "Almost there!")))
        assertNull(tracker.onProgramUpdate(programMsg(running = false, encouragement = "Almost there!")))
    }

    @Test
    fun `repeated one-shot encouragement alert surfaces again after intervening null frame`() {
        val tracker = SessionTransitionTracker()
        val alert = "Console took over — paused"

        assertEquals(alert, tracker.onProgramUpdate(programMsg(running = true, encouragement = alert)))
        assertNull("Normal frame with null encouragement clears dedupe state", tracker.onProgramUpdate(programMsg(running = true, encouragement = null)))
        assertEquals("Second identical alert later in same workout must surface", alert, tracker.onProgramUpdate(programMsg(running = true, encouragement = alert)))
    }

    @Test
    fun `TreadmillViewModel routes session and program alerts through SessionTransitionTracker`() {
        val vmSource = File(
            "src/main/java/com/precor/treadmill/ui/viewmodel/TreadmillViewModel.kt",
        ).readText()

        assertTrue(
            "TreadmillViewModel must hold a SessionTransitionTracker",
            vmSource.contains("private val sessionTransitions = SessionTransitionTracker()"),
        )
        val serverUrlCollector = vmSource
            .substringAfter("prefs.serverUrl")
            .substringBefore("webSocket.messages.collect")
        assertTrue("serverUrl switch must reset sessionTransitions", serverUrlCollector.contains("sessionTransitions.reset()"))
        assertTrue("serverUrl switch must clear stale _encouragement", serverUrlCollector.contains("_encouragement.value = null"))

        val sessionHandler = vmSource
            .substringAfter("private fun handleSessionUpdate(")
            .substringBefore("private fun handleProgramUpdate(")
        assertTrue(
            "handleSessionUpdate must delegate to sessionTransitions.onSessionUpdate(msg)",
            sessionHandler.contains("val transition = sessionTransitions.onSessionUpdate(msg)"),
        )
        assertTrue(
            "transition.sessionEnded must gate stopGeneration and toast emission",
            sessionHandler.contains("if (transition.sessionEnded)") &&
                sessionHandler.contains("stopGeneration.incrementAndGet()") &&
                sessionHandler.contains("transition.toastMessage?.let { _toast.tryEmit(it) }"),
        )
        assertFalse(
            "handleSessionUpdate must not unconditionally emit on !msg.active && msg.endReason != null",
            sessionHandler.contains("if (!msg.active && msg.endReason != null)"),
        )

        val programHandler = vmSource
            .substringAfter("private fun handleProgramUpdate(")
            .substringBefore("private fun handleConnectionUpdate(")
        assertTrue(
            "handleProgramUpdate must filter encouragement through sessionTransitions.onProgramUpdate(msg)",
            programHandler.contains("sessionTransitions.onProgramUpdate(msg)"),
        )
        assertTrue(
            "handleProgramUpdate must clear _encouragement when !msg.running",
            programHandler.contains("if (!msg.running)") && programHandler.contains("_encouragement.value = null"),
        )
    }
}
