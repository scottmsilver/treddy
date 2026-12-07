package com.precor.treadmill.ui.screens.running

import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.unit.dp
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.precor.treadmill.data.preferences.ServerPreferences
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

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

        // Drag UP back toward start -> camera clamps to 0.0 and head slides smoothly all the way to 0:00!
        val pannedBack = panTrailByDeltaY(
            currentCamLo = pannedDown.manualCamLo!!,
            currentInspectPosSec = pannedDown.inspectPosSec,
            deltaY = -drawableH * 2f,
            topY = topY,
            botY = botY,
            route = route,
        )
        assertEquals(0.0, pannedBack.manualCamLo!!, 1e-6)
        assertEquals(0.0, pannedBack.inspectPosSec!!, 1e-3)

        // Drag far DOWN -> camera clamps at maxCamLo = route.total - POS_WINDOW (3000s) and head reaches FINISH (3600s)!
        val pannedMax = panTrailByDeltaY(
            currentCamLo = 2800.0,
            currentInspectPosSec = 3100.0,
            deltaY = drawableH * 5f,
            topY = topY,
            botY = botY,
            route = route,
        )
        assertEquals(3000.0, pannedMax.manualCamLo!!, 1e-6)
        assertEquals(3600.0, pannedMax.inspectPosSec!!, 1e-3)

        // Smooth edge inspection step-by-step: pinned at camLo=0.0, inspectPosSec glides smoothly across [0, 300]
        val edgeStep = panTrailByDeltaY(
            currentCamLo = 0.0,
            currentInspectPosSec = 300.0,
            deltaY = -drawableH * 0.25f, // -150s
            topY = topY,
            botY = botY,
            route = route,
        )
        assertEquals(0.0, edgeStep.manualCamLo!!, 1e-6)
        assertEquals(150.0, edgeStep.inspectPosSec!!, 1e-3)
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
        assertFalse(
            "Old bottom TrailInspectorPill must be removed in favor of live head callouts",
            hudSource.contains("TrailInspectorPill"),
        )
    }

    @Test
    fun `placeTrailHeadCallout picks freer side, flips on edge or metricsGuard collision, and clamps cleanly`() {
        val mapW = 700f
        val centerX = 350f
        val topY = 74f
        val botY = 700f
        val pillW = 240f
        val pillH = 52f

        // Anchor left of center -> prefers right side
        val rightSide = placeTrailHeadCallout(
            anchorX = 250f, anchorY = 400f, pillW = pillW, pillH = pillH,
            centerX = centerX, mapW = mapW, topY = topY, botY = botY,
        )
        assertTrue("Anchor left of center should place callout on right", rightSide.placedRight)
        assertEquals(268f, rightSide.left, 1e-3f)

        // Anchor right of center -> prefers left side
        val leftSide = placeTrailHeadCallout(
            anchorX = 480f, anchorY = 400f, pillW = pillW, pillH = pillH,
            centerX = centerX, mapW = mapW, topY = topY, botY = botY,
        )
        assertFalse("Anchor right of center should place callout on left", leftSide.placedRight)
        assertEquals(480f - 18f - pillW, leftSide.left, 1e-3f)

        // Anchor near left edge where left would clip -> flips to right and stays in [8f, mapW - 6f - pillW]
        val flippedRight = placeTrailHeadCallout(
            anchorX = 120f, anchorY = 400f, pillW = pillW, pillH = pillH,
            centerX = 80f, mapW = mapW, topY = topY, botY = botY,
        )
        assertTrue("Clipped left preference must flip to right", flippedRight.placedRight)
        assertTrue(flippedRight.left >= 8f && flippedRight.left + pillW <= mapW - 6f)

        // Collision with top-left metricsGuard -> flips right (or nudges below) so final rect never overlaps guard
        val metricsGuard = Rect(left = 16f, top = 16f, right = 260f, bottom = 220f)
        val dodged = placeTrailHeadCallout(
            anchorX = 360f, anchorY = 120f, pillW = pillW, pillH = pillH,
            centerX = 300f, mapW = mapW, topY = topY, botY = botY,
            metricsGuard = metricsGuard,
        )
        val dodgedRect = Rect(dodged.left, dodged.top, dodged.left + pillW, dodged.top + pillH)
        assertFalse("Callout must never overlap metricsGuard: $dodgedRect vs $metricsGuard", dodgedRect.overlaps(metricsGuard))

        // Vertical bounds clamping at top and bottom extremes
        val atTop = placeTrailHeadCallout(250f, topY - 40f, pillW, pillH, centerX, mapW, topY, botY)
        assertEquals(topY, atTop.top, 1e-3f)
        val atBot = placeTrailHeadCallout(250f, botY + 40f, pillW, pillH, centerX, mapW, topY, botY)
        assertEquals(botY - pillH, atBot.top, 1e-3f)
    }

    @Test
    fun `trail thickness presets parse, persist in ServerPreferences, and speed wave ribbon extrudes safely`() = runBlocking {
        assertEquals(TrailThicknessPreset.SPEED_WAVE, TrailThicknessPreset.DEFAULT)
        assertEquals(TrailThicknessPreset.SPEED_WAVE, TrailThicknessPreset.fromKey(null))
        assertEquals(TrailThicknessPreset.SPEED_WAVE, TrailThicknessPreset.fromKey("unknown"))
        assertEquals(TrailThicknessPreset.THIN, TrailThicknessPreset.fromKey("thin"))
        assertEquals(TrailThicknessPreset.MEDIUM, TrailThicknessPreset.fromKey("medium"))
        assertEquals(TrailThicknessPreset.BOLD, TrailThicknessPreset.fromKey("BOLD"))
        assertEquals(TrailThicknessPreset.EXTRA_BOLD, TrailThicknessPreset.fromKey("xl"))
        assertEquals(TrailThicknessPreset.SPEED_WAVE, TrailThicknessPreset.fromKey("speed"))

        val tempDir = Files.createTempDirectory("trail-thickness-prefs-test").toFile()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val store = PreferenceDataStoreFactory.create(scope = scope) {
                File(tempDir, "prefs.preferences_pb")
            }
            val prefs = ServerPreferences(store)
            assertEquals(TrailThicknessPreset.SPEED_WAVE.key, prefs.trailThickness.first())
            prefs.setTrailThickness(TrailThicknessPreset.THIN.key)
            assertEquals(TrailThicknessPreset.THIN.key, prefs.trailThickness.first())
            prefs.setTrailThickness("invalid-key")
            assertEquals(TrailThicknessPreset.SPEED_WAVE.key, prefs.trailThickness.first())
        } finally {
            scope.cancel()
            tempDir.deleteRecursively()
        }

        val prefsSrc = File("src/main/java/com/precor/treadmill/data/preferences/ServerPreferences.kt").readText()
        assertTrue("ServerPreferences must migrate key to trail_thickness_v2", prefsSrc.contains("\"trail_thickness_v2\""))

        // Absolute speed wave width mapping: 3.0 dp at <= 2 mph -> 13.0 dp at >= 9.5 mph
        assertEquals(3.0f, trailSpeedWaveWidthDp(1.0), 1e-3f)
        assertEquals(3.0f, trailSpeedWaveWidthDp(2.0), 1e-3f)
        assertEquals(13.0f, trailSpeedWaveWidthDp(9.5), 1e-3f)
        assertEquals(13.0f, trailSpeedWaveWidthDp(12.0), 1e-3f)

        // Blended 45% abs + 55% rel contrast on a moderate 3.0 -> 5.0 mph hill workout (> 2.5x!)
        val hillSlow = trailSpeedWaveWidthDp(3.0, routeMinSpeedMph = 3.0, routeMaxSpeedMph = 5.0)
        val hillFast = trailSpeedWaveWidthDp(5.0, routeMinSpeedMph = 3.0, routeMaxSpeedMph = 5.0)
        assertTrue("3.0 -> 5.0 mph hill workout must have > 2.5x width contrast (got $hillSlow -> $hillFast)", hillFast / hillSlow > 2.5f)

        // Constant 4.0 mph route (range < 0.6 mph) stays cleanly uniform
        val constA = trailSpeedWaveWidthDp(4.0, routeMinSpeedMph = 4.0, routeMaxSpeedMph = 4.0)
        val constB = trailSpeedWaveWidthDp(4.0)
        assertEquals(constB, constA, 1e-4f)

        // Ribbon extrusion with coincident points (zero-length tangent guard) produces finite widths & wider fast section
        val route = RidgelineRoute(
            listOf(
                RouteInterval(grade = 1.0, speed = 2.0, durSec = 300.0),
                RouteInterval(grade = 3.0, speed = 10.0, durSec = 300.0),
            ),
        )
        val samples = listOf(0.0, 50.0, 50.0, 150.0, 300.0, 450.0, 550.0, 600.0)
        val ribbon = buildSpeedWaveTrailRibbon(
            samplePos = samples,
            route = route,
            xAt = { p -> 300f + (p * 0.1).toFloat() },
            yAt = { p -> 600f - p.toFloat() },
            density = 2f,
        )
        assertEquals(samples.size, ribbon.size)
        for (pt in ribbon) {
            assertTrue("All ribbon coords must be finite", pt.leftX.isFinite() && pt.leftY.isFinite() && pt.rightX.isFinite() && pt.rightY.isFinite() && pt.halfWidthPx > 0f)
        }
        assertTrue(
            "Fast 10 mph section must be wider than slow 2 mph section",
            ribbon.last().halfWidthPx > ribbon.first().halfWidthPx * 1.5f,
        )
    }

    @Test
    fun `placeAnchoredTrailHeadCallout stays stationary bottom-left with clean perimeter tether and exit chip aligns with timer`() {
        assertEquals(30.dp, EXIT_CHIP_START_PAD)
        assertEquals(HUD_OUTER_START_PAD + MAP_OVERLAY_INSET, EXIT_CHIP_START_PAD)

        val density = 2f
        val mapW = 760f
        val canvasH = 680f
        val topY = 60f
        val pillW = 280f
        val pillH = 56f
        val metricsGuard = Rect(left = 32f, top = 32f, right = 260f, bottom = 220f)

        // Rock-steady bottom-left pillLeft & pillTop across wildly varying switchback anchorX positions
        val layoutRight = placeAnchoredTrailHeadCallout(
            anchorX = 520f, anchorY = 260f, pillW = pillW, pillH = pillH,
            mapW = mapW, canvasH = canvasH, topY = topY, density = density, metricsGuard = metricsGuard,
        )
        val layoutAbove = placeAnchoredTrailHeadCallout(
            anchorX = 180f, anchorY = 300f, pillW = pillW, pillH = pillH,
            mapW = mapW, canvasH = canvasH, topY = topY, density = density, metricsGuard = metricsGuard,
        )
        assertEquals(32f, layoutRight.pillLeft, 1e-3f)
        assertEquals(layoutRight.pillLeft, layoutAbove.pillLeft, 1e-3f)
        assertEquals(layoutRight.pillTop, layoutAbove.pillTop, 1e-3f)
        assertTrue("Stationary card must sit below metricsGuard", layoutRight.pillTop >= metricsGuard.bottom + 8f * density)

        // Right-side head uses horizontal elbow from card's right edge and stops at 16 dp perimeter
        assertTrue(layoutRight.drawTether)
        assertEquals(layoutRight.pillLeft + pillW, layoutRight.tetherStartX, 1e-3f)
        assertNotNull("Right-side head must include horizontal elbow", layoutRight.tetherElbowX)
        val distToRightHead = kotlin.math.hypot(
            (layoutRight.tetherEndX - 520f).toDouble(),
            (layoutRight.tetherEndY - 260f).toDouble(),
        ).toFloat()
        assertEquals(16f * density, distToRightHead, 0.5f)

        // Above-card head starts from card's top edge with no elbow and stops at 16 dp perimeter
        assertTrue(layoutAbove.drawTether)
        assertEquals(layoutAbove.pillTop, layoutAbove.tetherStartY, 1e-3f)
        assertNull("Head above card must connect directly without elbow", layoutAbove.tetherElbowX)
        val distToAboveHead = kotlin.math.hypot(
            (layoutAbove.tetherEndX - 180f).toDouble(),
            (layoutAbove.tetherEndY - 300f).toDouble(),
        ).toFloat()
        assertEquals(16f * density, distToAboveHead, 0.5f)

        // Overlap suppression when trail head sits inside or within 18 dp of the card
        val overlapped = placeAnchoredTrailHeadCallout(
            anchorX = layoutRight.pillLeft + 80f, anchorY = layoutRight.pillTop + 20f,
            pillW = pillW, pillH = pillH, mapW = mapW, canvasH = canvasH, topY = topY, density = density,
        )
        assertFalse("Tether must be suppressed when head overlaps card", overlapped.drawTether)

        // Small canvas clamps pillTop below metricsGuard instead of colliding with it
        val tightGuard = placeAnchoredTrailHeadCallout(
            anchorX = 520f, anchorY = 180f, pillW = pillW, pillH = pillH,
            mapW = mapW, canvasH = 260f, topY = topY, density = density, metricsGuard = metricsGuard,
        )
        assertTrue("Tight canvas must still clear metricsGuard bottom + 8dp", tightGuard.pillTop >= metricsGuard.bottom + 8f * density)
    }
}
