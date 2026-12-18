package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import com.precor.treadmill.data.remote.models.ProgramMessage
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ActiveRunTimelineStateTest {

    private fun hamstringProgram(): Program = Program(
        name = "Hamstring Stretch",
        manual = false,
        intervals = listOf(
            Interval(name = "Warm-up", duration = 600.0, speed = 2.5, incline = 1.0),
            Interval(name = "Gentle Hill", duration = 600.0, speed = 3.0, incline = 2.5),
            Interval(name = "Steady Walk", duration = 1200.0, speed = 3.2, incline = 4.0),
            Interval(name = "Cool-down", duration = 1200.0, speed = 2.5, incline = 0.0),
        ),
    )

    @Test
    fun `splitAtNow conserves total duration to the exact second`() {
        val prog = hamstringProgram()
        val msg = ProgramMessage(
            program = prog,
            running = true,
            paused = false,
            completed = false,
            currentInterval = 1,
            intervalElapsed = 240.0,
            totalElapsed = 840.0,
            totalDuration = 3600.0,
        )

        val split = ActiveRunTimelineState.splitAtNow(msg)
        assertEquals(2, split.walkedPrefix.size)
        assertEquals(600.0, split.walkedPrefix[0].duration, 0.001)
        assertEquals(240.0, split.walkedPrefix[1].duration, 0.001)
        assertEquals(840.0, split.prefixDurationSec, 0.001)
        assertEquals(2760, split.remainingProgramSec)
        assertEquals(3600.0, split.prefixDurationSec + split.remainingProgramSec, 0.001)
        assertTrue(split.hadUpcomingStages)
    }

    @Test
    fun `stale pre-splice ws frame is shielded and live extend and skip stay projected`() {
        val state = ActiveRunTimelineState()
        val origProg = hamstringProgram()
        val origMsg = ProgramMessage(
            program = origProg,
            running = true,
            paused = false,
            completed = false,
            currentInterval = 1,
            intervalElapsed = 600.0,
            totalElapsed = 1200.0,
            totalDuration = 3600.0,
        )
        val split = ActiveRunTimelineState.splitAtNow(origMsg)
        val future = Program(
            name = "Hamstring Stretch",
            manual = false,
            intervals = listOf(
                Interval(name = "Hold 2.5@14%", duration = 2400.0, speed = 2.5, incline = 14.0),
            ),
        )

        val optimistic = state.installSplice(split.walkedPrefix, future, nowMs = 10_000L)
        assertEquals(3, optimistic.program!!.intervals.size)
        assertEquals(2, optimistic.currentInterval)
        assertEquals(1200.0, optimistic.totalElapsed, 0.001)
        assertEquals(3600.0, optimistic.totalDuration, 0.001)

        // In-flight stale WS tick from old 4-interval program 50ms later must NOT wipe splice
        val shielded = state.project(origMsg, nowMs = 10_050L)
        assertEquals(3, shielded.program!!.intervals.size)
        assertEquals(1200.0, shielded.totalElapsed, 0.001)

        // Board confirms the new 1-interval future program at t=15s
        val boardConfirmed = state.project(
            ProgramMessage(
                program = future,
                running = true,
                paused = false,
                completed = false,
                currentInterval = 0,
                intervalElapsed = 15.0,
                totalElapsed = 15.0,
                totalDuration = 2400.0,
            ),
            nowMs = 25_000L,
        )
        assertEquals(2, boardConfirmed.currentInterval)
        assertEquals(15.0, boardConfirmed.intervalElapsed, 0.001)
        assertEquals(1215.0, boardConfirmed.totalElapsed, 0.001)
        assertEquals(3600.0, boardConfirmed.totalDuration, 0.001)

        // Strictly idempotent: projecting an already-projected snapshot must return it unchanged
        val doubleProjected = state.project(boardConfirmed, nowMs = 25_050L)
        assertEquals(boardConfirmed, doubleProjected)

        // Live extend_interval (+120s) keeps matching and updates totalDuration to 3720s
        val extendedBoard = future.copy(
            intervals = listOf(future.intervals[0].copy(duration = 2520.0)),
        )
        val afterExtend = state.project(
            ProgramMessage(
                program = extendedBoard,
                running = true,
                paused = false,
                completed = false,
                currentInterval = 0,
                intervalElapsed = 20.0,
                totalElapsed = 20.0,
                totalDuration = 2520.0,
            ),
            nowMs = 30_000L,
        )
        assertEquals(1220.0, afterExtend.totalElapsed, 0.001)
        assertEquals(3720.0, afterExtend.totalDuration, 0.001)

        // Stop/reset automatically clears splice
        val stopped = state.project(
            ProgramMessage(program = null, running = false, paused = false, completed = false),
            nowMs = 35_000L,
        )
        assertFalse(stopped.running)
        // Subsequent unrelated program is returned raw
        val fresh = Program(
            name = "Fresh Run",
            manual = false,
            intervals = listOf(Interval("Run", 600.0, 6.0, 1.0)),
        )
        val freshMsg = ProgramMessage(
            program = fresh,
            running = true,
            currentInterval = 0,
            intervalElapsed = 5.0,
            totalElapsed = 5.0,
            totalDuration = 600.0,
        )
        val projectedFresh = state.project(freshMsg, nowMs = 36_000L)
        assertEquals(1, projectedFresh.program!!.intervals.size)
        assertEquals(5.0, projectedFresh.totalElapsed, 0.001)
    }

    @Test
    fun `manual splice tolerates split_for_manual segment growth`() {
        val state = ActiveRunTimelineState()
        val manualPrefix = listOf(Interval("Seg 1", 300.0, 2.5, 10.0))
        val manualFuture = Program("60-Min Manual", manual = true, intervals = listOf(Interval("Hold 2.5@14%", 1800.0, 2.5, 14.0)))
        state.installSplice(manualPrefix, manualFuture, nowMs = 2_000L)

        // Board splits manual program into 2 segments after user adjusts speed
        val boardSplit = ProgramMessage(
            program = Program(
                name = "60-Min Manual",
                manual = true,
                intervals = listOf(
                    Interval("Hold 2.5@14%", 120.0, 2.5, 14.0),
                    Interval("Seg 2", 1680.0, 3.0, 14.0),
                ),
            ),
            running = true,
            currentInterval = 1,
            intervalElapsed = 10.0,
            totalElapsed = 130.0,
            totalDuration = 1800.0,
        )
        val projected = state.project(boardSplit, nowMs = 132_000L)
        assertEquals(3, projected.program!!.intervals.size)
        assertEquals(true, projected.program!!.manual)
        assertEquals(2, projected.currentInterval)
        assertEquals(430.0, projected.totalElapsed, 0.001)
        // Idempotent on already-projected manual message
        assertEquals(projected, state.project(projected, nowMs = 132_050L))
    }
}
