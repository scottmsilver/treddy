package com.precor.treadmill.ui.screens.running

import androidx.compose.ui.geometry.Rect
import kotlin.math.exp
import kotlin.math.hypot
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

internal const val AUTO_RECENTER_TIMEOUT_MS = 10_000L
internal const val MINIMAP_TOUCH_SLOP_DP = 16f

/**
 * User-selectable trail thickness presets for the center switchback trail.
 * Purely human-facing labels (`Thin`, `Medium`, `Bold`, `XL`, `Speed`).
 */
enum class TrailThicknessPreset(
    val key: String,
    val label: String,
    val baseStrokeDp: Float,
) {
    THIN("thin", "Thin", 3.4f),
    MEDIUM("medium", "Medium", 6.0f),
    BOLD("bold", "Bold", 9.0f),
    EXTRA_BOLD("xl", "XL", 12.5f),
    SPEED_WAVE("speed", "Speed", 3.5f);

    companion object {
        val DEFAULT: TrailThicknessPreset = SPEED_WAVE

        fun fromKey(key: String?): TrailThicknessPreset {
            val normalized = key?.trim() ?: return DEFAULT
            return entries.firstOrNull { it.key.equals(normalized, ignoreCase = true) } ?: DEFAULT
        }
    }
}

/**
 * Placed bounding-box top-left for the center-trail live head callout pill.
 */
internal data class TrailHeadCalloutPlacement(
    val left: Float,
    val top: Float,
    val placedRight: Boolean,
)

/**
 * Stationary bottom-left layout + visual tether geometry connecting the anchored
 * trail inspection readout card to the live trail head reticle.
 */
internal data class AnchoredTrailCalloutLayout(
    val pillLeft: Float,
    val pillTop: Float,
    val drawTether: Boolean,
    val tetherStartX: Float,
    val tetherStartY: Float,
    val tetherElbowX: Float?,
    val tetherElbowY: Float?,
    val tetherEndX: Float,
    val tetherEndY: Float,
)

/**
 * One extruded cross-section of the variable-width `SPEED_WAVE` center trail ribbon.
 */
internal data class SpeedWaveRibbonPoint(
    val posSec: Double,
    val leftX: Float,
    val leftY: Float,
    val rightX: Float,
    val rightY: Float,
    val halfWidthPx: Float,
)

/**
 * Pure camera/inspection state for synchronized scrolling of the center switchback
 * trail map and the right-side Fluid Spline Wave minimap.
 *
 * When [manualCamLo] and [inspectPosSec] are both `null`, the camera follows the
 * live workout marker automatically (`computeTargetLo`).
 */
internal data class RidgelineScrollState(
    val manualCamLo: Double? = null,
    val inspectPosSec: Double? = null,
) {
    val isInspecting: Boolean
        get() = manualCamLo != null || inspectPosSec != null
}

/**
 * Summary of the interval under the user's current inspection point, plus overall
 * route stats for the Trail Inspector overlay pill.
 */
internal data class TrailInspectionInfo(
    val programName: String,
    val intervalIndex: Int,
    val intervalCount: Int,
    val intervalName: String,
    val startSec: Double,
    val endSec: Double,
    val durationSec: Double,
    val speedMph: Double,
    val inclinePct: Double,
    val totalDurationSec: Double,
    val totalMiles: Double,
    val totalVertFeet: Double,
) {
    fun primaryLine(): String =
        "$intervalName · ${ridgelineFmtTime(startSec)}–${ridgelineFmtTime(endSec)} " +
            "(${ridgelineFmtTime(durationSec)}) · ${"%.1f".format(speedMph)} mph · ${"%.1f".format(inclinePct)}%"

    fun summaryLine(): String =
        "$programName · $intervalCount ${if (intervalCount == 1) "interval" else "intervals"} · " +
            "${ridgelineFmtTime(totalDurationSec)} · ${"%.2f".format(totalMiles)} mi · " +
            "${"%,d".format(totalVertFeet.roundToInt())} ft"
}

/** True when the entire route fits in one screen without viewport windowing. */
internal fun ridgelineFitsWhole(route: RidgelineRoute): Boolean =
    route.total <= POS_WINDOW * 1.12

