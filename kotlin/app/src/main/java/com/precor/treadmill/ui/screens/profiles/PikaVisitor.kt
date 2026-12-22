package com.precor.treadmill.ui.screens.profiles

import android.provider.Settings
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.spring
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.TransformOrigin
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.IntOffset
import kotlinx.coroutines.delay
import kotlin.math.abs
import kotlin.math.roundToInt
import kotlin.random.Random

/** The first visit comes soon after the screen opens; later ones are rarer. */
private const val FIRST_VISIT_MS = 15_000L
private const val VISIT_GAP_MIN_MS = 60_000L
private const val VISIT_GAP_MAX_MS = 120_000L

private const val HOP_MS = 520
private const val CROUCH_MS = 110
private const val SIT_MS = 1_100L

/** The drawing's unit box is 100 x 70; its feet rest on this line. */
private const val FEET_Y = 66f
private const val UNIT_W = 100f
private const val UNIT_H = 70f

/** Its path: in from past the left edge, a stop on every perch left to right, out past the right edge. */
internal fun pikaRoute(perches: List<Offset>, layerWidth: Float, pikaWidth: Float): List<Offset> {
    if (perches.isEmpty()) return emptyList()
    val sorted = perches.sortedBy { it.x }
    return listOf(Offset(-pikaWidth, sorted.first().y)) + sorted +
        Offset(layerWidth + pikaWidth, sorted.last().y)
}

/** Where its feet are [t] (0 to 1) through a hop from [from] to [to] that arcs [height] high. */
internal fun hopPoint(from: Offset, to: Offset, t: Float, height: Float): Offset = Offset(
    x = from.x + (to.x - from.x) * t,
    y = from.y + (to.y - from.y) * t - 4f * height * t * (1f - t),
)

/** A pika hops about three body lengths at a time, so a long leg takes several hops. */
internal fun hopsFor(distance: Float, pikaWidth: Float): Int =
    if (pikaWidth <= 0f) 1 else (abs(distance) / (pikaWidth * 3.3f)).roundToInt().coerceAtLeast(1)

/**
 * Now and then a pika hops across the profile tiles: in from the left, a pause on each tile,
 * a longer one with a glance back on [lingerAt] (the last walker's tile), and off to the right.
 * [perches] gives the tile tops in this layer's coordinates, and [lingerAt] the last walker's;
 * both are read only when a visit starts, so tiles moving never recompose this layer. It
 * animates only while visiting and stays away entirely when the system has animations off.
 */
