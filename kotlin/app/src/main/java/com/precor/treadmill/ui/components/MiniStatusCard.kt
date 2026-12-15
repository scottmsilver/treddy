package com.precor.treadmill.ui.components

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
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
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.precor.treadmill.ui.theme.LegibleGlassPanel
import com.precor.treadmill.ui.theme.LegibleText
import com.precor.treadmill.ui.theme.LocalPrecorColors
import com.precor.treadmill.ui.util.fmtDur
import com.precor.treadmill.ui.util.haptic
import com.precor.treadmill.ui.viewmodel.DerivedProgram
import com.precor.treadmill.ui.viewmodel.ElevationSegment
import com.precor.treadmill.ui.viewmodel.TreadmillViewModel
import org.koin.androidx.compose.koinViewModel

/** What the Home card says about the walk: LIVE while the belt is (or should be) moving. */
internal enum class RunPhase { LIVE, PAUSED, DONE }

/** A stopped or finished run with the belt still reads DONE, never LIVE. */
internal fun runPhase(
    programRunning: Boolean,
    programPaused: Boolean,
    programCompleted: Boolean,
    beltMoving: Boolean,
): RunPhase = when {
    programRunning && programPaused -> RunPhase.PAUSED
    programRunning -> RunPhase.LIVE
    beltMoving -> RunPhase.LIVE
    else -> RunPhase.DONE
}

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
    // Optional row under the card (the lobby passes the run screen's own Stop/Resume row),
    // so the belt can be stopped from Home without opening the run screen.
    controls: (@Composable () -> Unit)? = null,
) {
    val colors = LocalPrecorColors.current
    val context = LocalContext.current
    val session by viewModel.derivedSession.collectAsState()
    val program by viewModel.derivedProgram.collectAsState()
    val status by viewModel.status.collectAsState()

    if (!session.active && !program.running) return

    val isPaused = program.running && program.paused
    val physicalBeltMoving = !status.emulate && (status.speed ?: 0.0) > 0.0
    // Any reading of a moving belt counts, including one still coasting down after a stop.
    val beltMoving = (status.emulate && status.emuSpeed > 0) || (status.speed ?: 0.0) > 0.0
    val phase = runPhase(program.running, program.paused, program.completed, beltMoving)
    val canResume = isPaused && !physicalBeltMoving
    val accentColor = when (phase) {
        RunPhase.LIVE -> colors.green
        RunPhase.PAUSED -> colors.yellow
        RunPhase.DONE -> colors.text2
    }
    val phaseLabel = phase.name
    val cardShape = RoundedCornerShape(16.dp)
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

    if (controls != null) {
        LiveStrip(
            onClick = onClick,
            controls = controls,
            accentColor = accentColor,
            phaseLabel = phaseLabel,
            program = program,
            title = workoutTitle,
            subtitle = subtitle,
            primaryTime = primaryTime,
            secondaryTime = secondaryTime,
            modifier = modifier,
        )
        return
    }

    LegibleGlassPanel(
        accents = listOf(colors.text, accentColor),
        modifier = modifier.fillMaxWidth(),
        shape = cardShape,
    ) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(cardShape)
            .clickable(onClickLabel = "Open the run screen") {
                haptic(context, 25)
                onClick()
            }
            .padding(horizontal = 18.dp, vertical = 16.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(
                        modifier = Modifier
                            .size(8.dp)
                            .clip(CircleShape)
                            .background(accentColor),
                    )
                    Spacer(Modifier.width(8.dp))
                    LegibleText(
                        text = phaseLabel,
                        color = accentColor,
                        style = TextStyle(fontSize = 13.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.2.sp),
                    )
                    if (program.running && program.intervalCount > 1) {
                        LegibleText(
                            text = " \u00B7 INTERVAL ${program.currentInterval + 1} OF ${program.intervalCount}",
                            color = colors.text2,
                            style = TextStyle(fontSize = 13.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.2.sp),
                            maxLines = 1,
                        )
                    }
                }
                Spacer(Modifier.height(6.dp))
                LegibleText(
                    text = workoutTitle,
                    color = colors.text,
                    style = TextStyle(fontSize = 22.sp, fontWeight = FontWeight.Bold),
                    maxLines = 1,
                )
                Spacer(Modifier.height(2.dp))
                LegibleText(
                    text = subtitle,
                    color = colors.text2,
                    style = TextStyle(fontSize = 15.sp),
                    maxLines = 1,
                )
            }

            Spacer(Modifier.width(12.dp))

            Row(
                horizontalArrangement = Arrangement.spacedBy(14.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Column(horizontalAlignment = Alignment.End) {
                    LegibleText(
                        text = primaryTime,
                        color = colors.text,
                        style = TextStyle(fontSize = 20.sp, fontWeight = FontWeight.SemiBold, fontFeatureSettings = "tnum"),
                    )
                    LegibleText(
                        text = secondaryTime,
                        color = colors.text2,
                        style = TextStyle(fontSize = 14.sp, fontFeatureSettings = "tnum"),
                    )
                }

                GlassActionButton(
                    text = if (canResume) "\u25B6 Resume" else "View Run \u2192",
                    brand = colors.green,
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
                    fontSize = 15.sp,
                    modifier = Modifier.height(48.dp).width(150.dp),
                )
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
                LegibleText(
                    text = "${session.distDisplay} mi \u00B7 ${session.vertDisplay} ft \u00B7 ${session.caloriesDisplay} cal",
                    color = colors.text2,
                    style = TextStyle(fontSize = 14.sp, fontFeatureSettings = "tnum"),
                )
            }
        }

    }
    }
}

