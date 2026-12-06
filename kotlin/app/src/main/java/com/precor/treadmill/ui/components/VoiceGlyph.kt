package com.precor.treadmill.ui.components

import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.withTransform
import com.precor.treadmill.ui.viewmodel.VoiceState
import kotlin.math.PI
import kotlin.math.sin

internal val VoiceListeningEmerald = Color(0xFF6BC89B)
internal val VoiceThinkingAmber = Color(0xFFFFB35C)
internal val VoiceSpeakingViolet = Color(0xFFA894D6)

/** State accent color shared across BottomBar, NavRail, and VoiceOverlay. */
internal fun voiceStateTint(
    voiceState: VoiceState,
    idleColor: Color = Color.White,
): Color = when (voiceState) {
    VoiceState.IDLE -> idleColor
    VoiceState.LISTENING -> VoiceListeningEmerald
    VoiceState.CONNECTING,
    VoiceState.PROCESSING -> VoiceThinkingAmber
    VoiceState.SPEAKING -> VoiceSpeakingViolet
}

/** Simple human-facing caption for active voice states (null when IDLE; zero internal model names). */
internal fun voiceStateMicroCaption(voiceState: VoiceState): String? = when (voiceState) {
    VoiceState.IDLE -> null
    VoiceState.LISTENING -> "Listening"
    VoiceState.CONNECTING,
    VoiceState.PROCESSING -> "Thinking"
    VoiceState.SPEAKING -> "Speaking"
}

/** Maps string voice states from NavRail / VoiceOverlay back to [VoiceState]. */
internal fun voiceStateFromKey(key: String): VoiceState = when (key.lowercase()) {
    "connecting" -> VoiceState.CONNECTING
    "listening" -> VoiceState.LISTENING
    "processing" -> VoiceState.PROCESSING
    "speaking" -> VoiceState.SPEAKING
    else -> VoiceState.IDLE
}

/**
 * Modern non-microphone voice emblem: 4 vertical rounded-pill waveform bars paired with a crisp
 * 4-point sparkle star at top-right.
 *
 * Distinct visual language per state AND strictly `0.00 fps` when [VoiceState.IDLE]
 * (never instantiates [rememberInfiniteTransition] in `IDLE`).
 */
@Composable
fun VoiceWaveformGlyph(
    voiceState: VoiceState,
    modifier: Modifier = Modifier,
    idleColor: Color = Color.White,
) {
    val tint = voiceStateTint(voiceState, idleColor)
    val sparklePath = remember { Path() }
    if (voiceState == VoiceState.IDLE) {
        Canvas(modifier = modifier) {
            drawStaticWaveform(tint, sparklePath)
        }
        return
    }

    val transition = rememberInfiniteTransition(label = "voiceGlyph")
    val phase = transition.animateFloat(
        initialValue = 0f,
        targetValue = (2.0 * PI).toFloat(),
        animationSpec = infiniteRepeatable(
            animation = tween(
                durationMillis = when (voiceState) {
                    VoiceState.LISTENING -> 900
                    VoiceState.CONNECTING, VoiceState.PROCESSING -> 1350
                    VoiceState.SPEAKING -> 1150
                    VoiceState.IDLE -> 1000
                },
                easing = LinearEasing,
            ),
            repeatMode = RepeatMode.Restart,
        ),
        label = "voiceGlyphPhase",
    )

    Canvas(modifier = modifier) {
        val p = phase.value
        when (voiceState) {
            VoiceState.LISTENING -> drawListeningEqualizer(tint, p, sparklePath)
            VoiceState.CONNECTING,
            VoiceState.PROCESSING -> drawThinkingOrbit(tint, p, sparklePath)
            VoiceState.SPEAKING -> drawSpeakingHarmonic(tint, p, sparklePath)
            VoiceState.IDLE -> drawStaticWaveform(tint, sparklePath)
        }
    }
}

private fun DrawScope.drawStaticWaveform(color: Color, sparklePath: Path) {
    val heights = floatArrayOf(0.36f, 0.72f, 0.56f, 0.34f)
    drawWaveformBars(color = color, fractions = heights, centerYOffset = size.height * 0.04f)
    drawFourPointSparkle(
        color = color.copy(alpha = 0.88f),
        center = Offset(size.width * 0.82f, size.height * 0.18f),
        radius = size.minDimension * 0.15f,
        path = sparklePath,
    )
}

private fun DrawScope.drawListeningEqualizer(color: Color, phaseRad: Float, sparklePath: Path) {
    val breathe = 0.5f + 0.5f * sin(phaseRad)
    drawCircle(
        color = color.copy(alpha = 0.14f + 0.12f * breathe),
        radius = size.minDimension * (0.46f + 0.06f * breathe),
        center = center,
    )
    val offsets = floatArrayOf(0f, 1.35f, 2.75f, 4.1f)
    val heights = FloatArray(4) { i ->
        val wave = 0.5f + 0.5f * sin(phaseRad * 1.5f + offsets[i])
        val base = if (i == 1 || i == 2) 0.34f else 0.24f
        val span = if (i == 1 || i == 2) 0.54f else 0.42f
        base + span * wave
    }
    drawWaveformBars(color = color, fractions = heights, centerYOffset = size.height * 0.03f)
    drawFourPointSparkle(
        color = color.copy(alpha = 0.72f + 0.28f * breathe),
        center = Offset(size.width * 0.83f, size.height * 0.17f),
        radius = size.minDimension * (0.14f + 0.025f * breathe),
        path = sparklePath,
    )
}

