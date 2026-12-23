package com.precor.treadmill.ui.theme.readability

import kotlin.math.abs
import kotlin.math.min

data class RegionFit(val scrimAlpha: Double, val lc: Double, val met: Boolean)
data class ThemeChoice(val theme: Theme, val cost: Double)

private fun clamp255(x: Double) = maxOf(0.0, minOf(255.0, x))

private val NEUTRAL_FALLBACK = Theme(Rgb(18.0, 18.0, 18.0), IVORY, 2.0, MAX_REGION_SCRIM)

fun harmonizePalette(globalDominant: Rgb, prior: AdvicePrior): List<TintCandidate> {
    val domH = rgbToOklch(globalDominant).h
    val hues = mutableListOf(domH)
    prior.paletteHue?.let { hues.add(it) }
    hues.add((domH + 180) % 360)
    val out = hues.map {
        val raw = oklchToRgb(Oklch(0.26, 0.05, it))
        val color = Rgb(clamp255(raw.r), clamp255(raw.g), clamp255(raw.b))
        TintCandidate(color)
    }.toMutableList()
    out.add(TintCandidate(Rgb(26.0,26.0,26.0)))
    return out
}

private fun moodOf(prior: AdvicePrior, avgLuma: Double): String =
    when {
        prior.mood?.contains("dark") == true || avgLuma < 70 -> "dark"
        prior.mood?.contains("cool") == true -> "cool"
        prior.mood?.contains("warm") == true -> "warm"
        else -> "neutral"
    }

fun beautyCost(theme: Theme, palette: List<TintCandidate>, w: BeautyWeights, mood: String): Double {
    val tintDist = palette.minOf { oklabDeltaE(rgbToOklab(it.color), rgbToOklab(theme.tint)) }
    var cost = w.scrim*theme.baseScrimAlpha + w.blur*(theme.blurDp/3.0) + w.palette*tintDist
    val textLuma = 0.299*theme.text.r + 0.587*theme.text.g + 0.114*theme.text.b
    val charcoalText = textLuma < 128
    if (charcoalText && mood == "dark") cost += w.charcoalOnDark
    return cost
}

/** Alpha-blend `tint` over `bg` at opacity `a` (0..1). Public so the UI can compute the
 *  effective color behind a scrimmed panel (the background APCA must measure against). */
fun composite(bg: Rgb, tint: Rgb, a: Double) =
    Rgb(bg.r*(1-a)+tint.r*a, bg.g*(1-a)+tint.g*a, bg.b*(1-a)+tint.b*a)

/**
 * Return a variant of [color] that clears [targetLc] APCA against [bg], preserving the
 * color's hue and chroma (OKLCH) and only moving its lightness toward the contrast-
 * increasing direction. If [color] already clears the target it is returned unchanged.
 * If the target is unreachable in-gamut, returns the most-legible variant found.
 * This is the guard every accent/overlay color passes through before it's drawn.
 */
/**
 * The single "glassiness" token: how much a glass surface must stand out (APCA Lc) from the
 * photo around it to read as a distinct element. Lower = glassier, higher = more solid. This
 * is the one taste constant; everything else about opacity is solved from it + legibility.
 */
const val GLASS_SURFACE_LC = 20.0

/**
 * Minimal [scrim] alpha so the scrimmed surface stands out from [bg] by at least [surfaceLc]
 * APCA — i.e. the element reads as distinct from the photo behind/around it. This replaces a
 * hand-picked opacity floor: it's adaptive (a surface whose color resembles the photo needs
 * more opacity to be seen; a contrasting one needs less). Caps at [maxScrim].
 */
fun surfaceScrimAlpha(bg: Rgb, scrim: Rgb, surfaceLc: Double = GLASS_SURFACE_LC, maxScrim: Double = 0.92): Double {
    var a = 0.0
    while (a <= maxScrim + 1e-9) {
        if (abs(apcaLc(composite(bg, scrim, a), bg)) >= surfaceLc) return a
        a += 0.04
    }
    return maxScrim
}

data class Treatment(val scrimAlpha: Double, val color: Rgb)

/**
 * Make [accent] legible against [bg] preferring to DARKEN the local background (a scrim of
 * [scrimTint]) over changing the accent — so the accent keeps its true hue. Returns the
 * minimal scrim alpha that clears [targetLc] with the color unchanged; if even [maxScrim]
 * is not enough (e.g. accent ≈ scrim color, or darkening hurts), it clamps the scrim and
 * nudges the color the rest of the way via [ensureLegible]. scrimAlpha 0 = already legible.
 */
