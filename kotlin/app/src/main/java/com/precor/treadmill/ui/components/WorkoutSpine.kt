package com.precor.treadmill.ui.components

import androidx.compose.foundation.Canvas
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.unit.dp
import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.ui.screens.running.RidgelineTheme

/** App incline range (0–15 %) and the walking speeds the thickness ramp spans. */
private const val SPINE_MAX_INCLINE = 15.0
private const val SPINE_SLOW_MPH = 1.5
private const val SPINE_FAST_MPH = 6.0

/**
 * One interval's bar in a [WorkoutSpine], in fractions of the drawing box:
 * [start]/[width] along time, [level] 0..1 = incline height, [weight] 0..1 = speed thickness.
 */
internal data class SpineBar(
    val start: Float,
    val width: Float,
    val level: Float,
    val weight: Float,
    val incline: Double,
)

/**
 * Lays out a workout's intervals as bars: time runs left to right (each bar as wide as its
 * share of the total), incline sets how high a bar sits, and speed sets how thick it is.
 * Intervals with no duration are dropped; empty or zero-length workouts give no bars.
 */
internal fun spineBars(intervals: List<Interval>): List<SpineBar> {
    val usable = intervals.filter { it.duration.isFinite() && it.duration > 0.0 }
    val total = usable.sumOf { it.duration }
    if (!total.isFinite() || total <= 0.0) return emptyList()
    var t = 0.0
    return usable.map { iv ->
        val incline = if (iv.incline.isFinite()) iv.incline.coerceIn(0.0, SPINE_MAX_INCLINE) else 0.0
        val speed = if (iv.speed.isFinite()) iv.speed else 0.0
        val bar = SpineBar(
            start = (t / total).toFloat(),
            width = (iv.duration / total).toFloat(),
            level = (incline / SPINE_MAX_INCLINE).toFloat(),
            weight = ((speed - SPINE_SLOW_MPH) / (SPINE_FAST_MPH - SPINE_SLOW_MPH)).toFloat().coerceIn(0f, 1f),
            incline = incline,
        )
        t += iv.duration
        bar
    }
}

/**
 * A workout at a glance: one rounded bar per interval, colored by the run screen's steepness
 * ramp ([RidgelineTheme.gradeColor]), raised by incline and thickened by speed. Bars after
 * [progress] (0..1, the share already walked) are dimmed; pass null to show all at full strength.
 */
@Composable
fun WorkoutSpine(
    intervals: List<Interval>,
    modifier: Modifier = Modifier,
    progress: Float? = null,
) {
    val bars = remember(intervals) { spineBars(intervals) }
    Canvas(modifier = modifier) {
        if (bars.isEmpty()) return@Canvas
        val gap = 2.dp.toPx()
        val minThick = 4.dp.toPx()
        val maxThick = (size.height * 0.34f).coerceAtLeast(minThick)
        val travel = (size.height - maxThick).coerceAtLeast(0f)
        val radius = CornerRadius(minThick / 2f)
        val doneX = progress?.takeIf { it.isFinite() }?.coerceIn(0f, 1f)?.let { it * size.width }
        for (bar in bars) {
            val x = bar.start * size.width
            val w = (bar.width * size.width - gap).coerceAtLeast(1f)
            val thick = minThick + (maxThick - minThick) * bar.weight
            val centerY = size.height - maxThick / 2f - travel * bar.level
            val dim = doneX != null && x >= doneX
            drawRoundRect(
                color = RidgelineTheme.gradeColor(bar.incline).copy(alpha = if (dim) 0.45f else 1f),
                topLeft = Offset(x, centerY - thick / 2f),
                size = Size(w, thick),
                cornerRadius = radius,
            )
        }
    }
}