private fun DrawScope.drawThinkingOrbit(color: Color, phaseRad: Float, sparklePath: Path) {
    val deg = (phaseRad * 180f / PI.toFloat()) % 360f
    val strokeW = (size.minDimension * 0.095f).coerceAtLeast(1.8f)
    val inset = strokeW * 1.1f
    val arcSize = Size(size.width - inset * 2f, size.height - inset * 2f)

    // Subtle track halo + orbiting amber arc
    drawArc(
        color = color.copy(alpha = 0.20f),
        startAngle = 0f,
        sweepAngle = 360f,
        useCenter = false,
        topLeft = Offset(inset, inset),
        size = arcSize,
        style = Stroke(width = strokeW * 0.75f),
    )
    drawArc(
        color = color,
        startAngle = deg - 90f,
        sweepAngle = 115f,
        useCenter = false,
        topLeft = Offset(inset, inset),
        size = arcSize,
        style = Stroke(width = strokeW, cap = StrokeCap.Round),
    )
    // Secondary trailing accent arc
    drawArc(
        color = color.copy(alpha = 0.50f),
        startAngle = deg + 90f,
        sweepAngle = 55f,
        useCenter = false,
        topLeft = Offset(inset, inset),
        size = arcSize,
        style = Stroke(width = strokeW * 0.8f, cap = StrokeCap.Round),
    )

    // Compact pulsing 3-bar/dot cluster at center
    val pulse = 0.5f + 0.5f * sin(phaseRad * 2f)
    val dotR = size.minDimension * 0.055f
    val spacing = size.width * 0.17f
    val cy = center.y + size.height * 0.05f
    for (i in -1..1) {
        val localPulse = 0.45f + 0.55f * (0.5f + 0.5f * sin(phaseRad * 2f - i * 0.9f))
        drawCircle(
            color = color.copy(alpha = 0.55f + 0.45f * localPulse),
            radius = dotR * (0.85f + 0.35f * localPulse),
            center = Offset(center.x + i * spacing, cy),
        )
    }

    // Gently rotating + pulsing 4-point sparkle at top-right
    val sparkleCenter = Offset(size.width * 0.80f, size.height * 0.20f)
    withTransform({
        rotate(degrees = deg * 0.5f, pivot = sparkleCenter)
    }) {
        drawFourPointSparkle(
            color = color.copy(alpha = 0.78f + 0.22f * pulse),
            center = sparkleCenter,
            radius = size.minDimension * (0.145f + 0.03f * pulse),
            path = sparklePath,
        )
    }
}

private fun DrawScope.drawSpeakingHarmonic(color: Color, phaseRad: Float, sparklePath: Path) {
    val heights = FloatArray(4) { i ->
        val primary = 0.5f + 0.5f * sin(phaseRad + i * 0.85f)
        val harmonic = 0.5f + 0.5f * sin(phaseRad * 2f - i * 0.65f)
        0.24f + 0.44f * primary + 0.20f * harmonic
    }
    drawWaveformBars(color = color, fractions = heights, centerYOffset = size.height * 0.03f)
    val glow = 0.5f + 0.5f * sin(phaseRad)
    drawFourPointSparkle(
        color = color.copy(alpha = 0.70f + 0.30f * glow),
        center = Offset(size.width * 0.83f, size.height * 0.17f),
        radius = size.minDimension * (0.14f + 0.02f * glow),
        path = sparklePath,
    )
}

private fun DrawScope.drawWaveformBars(
    color: Color,
    fractions: FloatArray,
    centerYOffset: Float = 0f,
) {
    val count = fractions.size
    val usableW = size.width * 0.72f
    val barW = (usableW / (count * 1.75f)).coerceAtLeast(2.2f)
    val gap = (usableW - barW * count) / (count - 1).coerceAtLeast(1)
    val startX = size.width * 0.10f
    val maxBarH = size.height * 0.74f
    val midY = size.height * 0.5f + centerYOffset
    val corner = CornerRadius(barW * 0.5f, barW * 0.5f)

    for (i in 0 until count) {
        val h = (maxBarH * fractions[i].coerceIn(0.18f, 0.94f)).coerceAtLeast(barW)
        val x = startX + i * (barW + gap)
        val y = midY - h * 0.5f
        drawRoundRect(
            color = color,
            topLeft = Offset(x, y),
            size = Size(barW, h),
            cornerRadius = corner,
        )
    }
}

private fun DrawScope.drawFourPointSparkle(
    color: Color,
    center: Offset,
    radius: Float,
    path: Path,
) {
    val inner = radius * 0.28f
    path.reset()
    path.moveTo(center.x, center.y - radius)
    path.quadraticTo(center.x + inner * 0.25f, center.y - inner * 0.25f, center.x + radius, center.y)
    path.quadraticTo(center.x + inner * 0.25f, center.y + inner * 0.25f, center.x, center.y + radius)
    path.quadraticTo(center.x - inner * 0.25f, center.y + inner * 0.25f, center.x - radius, center.y)
    path.quadraticTo(center.x - inner * 0.25f, center.y - inner * 0.25f, center.x, center.y - radius)
    path.close()
    drawPath(path = path, color = color)
}
