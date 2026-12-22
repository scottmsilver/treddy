package com.precor.treadmill.ble

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** Android refuses, silently, an app's 6th scan start in 30 s; the budget never asks for it. */
class ScanBudgetTest {
    @Test
    fun scansWithinTheLimitStartAtOnce() {
        val b = ScanBudget(maxStarts = 4, windowMs = 30_000)
        repeat(4) { i -> assertEquals(0L, b.reserve(nowMs = 1_000L * i, maxWaitMs = 0)) }
    }

    @Test
    fun theNextScanWaitsForTheOldestToAgeOut() {
        val b = ScanBudget(maxStarts = 4, windowMs = 30_000)
        listOf(0L, 1_000L, 2_000L, 3_000L).forEach { b.reserve(it, maxWaitMs = 0) }
        assertEquals(26_000L, b.reserve(nowMs = 4_000L, maxWaitMs = 30_000))
    }

    @Test
    fun aCallerThatCannotWaitThatLongGetsNoScanAndUsesNoSlot() {
        val b = ScanBudget(maxStarts = 2, windowMs = 30_000)
        b.reserve(0L, 0); b.reserve(10_000L, 0)
        assertNull(b.reserve(nowMs = 12_000L, maxWaitMs = 3_000))
        assertEquals(18_000L, b.reserve(nowMs = 12_000L, maxWaitMs = 30_000))
    }

    @Test
    fun twoWaitingCallersGetDifferentSlots() {
        val b = ScanBudget(maxStarts = 2, windowMs = 30_000)
        b.reserve(0L, 0); b.reserve(5_000L, 0)
        assertEquals(30_000L, b.reserve(nowMs = 0L, maxWaitMs = 60_000))
        assertEquals(35_000L, b.reserve(nowMs = 0L, maxWaitMs = 60_000))
    }

    @Test
    fun aScanThatNeverStartedGivesItsSlotBack() {
        val b = ScanBudget(maxStarts = 1, windowMs = 30_000)
        b.reserve(0L, 0)
        val wait = b.reserve(nowMs = 1_000L, maxWaitMs = 60_000)!!
        b.release(1_000L + wait) // cancelled while waiting
        assertEquals(29_000L, b.reserve(nowMs = 1_000L, maxWaitMs = 60_000))
    }

    @Test
    fun scansStartedElsewhereInTheAppCount() {
        val b = ScanBudget(maxStarts = 2, windowMs = 30_000)
        b.note(0L) // device discovery
        b.reserve(1_000L, 0)
        assertNull(b.reserve(nowMs = 2_000L, maxWaitMs = 0))
    }

    @Test
    fun oldStartsStopCounting() {
        val b = ScanBudget(maxStarts = 2, windowMs = 30_000)
        b.reserve(0L, 0); b.reserve(10_000L, 0)
        assertEquals(0L, b.reserve(nowMs = 31_000L, maxWaitMs = 0))
        assertEquals(9_000L, b.reserve(nowMs = 31_000L, maxWaitMs = 30_000))
    }
}
