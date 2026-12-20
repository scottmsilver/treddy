package com.precor.treadmill.torture

import com.precor.treadmill.ble.KeepAliveSample
import com.precor.treadmill.data.remote.models.LogResponse
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class TortureModelTest {
    private fun ok(at: Long, took: Long = 40) = KeepAliveSample(at - took, at, "ble_bridge", null)

    @Test
    fun aMissedBeatShowsAsAGap() {
        val s = KeepAliveStats()
        listOf(0L, 1_000L, 2_000L, 5_000L, 6_000L).forEach { s.add(ok(it)) }
        val sum = s.summary()
        assertEquals(1, sum.gaps.size)
        assertEquals(3_000L, sum.gaps[0].ms)
        assertEquals(1, sum.gapsOutsideFaults)
        assertEquals(5, sum.count)
    }

    @Test
    fun aGapDuringAnInjectedFaultIsExpected() {
        val s = KeepAliveStats(faultTailMs = 1_000)
        listOf(0L, 1_000L, 5_000L, 6_000L, 9_000L).forEach { s.add(ok(it)) }
        s.markFault(1_500, 2_000) // explains 1 s..5 s; 6 s..9 s is the program's own
        val sum = s.summary()
        assertEquals(2, sum.gaps.size)
        assertEquals(1, sum.gapsOutsideFaults)
        assertEquals(1, s.unexplainedGaps())
    }

    @Test
    fun anAutoSwitchInsideTheLeaseIsExplainedButALongOneIsNot() {
        val s = KeepAliveStats()
        s.add(ok(0))
        s.add(KeepAliveSample(2_040, 2_080, "ble_direct", null)) // bridge -> direct, 2.1 s: fine
        s.add(KeepAliveSample(7_000, 7_040, "ble_bridge", null)) // direct -> bridge, 5 s: the lease ran out
        val sum = s.summary()
        assertEquals(listOf("ble_bridge", "ble_direct"), sum.gaps.map { it.fromLink })
        assertEquals(1, sum.gapsOutsideFaults)
        assertEquals(1, s.unexplainedGaps())
    }

    @Test
    fun keepAlivesThatStopForGoodStillCountAsAGap() {
        val s = KeepAliveStats()
        listOf(0L, 1_000L).forEach { s.add(ok(it)) }
        assertEquals(0L, s.openGapMs(nowMs = 2_500L))
        assertEquals(9_000L, s.openGapMs(nowMs = 10_000L))
    }

    @Test
    fun failedKeepAlivesAreCountedButDoNotCloseAGap() {
        val s = KeepAliveStats()
        s.add(ok(0))
        s.add(KeepAliveSample(1_000, 1_500, "ble_direct", "timeout"))
        s.add(ok(2_600))
        val sum = s.summary()
        assertEquals(1, sum.failures)
        assertEquals(2_600L, sum.gaps.single().ms)
    }

    @Test
    fun boardCountersAndPeerLinesAreRead() {
        val log = LogResponse(
            lines = listOf("x ble: peripheral peer connected (handle 1)", "noise",
                "control: Treddy BLE peer (handle 1) gone; expiring app deadman and holding belt at zero"),
            safety = mapOf("deadman_expiries" to JsonPrimitive(3)),
        )
        assertEquals(3, BoardLog.deadmanExpiries(log))
        assertEquals(2, BoardLog.peerEvents(log).size)
        assertNull(BoardLog.deadmanExpiries(LogResponse()))
    }

    @Test
    fun verdicts() {
        fun r(s: StepState) = StepResult("x", "x", s)
        assertEquals(Verdict.PASS, verdictOf(listOf(r(StepState.PASS), r(StepState.PASS))))
        assertEquals(Verdict.INCOMPLETE, verdictOf(listOf(r(StepState.PASS), r(StepState.SKIP))))
        assertEquals(Verdict.FAIL, verdictOf(listOf(r(StepState.SKIP), r(StepState.FAIL))))
        assertEquals(Verdict.INCOMPLETE, verdictOf(emptyList()))
    }

    private class MemStore(var current: String = "ble_auto", var kept: String? = null) : ModeStore {
        override suspend fun mode() = current
        override suspend fun setMode(mode: String) { current = mode }
        override suspend fun saved() = kept
        override suspend fun setSaved(mode: String?) { kept = mode }
    }

    @Test
    fun theOwnersModeComesBack() = runBlocking {
        val store = MemStore("ble_bridge")
        val r = ModeRestore(store)
        r.save()
        store.current = "ble_direct" // the run changes it
        assertEquals("ble_bridge", r.restoreIfPending())
        assertEquals("ble_bridge", store.current)
        assertNull(store.kept)
        assertNull("nothing left to restore", r.restoreIfPending())
    }

    @Test
    fun aRunThatDiedKeepsTheFirstSavedMode() = runBlocking {
        val store = MemStore("ble_direct", kept = "ble_auto") // previous run died mid-way on direct
        val r = ModeRestore(store)
        r.save()
        assertEquals("ble_auto", r.restoreIfPending())
    }
}
