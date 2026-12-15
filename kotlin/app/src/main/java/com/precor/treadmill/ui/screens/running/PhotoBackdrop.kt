package com.precor.treadmill.ui.screens.running

import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxScope
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import com.precor.treadmill.data.preferences.ServerPreferences
import com.precor.treadmill.ui.theme.Backgrounds
import com.precor.treadmill.ui.theme.LocalGlassParams
import com.precor.treadmill.ui.theme.LocalOverlayBackground
import com.precor.treadmill.ui.theme.LocalOverlayScrimTint
import com.precor.treadmill.ui.theme.LocalPhotoSampler
import org.koin.compose.koinInject

/**
 * The user's chosen background photo, full-bleed, with the readability system wired up for
 * everything drawn on top: [LocalPhotoSampler] so each [com.precor.treadmill.ui.theme.LegibleGlassPanel]
 * and [com.precor.treadmill.ui.theme.LegibleText] measures the real pixels behind it, plus the
 * engine's tint and glass. Uses the same cached photo and readability as the run screen, so
 * Home and Run share one decode and look like one place.
 */
@Composable
fun PhotoBackdrop(
    modifier: Modifier = Modifier,
    // A slow pan-and-zoom across the photo so an idle screen (the profile picker) looks alive.
    // Small enough that the readability solve, made on the still photo, stays valid.
    drift: Boolean = false,
    content: @Composable BoxScope.() -> Unit,
) {
    val context = LocalContext.current
    val bgPrefs: ServerPreferences = koinInject()
    val bgKey by bgPrefs.backgroundImage.collectAsState(initial = "ridge")
    val bgRes = Backgrounds.resFor(bgKey)
    val readability = rememberRunReadability(bgRes)
    Box(modifier = modifier.fillMaxSize().background(Color.Black)) {
        val bgBitmap = remember(bgRes) { RunBackgroundCache.displayBitmap(context.resources, bgRes) }
        val photoModifier = if (drift) Modifier.fillMaxSize().photoDrift() else Modifier.fillMaxSize()
        if (bgBitmap != null) {
            Image(bitmap = bgBitmap, contentDescription = null, contentScale = ContentScale.Crop, modifier = photoModifier)
        } else {
            Image(painter = painterResource(bgRes), contentDescription = null, contentScale = ContentScale.Crop, modifier = photoModifier)
        }
        CompositionLocalProvider(
            LocalGlassParams provides readability.glass,
            LocalOverlayBackground provides readability.glass.panelBg,
            LocalPhotoSampler provides readability.sampler,
            LocalOverlayScrimTint provides readability.glass.tint,
        ) {
            Box(Modifier.fillMaxSize(), content = content)
        }
    }
}

/** One full drift cycle, out and back. Slow enough to notice only when you look away and back. */
private const val DRIFT_PERIOD_MS = 40_000

/**
 * Ken Burns drift: zoom 4%→10% while panning ~3% of the width, then back. The value is read
 * inside graphicsLayer, so each frame only re-draws the photo layer; nothing recomposes.
 */
@Composable
private fun Modifier.photoDrift(): Modifier {
    val transition = rememberInfiniteTransition(label = "photoDrift")
    val t = transition.animateFloat(
        initialValue = 0f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(
            animation = tween(DRIFT_PERIOD_MS / 2, easing = FastOutSlowInEasing),
            repeatMode = RepeatMode.Reverse,
        ),
        label = "photoDriftT",
    )
    return graphicsLayer {
        val p = t.value
        val scale = 1.04f + 0.06f * p
        scaleX = scale
        scaleY = scale
        translationX = (p - 0.5f) * size.width * 0.03f
        translationY = (0.5f - p) * size.height * 0.015f
    }
}
