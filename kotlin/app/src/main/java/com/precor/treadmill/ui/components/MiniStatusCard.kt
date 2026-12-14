package com.precor.treadmill.ui.components

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.clipRect
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.theme.PillShape
import com.precor.treadmill.ui.util.fmtDur
import com.precor.treadmill.ui.util.haptic
import com.precor.treadmill.ui.viewmodel.ElevationSegment
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import org.koin.androidx.compose.koinViewModel

private const val MINI_ELEV_W = 400f
private const val MINI_ELEV_H = 140f
private const val MINI_ELEV_BASE_Y = 130f

/**
 * Formats the mini-player subtitle without passing user/AI interval names through
 * `String.format(...)`, so `%` characters (e.g. `"8% Hill Push"`) can never crash composition.
 */
internal fun formatMiniPlayerSubtitle(
    intervalName: String?,
    speedMph: Double,
    inclinePct: Double,
    distDisplay: String = "0.00",
): String {
    val safeSpeed = if (speedMph.isFinite()) speedMph.coerceAtLeast(0.0) else 0.0
    val safeIncline = if (inclinePct.isFinite()) inclinePct.coerceAtLeast(0.0) else 0.0
    val spdText = "%.1f".format(safeSpeed)
    val incText = "%.1f".format(safeIncline)
    return if (!intervalName.isNullOrBlank()) {
        "$intervalName \u00B7 $spdText mph \u00B7 $incText% incline"
    } else {
        "$spdText mph \u00B7 $incText% incline \u00B7 $distDisplay mi"
    }
}

/**
 * Rich Home Workout Mini-Player Viewer displayed on Lobby whenever a workout
 * or manual run is active (`session.active || program.running`).
 *
 * Uses static status accents and cached [Path] instances in [MiniWorkoutSparkline]
 * so paused workouts settle at 0.00 fps with zero per-frame allocations.
 */
