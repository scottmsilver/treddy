package com.precor.treadmill.ui.components

import com.precor.treadmill.data.remote.models.Interval
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class WorkoutSpineTest {
    private fun iv(min: Double, incline: Double, mph: Double) = Interval("i", min * 60, mph, incline)

    @Test
    fun barsSplitTimeByDurationShare() {
        val bars = spineBars(listOf(iv(10.0, 0.0, 3.0), iv(30.0, 6.0, 3.0)))
        assertEquals(2, bars.size)
        assertEquals(0f, bars[0].start, 1e-6f)
        assertEquals(0.25f, bars[0].width, 1e-6f)
        assertEquals(0.25f, bars[1].start, 1e-6f)
        assertEquals(0.75f, bars[1].width, 1e-6f)
    }

    @Test
    fun inclineRaisesAndSpeedThickens() {
        val bars = spineBars(listOf(iv(5.0, 0.0, 1.5), iv(5.0, 15.0, 6.0), iv(5.0, 7.5, 3.75)))
        assertEquals(0f, bars[0].level, 1e-6f)
        assertEquals(1f, bars[1].level, 1e-6f)
        assertEquals(0.5f, bars[2].level, 1e-6f)
        assertEquals(0f, bars[0].weight, 1e-6f)
        assertEquals(1f, bars[1].weight, 1e-6f)
        assertEquals(0.5f, bars[2].weight, 1e-6f)
    }

    @Test
    fun outOfRangeAndBadValuesAreClampedOrDropped() {
        val bars = spineBars(
            listOf(
                iv(0.0, 5.0, 3.0), // zero length: dropped
                Interval("nan", Double.NaN, 3.0, 2.0), // bad duration: dropped
                iv(5.0, 40.0, 20.0), // past the app's 15% / fast-walk ranges: clamped
                Interval("bad", 60.0, Double.NaN, Double.POSITIVE_INFINITY),
            ),
        )
        assertEquals(2, bars.size)
        assertEquals(1f, bars[0].level, 1e-6f)
        assertEquals(1f, bars[0].weight, 1e-6f)
        assertEquals(0f, bars[1].level, 1e-6f)
        assertEquals(0f, bars[1].weight, 1e-6f)
        assertEquals(1f, bars.last().start + bars.last().width, 1e-6f)
    }

    @Test
    fun emptyWorkoutHasNoBars() {
        assertTrue(spineBars(emptyList()).isEmpty())
        assertTrue(spineBars(listOf(iv(0.0, 3.0, 3.0))).isEmpty())
    }

    @Test
    fun durationsThatOverflowTheTotalDrawNothing() {
        val huge = Interval("huge", Double.MAX_VALUE, 3.0, 2.0)
        assertTrue(spineBars(listOf(huge, huge)).isEmpty())
    }
}
