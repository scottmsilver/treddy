package com.precor.treadmill.ui.navigation

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class IdleReturnTest {
    private fun eligible(
        route: String = Routes.RUNNING,
        beltMoving: Boolean = false,
        running: Boolean = true,
        paused: Boolean = true,
        voice: Boolean = false,
        sheet: Boolean = false,
    ) = idleReturnEligible(route, beltMoving, running, paused, voice, sheet)

    @Test
    fun pausedOrFinishedRunScreenCountsDown() {
        assertTrue(eligible(running = true, paused = true))
        assertTrue(eligible(running = false, paused = false))
    }

    @Test
    fun aWalkInProgressNeverTimesOut() {
        assertFalse(eligible(running = true, paused = false))
        // Paused program but the console is still driving the belt.
        assertFalse(eligible(beltMoving = true))
    }

    @Test
    fun homeTimesOutToo() {
        // Paused workout left on Home, and an empty Home with nothing loaded.
        assertTrue(eligible(route = Routes.LOBBY, running = true, paused = true))
        assertTrue(eligible(route = Routes.LOBBY, running = false, paused = false))
        assertFalse(eligible(route = Routes.LOBBY, running = true, paused = false))
        assertFalse(eligible(route = Routes.LOBBY, beltMoving = true))
    }

    @Test
    fun onlyHomeAndRunAndOnlyWhenNobodyIsUsingIt() {
        assertFalse(eligible(route = Routes.PROFILES))
        assertFalse(eligible(route = Routes.SETUP))
        assertFalse(eligible(route = Routes.DEBUG))
        assertFalse(eligible(voice = true))
        assertFalse(eligible(sheet = true))
    }

    @Test
    fun remainingTimeCountsFromTheLastTouch() {
        assertEquals(IDLE_RETURN_MS, idleRemainingMs(nowMs = 1_000, lastActivityMs = 1_000))
        assertEquals(IDLE_RETURN_MS - 60_000, idleRemainingMs(nowMs = 61_000, lastActivityMs = 1_000))
        assertEquals(0L, idleRemainingMs(nowMs = IDLE_RETURN_MS + 10_000, lastActivityMs = 0))
    }
}
