package com.precor.treadmill.ui.theme

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Build
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.currentCompositeKeyHash
import androidx.compose.runtime.remember
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.blur
import androidx.compose.ui.graphics.Color
import androidx.compose.material3.LocalTextStyle
import androidx.compose.material3.Text
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import com.precor.treadmill.ui.theme.readability.IntegralRgb
import com.precor.treadmill.ui.theme.readability.Rgb
import com.precor.treadmill.ui.theme.readability.Theme as ReadTheme
import com.precor.treadmill.ui.theme.readability.ensureLegible
import androidx.compose.runtime.getValue
import androidx.compose.runtime.setValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.ui.layout.LayoutCoordinates
import androidx.compose.ui.layout.boundsInWindow
import androidx.compose.ui.layout.onGloballyPositioned
import com.precor.treadmill.ui.theme.readability.NormRect
import com.precor.treadmill.ui.theme.readability.Role
import com.precor.treadmill.ui.theme.readability.composite
import com.precor.treadmill.ui.theme.readability.cropMapRect
import java.util.concurrent.ConcurrentHashMap
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import com.precor.treadmill.ui.theme.readability.legibleTreatment
import com.precor.treadmill.ui.theme.readability.surfaceScrimAlpha
import com.precor.treadmill.ui.theme.readability.GLASS_SURFACE_LC
import com.precor.treadmill.ui.theme.readability.solveFreeText
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.graphics.drawscope.drawIntoCanvas
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.platform.LocalDensity

/**
 * Glass panel parameters derived from background image brightness.
 * Tint opacity is the primary readability lever (not blur).
 * Based on WCAG contrast research and Apple's materials system approach.
 */
data class GlassParams(
    val blur: Dp = 2.dp,
    val panelOpacity: Float = 0.34f,
    val borderOpacity: Float = 0.30f,
    val overlayOpacity: Float = 0.12f,
    // Photo-derived scrim color (engine `Theme.tint`). Defaults to black so legacy
    // callers behave exactly as before; the running screen overrides it.
    val tint: Color = Color.Black,
    // Engine-chosen text color (ivory/charcoal). Defaults to the app's ivory so legacy
    // callers are unchanged; the running screen overrides it for readability-driven text.
    val textColor: Color = Color(0xFFE8E4DF),
    // Effective background color behind panel text (scrim composited over the photo).
    // This is what accent colors must be checked against by ensureLegible / LegibleText.
    val panelBg: Color = Color(0xFF101010),
) {
    companion object {
        val Default = GlassParams()

        fun fromBrightness(brightness: Float): GlassParams {
            val b = brightness.coerceIn(0f, 255f)
            // Tint opacity is the primary readability lever.
            // Min 38% ensures glass is always clearly visible against any photo.
            return GlassParams(
                blur = (b * 0.012f).coerceIn(0f, 3f).dp,
                panelOpacity = (38f + b * 0.06f).coerceIn(38f, 52f) / 100f,
                borderOpacity = (45f - b * 0.08f).coerceIn(22f, 38f) / 100f,
                overlayOpacity = (10f + (b - 60f) * 0.10f).coerceIn(10f, 28f) / 100f,
            )
        }

        fun sampleBrightness(bitmap: Bitmap): Float {
            val scaled = Bitmap.createScaledBitmap(bitmap, 200, 125, true)
            val pixels = IntArray(scaled.width * scaled.height)
            scaled.getPixels(pixels, 0, scaled.width, 0, 0, scaled.width, scaled.height)
            if (scaled !== bitmap) scaled.recycle()

            var totalLum = 0.0
            for (pixel in pixels) {
                val r = (pixel shr 16) and 0xFF
                val g = (pixel shr 8) and 0xFF
                val b2 = pixel and 0xFF
                totalLum += 0.299 * r + 0.587 * g + 0.114 * b2
            }
            return (totalLum / pixels.size).toFloat()
        }
    }
}

val LocalGlassParams = compositionLocalOf { GlassParams.Default }