/** Visible route span in planned seconds for the current route. */
internal fun ridgelineWindowSpan(route: RidgelineRoute): Double =
    if (ridgelineFitsWhole(route)) route.total * 1.02 else POS_WINDOW

/** Maximum valid lower camera bound (`camLo`) for the current route. */
internal fun ridgelineMaxCamLo(route: RidgelineRoute): Double =
    if (ridgelineFitsWhole(route)) 0.0 else max(0.0, route.total - POS_WINDOW)

/** Primitive vertical drawable top bound (zero-alloc for 60 fps draw path). */
internal fun ridgelineDrawableTopY(canvasHeight: Float): Float = 74f / 800f * canvasHeight

/** Primitive vertical drawable bottom bound (zero-alloc for 60 fps draw path). */
internal fun ridgelineDrawableBotY(canvasHeight: Float, density: Float): Float =
    canvasHeight - 50f * density

/** Left X threshold (px) for the right-side minimap touch hit zone (includes generous thumb slop). */
internal fun minimapTouchLeftX(canvasWidth: Float, density: Float): Float =
    max(0f, ridgelineMapWidth(canvasWidth, density) - MINIMAP_TOUCH_SLOP_DP * density)

/** True if touch X falls within the right-side minimap scrubbing strip (including hit slop). */
internal fun isMinimapTouch(x: Float, canvasWidth: Float, density: Float): Boolean =
    x.isFinite() && canvasWidth > 0f && x >= minimapTouchLeftX(canvasWidth, density)

/**
 * Natural vertical map pan on the center trail:
 * dragging DOWN (`deltaY > 0`) pulls higher-up future trail downward into view (`camLo` increases
 * toward finish); dragging UP (`deltaY < 0`) pans back toward the start (`camLo` decreases).
 */
internal fun panTrailByDeltaY(
    currentCamLo: Double,
    currentInspectPosSec: Double?,
    deltaY: Float,
    topY: Float,
    botY: Float,
    route: RidgelineRoute,
): RidgelineScrollState {
    if (route.count <= 0 || route.total <= 0.0 || !deltaY.isFinite() || botY <= topY) {
        return RidgelineScrollState()
    }
    val ew = ridgelineWindowSpan(route)
    val maxLo = ridgelineMaxCamLo(route)
    val drawableH = (botY - topY).toDouble()
    val deltaPos = (deltaY.toDouble() / drawableH) * ew
    return if (maxLo > 0.0) {
        val baseLo = if (currentCamLo.isFinite()) currentCamLo.coerceIn(0.0, maxLo) else 0.0
        val baseInspect = currentInspectPosSec?.takeIf { it.isFinite() }
            ?: (baseLo + ew * 0.5).coerceIn(0.0, route.total)
        val nextInspect = (baseInspect + deltaPos).coerceIn(0.0, route.total)
        val nextLo = (nextInspect - ew * 0.5).coerceIn(0.0, maxLo)
        val clampedInspect = nextInspect.coerceIn(nextLo, min(route.total, nextLo + ew))
        RidgelineScrollState(manualCamLo = nextLo, inspectPosSec = clampedInspect)
    } else {
        // Short route fits whole: dragging still scrubs the inspected position across [0, total].
        val baseInspect = currentInspectPosSec?.takeIf { it.isFinite() } ?: (route.total * 0.5)
        val nextInspect = (baseInspect + deltaPos).coerceIn(0.0, route.total)
        RidgelineScrollState(manualCamLo = 0.0, inspectPosSec = nextInspect)
    }
}

/**
 * Tap or vertical drag on the right-side minimap: maps screen Y directly to route position
 * (`botY` = 0 s start, `topY` = `route.total` finish) and centers the amber viewport lens there.
 */
internal fun scrubMinimapToY(
    y: Float,
    topY: Float,
    botY: Float,
    route: RidgelineRoute,
): RidgelineScrollState {
    if (route.count <= 0 || route.total <= 0.0 || !y.isFinite() || botY <= topY) {
        return RidgelineScrollState()
    }
    val frac = ((botY - y) / (botY - topY)).toDouble().coerceIn(0.0, 1.0)
    val targetPos = (frac * route.total).coerceIn(0.0, route.total)
    val maxLo = ridgelineMaxCamLo(route)
    val ew = ridgelineWindowSpan(route)
    val camLo = if (maxLo > 0.0) (targetPos - ew * 0.5).coerceIn(0.0, maxLo) else 0.0
    return RidgelineScrollState(manualCamLo = camLo, inspectPosSec = targetPos)
}

