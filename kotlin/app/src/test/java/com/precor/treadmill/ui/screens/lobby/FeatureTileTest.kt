package com.precor.treadmill.ui.screens.lobby

import com.precor.treadmill.data.remote.models.HistoryEntry
import com.precor.treadmill.data.remote.models.Interval
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class FeatureTileTest {
    private val ivs = listOf(Interval("Warm up", 300.0, 3.0, 1.0), Interval("Climb", 600.0, 3.2, 8.0))
    private val stopped = HistoryEntry(id = "h1", totalDuration = 900.0, lastElapsed = 335.0)
    private val finished = HistoryEntry(id = "h2", totalDuration = 900.0, lastElapsed = 900.0, completed = true)

    @Test
    fun liveWinsWhileAWorkoutRuns() {
        assertEquals(FeatureTile.Live, chooseFeatureTile(true, "Pyramid", ivs, 10.0, listOf(stopped)))
    }

    @Test
    fun aLoadedProgramComesNext() {
        val t = chooseFeatureTile(false, "Pyramid", ivs, 0.0, listOf(stopped))
        assertTrue(t is FeatureTile.StartLoaded)
        t as FeatureTile.StartLoaded
        assertEquals("Pyramid", t.name)
        assertEquals(false, t.startOver)
        val again = chooseFeatureTile(false, "", ivs, 120.0, emptyList()) as FeatureTile.StartLoaded
        assertEquals("Workout", again.name)
        assertEquals(true, again.startOver)
    }

    @Test
    fun resumeOnlyTheMostRecentUnfinishedProgram() {
        assertEquals(FeatureTile.Resume(stopped), chooseFeatureTile(false, null, emptyList(), 0.0, listOf(stopped, finished)))
        // An older unfinished one does not take the tile when the latest was finished.
        assertEquals(FeatureTile.OpenTrail, chooseFeatureTile(false, null, emptyList(), 0.0, listOf(finished, stopped)))
    }

    @Test
    fun nothingToContinueOpensTheTrail() {
        assertEquals(FeatureTile.OpenTrail, chooseFeatureTile(false, null, emptyList(), 0.0, emptyList()))
    }
}