@Composable
fun rememberGlassParams(drawableRes: Int): GlassParams {
    val context = LocalContext.current
    return remember(drawableRes) {
        try {
            val opts = BitmapFactory.Options().apply { inSampleSize = 8 }
            val bitmap = BitmapFactory.decodeResource(context.resources, drawableRes, opts)
                ?: return@remember GlassParams.Default
            val brightness = GlassParams.sampleBrightness(bitmap)
            bitmap.recycle()
            GlassParams.fromBrightness(brightness)
        } catch (_: Exception) {
            GlassParams.Default
        }
    }
}

fun Modifier.glassPanel(
    params: GlassParams,
    shape: RoundedCornerShape = RoundedCornerShape(12.dp),
): Modifier {
    var m = this
        .background(params.tint.copy(alpha = params.panelOpacity), shape)
        .border(1.dp, Color.White.copy(alpha = params.borderOpacity), shape)
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        m = m.blur(params.blur)
    }
    return m
}

fun ReadTheme.composeTextColor() =
    Color(text.r.toInt().coerceIn(0,255), text.g.toInt().coerceIn(0,255), text.b.toInt().coerceIn(0,255))

// --- Overlay-text legibility guard ------------------------------------------
// Every piece of text drawn on top of the background photo should pass through
// ensureLegible against the actual background behind it. LocalOverlayBackground
// carries that background down the tree; LegibleText is the sanctioned way to
// render overlay text so the APCA check cannot be forgotten.

/** Effective background color behind overlay content at this point in the tree. */
val LocalOverlayBackground = compositionLocalOf { Color(0xFF101010) }

private fun Color.toReadRgb() = Rgb(red.toDouble() * 255, green.toDouble() * 255, blue.toDouble() * 255)
private fun Rgb.toComposeColor() = Color(r.toInt().coerceIn(0, 255), g.toInt().coerceIn(0, 255), b.toInt().coerceIn(0, 255))

private data class LegibleColorKey(val fgValue: ULong, val bgValue: ULong, val targetLcBits: Long)

private object LegibleColorCache {
    private const val MAX_ENTRIES = 256
    private val map = object : LinkedHashMap<LegibleColorKey, Color>(MAX_ENTRIES + 1, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<LegibleColorKey, Color>?): Boolean =
            size > MAX_ENTRIES
    }

    @Synchronized
    fun getOrPut(fg: Color, bg: Color, targetLc: Double, compute: () -> Color): Color {
        val key = LegibleColorKey(fg.value, bg.value, targetLc.toRawBits())
        return map[key] ?: compute().also { map[key] = it }
    }
}

/** Return this color adjusted (hue/chroma preserved) to clear [targetLc] APCA against [bg]. */
fun Color.legibleOn(bg: Color, targetLc: Double = 60.0): Color =
    LegibleColorCache.getOrPut(this, bg, targetLc) {
        ensureLegible(toReadRgb(), bg.toReadRgb(), targetLc).toComposeColor()
    }

/**
 * Samples the *actual* background pixels behind a widget at its measured screen bounds
 * (after ContentScale.Crop), composited with the panel scrim. This is what overlay
 * colors are checked against, so legibility is measured against what's really rendered
 * behind each element — not one screen-wide estimate.
 *
 * Uses a 2D summed-area table ([IntegralRgb]) for O(1) exact region means and caches
 * per-slot initial colors across navigation swaps to avoid 2-pass layout recompositions.
 */
