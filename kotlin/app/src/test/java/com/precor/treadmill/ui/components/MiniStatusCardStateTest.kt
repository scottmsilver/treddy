package com.precor.treadmill.ui.components

import org.junit.Assert.assertEquals
import org.junit.Test

class MiniStatusCardStateTest {
    @Test
    fun runningProgramIsLive() {
        assertEquals(RunPhase.LIVE, runPhase(programRunning = true, programPaused = false, programCompleted = false, beltMoving = true))
    }

    @Test
    fun pausedProgramIsPaused() {
        assertEquals(RunPhase.PAUSED, runPhase(programRunning = true, programPaused = true, programCompleted = false, beltMoving = false))
    }

    @Test
    fun stoppedSessionWithBeltStillIsDone() {
        // The tablet case: run stopped (Start Over showing), session still open, belt at 0.
        assertEquals(RunPhase.DONE, runPhase(programRunning = false, programPaused = false, programCompleted = false, beltMoving = false))
    }

    @Test
    fun completedProgramIsDone() {
        assertEquals(RunPhase.DONE, runPhase(programRunning = false, programPaused = false, programCompleted = true, beltMoving = false))
    }

    @Test
    fun beltDrivenFromTheConsoleWithNoProgramIsLive() {
        assertEquals(RunPhase.LIVE, runPhase(programRunning = false, programPaused = false, programCompleted = false, beltMoving = true))
    }
}