/**
 * The lobby's one-row version: a reminder of the walk in progress plus the run screen's own
 * Stop/Resume buttons ([controls]), sized so Home stays Home. Tapping the strip opens the run.
 */
@Composable
private fun LiveStrip(
    onClick: () -> Unit,
    controls: @Composable () -> Unit,
    accentColor: Color,
    phaseLabel: String,
    program: DerivedProgram,
    title: String,
    subtitle: String,
    primaryTime: String,
    secondaryTime: String,
    modifier: Modifier = Modifier,
) {
    val colors = LocalPrecorColors.current
    val context = LocalContext.current
    val shape = RoundedCornerShape(16.dp)
    val intervals = program.program?.intervals.orEmpty()
    val progress = if (program.totalDuration > 0.0) (program.totalElapsed / program.totalDuration).toFloat() else null
    // Below 840dp the 280dp button box leaves no room for the label and title: stack it.
    val narrow = LocalConfiguration.current.screenWidthDp < 840

    LegibleGlassPanel(
        accents = listOf(colors.text, accentColor),
        modifier = modifier.fillMaxWidth(),
        shape = shape,
    ) {
        Column {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .clip(shape)
                .clickable(onClickLabel = "Open the run screen") {
                    haptic(context, 25)
                    onClick()
                }
                .padding(horizontal = 16.dp, vertical = 12.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            if (!narrow && program.running && intervals.isNotEmpty()) {
                WorkoutSpine(intervals = intervals, progress = progress, modifier = Modifier.size(width = 112.dp, height = 36.dp))
                Spacer(Modifier.width(16.dp))
            }
            Column(Modifier.weight(1f)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(Modifier.size(8.dp).clip(CircleShape).background(accentColor))
                    Spacer(Modifier.width(8.dp))
                    LegibleText(
                        text = phaseLabel,
                        color = accentColor,
                        style = TextStyle(fontSize = 12.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.2.sp),
                    )
                    Spacer(Modifier.width(10.dp))
                    LegibleText(
                        text = title,
                        color = colors.text,
                        style = TextStyle(fontSize = 18.sp, fontWeight = FontWeight.Bold),
                        maxLines = 1,
                    )
                }
                LegibleText(
                    text = if (program.running && program.intervalCount > 1) {
                        "${program.currentInterval.coerceIn(0, program.intervalCount - 1) + 1} of ${program.intervalCount} \u00B7 $subtitle"
                    } else {
                        subtitle
                    },
                    color = colors.text2,
                    style = TextStyle(fontSize = 14.sp),
                    maxLines = 1,
                )
            }
            Spacer(Modifier.width(12.dp))
            Column(horizontalAlignment = Alignment.End) {
                LegibleText(
                    text = primaryTime,
                    color = colors.text,
                    style = TextStyle(fontSize = 18.sp, fontWeight = FontWeight.SemiBold, fontFeatureSettings = "tnum"),
                )
                LegibleText(
                    text = secondaryTime,
                    color = colors.text2,
                    style = TextStyle(fontSize = 13.sp, fontFeatureSettings = "tnum"),
                )
            }
            if (!narrow) {
                Spacer(Modifier.width(16.dp))
                Box(Modifier.width(280.dp)) { controls() }
            }
        }
        // On a phone the buttons can't share the row with the summary; they sit under it.
        if (narrow) {
            Box(Modifier.padding(start = 16.dp, end = 16.dp, bottom = 12.dp)) { controls() }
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