class PhotoSampler internal constructor(
    private val integral: IntegralRgb,
    private val containerW: Float,
    private val containerH: Float,
) {
    constructor(
        pixels: IntArray,
        imgW: Int,
        imgH: Int,
        containerW: Float,
        containerH: Float,
    ) : this(IntegralRgb(pixels, imgW, imgH), containerW, containerH)

    private val slotBgCache = ConcurrentHashMap<Int, Color>()

    internal fun cachedSlotBg(slotKey: Int): Color? = slotBgCache[slotKey]

    internal fun cacheSlotBg(slotKey: Int, color: Color) {
        if (slotBgCache.size < 128 || slotBgCache.containsKey(slotKey)) {
            slotBgCache[slotKey] = color
        }
    }

    /** The RAW (un-scrimmed) average photo color behind [coords], or null if not measurable yet. */
    fun bgAt(coords: LayoutCoordinates): Color? {
        if (!coords.isAttached || containerW <= 0f || containerH <= 0f) return null
        val r = coords.boundsInWindow()
        if (r.width <= 0f || r.height <= 0f) return null
        val rect = NormRect(
            (r.left / containerW).toDouble(),
            (r.top / containerH).toDouble(),
            (r.width / containerW).toDouble(),
            (r.height / containerH).toDouble(),
        )
        val mapped = cropMapRect(integral.width, integral.height, containerW, containerH, rect)
        return integral.avgIn(mapped).toComposeColor()
    }
}

/**
 * The raw photo color behind the element [Modifier] is attached to (null until measured), and
 * that modifier. Re-measures when the photo changes, not only when the element moves:
 * `onGloballyPositioned` alone never re-fires for an element that stays put while the
 * background is swapped under it (the lobby, sitting beneath the Settings sheet).
 */
@Composable
private fun rememberPhotoBg(sampler: PhotoSampler?): Pair<Color?, Modifier> {
    val slotKey = currentCompositeKeyHash
    var rawBg by remember(sampler, slotKey) { mutableStateOf(sampler?.cachedSlotBg(slotKey)) }
    val lastCoords = remember { arrayOfNulls<LayoutCoordinates>(1) }
    LaunchedEffect(sampler) {
        val s = sampler ?: return@LaunchedEffect
        lastCoords[0]?.let { s.bgAt(it) }?.let { sampled ->
            s.cacheSlotBg(slotKey, sampled)
            rawBg = sampled
        }
    }
    val measure = Modifier.onGloballyPositioned { c ->
        lastCoords[0] = c
        sampler?.bgAt(c)?.let { sampled ->
            sampler.cacheSlotBg(slotKey, sampled)
            if (sampled != rawBg) rawBg = sampled
        }
    }
    return rawBg to measure
}

/**
 * A glass panel that darkens itself UNIFORMLY (one scrim value, consistent across its whole
 * area) just enough to make its [accents] clear [targetLc] APCA over the actual photo behind
 * it — measured at the panel's real bounds via [LocalPhotoSampler]. Provides the resulting
 * effective background + opacity to its [content] (via [LocalGlassParams]/[LocalOverlayBackground])
 * so text inside is checked against the right background. This is the per-panel analog of the
 * engine's region scrim: every panel on the photo gets its own consistent darkening.
 */
