package com.precor.treadmill.ui.screens.running

import kotlin.math.max
import kotlin.math.roundToInt

internal const val AUTO_RECENTER_TIMEOUT_MS = 10_000L
internal const val MINIMAP_TOUCH_SLOP_DP = 16f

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
        val baseLo = if (currentCamLo.isFinite()) currentCamLo else 0.0
        val nextLo = (baseLo + deltaPos).coerceIn(0.0, maxLo)
        val centerPos = (nextLo + ew * 0.5).coerceIn(0.0, route.total)
        RidgelineScrollState(manualCamLo = nextLo, inspectPosSec = centerPos)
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
