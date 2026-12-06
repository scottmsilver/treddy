package com.precor.treadmill.ui.screens.running

import androidx.compose.ui.graphics.Color
import kotlin.math.ceil
import kotlin.math.exp
import kotlin.math.max
import kotlin.math.min

/** Right-edge minimap layout dimensions shared by drawing and geometry tests. */
internal const val MINIMAP_STRIP_WIDTH_DP = 26f
internal const val MINIMAP_RIGHT_MARGIN_DP = 16f
internal const val MINIMAP_MAP_GAP_DP = 14f

/** V2 Fluid Spline Wave tuning constants (ported from minimap_opt2_variants.html). */
internal const val MINIMAP_RIBBON_FILL_RATIO = 25f / 28f
internal const val MINIMAP_MIN_WIDTH_FRAC = 0.28f
internal const val MINIMAP_DEFAULT_RAMP_SEC = 24.0
internal const val MINIMAP_DEFAULT_GLOW_SCALE = 1.0f
internal const val MINIMAP_SPLINE_SAMPLES = 260
internal const val MINIMAP_GRADIENT_STOPS = 65
internal const val MINIMAP_TRAVERSED_ALPHA = 0.24f
internal const val MINIMAP_GLOW_BASE_BLUR_DP = 7.5f
internal const val MINIMAP_GLOW_SPREAD_DP = 2.5f
internal const val MINIMAP_MIN_HALF_W_DP = 1.5f

private const val MINIMAP_SPEED_MIN_MPH = 2.0
private const val MINIMAP_SPEED_MAX_MPH = 10.0
private const val MINIMAP_GAP_INCLINE_FACTOR = 0.045
private const val MINIMAP_EFFORT_MIN = 2.5
private const val MINIMAP_EFFORT_MAX = 11.5
private const val MINIMAP_MAX_SIGMA_SPAN_FRAC = 0.08

/** One dense vertex along the V2 Fluid Spline Wave minimap ribbon. */
internal data class MinimapRibbonSample(
    val posSec: Double,
    val speedMph: Double,
    val gradePct: Double,
    val effort: Float,
    val halfWidthPx: Float,
    val color: Color,
    val liveAlpha: Float,
    val glowAlpha: Float,
)

internal fun minimapSpeedNorm(speedMph: Double): Float {
    if (!speedMph.isFinite()) return 0f
    return ((speedMph - MINIMAP_SPEED_MIN_MPH) /
        (MINIMAP_SPEED_MAX_MPH - MINIMAP_SPEED_MIN_MPH))
        .coerceIn(0.0, 1.0)
        .toFloat()
}

internal fun minimapGapEffort(speedMph: Double, gradePct: Double): Double {
    val safeSpeed = if (speedMph.isFinite()) speedMph.coerceAtLeast(0.0) else 0.0
    val safeGrade = if (gradePct.isFinite()) gradePct.coerceIn(0.0, 14.0) else 0.0
    return safeSpeed * (1.0 + MINIMAP_GAP_INCLINE_FACTOR * safeGrade)
}

internal fun minimapEffortNorm(speedMph: Double, gradePct: Double): Float {
    val gap = minimapGapEffort(speedMph, gradePct)
    return ((gap - MINIMAP_EFFORT_MIN) / (MINIMAP_EFFORT_MAX - MINIMAP_EFFORT_MIN))
        .coerceIn(0.0, 1.0)
        .toFloat()
}

internal fun minimapCombinedEffort(speedMph: Double, gradePct: Double): Float =
    max(minimapSpeedNorm(speedMph), minimapEffortNorm(speedMph, gradePct))

internal fun minimapRibbonHalfWidth(
    speedMph: Double,
    maxRibbonWidthPx: Float,
    minHalfWidthPx: Float = 0f,
): Float {
    if (!maxRibbonWidthPx.isFinite() || maxRibbonWidthPx <= 0f) return 0f
    val maxHalf = maxRibbonWidthPx * 0.5f
    val safeMinHalf = if (minHalfWidthPx.isFinite() && minHalfWidthPx > 0f) {
        min(minHalfWidthPx, maxHalf)
    } else {
        0f
    }
    val widthFrac = MINIMAP_MIN_WIDTH_FRAC +
        (1f - MINIMAP_MIN_WIDTH_FRAC) * minimapSpeedNorm(speedMph)
    return max(safeMinHalf, maxHalf * widthFrac).coerceIn(0f, maxHalf)
}