@Composable
fun LegibleGlassPanel(
    accents: List<Color>,
    modifier: Modifier = Modifier,
    shape: RoundedCornerShape = RoundedCornerShape(12.dp),
    targetLc: Double = 70.0,
    // The surface color. Defaults to the engine's dark tint (a neutral scrim); a colored
    // button passes its OWN brand color, so "how opaque should the surface be" is solved by
    // the SAME math as a scrim — raise the color's opacity until the accents clear APCA.
    scrimColor: Color = LocalOverlayScrimTint.current,
    // The one "glassiness" token: how much the surface must stand out from the photo around it.
    // Lower = glassier. Opacity is the MAX of (text legibility need, this surface-contrast need)
    // — no hand-picked opacity floor.
    surfaceLc: Double = GLASS_SURFACE_LC,
    maxOpacity: Float = 0.92f,
    content: @Composable () -> Unit,
) {
    val sampler = LocalPhotoSampler.current
    val base = LocalGlassParams.current
    val (rawBg, measure) = rememberPhotoBg(sampler)
    val ownAlpha: Float = remember(rawBg, accents, scrimColor, targetLc, surfaceLc, maxOpacity, base.panelOpacity) {
        val b = rawBg ?: return@remember base.panelOpacity.coerceAtMost(maxOpacity) // pre-measure fallback
        val scrimRgb = scrimColor.toReadRgb()
        val bRgb = b.toReadRgb()
        val legibilityNeed = accents.maxOfOrNull { acc ->
            legibleTreatment(acc.toReadRgb(), bRgb, scrimRgb, targetLc).scrimAlpha
        } ?: 0.0
        val affordanceNeed = surfaceScrimAlpha(bRgb, scrimRgb, surfaceLc, maxOpacity.toDouble())
        maxOf(legibilityNeed, affordanceNeed).toFloat().coerceIn(0f, maxOpacity)
    }
    // If inside an opacity group (e.g. a button row), all members share the MAX need so they
    // read uniformly; otherwise each panel is individually adaptive.
    val group = LocalOpacityGroup.current
    val key = remember { Any() }
    DisposableEffect(group, ownAlpha) {
        group?.report(key, ownAlpha)
        onDispose { group?.release(key) }
    }
    val alpha = group?.maxAlpha() ?: ownAlpha
    val effectiveBg = remember(rawBg, base.panelBg, scrimColor, alpha) {
        composite((rawBg ?: base.panelBg).toReadRgb(), scrimColor.toReadRgb(), alpha.toDouble()).toComposeColor()
    }
    var m = modifier
        .then(measure)
        .background(scrimColor.copy(alpha = alpha), shape)
        .border(1.dp, Color.White.copy(alpha = base.borderOpacity), shape)
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && base.blur.value > 0f) m = m.blur(base.blur)
    androidx.compose.foundation.layout.Box(modifier = m) {
        CompositionLocalProvider(
            LocalOverlayBackground provides effectiveBg,
            LocalGlassParams provides base.copy(panelOpacity = alpha, panelBg = effectiveBg),
        ) { content() }
    }
}

/** Per-screen photo sampler so overlay widgets can measure their own background. Null off the photo. */
val LocalPhotoSampler = compositionLocalOf<PhotoSampler?> { null }

/**
 * Groups glass surfaces (e.g. the buttons in one row) so they share a UNIFORM opacity — each
 * reports its own computed need and every member renders at the group max, so a row reads as
 * one consistent material instead of mismatched per-element opacities. Null = individually adaptive.
 */
class OpacityGroup {
    private val needs = mutableStateMapOf<Any, Float>()
    fun report(key: Any, alpha: Float) { needs[key] = alpha }
    fun release(key: Any) { needs.remove(key) }
    fun maxAlpha(): Float? = needs.values.maxOrNull()
}
val LocalOpacityGroup = compositionLocalOf<OpacityGroup?> { null }

/** The scrim color the local-darkening lever uses (the engine's photo-cohesive dark tint). */
val LocalOverlayScrimTint = compositionLocalOf { Color(0xFF101010) }

/**
 * Text drawn on top of the background photo, guaranteed legible by a two-lever guard run
 * against the actual pixels behind it (measured via [LocalPhotoSampler], falling back to
 * [LocalOverlayBackground] until laid out):
 *   1. darken the local background — a soft scrim of [LocalOverlayScrimTint] drawn behind
 *      the text, only as strong as needed (zero when the color already passes), so accent
 *      colors keep their true hue;
 *   2. nudge the text color — only if even max scrim is not enough.
 * Use this instead of a raw `Text` for any overlay text so the check can't be skipped.
 */
@Composable
fun LegibleText(
    text: String,
    color: Color,
    modifier: Modifier = Modifier,
    targetLc: Double = 60.0,
    style: TextStyle = LocalTextStyle.current,
    maxLines: Int = Int.MAX_VALUE,
) {
    // Off the photo (no PhotoSampler in scope — e.g. the profile picker's solid background) the given
    // color is a deliberate hierarchy choice (faint labels, exact alpha) and is left untouched.
    // Over the photo we solve it: background darkening is applied UNIFORMLY by the enclosing
    // LegibleGlassPanel (consistent in x/y), which provides the effective background here; we
    // only fall back to a per-element color nudge if that uniform panel still leaves the color
    // short — no per-element scrim, which the eye would read as patchy.
    if (LocalPhotoSampler.current == null) {
        Text(text = text, modifier = modifier, style = style.copy(color = color), maxLines = maxLines, overflow = TextOverflow.Ellipsis)
        return
    }
    val bg = LocalOverlayBackground.current
    val legibleColor = remember(color, bg, targetLc) { color.legibleOn(bg, targetLc) }
    Text(text = text, modifier = modifier, style = style.copy(color = legibleColor), maxLines = maxLines, overflow = TextOverflow.Ellipsis)
}

