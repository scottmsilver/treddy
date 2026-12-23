package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import java.util.UUID
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class StoreIdsTest {
    private val key = BoardRunKey(3, 600, 804_672, 1_234, "user_stop", 0xBEEF)

    private fun program(name: String, intervalName: String = "a") =
        Program(name = name, intervals = listOf(Interval(name = intervalName, duration = 60.0, speed = 3.0, incline = 1.0)))

    @Test
    fun uuid5_matchesTheRfcVector() {
        val dns = UUID.fromString("6ba7b810-9dad-11d1-80b4-00c04fd430c8")
        assertEquals("2ed6657d-e927-568b-95e1-2665a8aea6a2", StoreIds.uuid5(dns, "www.example.com"))
    }

    @Test
    fun runId_isStableAcrossReplays_andChangesWithEachField() {
        val id = StoreIds.runId("board", key)
        assertEquals(id, StoreIds.runId("board", key.copy()))
        val others = listOf(
            StoreIds.runId("other", key),
            StoreIds.runId("board", key.copy(runSeq = 4)),
            StoreIds.runId("board", key.copy(elapsedSec = 601)),
            StoreIds.runId("board", key.copy(distanceMm = 1)),
            StoreIds.runId("board", key.copy(caloriesTenths = 1)),
            StoreIds.runId("board", key.copy(endReason = "completed")),
            StoreIds.runId("board", key.copy(programCrc16 = 1)),
        )
        assertEquals(8, (others + id).toSet().size)
        assertTrue(StoreIds.isUuid(id))
    }

    @Test
    fun historyId_differsByProfileAndName_butNotByIntervalNames() {
        val id = StoreIds.historyId("p1", program("Hills"))
        assertEquals(id, StoreIds.historyId("p1", program("Hills", "renamed")))
        assertNotEquals(id, StoreIds.historyId("p2", program("Hills")))
        assertNotEquals(id, StoreIds.historyId("p1", program("Flat")))
    }

    @Test
    fun oldIdsAreNotUuids() {
        assertFalse(StoreIds.isUuid("1"))
        assertFalse(StoreIds.isUuid("p-e6a4270c73"))
        assertFalse(StoreIds.isUuid("1-1-1-1-1"))
    }
}
