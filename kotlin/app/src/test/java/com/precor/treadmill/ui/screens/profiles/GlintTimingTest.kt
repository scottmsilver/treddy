package com.precor.treadmill.ui.screens.profiles

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class GlintTimingTest {

    @Test
    fun idleClockDrawsNothing() {
        assertNull(glintPhase(clockMs = -1f, tileIndex = 0))
    }

    @Test
    fun theFirstTileSweepsFromTheStart() {
        assertEquals(0f, glintPhase(0f, 0)!!, 0.001f)
        assertEquals(0.5f, glintPhase(GLINT_SWEEP_MS / 2f, 0)!!, 0.001f)
        assertNull(glintPhase(GLINT_SWEEP_MS + 1f, 0))
    }

    @Test
    fun laterTilesCatchTheLightLaterSoItCrossesTheRow() {
        assertNull(glintPhase(GLINT_STAGGER_MS - 1f, 1))
        assertEquals(0f, glintPhase(GLINT_STAGGER_MS.toFloat(), 1)!!, 0.001f)
        assertEquals(0f, glintPhase(3f * GLINT_STAGGER_MS, 3)!!, 0.001f)
    }

    @Test
    fun oneSweepLastsUntilTheLastTileIsDone() {
        assertEquals(GLINT_SWEEP_MS + 3 * GLINT_STAGGER_MS, glintSweepTotalMs(tileCount = 4))
        assertEquals(GLINT_SWEEP_MS, glintSweepTotalMs(tileCount = 0))
    }
}

class GlintBandTest {
    /** Where a point sits on the band's gradient: 0 at its start edge, 1 at its end edge. */
    private fun t(band: GlintBand, x: Float, y: Float): Float {
        val dx = band.endX - band.startX
        val dy = band.endY - band.startY
        return ((x - band.startX) * dx + (y - band.startY) * dy) / (dx * dx + dy * dy)
    }

    private val w = 440f
    private val h = 560f
    private val corners = listOf(0f to 0f, w to 0f, 0f to h, w to h)

    @Test
    fun theBandStartsWhollyBeforeTheTile() {
        val band = glintBand(0f, w, h)
        corners.forEach { (x, y) -> assertTrue("corner $x,$y lit at start", t(band, x, y) >= 0.999f) }
    }

    @Test
    fun theBandEndsWhollyPastTheTile() {
        val band = glintBand(1f, w, h)
        corners.forEach { (x, y) -> assertTrue("corner $x,$y lit at end", t(band, x, y) <= 0.001f) }
    }
}
