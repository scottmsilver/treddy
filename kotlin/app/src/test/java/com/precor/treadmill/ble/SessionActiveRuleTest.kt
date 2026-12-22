package com.precor.treadmill.ble

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** The app's "session active" must match the board's own rule: the belt moves or a program runs. */
class SessionActiveRuleTest {

    private fun frame(flags: Int, mode: Int = TreddyBleProtocol.MODE_EMULATE, emu: Int = 0, bus: Int = 0, sessElapsed: Long = 0) =
        TreddyBleProtocol.StateNotifyFrame(
            version = 1, mode = mode, flags = flags, stateSeq = 1, lastCmdSeqAck = 0, motorErr = 0,
            emuSpeedTenths = emu, emuInclineHalfPct = 0, busSpeedTenths = bus, busInclineHalfPct = 0,
            hrBpm = 0, curIv = 0, ivElapsedSec = 0, totalElapsedSec = sessElapsed, totalDurSec = 798,
            sessElapsedSec = sessElapsed, distMm = 0, vertTenthsFt = 0, calories = 0, progCrc16 = 0,
        )

    @Test
    fun aFinishedWorkoutThatStillShowsItsTimeIsNotActive() {
        assertFalse(frame(flags = 0, sessElapsed = 798).sessionActive)
    }

    @Test
    fun aPausedProgramIsActive() {
        assertTrue(frame(flags = TreddyBleProtocol.FLAG_RUNNING or TreddyBleProtocol.FLAG_PAUSED, sessElapsed = 13).sessionActive)
    }

    @Test
    fun aBeltDrivenFromTheConsoleIsActive() {
        // emuSpeedTenths carries the board's commanded speed in every mode, the console's included.
        assertTrue(frame(flags = 0, mode = TreddyBleProtocol.MODE_PROXY, emu = 30, bus = 30).sessionActive)
    }

    @Test
    fun aBeltStillCoastingAfterAStopIsNotActive() {
        assertFalse(frame(flags = 0, emu = 0, bus = 12, sessElapsed = 798).sessionActive)
    }

    @Test
    fun anUnobservedBusSpeedIsNotMotion() {
        assertFalse(frame(flags = 0, mode = TreddyBleProtocol.MODE_PROXY, bus = -1).sessionActive)
    }
}