@Composable
internal fun PikaVisitor(
    perches: () -> List<Offset>,
    lingerAt: () -> Offset?,
    pikaWidth: Dp,
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    val widthPx = with(LocalDensity.current) { pikaWidth.toPx() }
    val heightPx = widthPx * UNIT_H / UNIT_W
    val latestPerches by rememberUpdatedState(perches)
    val latestLinger by rememberUpdatedState(lingerAt)
    val latestWidthPx by rememberUpdatedState(widthPx)
    var layerWidth by remember { mutableStateOf(0f) }
    var feet by remember { mutableStateOf<Offset?>(null) }
    // Composition reads only whether it's here; its position is read in layout, so a hop
    // moves it without recomposing.
    val visiting by remember { derivedStateOf { feet != null } }
    var airborne by remember { mutableStateOf(false) }
    var facingLeft by remember { mutableStateOf(false) }
    val squash = remember { Animatable(1f) }
    val motionOn = remember {
        runCatching {
            Settings.Global.getFloat(context.contentResolver, Settings.Global.ANIMATOR_DURATION_SCALE, 1f)
        }.getOrDefault(1f) > 0f
    }

    LaunchedEffect(motionOn) {
        if (!motionOn) return@LaunchedEffect
        delay(FIRST_VISIT_MS)
        while (true) {
            val w = latestWidthPx
            val onScreen = latestPerches().filter { it.x in 0f..layerWidth }
            if (layerWidth <= 0f || w <= 0f || onScreen.isEmpty()) {
                delay(2_000) // not laid out yet; look again shortly
                continue
            }
            val route = pikaRoute(onScreen, layerWidth, w)
            // The perch it lingers on, chosen now so a later pixel of layout shift can't lose it.
            val target = latestLinger()
            val linger = target?.let { t ->
                onScreen.minByOrNull { (it - t).getDistance() }?.takeIf { (it - t).getDistance() < w / 2 }
            }
            try {
                for (leg in 0 until route.size - 1) {
                    val from = route[leg]
                    val to = route[leg + 1]
                    val hops = hopsFor(to.x - from.x, w)
                    for (h in 0 until hops) {
                        val a = hopPoint(from, to, h / hops.toFloat(), 0f)
                        val b = hopPoint(from, to, (h + 1) / hops.toFloat(), 0f)
                        if (feet == null) feet = a
                        squash.animateTo(0.84f, tween(CROUCH_MS))
                        airborne = true
                        squash.snapTo(1.1f)
                        val t = Animatable(0f)
                        t.animateTo(1f, tween(HOP_MS, easing = LinearEasing)) {
                            feet = hopPoint(a, b, value, w * 0.5f)
                        }
                        airborne = false
                        squash.snapTo(0.8f)
                        squash.animateTo(1f, spring(dampingRatio = 0.45f, stiffness = 600f))
                    }
                    if (leg + 1 < route.size - 1) {
                        if (to == linger) {
                            delay(900)
                            facingLeft = true
                            delay(800)
                            facingLeft = false
                            delay(900)
                        } else {
                            delay(SIT_MS)
                        }
                    }
                }
            } finally {
                feet = null
                airborne = false
                facingLeft = false
            }
            delay(Random.nextLong(VISIT_GAP_MIN_MS, VISIT_GAP_MAX_MS))
        }
    }

    Box(modifier.fillMaxSize().onSizeChanged { layerWidth = it.width.toFloat() }) {
        if (visiting) {
            Canvas(
                Modifier
                    .offset {
                        val f = feet ?: Offset.Zero
                        IntOffset(
                            (f.x - widthPx / 2).roundToInt(),
                            (f.y - heightPx * FEET_Y / UNIT_H).roundToInt(),
                        )
                    }
                    .size(pikaWidth, pikaWidth * (UNIT_H / UNIT_W))
                    .graphicsLayer {
                        val s = squash.value
                        scaleY = s
                        scaleX = (2f - s) * if (facingLeft) -1f else 1f
                        transformOrigin = TransformOrigin(0.5f, FEET_Y / UNIT_H)
                    },
            ) { drawPika(shadow = !airborne) }
        }
    }
}

private val Fur = Color(0xFFA48E76)
private val FurDark = Color(0xFF7A6754)
private val Belly = Color(0xFFD6C6AE)
private val EarInside = Color(0xFFE2BEB0)
private val Eye = Color(0xFF281F1A)
private val Nose = Color(0xFF604038)

/** A round, tailless pika facing right, drawn in a 100 x 70 unit box. */
private fun DrawScope.drawPika(shadow: Boolean) {
    val k = size.width / UNIT_W
    fun oval(cx: Float, cy: Float, rx: Float, ry: Float, color: Color) =
        drawOval(color, topLeft = Offset((cx - rx) * k, (cy - ry) * k), size = Size(2 * rx * k, 2 * ry * k))
    if (shadow) oval(50f, 66.5f, 30f, 3f, Color.Black.copy(alpha = 0.28f))
    oval(34f, 63f, 8f, 4f, FurDark)
    oval(58f, 64f, 8f, 4f, FurDark)
    oval(45f, 47f, 31f, 20f, Fur)
    oval(50f, 59f, 15f, 6.5f, Belly)
    oval(59f, 16f, 8f, 8.5f, FurDark)
    oval(74f, 14f, 8f, 8.5f, FurDark)
    oval(59f, 16.5f, 4.6f, 5f, EarInside)
    oval(74f, 14.5f, 4.6f, 5f, EarInside)
    oval(69f, 33f, 19.5f, 17.5f, Fur)
    oval(80f, 40f, 7.5f, 5.2f, Belly)
    oval(77f, 30f, 3.3f, 3.3f, Eye)
    oval(78.2f, 28.8f, 1.1f, 1.1f, Color.White)
    oval(87.5f, 37.5f, 2.3f, 1.9f, Nose)
}
