package com.precor.treadmill.ui.screens.running

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class ProgramPositionClockTest {

    private companion object {
        const val SEC = 1_000_000_000L
        const val FRAME_NS = 16_666_667L // ~60 fps
    }

    private fun advanceFrames(clock: ProgramPositionClock, startNs: Long, durationSec: Double): Double {
        val endNs = startNs + (durationSec * SEC).toLong()
        var t = startNs
        var pos = clock.position
        while (t < endNs) {
            t = minOf(t + FRAME_NS, endNs)
            pos = clock.tick(t)
        }
        return pos
    }

    @Test
    fun `advancing 2_5s and 5_0s with zero server updates decrements countdown smoothly with no stall or backward snap`() {
        val total = 600.0
        val clock = ProgramPositionClock(
            totalDuration = total,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )

        // Track displayed countdown seconds at every 1.0s mark across a 5.0s WS outage.
        val countdownTexts = mutableListOf<String>()
        var prevPos = clock.position
        for (sec in 1..5) {
            val pos = advanceFrames(clock, (sec - 1) * SEC, 1.0)
            assertTrue("Position must advance monotonically at ${sec}s: prev=$prevPos cur=$pos", pos > prevPos + 0.95)
            prevPos = pos
            countdownTexts += runningTimer(
                countUpElapsedSeconds = pos,
                programElapsedSeconds = pos,
                totalDurationSeconds = total,
                mode = TimerMode.COUNT_DOWN,
            ).text
        }

        // At 2.5s and 5.0s, position must match real elapsed wall time (no 1.11s asymptote stall, no 3.0s rewind!)
        assertEquals(15.0, prevPos, 0.02)
        assertEquals(listOf("9:49", "9:48", "9:47", "9:46", "9:45"), countdownTexts)

        // Also check 2.5s mid-outage directly
        val clock25 = ProgramPositionClock(
            totalDuration = total,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )
        val pos25 = advanceFrames(clock25, 0L, 2.5)
        assertEquals(12.5, pos25, 0.02)
    }

    @Test
    fun `late server update after 4_0s at matching real position causes zero jump or rewind`() {
        val clock = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )

        val beforeUpdate = advanceFrames(clock, 0L, 4.0)
        assertEquals(14.0, beforeUpdate, 0.02)

        clock.onServerUpdate(
            serverPosition = 14.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = 4 * SEC,
        )
        val rightAfter = clock.tick(4 * SEC)
        assertEquals(beforeUpdate, rightAfter, 0.02)

        val afterAnotherSec = advanceFrames(clock, 4 * SEC, 1.0)
        assertEquals(15.0, afterAnotherSec, 0.02)
    }

    @Test
    fun `duplicate server integer-second frames do not pull clock backward or stall countdown`() {
        val clock = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )

        val at09 = advanceFrames(clock, 0L, 0.9)
        assertEquals(10.9, at09, 0.02)

        // Server repeats 10.0 at t=0.9s
        clock.onServerUpdate(
            serverPosition = 10.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = (0.9 * SEC).toLong(),
        )
        val at15 = advanceFrames(clock, (0.9 * SEC).toLong(), 0.6)
        assertEquals(11.5, at15, 0.02)
    }

    @Test
    fun `slight positive and negative drift blend smoothly without jitter or backward flicker`() {
        // Positive drift (+0.4s ahead on server)
        val fastServer = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )
        advanceFrames(fastServer, 0L, 1.0)
        fastServer.onServerUpdate(
            serverPosition = 11.4,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = 1 * SEC,
        )
        // Must not jump immediately to 11.4 on the very next frame
        val oneFrameLater = fastServer.tick(1 * SEC + FRAME_NS)
        assertTrue("Drift must blend, not jump to 11.4 immediately: $oneFrameLater", oneFrameLater < 11.15)
        assertTrue("Position must still move forward: $oneFrameLater", oneFrameLater > 11.01)

        // Negative drift (-0.4s behind on server): must never step backward
        val slowServer = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )
        var prev = advanceFrames(slowServer, 0L, 1.0)
        slowServer.onServerUpdate(
            serverPosition = 10.6,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = 1 * SEC,
        )
        var t = 1 * SEC
        repeat(60) {
            t += FRAME_NS
            val cur = slowServer.tick(t)
            assertTrue("Negative drift must never pull position backward: prev=$prev cur=$cur", cur >= prev)
            prev = cur
        }
        // Converged closer to 11.6 than unblended 12.0
        assertTrue("Expected smooth negative drift convergence (< 11.98), got $prev", prev < 11.98)
    }

    @Test
    fun `skip prev extend and reset snap immediately`() {
        val clock = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )
        advanceFrames(clock, 0L, 1.0)

        // Skip forward (> 3s jump)
        clock.onServerUpdate(
            serverPosition = 70.0,
            currentInterval = 1,
            advancing = true,
            completed = false,
            nowNanos = 1 * SEC,
        )
        assertEquals(70.0, clock.tick(1 * SEC), 1e-6)

        // Prev to earlier interval even with small delta (< 3s)
        advanceFrames(clock, 1 * SEC, 0.5)
        clock.onServerUpdate(
            serverPosition = 68.5,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = (1.5 * SEC).toLong(),
        )
        assertEquals(68.5, clock.tick((1.5 * SEC).toLong()), 1e-6)

        // Prev / restart within the same interval (serverPosition drops)
        advanceFrames(clock, (1.5 * SEC).toLong(), 1.0)
        clock.onServerUpdate(
            serverPosition = 67.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = (2.5 * SEC).toLong(),
        )
        assertEquals(67.0, clock.tick((2.5 * SEC).toLong()), 1e-6)

        // Reset to 0
        clock.onServerUpdate(
            serverPosition = 0.0,
            currentInterval = 0,
            advancing = false,
            completed = false,
            nowNanos = 3 * SEC,
        )
        assertEquals(0.0, clock.tick(3 * SEC), 1e-6)
    }

    @Test
    fun `pause stop and completed freeze immediately at exact server position and resume cleanly`() {
        val clock = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )
        advanceFrames(clock, 0L, 2.0)

        // Pause at serverPosition = 12.25
        clock.onServerUpdate(
            serverPosition = 12.25,
            currentInterval = 0,
            advancing = false,
            completed = false,
            nowNanos = 2 * SEC,
        )
        assertEquals(12.25, clock.tick(2 * SEC), 1e-6)
        assertEquals(12.25, advanceFrames(clock, 2 * SEC, 5.0), 1e-6)

        // Resume at t=7s
        clock.onServerUpdate(
            serverPosition = 12.25,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = 7 * SEC,
        )
        assertEquals(14.25, advanceFrames(clock, 7 * SEC, 2.0), 0.02)

        // Complete
        clock.onServerUpdate(
            serverPosition = 600.0,
            currentInterval = 2,
            advancing = false,
            completed = true,
            nowNanos = 9 * SEC,
        )
        assertEquals(600.0, advanceFrames(clock, 9 * SEC, 3.0), 1e-6)
    }

    @Test
    fun `delayed queued forward tick after 4_5s ws gap does not rewind countdown and catch-up reconciles smoothly`() {
        val clock = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )

        // 4.5s /ws outage: extrapolated position reaches ~14.5s
        val at45 = advanceFrames(clock, 0L, 4.5)
        assertEquals(14.5, at45, 0.02)

        // Queued delayed forward tick (11.0 > lastServerPosition 10.0, delta = -3.5s) arrives first
        val tDelayed = (4.5 * SEC).toLong()
        clock.onServerUpdate(
            serverPosition = 11.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = tDelayed,
        )
        val afterDelayed = clock.tick(tDelayed)
        assertTrue(
            "Delayed forward tick must NOT snap backward from $at45 to 11.0 (got $afterDelayed)",
            afterDelayed >= at45 - 1e-6,
        )

        // 7ms later (matching #146's 7.3ms recovery pair), catch-up tick 15.0 arrives
        val tCatchup = tDelayed + 7_000_000L
        clock.onServerUpdate(
            serverPosition = 15.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = tCatchup,
        )
        val afterCatchup = clock.tick(tCatchup)
        assertTrue("Catch-up tick must not move backward: $afterCatchup", afterCatchup >= afterDelayed - 1e-6)
        val oneSecLater = advanceFrames(clock, tCatchup, 1.0)
        assertTrue("Clock should continue tracking near 16.0s smoothly, got $oneSecLater", oneSecLater in 15.2..16.2)
    }

    @Test
    fun `live extend and shorten update totalDuration without rewinding extrapolated position`() {
        val clock = ProgramPositionClock(
            totalDuration = 600.0,
            initialPosition = 10.0,
            initialInterval = 0,
            initialAdvancing = true,
            initialCompleted = false,
            initialTimeNs = 0L,
        )

        val beforeExtend = advanceFrames(clock, 0L, 2.5)
        assertEquals(12.5, beforeExtend, 0.02)

        // Extend +60s while serverMd is still at 10.0 (no new 1s tick yet)
        clock.onServerUpdate(
            serverPosition = 10.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = (2.5 * SEC).toLong(),
            totalDuration = 660.0,
        )
        val afterExtend = clock.tick((2.5 * SEC).toLong())
        assertEquals("Extend must preserve extrapolated position", beforeExtend, afterExtend, 1e-6)
        // Countdown immediately reflects +60s extra duration
        assertEquals(
            "10:48",
            runningTimer(afterExtend, afterExtend, 660.0, TimerMode.COUNT_DOWN).text,
        )

        // Shorten -120s (660 -> 540) while advancing
        val beforeShorten = advanceFrames(clock, (2.5 * SEC).toLong(), 1.0)
        assertEquals(13.5, beforeShorten, 0.02)
        clock.onServerUpdate(
            serverPosition = 10.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = (3.5 * SEC).toLong(),
            totalDuration = 540.0,
        )
        val afterShorten = clock.tick((3.5 * SEC).toLong())
        assertEquals("Shorten above current position must not rewind", beforeShorten, afterShorten, 1e-6)

        // Shorten below current position (540 -> 12.0) clamps cleanly to new maxPosition
        clock.onServerUpdate(
            serverPosition = 12.0,
            currentInterval = 0,
            advancing = true,
            completed = false,
            nowNanos = (3.5 * SEC).toLong(),
            totalDuration = 12.0,
        )
        assertEquals(12.0, clock.tick((3.5 * SEC).toLong()), 1e-6)
    }

    @Test
    fun `RidgelineHud uses ProgramPositionClock without restarting clock on route duration edits`() {
        val hudSource = File(
            "src/main/java/com/precor/treadmill/ui/screens/running/RidgelineHud.kt",
        ).readText()

        assertTrue("RidgelineHud must use ProgramPositionClock", hudSource.contains("ProgramPositionClock("))
        assertTrue("RidgelineHud must feed server updates into clock", hudSource.contains("clock.onServerUpdate("))
        assertTrue("RidgelineHud must pass totalDuration to clock", hudSource.contains("totalDuration = snap.totalDuration"))
        assertTrue("RidgelineHud must advance via clock.tick(", hudSource.contains("clock.tick("))
        assertTrue(
            "Program clock loop must key on advancing (not route duration) and skip withFrameNanos when stopped/paused",
            hudSource.contains("LaunchedEffect(advancing) {\n        if (!advancing) {\n            animatedMd = serverMd\n            return@LaunchedEffect\n        }\n        val firstFrameNs = withFrameNanos"),
        )
        assertFalse(
            "Old static-serverMd spring that stalled at +1.11s must be removed",
            hudSource.contains("val gap = serverMdState.value - animatedMd"),
        )
    }

    @Test
    fun `idle screens gate all infinite animations and frame loops to avoid overnight CPU burn`() {
        val mapSource = File(
            "src/main/java/com/precor/treadmill/ui/screens/running/RidgelineMap.kt",
        ).readText()
        assertTrue(
            "RidgelineMap must only run marker-pulse infinite transition when advancing",
            mapSource.contains("if (advancing) {\n        val pulseT = rememberInfiniteTransition(label = \"marker-pulse\")"),
        )

        val bottomBarSource = File(
            "src/main/java/com/precor/treadmill/ui/screens/running/BottomBar.kt",
        ).readText()
        assertFalse(
            "BottomBar must delegate voice animation to VoiceWaveformGlyph with zero direct infinite transitions",
            bottomBarSource.contains("rememberInfiniteTransition("),
        )

        val navRailSource = File(
            "src/main/java/com/precor/treadmill/ui/components/NavRail.kt",
        ).readText()
        assertFalse(
            "NavRail must delegate voice animation to VoiceWaveformGlyph with zero direct infinite transitions",
            navRailSource.contains("rememberInfiniteTransition("),
        )

        val voiceGlyphSource = File(
            "src/main/java/com/precor/treadmill/ui/components/VoiceGlyph.kt",
        ).readText()
        assertTrue(
            "VoiceWaveformGlyph must return static Canvas before rememberInfiniteTransition when IDLE",
            voiceGlyphSource.indexOf("if (voiceState == VoiceState.IDLE)") in
                1 until voiceGlyphSource.indexOf("rememberInfiniteTransition(label = \"voiceGlyph\")"),
        )

        val voiceOverlaySource = File(
            "src/main/java/com/precor/treadmill/ui/components/VoiceOverlay.kt",
        ).readText()
        assertTrue(
            "VoiceOverlay must only run voicePulse infinite transition inside if (isListening || isProcessing)",
            voiceOverlaySource.contains("if (isListening || isProcessing) {\n                    val infiniteTransition = rememberInfiniteTransition(label = \"voicePulse\")"),
        )

        val metricsRowSource = File(
            "src/main/java/com/precor/treadmill/ui/screens/running/MetricsRow.kt",
        ).readText()
        assertTrue(
            "MetricsRow HeartRateMetric must only run hrPulse infinite transition when bpm > 0 && advancing",
            metricsRowSource.contains("val pulseScale = if (bpm > 0 && advancing) {\n        val pulseDurationMs = max(400, (60_000 / bpm))\n        val infiniteTransition = rememberInfiniteTransition(label = \"hrPulse\")"),
        )
    }
}
