package com.precor.treadmill.ui.screens.running

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs

class MinimapFluidSplineTest {

    @Test
    fun `ribbon half width respects 28 to 100 percent speed bounds`() {
        val stripW = MINIMAP_STRIP_WIDTH_DP * 2f
        val maxRibbonW = stripW * MINIMAP_RIBBON_FILL_RATIO
        val maxHalf = maxRibbonW * 0.5f
        val minHalf = maxHalf * MINIMAP_MIN_WIDTH_FRAC

        assertEquals(minHalf, minimapRibbonHalfWidth(0.0, maxRibbonW), 1e-4f)
        assertEquals(minHalf, minimapRibbonHalfWidth(2.0, maxRibbonW), 1e-4f)
        assertEquals(maxHalf, minimapRibbonHalfWidth(10.0, maxRibbonW), 1e-4f)
        assertEquals(maxHalf, minimapRibbonHalfWidth(16.0, maxRibbonW), 1e-4f)

        val mid = minimapRibbonHalfWidth(6.0, maxRibbonW)
        assertEquals((minHalf + maxHalf) * 0.5f, mid, 1e-4f)
    }

    @Test
    fun `ribbon width rises strictly monotonically across treadmill running speeds`() {
        val maxRibbonW = 25f
        val speeds = listOf(2.0, 3.0, 4.5, 6.0, 7.5, 9.0, 10.0)
        val widths = speeds.map { minimapRibbonHalfWidth(it, maxRibbonW) }
        for (i in 1 until widths.size) {
            assertTrue(
                "speed ${speeds[i]} width ${widths[i]} did not exceed ${speeds[i - 1]} width ${widths[i - 1]}",
                widths[i] > widths[i - 1],
            )
        }
    }

    @Test
    fun `gaussian fluid spline smooths step boundary without abrupt jump`() {
        val route = RidgelineRoute(
            listOf(
                RouteInterval(grade = 0.0, speed = 3.0, durSec = 300.0),
                RouteInterval(grade = 8.0, speed = 9.5, durSec = 300.0),
            ),
        )
        val stripW = MINIMAP_STRIP_WIDTH_DP * 2f
        val samples = sampleMinimapFluidSpline(route, stripWidthPx = stripW, dp = 2f)
        assertEquals(MINIMAP_SPLINE_SAMPLES + 1, samples.size)

        // Raw step difference in half-width would be large; Gaussian spline distributes it smoothly.
        val rawLow = minimapRibbonHalfWidth(3.0, stripW * MINIMAP_RIBBON_FILL_RATIO)
        val rawHigh = minimapRibbonHalfWidth(9.5, stripW * MINIMAP_RIBBON_FILL_RATIO)
        val rawJump = rawHigh - rawLow

        var maxStepDelta = 0f
        for (i in 1 until samples.size) {
            val delta = abs(samples[i].halfWidthPx - samples[i - 1].halfWidthPx)
            if (delta > maxStepDelta) maxStepDelta = delta
            // Monotonically non-decreasing across a single upward step.
            assertTrue(
                "width dipped backward at index $i: ${samples[i].halfWidthPx} < ${samples[i - 1].halfWidthPx}",
                samples[i].halfWidthPx >= samples[i - 1].halfWidthPx - 1e-4f,
            )
        }
        assertTrue(
            "expected smooth per-sample step << rawJump ($maxStepDelta vs $rawJump)",
            maxStepDelta < rawJump * 0.25f,
        )

        // Endpoints still reach the true plateaus away from the boundary.
        assertEquals(rawLow, samples.first().halfWidthPx, 0.25f)
        assertEquals(rawHigh, samples.last().halfWidthPx, 0.25f)
        // Midpoint at the exact boundary averages smoothly near the middle.
        val boundarySample = samples[MINIMAP_SPLINE_SAMPLES / 2]
        assertTrue(boundarySample.speedMph in 5.5..7.0)
        assertTrue(boundarySample.gradePct in 3.0..5.0)
    }

    @Test
    fun `single interval manual route produces uniform profile with no edge artifacts`() {
        val manualRoute = RidgelineRoute(
            listOf(RouteInterval(grade = 3.5, speed = 5.2, durSec = 600.0)),
        )
        val stripW = MINIMAP_STRIP_WIDTH_DP * 1.5f
        val samples = sampleMinimapFluidSpline(manualRoute, stripWidthPx = stripW, dp = 1.5f)
        val first = samples.first()
        for (s in samples) {
            assertEquals(first.speedMph, s.speedMph, 1e-6)
            assertEquals(first.gradePct, s.gradePct, 1e-6)
            assertEquals(first.halfWidthPx, s.halfWidthPx, 1e-5f)
            assertEquals(first.effort, s.effort, 1e-5f)
            assertEquals(first.liveAlpha, s.liveAlpha, 1e-5f)
            assertEquals(first.glowAlpha, s.glowAlpha, 1e-5f)
        }
    }