/** Computes interval + overall route metadata for the Trail Inspector pill at [inspectPosSec]. */
internal fun inspectTrailAt(
    route: RidgelineRoute,
    programName: String?,
    intervalNames: List<String>,
    inspectPosSec: Double,
): TrailInspectionInfo? {
    if (route.count <= 0 || route.total <= 0.0 || !inspectPosSec.isFinite()) return null
    val clampedPos = inspectPosSec.coerceIn(0.0, route.total)
    val idx = route.idxAt(clampedPos).coerceIn(0, route.count - 1)
    val startSec = route.startOf(idx)
    val endSec = route.endOf(idx)
    val ivName = intervalNames.getOrNull(idx)?.takeIf { it.isNotBlank() } ?: "Interval ${idx + 1}"
    val progName = programName?.takeIf { it.isNotBlank() } ?: "Workout"
    return TrailInspectionInfo(
        programName = progName,
        intervalIndex = idx,
        intervalCount = route.count,
        intervalName = ivName,
        startSec = startSec,
        endSec = endSec,
        durationSec = (endSec - startSec).coerceAtLeast(0.0),
        speedMph = route.speedIdx(idx),
        inclinePct = route.gradeIdx(idx),
        totalDurationSec = route.total,
        totalMiles = route.totalMi,
        totalVertFeet = route.vertAt(route.total),
    )
}

/** Auto-recenter after inactivity ONLY while the workout is actively advancing and no drag is active. */
internal fun shouldAutoRecenter(
    isInspecting: Boolean,
    advancing: Boolean,
    isActivelyDragging: Boolean,
): Boolean = isInspecting && advancing && !isActivelyDragging

/**
 * Pure placement for the live center-trail head callout pill.
 * Picks the freer horizontal side relative to [centerX], flips if the preferred side clips
 * `[8f, mapW - 6f]` or overlaps [metricsGuard], clamps cleanly inside the drawable area, and
 * nudges vertically below [metricsGuard] if both horizontal sides still collide with it.
 */
internal fun placeTrailHeadCallout(
    anchorX: Float,
    anchorY: Float,
    pillW: Float,
    pillH: Float,
    centerX: Float,
    mapW: Float,
    topY: Float,
    botY: Float,
    metricsGuard: Rect? = null,
    gapPx: Float = 18f,
): TrailHeadCalloutPlacement {
    val safeW = if (pillW.isFinite() && pillW > 0f) pillW else 0f
    val safeH = if (pillH.isFinite() && pillH > 0f) pillH else 0f
    val safeAnchorX = if (anchorX.isFinite()) anchorX else centerX
    val safeAnchorY = if (anchorY.isFinite()) anchorY else (topY + botY) * 0.5f
    val minLeft = 8f
    val maxLeft = max(minLeft, mapW - 6f - safeW)
    val minTop = topY
    val maxTop = max(minTop, botY - safeH)
    var top = (safeAnchorY - safeH * 0.5f).coerceIn(minTop, maxTop)

    val preferRight = safeAnchorX <= centerX
    val rightRawLeft = safeAnchorX + gapPx
    val leftRawLeft = safeAnchorX - gapPx - safeW

    fun fitsBounds(rawLeft: Float): Boolean =
        rawLeft >= minLeft && rawLeft + safeW <= mapW - 6f

    fun overlapsGuard(left: Float, t: Float): Boolean {
        val guard = metricsGuard ?: return false
        return Rect(left, t, left + safeW, t + safeH).overlaps(guard)
    }

    fun evaluate(isRight: Boolean): Triple<Float, Boolean, Boolean> {
        val raw = if (isRight) rightRawLeft else leftRawLeft
        val clamped = raw.coerceIn(minLeft, maxLeft)
        return Triple(clamped, fitsBounds(raw), overlapsGuard(clamped, top))
    }

    val (prefLeft, prefFits, prefOverlap) = evaluate(preferRight)
    val (altLeft, altFits, altOverlap) = evaluate(!preferRight)

    val chooseAlt = when {
        !prefOverlap && prefFits -> false
        !altOverlap && altFits -> true
        prefOverlap && !altOverlap -> true
        !prefFits && altFits && !altOverlap -> true
        else -> false
    }

    val placedRight = if (chooseAlt) !preferRight else preferRight
    val chosenLeft = if (chooseAlt) altLeft else prefLeft
    if (overlapsGuard(chosenLeft, top) && metricsGuard != null) {
        val belowGuard = (metricsGuard.bottom + 8f).coerceIn(minTop, maxTop)
        if (!overlapsGuard(chosenLeft, belowGuard)) {
            top = belowGuard
        }
    }

    return TrailHeadCalloutPlacement(
        left = chosenLeft.coerceIn(minLeft, maxLeft),
        top = top.coerceIn(minTop, maxTop),
        placedRight = placedRight,
    )
}