private val FREE_TEXT_FEATHER = 14.dp

/**
 * Free-floating text drawn straight on the photo, with no panel behind it (a greeting, a
 * heading). The hero timer's treatment, generalized: it measures the photo behind its own
 * bounds and lets [solveFreeText] pick its polarity (charcoal over a bright sky, ivory
 * otherwise) plus a soft scrim only when a mid-tone forces one. Off the photo it draws
 * [fallbackColor] unchanged, like [LegibleText].
 */
@Composable
fun LegibleFreeText(
    text: String,
    modifier: Modifier = Modifier,
    style: TextStyle = LocalTextStyle.current,
    targetLc: Double = 75.0,
    fallbackColor: Color = Color(0xFFE8E4DF),
    maxLines: Int = Int.MAX_VALUE,
) {
    val sampler = LocalPhotoSampler.current
    if (sampler == null) {
        Text(text = text, modifier = modifier, style = style.copy(color = fallbackColor), maxLines = maxLines, overflow = TextOverflow.Ellipsis)
        return
    }
    val tint = LocalOverlayScrimTint.current
    val (rawBg, measure) = rememberPhotoBg(sampler)
    val solved = remember(rawBg, tint, targetLc) {
        rawBg?.let { solveFreeText(it.toReadRgb(), tint.toReadRgb(), targetLc) }
    }
    val color = solved?.first?.toComposeColor() ?: fallbackColor
    val scrimAlpha = solved?.second?.toFloat() ?: 0f
    val featherPx = with(LocalDensity.current) { FREE_TEXT_FEATHER.toPx() }
    val shadePaint = remember(scrimAlpha, tint, featherPx) {
        if (scrimAlpha <= 0f) null else android.graphics.Paint().apply {
            isAntiAlias = true
            this.color = tint.copy(alpha = scrimAlpha).toArgb()
            maskFilter = android.graphics.BlurMaskFilter(featherPx, android.graphics.BlurMaskFilter.Blur.NORMAL)
        }
    }
    Text(
        text = text,
        modifier = modifier
            .then(measure)
            .drawBehind {
                // A feathered shade, not a box: the scrim is blurred past the text's edges so it
                // reads as the photo darkening behind the words (the timer's soft-tint lever).
                if (shadePaint != null) {
                    val feather = FREE_TEXT_FEATHER.toPx()
                    drawIntoCanvas { canvas ->
                        canvas.nativeCanvas.drawRoundRect(
                            -feather / 2, 0f, size.width + feather / 2, size.height,
                            size.height / 2, size.height / 2, shadePaint,
                        )
                    }
                }
            },
        style = style.copy(color = color),
        maxLines = maxLines,
        overflow = TextOverflow.Ellipsis,
    )
}

/** The engine's photo-derived scrim tint as an opaque Compose color (alpha applied by the panel). */
fun ReadTheme.composeTintColor() =
    Color(tint.r.toInt().coerceIn(0,255), tint.g.toInt().coerceIn(0,255), tint.b.toInt().coerceIn(0,255))

fun Modifier.glassPanelTinted(
    params: GlassParams,
    tint: Color,
    tintAlpha: Float = 1.0f,
    shape: RoundedCornerShape = RoundedCornerShape(14.dp),
): Modifier {
    var m = this
        .background(tint.copy(alpha = params.panelOpacity * tintAlpha), shape)
        .border(1.dp, tint.copy(alpha = (params.borderOpacity + 0.15f).coerceAtMost(1f)), shape)
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        m = m.blur(params.blur)
    }
    return m
}