/**
 * Incline color on the Ridgeline earth ramp with subtle effort saturation/brightness lift:
 * quieter clay-sage at easy pace opening up into a vivid sunlit earth tone at sprint/climb effort.
 */
internal fun minimapEffortColor(
    gradePct: Double,
    speedMph: Double,
    glowScale: Float = MINIMAP_DEFAULT_GLOW_SCALE,
): Color {
    val safeGlow = if (glowScale.isFinite()) glowScale.coerceIn(0f, 1.5f) else 0f
    val safeGrade = if (gradePct.isFinite()) gradePct.coerceIn(0.0, 14.0) else 0.0
    val effT = minimapCombinedEffort(speedMph, safeGrade)
    val raw = RidgelineTheme.gradeColor(safeGrade)
    val dim = RidgelineTheme.dim

    val muteEnd = (0.14f - 0.06f * safeGlow).coerceIn(0.02f, 0.28f)
    val muteAmt = 0.58f + (muteEnd - 0.58f) * effT
    val baseR = raw.red + (dim.red - raw.red) * muteAmt
    val baseG = raw.green + (dim.green - raw.green) * muteAmt
    val baseB = raw.blue + (dim.blue - raw.blue) * muteAmt

    val lumGain = 0.76f + (1.24f + 0.08f * safeGlow - 0.76f) * effT
    val hotLift = max(0f, effT - 0.58f) * (36f / 255f) * (0.45f + 0.55f * safeGlow)

    return Color(
        red = (baseR * lumGain + hotLift).coerceIn(0f, 1f),
        green = (baseG * lumGain + hotLift * 0.92f).coerceIn(0f, 1f),
        blue = (baseB * lumGain + hotLift * 0.78f).coerceIn(0f, 1f),
        alpha = 1f,
    )
}

internal fun minimapLiveAlpha(effort: Float): Float {
    val safeEffort = if (effort.isFinite()) effort.coerceIn(0f, 1f) else 0f
    return 0.76f + (0.98f - 0.76f) * safeEffort
}

internal fun minimapGlowAlpha(
    effort: Float,
    glowScale: Float = MINIMAP_DEFAULT_GLOW_SCALE,
): Float {
    val safeEffort = if (effort.isFinite()) effort.coerceIn(0f, 1f) else 0f
    val safeGlow = if (glowScale.isFinite()) glowScale.coerceIn(0f, 1.5f) else 0f
    val peak = ((safeEffort - 0.32f) / 0.68f).coerceIn(0f, 1f)
    return (peak * 0.52f * safeGlow).coerceIn(0f, 1f)
}

internal fun minimapGlowBlurRadiusPx(
    dp: Float,
    glowScale: Float = MINIMAP_DEFAULT_GLOW_SCALE,
): Float {
    val safeDp = if (dp.isFinite() && dp > 0f) dp else 1f
    val safeGlow = if (glowScale.isFinite()) glowScale.coerceIn(0f, 1.5f) else 0f
    if (safeGlow <= 0.01f) return 0f
    return MINIMAP_GLOW_BASE_BLUR_DP * min(1.4f, 0.45f + 0.65f * safeGlow) * safeDp
}

/**
 * Evaluates the dense Gaussian-filtered V2 Fluid Spline Wave profile across `[mStart, mEnd]`.
 *
 * Pure JVM math (no Android framework calls) so unit tests verify bounds, smoothness,
 * monotonicity, and edge cases directly.
 */