/**
 * Anchors the trail inspection readout card in ONE stationary bottom-left position on the map
 * and computes a clean dashed visual tether from the card border to the outer perimeter
 * ([headOuterRadiusPx]) of the live trail head reticle at ([anchorX], [anchorY]).
 */
internal fun placeAnchoredTrailHeadCallout(
    anchorX: Float,
    anchorY: Float,
    pillW: Float,
    pillH: Float,
    mapW: Float,
    canvasH: Float,
    topY: Float,
    density: Float,
    metricsGuard: Rect? = null,
    headOuterRadiusPx: Float = 16f * density,
): AnchoredTrailCalloutLayout {
    val safeDensity = if (density.isFinite() && density > 0f) density else 1f
    val safeW = if (pillW.isFinite() && pillW > 0f) pillW else 0f
    val safeH = if (pillH.isFinite() && pillH > 0f) pillH else 0f
    val safeMapW = if (mapW.isFinite() && mapW > 0f) mapW else safeW + 16f
    val safeTopY = if (topY.isFinite()) topY else 0f
    val safeCanvasH = if (canvasH.isFinite() && canvasH > 0f) canvasH else safeTopY + safeH + 32f
    val guardFloor = (metricsGuard?.bottom?.takeIf { it.isFinite() } ?: safeTopY) + 8f * safeDensity

    val pillLeft = (16f * safeDensity).coerceIn(8f, max(8f, safeMapW - 6f - safeW))
    val pillTop = (safeCanvasH - 16f * safeDensity - safeH).coerceAtLeast(max(safeTopY, guardFloor))
    val pillRight = pillLeft + safeW
    val pillBottom = pillTop + safeH

    val safeAnchorX = if (anchorX.isFinite()) anchorX else pillLeft
    val safeAnchorY = if (anchorY.isFinite()) anchorY else pillTop
    val outerR = if (headOuterRadiusPx.isFinite() && headOuterRadiusPx >= 0f) headOuterRadiusPx else 16f * safeDensity

    // Suppress tether whenever the trail head is inside or within 18 dp of the card rect.
    val nearDx = max(0f, max(pillLeft - safeAnchorX, safeAnchorX - pillRight))
    val nearDy = max(0f, max(pillTop - safeAnchorY, safeAnchorY - pillBottom))
    if (hypot(nearDx.toDouble(), nearDy.toDouble()).toFloat() <= 18f * safeDensity) {
        return AnchoredTrailCalloutLayout(
            pillLeft = pillLeft,
            pillTop = pillTop,
            drawTether = false,
            tetherStartX = pillRight,
            tetherStartY = pillTop + safeH * 0.38f,
            tetherElbowX = null,
            tetherElbowY = null,
            tetherEndX = safeAnchorX,
            tetherEndY = safeAnchorY,
        )
    }

    val startX: Float
    val startY: Float
    val elbowX: Float?
    val elbowY: Float?
    val fromX: Float
    val fromY: Float

    if (safeAnchorX > pillRight + 16f * safeDensity) {
        startX = pillRight
        startY = pillTop + safeH * 0.38f
        val ex = pillRight + min(24f * safeDensity, (safeAnchorX - pillRight) * 0.35f)
        elbowX = ex
        elbowY = startY
        fromX = ex
        fromY = startY
    } else {
        val inset = min(14f * safeDensity, safeW * 0.5f)
        startX = safeAnchorX.coerceIn(pillLeft + inset, max(pillLeft + inset, pillRight - inset))
        startY = pillTop
        elbowX = null
        elbowY = null
        fromX = startX
        fromY = startY
    }

    val vx = safeAnchorX - fromX
    val vy = safeAnchorY - fromY
    val dist = hypot(vx.toDouble(), vy.toDouble()).toFloat()
    if (!dist.isFinite() || dist <= outerR + 1e-3f) {
        return AnchoredTrailCalloutLayout(
            pillLeft = pillLeft,
            pillTop = pillTop,
            drawTether = false,
            tetherStartX = startX,
            tetherStartY = startY,
            tetherElbowX = elbowX,
            tetherElbowY = elbowY,
            tetherEndX = safeAnchorX,
            tetherEndY = safeAnchorY,
        )
    }

    val endX = safeAnchorX - (vx / dist) * outerR
    val endY = safeAnchorY - (vy / dist) * outerR
    return AnchoredTrailCalloutLayout(
        pillLeft = pillLeft,
        pillTop = pillTop,
        drawTether = true,
        tetherStartX = startX,
        tetherStartY = startY,
        tetherElbowX = elbowX,
        tetherElbowY = elbowY,
        tetherEndX = endX,
        tetherEndY = endY,
    )
}

