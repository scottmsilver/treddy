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
    fun `2B backup preserves original upcoming stages across multi-tap bursts and restores on keepStages`() {
        val state = ActiveRunTimelineState()
        val orig = hamstringProgram()
        val atTwoMin = ProgramMessage(
            program = orig,
            running = true,
            paused = false,
            completed = false,
            currentInterval = 0,
            intervalElapsed = 120.0,
            totalElapsed = 120.0,
            totalDuration = 3600.0,
        )

        // Tap 1 at t=1000ms: captures 4-stage backup
        assertTrue(state.captureBackupIfNeeded(atTwoMin, nowMs = 1_000L))
        // Flatten after 600ms debounce to 12%
        val split1 = ActiveRunTimelineState.splitAtNow(atTwoMin)
        val hold12 = Program(
            name = orig.name,
            manual = false,
            intervals = listOf(Interval("Hold 2.5@12%", split1.remainingProgramSec.toDouble(), 2.5, 12.0)),
        )
        val flattened = state.installSplice(split1.walkedPrefix, hold12, nowMs = 1_600L)

        // Tap 2 at t=3000ms (user nudges 12% -> 14% after first flatten): must KEEP original 4-stage backup!
        assertTrue(state.captureBackupIfNeeded(flattened, nowMs = 3_000L))
        assertTrue(state.hasActiveBackup(nowMs = 5_000L))

        // User taps "Keep stages" 4 seconds later (at 124s elapsed)
        val at124s = flattened.copy(intervalElapsed = 4.0, totalElapsed = 124.0)
        val plan = state.consumeBackupForKeepStages(at124s, currentSpeedMph = 2.5, currentInclinePct = 14.0, nowMs = 5_000L)
        assertNotNull(plan)
        // Walked prefix = 120s @ 1% + 4s @ 12% = 124s
        assertEquals(124.0, plan!!.walkedPrefix.sumOf { it.duration }, 0.001)
        // Future = remainder of Warm-up (600 - 124 = 476s @ 2.5mph, 14%) + 3 upcoming stages
        assertEquals(4, plan.futureProgram.intervals.size)
        assertEquals(476.0, plan.futureProgram.intervals[0].duration, 0.001)
        assertEquals(14.0, plan.futureProgram.intervals[0].incline, 0.001)
        assertEquals("Gentle Hill", plan.futureProgram.intervals[1].name)
        assertEquals(2.5, plan.futureProgram.intervals[1].incline, 0.001)
        assertEquals("Steady Walk", plan.futureProgram.intervals[2].name)
        assertEquals("Cool-down", plan.futureProgram.intervals[3].name)
        assertFalse(state.hasActiveBackup(nowMs = 5_001L))
    }

    @Test
    fun `keepStages respects expiration and subtracts elapsed time across stage boundaries`() {
        val state = ActiveRunTimelineState()
        val orig = hamstringProgram()
        val at598s = ProgramMessage(
            program = orig,
            running = true,
            paused = false,
            currentInterval = 0,
            intervalElapsed = 598.0,
            totalElapsed = 598.0,
            totalDuration = 3600.0,
        )
        assertTrue(state.captureBackupIfNeeded(at598s, nowMs = 1_000L, bannerTtlMs = 10_000L))
        val split = ActiveRunTimelineState.splitAtNow(at598s)
        val hold = Program(orig.name, manual = false, intervals = listOf(Interval("Hold 2.5@14%", split.remainingProgramSec.toDouble(), 2.5, 14.0)))
        val flattened = state.installSplice(split.walkedPrefix, hold, nowMs = 1_600L)

        // User walks 6 more seconds -> 604s total (4s past the 600s Warm-up boundary into Gentle Hill!)
        val at604s = flattened.copy(intervalElapsed = 6.0, totalElapsed = 604.0)
        val plan = state.consumeBackupForKeepStages(at604s, currentSpeedMph = 2.5, currentInclinePct = 14.0, nowMs = 7_600L)
        assertNotNull(plan)
        // Must land in Gentle Hill (600 - 4 = 596s remaining at Gentle Hill's original 3.0 mph / 2.5%)
        assertEquals(3, plan!!.futureProgram.intervals.size)
        assertEquals("Gentle Hill", plan.futureProgram.intervals[0].name)
        assertEquals(596.0, plan.futureProgram.intervals[0].duration, 0.001)
        assertEquals(2.5, plan.futureProgram.intervals[0].incline, 0.001)

        // Expired backup returns null
        assertTrue(state.captureBackupIfNeeded(at598s, nowMs = 20_000L, bannerTtlMs = 10_000L))
        assertEquals(null, state.consumeBackupForKeepStages(at604s, 2.5, 14.0, nowMs = 30_001L))
    }

    @Test
    fun `paused program refuses backup capture and manual splice tolerates split_for_manual segment growth`() {
        val state = ActiveRunTimelineState()
        val pausedMsg = ProgramMessage(
            program = hamstringProgram(),
            running = true,
            paused = true,
            currentInterval = 0,
            intervalElapsed = 60.0,
            totalElapsed = 60.0,
            totalDuration = 3600.0,
        )
        assertFalse(state.captureBackupIfNeeded(pausedMsg, nowMs = 1_000L))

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

    @Test
    fun `2B backup is not captured on manual programs or final interval`() {
        val state = ActiveRunTimelineState()
        val manualMsg = ProgramMessage(
            program = Program("60-Min Manual", manual = true, intervals = listOf(Interval("Seg 1", 3600.0, 2.5, 14.0))),
            running = true,
            currentInterval = 0,
            intervalElapsed = 100.0,
            totalElapsed = 100.0,
            totalDuration = 3600.0,
        )
        assertFalse(state.captureBackupIfNeeded(manualMsg, nowMs = 1_000L))

        val finalStageMsg = ProgramMessage(
            program = hamstringProgram(),
            running = true,
            currentInterval = 3,
            intervalElapsed = 100.0,
            totalElapsed = 2500.0,
            totalDuration = 3600.0,
        )
        assertFalse(state.captureBackupIfNeeded(finalStageMsg, nowMs = 2_000L))
    }
}
