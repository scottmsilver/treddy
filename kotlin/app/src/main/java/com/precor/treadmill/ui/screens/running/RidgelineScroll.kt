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
        val DEFAULT: TrailThicknessPreset = THIN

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

internal const val SPEED_WAVE_MIN_WIDTH_DP = 3.5f
internal const val SPEED_WAVE_MAX_WIDTH_DP = 11.5f

/** Maps belt speed (mph) to ribbon stroke width in dp (`3.5 dp` at `<=2 mph` -> `11.5 dp` at `>=10 mph`). */
internal fun trailSpeedWaveWidthDp(speedMph: Double): Float {
    val norm = minimapSpeedNorm(speedMph)
    return SPEED_WAVE_MIN_WIDTH_DP + (SPEED_WAVE_MAX_WIDTH_DP - SPEED_WAVE_MIN_WIDTH_DP) * norm
}

/**
 * Builds normal-extruded left/right ribbon edge points for the `SPEED_WAVE` center trail preset.
 * Reuses [minimapSpeedNorm] + Gaussian smoothing over visible samples so speed transitions swell
 * smoothly, and guards degenerate zero-length tangents / non-finite coordinates against NaN.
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
        rawHalfW[i] = trailSpeedWaveWidthDp(speed) * density * 0.5f
    }

    // Gaussian smoothing over visible sample indices (radius = 4, sigma = 1.8) for organic swells.
    val radius = 4
    val sigma = 1.8
    val weights = FloatArray(radius * 2 + 1) { k ->
        val d = (k - radius).toDouble()
        exp(-(d * d) / (2.0 * sigma * sigma)).toFloat()
    }
    val smoothHalfW = FloatArray(n)
    for (i in 0 until n) {
        var sum = 0f
        var wSum = 0f
        for (o in -radius..radius) {
            val j = (i + o).coerceIn(0, n - 1)
            val w = weights[o + radius]
            sum += rawHalfW[j] * w
            wSum += w
        }
        smoothHalfW[i] = if (wSum > 0f) sum / wSum else rawHalfW[i]
    }

    val out = ArrayList<SpeedWaveRibbonPoint>(n)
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
        val nx: Float
        val ny: Float
        if (len >= 1e-4f && len.isFinite()) {
            nx = -dy / len
            ny = dx / len
            lastNx = nx
            lastNy = ny
        } else {
            nx = lastNx
            ny = lastNy
        }
        val hw = smoothHalfW[i]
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