internal const val SPEED_WAVE_MIN_WIDTH_DP = 3.0f
internal const val SPEED_WAVE_MAX_WIDTH_DP = 13.0f

/**
 * Maps belt speed (mph) to 2D ribbon stroke width in dp (`3.0 dp`..`13.0 dp`).
 * Blends 45% absolute speed (`2.0..9.5 mph`) with 55% route-relative speed whenever the route
 * spans `>= 0.6 mph`, so moderate hill workouts (e.g. `3.0 -> 5.0 mph`) still show crisp contrast
 * while constant-speed routes remain cleanly uniform.
 */
internal fun trailSpeedWaveWidthDp(
    speedMph: Double,
    routeMinSpeedMph: Double = Double.NaN,
    routeMaxSpeedMph: Double = Double.NaN,
): Float {
    val safeSpeed = if (speedMph.isFinite()) speedMph else 0.0
    val absNorm = ((safeSpeed - 2.0) / (9.5 - 2.0)).coerceIn(0.0, 1.0).toFloat()
    val hasRange = routeMinSpeedMph.isFinite() && routeMaxSpeedMph.isFinite() &&
        (routeMaxSpeedMph - routeMinSpeedMph) >= 0.6
    val norm = if (hasRange) {
        val relNorm = ((safeSpeed - routeMinSpeedMph) / (routeMaxSpeedMph - routeMinSpeedMph))
            .coerceIn(0.0, 1.0).toFloat()
        0.45f * absNorm + 0.55f * relNorm
    } else {
        absNorm
    }
    return SPEED_WAVE_MIN_WIDTH_DP + (SPEED_WAVE_MAX_WIDTH_DP - SPEED_WAVE_MIN_WIDTH_DP) * norm
}

/**
 * Builds normal-extruded left/right ribbon edge points for the 2D `SPEED_WAVE` center trail preset.
 * Computes route-wide speed min/max for blended contrast, smooths half-widths with time-domain
 * Gaussian weights (`sigmaSec = min(14.0, max(3.0, route.total * 0.025))`), gently clamps sharp
 * switchback normal turns (`dot < 0.6`) to prevent bow-tie self-intersection, and guards degenerate
 * zero-length tangents / non-finite coordinates against NaN.
 */