internal fun sampleMinimapFluidSpline(
    route: RidgelineRoute,
    mStart: Double = 0.0,
    mEnd: Double = max(1.0, route.total),
    stripWidthPx: Float,
    dp: Float = 1f,
    sampleCount: Int = MINIMAP_SPLINE_SAMPLES,
    rampSec: Double = MINIMAP_DEFAULT_RAMP_SEC,
    glowScale: Float = MINIMAP_DEFAULT_GLOW_SCALE,
): List<MinimapRibbonSample> {
    val n = sampleCount.coerceAtLeast(2)
    val safeStart = if (mStart.isFinite()) mStart else 0.0
    val safeEnd = if (mEnd.isFinite()) max(safeStart + 1e-6, mEnd) else safeStart + 1.0
    val span = max(1e-6, safeEnd - safeStart)
    val safeStripW = if (stripWidthPx.isFinite() && stripWidthPx > 0f) stripWidthPx else 0f
    val safeDp = if (dp.isFinite() && dp > 0f) dp else 1f
    val maxRibbonW = safeStripW * MINIMAP_RIBBON_FILL_RATIO
    val minHalfW = MINIMAP_MIN_HALF_W_DP * safeDp

    val rawSpeed = DoubleArray(n + 1)
    val rawGrade = DoubleArray(n + 1)
    for (k in 0..n) {
        val pos = safeStart + (k.toDouble() / n) * span
        val idx = route.idxAt(pos)
        val s = route.speedIdx(idx)
        val g = route.gradeIdx(idx)
        rawSpeed[k] = if (s.isFinite()) s.coerceAtLeast(0.0) else 0.0
        rawGrade[k] = if (g.isFinite()) g.coerceIn(0.0, 14.0) else 0.0
    }

    val safeRamp = if (rampSec.isFinite() && rampSec > 0.0) rampSec else 0.0
    val dt = span / n
    val sigmaSec = min(safeRamp * 0.62, span * MINIMAP_MAX_SIGMA_SPAN_FRAC)
    val sigmaPts = if (safeRamp <= 0.0 || dt <= 0.0) 0.0 else max(1.2, sigmaSec / dt)

    val out = ArrayList<MinimapRibbonSample>(n + 1)
    if (sigmaPts <= 0.0) {
        for (k in 0..n) {
            val pos = safeStart + (k.toDouble() / n) * span
            val spd = rawSpeed[k]
            val grd = rawGrade[k]
            val eff = minimapCombinedEffort(spd, grd)
            out.add(
                MinimapRibbonSample(
                    posSec = pos,
                    speedMph = spd,
                    gradePct = grd,
                    effort = eff,
                    halfWidthPx = minimapRibbonHalfWidth(spd, maxRibbonW, minHalfW),
                    color = minimapEffortColor(grd, spd, glowScale),
                    liveAlpha = minimapLiveAlpha(eff),
                    glowAlpha = minimapGlowAlpha(eff, glowScale),
                ),
            )
        }
        return out
    }

    val radius = min(n, ceil(sigmaPts * 3.0).toInt())
    val weights = DoubleArray(radius * 2 + 1) { offset ->
        val d = (offset - radius).toDouble()
        exp(-0.5 * (d / sigmaPts) * (d / sigmaPts))
    }

    for (k in 0..n) {
        var sumW = 0.0
        var accSpeed = 0.0
        var accGrade = 0.0
        for (d in -radius..radius) {
            val j = (k + d).coerceIn(0, n)
            val w = weights[d + radius]
            sumW += w
            accSpeed += rawSpeed[j] * w
            accGrade += rawGrade[j] * w
        }
        val spd = if (sumW > 0.0) accSpeed / sumW else rawSpeed[k]
        val grd = if (sumW > 0.0) accGrade / sumW else rawGrade[k]
        val pos = safeStart + (k.toDouble() / n) * span
        val eff = minimapCombinedEffort(spd, grd)
        out.add(
            MinimapRibbonSample(
                posSec = pos,
                speedMph = spd,
                gradePct = grd,
                effort = eff,
                halfWidthPx = minimapRibbonHalfWidth(spd, maxRibbonW, minHalfW),
                color = minimapEffortColor(grd, spd, glowScale),
                liveAlpha = minimapLiveAlpha(eff),
                glowAlpha = minimapGlowAlpha(eff, glowScale),
            ),
        )
    }
    return out
}