fun legibleTreatment(
    accent: Rgb,
    bg: Rgb,
    scrimTint: Rgb,
    targetLc: Double,
    maxScrim: Double = 0.85,
): Treatment {
    if (abs(apcaLc(accent, bg)) >= targetLc) return Treatment(0.0, accent)
    var a = 0.0
    while (a <= maxScrim + 1e-9) {
        if (abs(apcaLc(accent, composite(bg, scrimTint, a))) >= targetLc) return Treatment(a, accent)
        a += 0.05
    }
    val over = composite(bg, scrimTint, maxScrim)
    return Treatment(maxScrim, ensureLegible(accent, over, targetLc))
}

fun ensureLegible(color: Rgb, bg: Rgb, targetLc: Double): Rgb {
    if (abs(apcaLc(color, bg)) >= targetLc) return color
    val lch = rgbToOklch(color)
    fun atL(l: Double): Rgb {
        val raw = oklchToRgb(Oklch(l.coerceIn(0.0, 1.0), lch.C, lch.h))
        return Rgb(clamp255(raw.r), clamp255(raw.g), clamp255(raw.b))
    }
    // Choose direction by which extreme actually yields more contrast on THIS background
    // (OKLCH lightness is a poor proxy — a mid green is perceptually "light" but APCA-dark).
    val step = if (abs(apcaLc(atL(0.98), bg)) >= abs(apcaLc(atL(0.05), bg))) 0.02 else -0.02
    var L = lch.L
    var best = color
    var bestLc = abs(apcaLc(color, bg))
    repeat(60) {
        L = (L + step).coerceIn(0.0, 1.0)
        val cand = atL(L)
        val lc = abs(apcaLc(cand, bg))
        if (lc > bestLc) { bestLc = lc; best = cand }
        if (lc >= targetLc) return cand
    }
    return best
}

/**
 * Solve free-floating text drawn directly on the raw photo (e.g. the hero timer). Picks the
 * polarity (ivory/charcoal) that reads best against [bg] and returns it with the minimal tint
 * scrim ([scrimAlpha] 0 = none). Charcoal is kept scrim-free ONLY when it already clears
 * [target] on its own (a genuinely bright background) — a darkening scrim can't help dark text.
 * Otherwise we fall back to ivory + a darkening scrim, the reliable monotonic lever (more scrim
 * -> darker bg -> ivory contrast only grows), so a mid-tone background can never leave the text
 * below target with no scrim.
 */
fun solveFreeText(bg: Rgb, tint: Rgb, target: Double): Pair<Rgb, Double> {
    // Keep charcoal scrim-free ONLY when it already clears the target on its own (a genuinely
    // bright bg) — a darkening scrim can't help dark text. Otherwise fall back to ivory + a
    // darkening scrim, the reliable monotonic lever, so a mid-tone bg can't leave text below target.
    if (abs(apcaLc(CHARCOAL, bg)) >= target) return CHARCOAL to 0.0
    val ivoryLc = abs(apcaLc(IVORY, bg))
    return IVORY to (if (ivoryLc >= target) 0.0 else legibleTreatment(IVORY, bg, tint, target).scrimAlpha)
}

fun fitRegion(theme: Theme, region: RegionStats): RegionFit {
    val target = ROLE_TARGET_LC.getValue(region.role)
    var alpha = theme.baseScrimAlpha
    while (alpha <= MAX_REGION_SCRIM + 1e-9) {
        val a = min(alpha, MAX_REGION_SCRIM)
        val lc = abs(apcaLc(theme.text, composite(region.avg, theme.tint, a)))
        if (lc >= target) return RegionFit(a, lc, true)
        alpha += 0.04
    }
    val lc = abs(apcaLc(theme.text, composite(region.avg, theme.tint, MAX_REGION_SCRIM)))
    return RegionFit(MAX_REGION_SCRIM, lc, false)
}

fun chooseTheme(regions: List<RegionStats>, prior: AdvicePrior, weights: BeautyWeights = BeautyWeights()): ThemeChoice {
    if (regions.isEmpty()) return ThemeChoice(NEUTRAL_FALLBACK, Double.POSITIVE_INFINITY)
    val globalDominant = regions.first().dominant
    val palette = harmonizePalette(globalDominant, prior)
    val avgLuma = regions.map { it.luma }.average()
    val mood = moodOf(prior, avgLuma)
    val textOrder = if (prior.suggestedPolarity == "dark") listOf(CHARCOAL, IVORY) else listOf(IVORY, CHARCOAL)

    val scored = mutableListOf<Pair<Theme, Double>>()
    for (tintC in palette) for (text in textOrder) for (scrim in SCRIM_STEPS) for (blur in BLUR_STEPS) {
        val theme = Theme(tintC.color, text, blur, scrim)
        if (regions.all { fitRegion(theme, it).met }) scored.add(theme to beautyCost(theme, palette, weights, mood))
    }
    if (scored.isEmpty()) {
        return ThemeChoice(NEUTRAL_FALLBACK, Double.POSITIVE_INFINITY)
    }
    scored.sortBy { it.second }
    return ThemeChoice(scored[0].first, scored[0].second)
}