internal fun buildSpeedWaveTrailRibbon(
    samplePos: List<Double>,
    route: RidgelineRoute,
    xAt: (Double) -> Float,
    yAt: (Double) -> Float,
    density: Float,
): List<SpeedWaveRibbonPoint> {
    if (samplePos.size < 2 || !density.isFinite() || density <= 0f) return emptyList()
    val n = samplePos.size
    var routeMinSpeed = Double.POSITIVE_INFINITY
    var routeMaxSpeed = Double.NEGATIVE_INFINITY
    for (idx in 0 until route.count) {
        val spd = route.speedIdx(idx)
        if (spd.isFinite()) {
            if (spd < routeMinSpeed) routeMinSpeed = spd
            if (spd > routeMaxSpeed) routeMaxSpeed = spd
        }
    }
    if (!routeMinSpeed.isFinite() || !routeMaxSpeed.isFinite()) {
        routeMinSpeed = Double.NaN
        routeMaxSpeed = Double.NaN
    }

    val xs = FloatArray(n)
    val ys = FloatArray(n)
    val rawHalfW = FloatArray(n)
    for (i in 0 until n) {
        val p = samplePos[i]
        val x = xAt(p)
        val y = yAt(p)
        if (!x.isFinite() || !y.isFinite()) return emptyList()
        xs[i] = x
        ys[i] = y
        val speed = route.speedIdx(route.idxAt(p))
        rawHalfW[i] = trailSpeedWaveWidthDp(speed, routeMinSpeed, routeMaxSpeed) * density * 0.5f
    }

    // Time-domain Gaussian smoothing over samplePos[j] - samplePos[i] for organic speed swells.
    val sigmaSec = min(14.0, max(3.0, route.total * 0.025))
    val invTwoSigmaSq = 1.0 / (2.0 * sigmaSec * sigmaSec)
    val cutoffSec = sigmaSec * 3.0
    val smoothHalfW = FloatArray(n)
    for (i in 0 until n) {
        val pi = samplePos[i]
        var sum = rawHalfW[i]
        var wSum = 1f
        var j = i - 1
        while (j >= 0) {
            val dt = kotlin.math.abs(samplePos[j] - pi)
            if (dt > cutoffSec) break
            val w = exp(-(dt * dt) * invTwoSigmaSq).toFloat()
            sum += rawHalfW[j] * w
            wSum += w
            j--
        }
        j = i + 1
        while (j < n) {
            val dt = kotlin.math.abs(samplePos[j] - pi)
            if (dt > cutoffSec) break
            val w = exp(-(dt * dt) * invTwoSigmaSq).toFloat()
            sum += rawHalfW[j] * w
            wSum += w
            j++
        }
        smoothHalfW[i] = if (wSum > 0f) sum / wSum else rawHalfW[i]
    }

    val nxArr = FloatArray(n)
    val nyArr = FloatArray(n)
    var lastNx = 1f
    var lastNy = 0f
    for (i in 0 until n) {
        val prevIdx = max(0, i - 1)
        val nextIdx = min(n - 1, i + 1)
        var dx = xs[nextIdx] - xs[prevIdx]
        var dy = ys[nextIdx] - ys[prevIdx]
        var len = hypot(dx.toDouble(), dy.toDouble()).toFloat()
        if (len < 1e-4f && i > 0) {
            dx = xs[i] - xs[i - 1]
            dy = ys[i] - ys[i - 1]
            len = hypot(dx.toDouble(), dy.toDouble()).toFloat()
        }
        if (len < 1e-4f && i + 1 < n) {
            dx = xs[i + 1] - xs[i]
            dy = ys[i + 1] - ys[i]
            len = hypot(dx.toDouble(), dy.toDouble()).toFloat()
        }
        if (len >= 1e-4f && len.isFinite()) {
            lastNx = -dy / len
            lastNy = dx / len
        }
        nxArr[i] = lastNx
        nyArr[i] = lastNy
    }

    val out = ArrayList<SpeedWaveRibbonPoint>(n)
    for (i in 0 until n) {
        val nx = nxArr[i]
        val ny = nyArr[i]
        var minDot = 1f
        if (i > 0) {
            minDot = min(minDot, nx * nxArr[i - 1] + ny * nyArr[i - 1])
        }
        if (i + 1 < n) {
            minDot = min(minDot, nx * nxArr[i + 1] + ny * nyArr[i + 1])
        }
        val turnFactor = if (minDot < 0.6f) {
            ((minDot + 0.4f) / 1.0f).coerceIn(0.35f, 1.0f)
        } else {
            1f
        }
        val hw = smoothHalfW[i] * turnFactor
        val x = xs[i]
        val y = ys[i]
        out.add(
            SpeedWaveRibbonPoint(
                posSec = samplePos[i],
                leftX = x + nx * hw,
                leftY = y + ny * hw,
                rightX = x - nx * hw,
                rightY = y - ny * hw,
                halfWidthPx = hw,
            ),
        )
    }
    return out
}
