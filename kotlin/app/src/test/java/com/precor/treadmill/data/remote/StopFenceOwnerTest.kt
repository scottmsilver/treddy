package com.precor.treadmill.data.remote

import org.junit.Assert.assertEquals
import org.junit.Test

/** The torture test's belt guard ends a run only on a person's Stop, not on the app's own invalidations. */
class StopFenceOwnerTest {
    @Test
    fun onlyAPersonsStopCountsAsAnOwnerStop() {
        val fence = StopFence()
        fence.counter.incrementAndGet() // session ended, link lost, mode change: the app's own
        assertEquals(0L, fence.ownerStops())
        fence.trip() // Stop, Pause, Reset, or a stop by voice or the coach
        assertEquals(1L, fence.ownerStops())
        assertEquals(2L, fence.current())
    }
}
