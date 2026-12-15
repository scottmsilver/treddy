package com.precor.treadmill.ui.theme.readability

import androidx.compose.ui.graphics.Color
import com.precor.treadmill.ui.screens.running.RidgelineRoute
import com.precor.treadmill.ui.screens.running.RidgelineSessionCache
import com.precor.treadmill.ui.screens.running.RouteInterval
import com.precor.treadmill.ui.theme.legibleOn
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotSame
import org.junit.Assert.assertSame
import org.junit.Test

class SampleTest {
    @Test fun meanColorOverRect() {
        val w = 100; val h = 100
        val pixels = IntArray(w*h) { (0xFF shl 24) or (80 shl 16) or (160 shl 8) or 120 }
        val s = sampleRegionPixels(pixels, w, h, NormRect(0.25, 0.25, 0.5, 0.5), "m", Role.BODY)
        assertEquals(80.0, s.avg.r, 1.0)
        assertEquals(160.0, s.avg.g, 1.0)
    }

    @Test fun cropMapIsIdentityWhenAspectMatches() {
        // container same aspect as image -> no crop, rect unchanged.
        val r = cropMapRect(100, 100, 100f, 100f, NormRect(0.2, 0.3, 0.4, 0.5))
        assertEquals(0.2, r.x, 1e-6); assertEquals(0.3, r.y, 1e-6)
        assertEquals(0.4, r.w, 1e-6); assertEquals(0.5, r.h, 1e-6)
    }

    @Test fun cropMapTallerContainerCropsSides() {
        // square image into a 100x200 (taller) container: ContentScale.Crop scales x2,
        // shows the middle 50% horizontally, full height.
        val r = cropMapRect(100, 100, 100f, 200f, NormRect(0.0, 0.0, 1.0, 1.0))
        assertEquals(0.25, r.x, 1e-6); assertEquals(0.0, r.y, 1e-6)
        assertEquals(0.5, r.w, 1e-6); assertEquals(1.0, r.h, 1e-6)
    }

    @Test fun cropMapWiderContainerCropsTopBottom() {
        // square image into a 200x100 (wider) container: shows full width, middle 50% vertically.
        val r = cropMapRect(100, 100, 200f, 100f, NormRect(0.0, 0.0, 1.0, 1.0))
        assertEquals(0.0, r.x, 1e-6); assertEquals(0.25, r.y, 1e-6)
        assertEquals(1.0, r.w, 1e-6); assertEquals(0.5, r.h, 1e-6)
    }

    @Test fun cropMapDegradesToInputOnZeroContainer() {
        val rect = NormRect(0.1, 0.1, 0.2, 0.2)
        assertEquals(rect, cropMapRect(100, 100, 0f, 0f, rect))
    }

    @Test fun integralRgbMatchesSampleRegionPixelsAcrossRects() {
        val w = 64; val h = 48
        val pixels = IntArray(w * h) { idx ->
            val x = idx % w; val y = idx / w
            val r = (x * 4 + y) and 0xFF
            val g = (y * 5 + 17) and 0xFF
            val b = ((x * 3) xor (y * 7)) and 0xFF
            (0xFF shl 24) or (r shl 16) or (g shl 8) or b
        }
        val integral = IntegralRgb(pixels, w, h)
        val rects = listOf(
            NormRect(0.0, 0.0, 1.0, 1.0),
            NormRect(0.13, 0.21, 0.37, 0.44),
            NormRect(0.5, 0.5, 0.01, 0.01),
            cropMapRect(w, h, 1340f, 800f, NormRect(0.05, 0.10, 0.40, 0.30)),
            NormRect(0.9, 0.9, 0.0, 0.0),
            NormRect(1.2, 1.2, 0.2, 0.2),
        )
        for (rect in rects) {
            val expected = sampleRegionPixels(pixels, w, h, rect, "t", Role.BODY).avg
            val actual = integral.avgIn(rect)
            assertEquals("r mismatch for $rect", expected.r, actual.r, 1e-9)
            assertEquals("g mismatch for $rect", expected.g, actual.g, 1e-9)
            assertEquals("b mismatch for $rect", expected.b, actual.b, 1e-9)
        }
    }

    @Test fun sampleRegionPixelsTieBreaksByLowestQuantizedKeyAndHandlesEmpty() {
        // Two equal-count buckets: (r=64,g=0,b=0) key=128 vs (r=192,g=0,b=0) key=384 -> lowest key wins.
        val cLow = (0xFF shl 24) or (64 shl 16)
        val cHigh = (0xFF shl 24) or (192 shl 16)
        val pixels = intArrayOf(cHigh, cLow, cHigh, cLow)
        val tied = sampleRegionPixels(pixels, 2, 2, NormRect(0.0, 0.0, 1.0, 1.0), "tie", Role.BODY)
        assertEquals(80.0, tied.dominant.r, 1e-9) // bucket 2 -> 2*32+16 = 80
        assertEquals(16.0, tied.dominant.g, 1e-9)
        assertEquals(16.0, tied.dominant.b, 1e-9)

        val empty = sampleRegionPixels(pixels, 2, 2, NormRect(0.0, 0.0, 0.0, 0.0), "empty", Role.BODY)
        assertEquals(0.0, empty.avg.r, 1e-9)
        assertEquals(16.0, empty.dominant.r, 1e-9)
    }

    @Test fun legibleOnMemoizationReturnsIdenticalResult() {
        val fg = Color(0xFF6BC89B)
        val bg = Color(0xFF2A3B4C)
        val first = fg.legibleOn(bg, 60.0)
        val second = fg.legibleOn(bg, 60.0)
        val expected = ensureLegible(
            Rgb(fg.red.toDouble() * 255, fg.green.toDouble() * 255, fg.blue.toDouble() * 255),
            Rgb(bg.red.toDouble() * 255, bg.green.toDouble() * 255, bg.blue.toDouble() * 255),
            60.0,
        )
        assertEquals(first, second)
        assertEquals(expected.r.toInt().coerceIn(0, 255), (first.red * 255f + 0.5f).toInt())
        assertEquals(expected.g.toInt().coerceIn(0, 255), (first.green * 255f + 0.5f).toInt())
        assertEquals(expected.b.toInt().coerceIn(0, 255), (first.blue * 255f + 0.5f).toInt())
    }

    @Test fun ridgelineSessionCacheReusesRouteAndSlotsUntilIntervalsChange() {
        RidgelineSessionCache.clearForTest()
        val ivA = listOf(RouteInterval(2.0, 5.0, 120.0), RouteInterval(6.0, 4.5, 180.0))
        val ivB = listOf(RouteInterval(3.0, 5.5, 120.0))

        val r1 = RidgelineSessionCache.routeFor(ivA)
        val r2 = RidgelineSessionCache.routeFor(ivA.toList())
        assertSame(r1, r2)
        assertEquals(true, RidgelineSessionCache.isCachedRoute(r1))

        val standalone = RidgelineRoute(ivA)
        assertEquals(false, RidgelineSessionCache.isCachedRoute(standalone))

        val r3 = RidgelineSessionCache.routeFor(ivB)
        assertNotSame(r1, r3)
        assertEquals(false, RidgelineSessionCache.isCachedRoute(r1))
        assertEquals(true, RidgelineSessionCache.isCachedRoute(r3))
    }
}
