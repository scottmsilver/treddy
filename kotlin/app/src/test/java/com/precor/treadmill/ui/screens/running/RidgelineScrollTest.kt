package com.precor.treadmill.ui.screens.running

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class RidgelineScrollTest {

    private fun sample60MinRoute(): Pair<RidgelineRoute, List<String>> {
        val names = listOf(
            "Warm-up",
            "Steady Climb",
            "Threshold Surge",
            "Steep Peak",
            "Active Recovery",
            "Fast Finish",
            "Cool-down",
        )
        val route = RidgelineRoute(
            listOf(
                RouteInterval(grade = 0.5, speed = 3.5, durSec = 300.0),
                RouteInterval(grade = 4.0, speed = 6.0, durSec = 600.0),
                RouteInterval(grade = 2.0, speed = 7.5, durSec = 600.0),
                RouteInterval(grade = 10.0, speed = 6.5, durSec = 600.0),
                RouteInterval(grade = 1.0, speed = 4.5, durSec = 300.0),
                RouteInterval(grade = 2.0, speed = 9.0, durSec = 900.0),
                RouteInterval(grade = 0.5, speed = 3.5, durSec = 300.0),
            ),
        )
        return route to names
    }

    @Test
    fun `natural vertical trail drag pans down toward finish and up toward start within bounds`() {
        val (route, _) = sample60MinRoute()
        assertFalse("60 min route must window", ridgelineFitsWhole(route))
        assertEquals(3000.0, ridgelineMaxCamLo(route), 1e-6)

        val topY = ridgelineDrawableTopY(canvasHeight = 800f)
        val botY = ridgelineDrawableBotY(canvasHeight = 800f, density = 2f)
        val drawableH = botY - topY

        // Drag DOWN by half the drawable height -> pulls +300s (half of 600s window) higher up the trail into view
        val pannedDown = panTrailByDeltaY(
            currentCamLo = 0.0,
            currentInspectPosSec = null,
            deltaY = drawableH * 0.5f,
            topY = topY,
            botY = botY,
            route = route,
        )
        assertTrue(pannedDown.isInspecting)
        assertEquals(300.0, pannedDown.manualCamLo!!, 1e-3)
        assertEquals(600.0, pannedDown.inspectPosSec!!, 1e-3)

        // Drag UP back toward start -> clamps cleanly to 0.0
        val pannedBack = panTrailByDeltaY(
            currentCamLo = pannedDown.manualCamLo!!,
            currentInspectPosSec = pannedDown.inspectPosSec,
            deltaY = -drawableH * 2f,
            topY = topY,
            botY = botY,
            route = route,
        )
        assertEquals(0.0, pannedBack.manualCamLo!!, 1e-6)
        assertEquals(300.0, pannedBack.inspectPosSec!!, 1e-3)

        // Drag far DOWN -> clamps cleanly at maxCamLo = route.total - POS_WINDOW (3000s)
        val pannedMax = panTrailByDeltaY(
            currentCamLo = 2800.0,
            currentInspectPosSec = 3100.0,
            deltaY = drawableH * 5f,
            topY = topY,
            botY = botY,
            route = route,
        )
        assertEquals(3000.0, pannedMax.manualCamLo!!, 1e-6)
        assertEquals(3300.0, pannedMax.inspectPosSec!!, 1e-3)
    }

    @Test
    fun `minimap touch hit zone includes generous thumb slop and scrubs lens synchronously`() {
        val (route, _) = sample60MinRoute()
        val canvasW = 1000f
        val canvasH = 800f
        val density = 2f
        val mapW = ridgelineMapWidth(canvasW, density)
        val topY = ridgelineDrawableTopY(canvasH)
        val botY = ridgelineDrawableBotY(canvasH, density)

        assertFalse("Center trail tap must NOT be classified as minimap", isMinimapTouch(mapW * 0.5f, canvasW, density))
        assertTrue("Tap within 16dp left slop of minimap must hit minimap", isMinimapTouch(mapW - 8f * density, canvasW, density))
        assertTrue("Tap directly on minimap strip must hit minimap", isMinimapTouch(canvasW - 16f * density, canvasW, density))

        // Bottom of minimap -> start (0s, camLo=0)
        val atBottom = scrubMinimapToY(y = botY, topY = topY, botY = botY, route = route)
        assertEquals(0.0, atBottom.inspectPosSec!!, 1e-6)
        assertEquals(0.0, atBottom.manualCamLo!!, 1e-6)

        // Midpoint of minimap -> 1800s, viewport lens centered at 1800s -> camLo = 1500s
        val midY = (topY + botY) * 0.5f
        val atMid = scrubMinimapToY(y = midY, topY = topY, botY = botY, route = route)
        assertEquals(1800.0, atMid.inspectPosSec!!, 1e-3)
        assertEquals(1500.0, atMid.manualCamLo!!, 1e-3)

        // Top of minimap -> finish (3600s, camLo clamped to 3000s)
        val atTop = scrubMinimapToY(y = topY, topY = topY, botY = botY, route = route)
        assertEquals(3600.0, atTop.inspectPosSec!!, 1e-6)
        assertEquals(3000.0, atTop.manualCamLo!!, 1e-6)
    }

    @Test
    fun `short route that fits whole still supports scrubbing inspectPosSec across all intervals`() {
        val shortRoute = RidgelineRoute(
            listOf(
                RouteInterval(grade = 0.0, speed = 3.5, durSec = 180.0),
                RouteInterval(grade = 5.0, speed = 6.0, durSec = 180.0),
            ),
        )
        assertTrue(ridgelineFitsWhole(shortRoute))
        assertEquals(0.0, ridgelineMaxCamLo(shortRoute), 1e-6)

        val scrubbed = scrubMinimapToY(y = 200f, topY = 100f, botY = 500f, route = shortRoute)
        assertEquals(0.0, scrubbed.manualCamLo!!, 1e-6)
        assertEquals(270.0, scrubbed.inspectPosSec!!, 1e-3)
    }

    @Test
    fun `inspectTrailAt formats interval details and total route summary cleanly`() {
        val (route, names) = sample60MinRoute()
        // 2800s sits inside interval 5 ("Fast Finish", 2400..3300s, 9.0 mph, 2.0%)
        val info = inspectTrailAt(
            route = route,
            programName = "1000 Calorie Burn",
            intervalNames = names,
            inspectPosSec = 2800.0,
        )
        assertNotNull(info)
        info!!
        assertEquals("Fast Finish", info.intervalName)
        assertEquals(5, info.intervalIndex)
        assertEquals(7, info.intervalCount)
        assertEquals(2400.0, info.startSec, 1e-6)
        assertEquals(3300.0, info.endSec, 1e-6)
        assertEquals(900.0, info.durationSec, 1e-6)
        assertEquals(9.0, info.speedMph, 1e-6)
        assertEquals(2.0, info.inclinePct, 1e-6)

        val primary = info.primaryLine()
        assertTrue("Primary line must show interval name, range, speed, incline: $primary", "Fast Finish" in primary && "9.0 mph" in primary && "2.0%" in primary)
        val summary = info.summaryLine()
        assertTrue("Summary line must show program name, interval count, total duration, miles, vert: $summary", "1000 Calorie Burn" in summary && "7 intervals" in summary && "1:00:00" in summary && "mi" in summary && "ft" in summary)

        // Non-finite position returns null cleanly; blank/missing names fall back cleanly
        assertNull(inspectTrailAt(route, "1000 Calorie Burn", names, Double.NaN))
        val fallback = inspectTrailAt(route, null, emptyList(), 10.0)!!
        assertEquals("Workout", fallback.programName)
        assertEquals("Interval 1", fallback.intervalName)
    }

    @Test
    fun `auto recenter runs only while advancing and not dragging, and scroll adds zero infinite idle loops`() {
        assertTrue(shouldAutoRecenter(isInspecting = true, advancing = true, isActivelyDragging = false))
        assertFalse("Must stay put while paused/stopped", shouldAutoRecenter(isInspecting = true, advancing = false, isActivelyDragging = false))
        assertFalse("Must not recenter mid-drag", shouldAutoRecenter(isInspecting = true, advancing = true, isActivelyDragging = true))
        assertFalse(shouldAutoRecenter(isInspecting = false, advancing = true, isActivelyDragging = false))

        val mapSource = File("src/main/java/com/precor/treadmill/ui/screens/running/RidgelineMap.kt").readText()
        assertTrue(
            "RidgelineMap must use snap() during active drag and easeInOutCubic otherwise",
            mapSource.contains("if (isActivelyDragging) snap() else tween(1000"),
        )
        assertEquals(
            "RidgelineMap must keep only the advancing-gated marker-pulse infinite transition (zero scroll loops)",
            1,
            Regex("rememberInfiniteTransition\\(").findAll(mapSource).count(),
        )
        assertFalse(
            "RidgelineMap draw path must use primitive topY/botY helpers without Pair allocation",
            mapSource.contains("ridgelineDrawableVerticalBounds("),
        )
        val hudSource = File("src/main/java/com/precor/treadmill/ui/screens/running/RidgelineHud.kt").readText()
        assertTrue(
            "RidgelineHud must track dragCamLo and dragInspectPosSec synchronously across rapid touch events",
            hudSource.contains("var dragCamLo = 0.0") &&
                hudSource.contains("var dragInspectPosSec: Double? = null") &&
                hudSource.contains("currentCamLo = dragCamLo"),
        )
    }
}