    @Test
    fun `effort glow and color clamp cleanly across zero, extreme, and non-finite inputs`() {
        // Low easy pace produces zero bloom.
        assertEquals(0f, minimapGlowAlpha(0.0f), 1e-6f)
        assertEquals(0f, minimapGlowAlpha(0.32f), 1e-6f)
        // Peak sprint produces bounded bloom.
        assertTrue(minimapGlowAlpha(1.0f) in 0.45f..0.60f)
        assertEquals(0f, minimapGlowAlpha(1.0f, glowScale = 0f), 1e-6f)
        assertEquals(0f, minimapGlowBlurRadiusPx(dp = 2f, glowScale = 0f), 1e-6f)
        assertTrue(minimapGlowBlurRadiusPx(dp = 2f, glowScale = 1.0f) > 0f)

        // Non-finite and extreme inputs stay finite and inside [0, 1].
        val inputs = listOf(
            Double.NaN to Double.NaN,
            Double.POSITIVE_INFINITY to Double.NEGATIVE_INFINITY,
            -10.0 to -5.0,
            0.0 to 0.0,
            25.0 to 30.0,
        )
        for ((speed, grade) in inputs) {
            val eff = minimapCombinedEffort(speed, grade)
            assertTrue(eff.isFinite() && eff in 0f..1f)
            val color = minimapEffortColor(grade, speed, glowScale = 1.5f)
            assertTrue(color.red.isFinite() && color.red in 0f..1f)
            assertTrue(color.green.isFinite() && color.green in 0f..1f)
            assertTrue(color.blue.isFinite() && color.blue in 0f..1f)
            val glow = minimapGlowAlpha(eff, glowScale = Float.POSITIVE_INFINITY)
            assertTrue(glow.isFinite() && glow in 0f..1f)
        }

        // Higher effort lifts brightness compared to easy walk at the same grade.
        val easyColor = minimapEffortColor(gradePct = 4.0, speedMph = 2.5)
        val hardColor = minimapEffortColor(gradePct = 4.0, speedMph = 9.5)
        val easyLum = easyColor.red + easyColor.green + easyColor.blue
        val hardLum = hardColor.red + hardColor.green + hardColor.blue
        assertTrue("hard effort should lift luminance ($hardLum <= $easyLum)", hardLum > easyLum)
    }

    @Test
    fun `zero speed, very short intervals, and degenerate strip geometry remain finite and bounded`() {
        val edgeRoute = RidgelineRoute(
            listOf(
                RouteInterval(grade = 0.0, speed = 0.0, durSec = 5.0),
                RouteInterval(grade = 15.0, speed = 14.0, durSec = 1.0),
                RouteInterval(grade = -2.0, speed = 0.0, durSec = 4.0),
            ),
        )
        val stripW = MINIMAP_STRIP_WIDTH_DP * 2f
        val maxHalf = stripW * MINIMAP_RIBBON_FILL_RATIO * 0.5f
        val samples = sampleMinimapFluidSpline(edgeRoute, stripWidthPx = stripW, dp = 2f)
        assertTrue(samples.isNotEmpty())
        for (s in samples) {
            assertTrue(s.posSec.isFinite())
            assertTrue(s.speedMph.isFinite() && s.speedMph >= 0.0)
            assertTrue(s.gradePct.isFinite() && s.gradePct in 0.0..14.0)
            assertTrue(s.halfWidthPx.isFinite() && s.halfWidthPx in 0f..maxHalf + 1e-4f)
            assertTrue(s.liveAlpha.isFinite() && s.liveAlpha in 0f..1f)
            assertTrue(s.glowAlpha.isFinite() && s.glowAlpha in 0f..1f)
        }

        // Tiny / degenerate strip widths must never exceed half the strip or produce NaN.
        val zeroSamples = sampleMinimapFluidSpline(edgeRoute, stripWidthPx = 0f, dp = 2f)
        assertTrue(zeroSamples.all { it.halfWidthPx == 0f })
        val nanSamples = sampleMinimapFluidSpline(edgeRoute, stripWidthPx = Float.NaN, dp = Float.NaN)
        assertTrue(nanSamples.all { it.halfWidthPx.isFinite() && it.halfWidthPx == 0f })
        val tinyHalf = minimapRibbonHalfWidth(10.0, maxRibbonWidthPx = 2f, minHalfWidthPx = 5f)
        assertEquals(1f, tinyHalf, 1e-6f)
    }

    @Test
    fun `widened strip layout keeps clean clearance from map width and viewport lens`() {
        val w = 1280f
        val dp = 2f
        val stripW = MINIMAP_STRIP_WIDTH_DP * dp
        val stripX = w - MINIMAP_RIGHT_MARGIN_DP * dp - stripW / 2f
        val mapW = ridgelineMapWidth(w, dp)
        val stripLeft = stripX - stripW / 2f
        val leaderX = stripLeft - 6f
        val lens = minimapViewportLens(leaderX, vTop = 100f, vBot = 220f, stripW = stripW)

        // Exact MINIMAP_MAP_GAP_DP between drawable switchback area and the strip's left edge.
        assertEquals(MINIMAP_MAP_GAP_DP * dp, stripLeft - mapW, 1e-4f)
        // Lens stays strictly inside canvas right edge and right of mapW.
        assertTrue(lens.left > mapW)
        assertTrue(lens.left + lens.width < w)
    }
}