@Composable
fun MiniStatusCard(
    onClick: () -> Unit = {},
    onResume: (() -> Unit)? = null,
    viewModel: TreadmillViewModel = koinViewModel(),
    modifier: Modifier = Modifier,
) {
    val colors = LocalPrecorColors.current
    val context = LocalContext.current
    val session by viewModel.derivedSession.collectAsState()
    val program by viewModel.derivedProgram.collectAsState()
    val status by viewModel.status.collectAsState()

    if (!session.active && !program.running) return

    val isPaused = program.running && program.paused
    val physicalBeltMoving = !status.emulate && (status.speed ?: 0.0) > 0.0
    val canResume = isPaused && !physicalBeltMoving
    val accentColor = if (isPaused) colors.yellow else colors.green
    val cardShape = RoundedCornerShape(18.dp)
    val liveIncline = if (status.emulate) status.emuIncline.toDouble() else (status.incline ?: 0.0)
    val workoutTitle = if (program.running) {
        program.program?.name?.takeIf { it.isNotBlank() } ?: "Manual Run"
    } else {
        "Manual Run"
    }

    val subtitle = if (program.running && program.currentIv != null) {
        val iv = program.currentIv!!
        val showSpeed = if (!isPaused && session.speedMph > 0.05) session.speedMph else iv.speed
        val showIncline = if (!isPaused && session.speedMph > 0.05) liveIncline else iv.incline
        formatMiniPlayerSubtitle(
            intervalName = iv.name,
            speedMph = showSpeed,
            inclinePct = showIncline,
        )
    } else {
        formatMiniPlayerSubtitle(
            intervalName = null,
            speedMph = session.speedMph,
            inclinePct = liveIncline,
            distDisplay = session.distDisplay,
        )
    }

    val primaryTime = if (program.running && program.totalDuration > 0.0) {
        "${fmtDur(program.totalElapsed.toInt())} / ${fmtDur(program.totalDuration.toInt())}"
    } else {
        session.elapsedDisplay
    }
    val secondaryTime = if (program.running && program.totalDuration > 0.0) {
        "${fmtDur(program.totalRemaining.toInt())} left"
    } else {
        "${session.distDisplay} mi \u00B7 ${session.caloriesDisplay} cal"
    }

    Column(
        modifier = modifier
            .fillMaxWidth()
            .clip(cardShape)
            .background(colors.card)
            .border(1.dp, accentColor.copy(alpha = 0.45f), cardShape)
            .clickable {
                haptic(context, 25)
                onClick()
            }
            .padding(horizontal = 16.dp, vertical = 14.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(
                        modifier = Modifier
                            .size(7.dp)
                            .clip(CircleShape)
                            .background(accentColor),
                    )
                    Spacer(Modifier.width(6.dp))
                    Text(
                        text = if (isPaused) "PAUSED" else "LIVE",
                        color = accentColor,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Bold,
                        letterSpacing = 1.sp,
                    )
                    if (program.running && program.intervalCount > 1) {
                        Text(
                            text = " \u00B7 Interval ${program.currentInterval + 1} of ${program.intervalCount}",
                            color = colors.text3,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Medium,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                }
                Spacer(Modifier.height(4.dp))
                Text(
                    text = workoutTitle,
                    color = colors.text,
                    fontSize = 17.sp,
                    fontWeight = FontWeight.Bold,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
                Spacer(Modifier.height(2.dp))
                Text(
                    text = subtitle,
                    color = colors.text2,
                    fontSize = 13.sp,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
            }

            Spacer(Modifier.width(12.dp))

            Row(
                horizontalArrangement = Arrangement.spacedBy(14.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Column(horizontalAlignment = Alignment.End) {
                    Text(
                        text = primaryTime,
                        color = colors.text,
                        fontSize = 15.sp,
                        fontWeight = FontWeight.SemiBold,
                        style = TextStyle(fontFeatureSettings = "tnum"),
                    )
                    Text(
                        text = secondaryTime,
                        color = colors.text3,
                        fontSize = 12.sp,
                        style = TextStyle(fontFeatureSettings = "tnum"),
                    )
                }

                Button(
                    onClick = {
                        haptic(context, 25)
                        if (canResume) {
                            (onResume ?: {
                                viewModel.requestResumeProgram()
                                onClick()
                            })()
                        } else {
                            onClick()
                        }
                    },
                    colors = ButtonDefaults.buttonColors(
                        containerColor = colors.green,
                        contentColor = colors.bg,
                    ),
                    shape = PillShape,
                    contentPadding = PaddingValues(horizontal = 16.dp, vertical = 0.dp),
                    modifier = Modifier.height(42.dp),
                ) {
                    Text(
                        text = if (canResume) "\u25B6 Resume" else "View Run \u2192",
                        fontSize = 14.sp,
                        fontWeight = FontWeight.Bold,
                    )
                }
            }
        }

        Spacer(Modifier.height(12.dp))

        if (program.running && program.segments.isNotEmpty()) {
            MiniWorkoutSparkline(
                segments = program.segments,
                intervalBoundaryXs = program.intervalBoundaryXs,
                elevPosX = program.elevPosX,
                elevPosY = program.elevPosY,
                accentColor = accentColor,
                dimStrokeColor = colors.text3,
                baselineColor = colors.text4,
            )
        } else if (session.active) {
            Column(modifier = Modifier.fillMaxWidth()) {
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(4.dp)
                        .clip(RoundedCornerShape(2.dp))
                        .background(accentColor.copy(alpha = 0.35f)),
                )
                Spacer(Modifier.height(6.dp))
                Text(
                    text = "${session.distDisplay} mi \u00B7 ${session.vertDisplay} ft \u00B7 ${session.caloriesDisplay} cal",
                    color = colors.text3,
                    fontSize = 12.sp,
                    style = TextStyle(fontFeatureSettings = "tnum"),
                )
            }
        }
    }
}

@Composable
private fun MiniWorkoutSparkline(
    segments: List<ElevationSegment>,
    intervalBoundaryXs: FloatArray,
    elevPosX: Float,
    elevPosY: Float,
    accentColor: Color,
    dimStrokeColor: Color,
    baselineColor: Color,
    modifier: Modifier = Modifier,
) {
    // Cached Path objects reused across draws so onDraw allocates zero heap Path objects.
    val linePath = remember { Path() }
    val fillPath = remember { Path() }

    Canvas(
        modifier = modifier
            .fillMaxWidth()
            .height(44.dp),
    ) {
        if (segments.isEmpty()) return@Canvas

        val padPx = 6.dp.toPx()
        val drawW = (size.width - padPx * 2f).coerceAtLeast(1f)
        val drawH = (size.height - padPx * 2f).coerceAtLeast(1f)
        val sx = drawW / MINI_ELEV_W
        val sy = drawH / MINI_ELEV_H

        fun mapX(x: Float): Float = padPx + ((if (x.isFinite()) x.coerceIn(0f, MINI_ELEV_W) else 0f) * sx)
        fun mapY(y: Float): Float = padPx + ((if (y.isFinite()) y.coerceIn(0f, MINI_ELEV_H) else MINI_ELEV_BASE_Y) * sy)

        val baseY = mapY(MINI_ELEV_BASE_Y)
        val startX = mapX(0f)
        val endX = mapX(MINI_ELEV_W)

        // Baseline
        drawLine(
            color = baselineColor,
            start = Offset(startX, baseY),
            end = Offset(endX, baseY),
            strokeWidth = 1.dp.toPx(),
        )

        // Subtle interior interval boundary ticks
        if (intervalBoundaryXs.size > 2) {
            val tickTop = (baseY - 4.dp.toPx()).coerceAtLeast(padPx)
            val tickStroke = 1.dp.toPx()
            for (i in 1 until intervalBoundaryXs.lastIndex) {
                val tx = mapX(intervalBoundaryXs[i])
                drawLine(
                    color = baselineColor,
                    start = Offset(tx, tickTop),
                    end = Offset(tx, baseY),
                    strokeWidth = tickStroke,
                )
            }
        }

        // Rebuild cached staircase profile paths in place
        linePath.reset()
        fillPath.reset()
        val firstSeg = segments.first()
        val firstX = mapX(firstSeg.x)
        val firstY = mapY(firstSeg.y)
        linePath.moveTo(firstX, firstY)
        fillPath.moveTo(firstX, baseY)
        fillPath.lineTo(firstX, firstY)
        var lastRightX = firstX
        for (seg in segments) {
            val segStart = mapX(seg.x)
            val segEnd = mapX(seg.x + seg.w)
            val segY = mapY(seg.y)
            linePath.lineTo(segStart, segY)
            linePath.lineTo(segEnd, segY)
            fillPath.lineTo(segStart, segY)
            fillPath.lineTo(segEnd, segY)
            lastRightX = segEnd
        }
        fillPath.lineTo(lastRightX, baseY)
        fillPath.close()

        val dotX = mapX(elevPosX)
        val dotY = mapY(elevPosY)

        // Dimmed upcoming area + stroke (dotX..width)
        clipRect(left = dotX, top = 0f, right = size.width, bottom = size.height) {
            drawPath(
                path = fillPath,
                color = dimStrokeColor.copy(alpha = 0.14f),
            )
            drawPath(
                path = linePath,
                color = dimStrokeColor.copy(alpha = 0.45f),
                style = Stroke(
                    width = 1.5.dp.toPx(),
                    cap = StrokeCap.Round,
                    join = StrokeJoin.Round,
                ),
            )
        }

        // Highlighted completed area + stroke (0..dotX)
        clipRect(left = 0f, top = 0f, right = dotX, bottom = size.height) {
            drawPath(
                path = fillPath,
                color = accentColor.copy(alpha = 0.28f),
            )
            drawPath(
                path = linePath,
                color = accentColor,
                style = Stroke(
                    width = 2.dp.toPx(),
                    cap = StrokeCap.Round,
                    join = StrokeJoin.Round,
                ),
            )
        }

        // Glowing "You Are Here" position dot
        drawCircle(
            color = accentColor.copy(alpha = 0.26f),
            radius = 7.dp.toPx(),
            center = Offset(dotX, dotY),
        )
        drawCircle(
            color = accentColor,
            radius = 3.8.dp.toPx(),
            center = Offset(dotX, dotY),
        )
        drawCircle(
            color = Color.White.copy(alpha = 0.9f),
            radius = 1.5.dp.toPx(),
            center = Offset(dotX, dotY),
        )
    }
}
