package com.precor.treadmill.data.remote

import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import java.util.Locale
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Local `< 1 ms` deterministic builder for unambiguous steady-state treadmill workouts.
 *
 * Matches explicit duration + explicit speed (+ optional incline) requests that do NOT ask
 * for intervals, hills, pyramids, HIIT, tempo progressions, or fartleks, so simple requests
 * like "30 minutes at 4 mph" or "20 minute walk at 3.5 mph incline 3" skip the REST LLM
 * round-trip completely.
 *
 * Normalizes spoken number words (e.g. Sherpa-ONNX "THIRTY MINUTE WALK AT THREE POINT FIVE
 * MILES PER HOUR") as well as digit phrasing from Gemini Live tool arguments.
 */
object SteadyStateWorkoutParser {

    private const val MIN_DURATION_MIN = 2.0
    private const val MAX_DURATION_MIN = 120.0
    private const val MIN_SPEED_MPH = 0.5
    private const val MAX_SPEED_MPH = 12.0
    private const val MIN_INCLINE_PCT = 0.0
    private const val MAX_INCLINE_PCT = 15.0

    private val COMPLEX_KEYWORDS = Regex(
        "\\b(" +
            "interval|intervals|pyramid|hill|hills|hiit|hit|sprint|sprints|tempo|" +
            "progression|progressive|fartlek|ladder|tabata|surge|surges|repeats|repeat|" +
            "5k|10k|five\\s+k|ten\\s+k|race|peaks|peak|rolling|alternating|alternate|" +
            "ramping|ramp|build\\s+up|speed\\s+play|vo2|threshold|recovery|recoveries|" +
            "then|after|followed\\s+by|starting\\s+at|start\\s+at|finishing\\s+at|finish\\s+at|" +
            "ending\\s+at|end\\s+at|slow\\s+to|slow\\s+down|speed\\s+up|increase|decrease|" +
            "switch|change|drop\\s+to|bump\\s+to|step\\s+up|step\\s+down|build\\s+to|ramp\\s+to|" +
            "cool\\s+down\\s+to|warm\\s+up\\s+at|for\\s+the\\s+last|for\\s+the\\s+first|halfway|" +
            "decline|downhill|negative|minus|between|varying|vary|varies" +
            ")\\b",
        RegexOption.IGNORE_CASE,
    )

    private val NEGATIVE_NUMBER_REGEX = Regex("(?<!\\w)-\\s*\\d")

    private val RANGE_TRANSITION_REGEX = Regex(
        "\\bfrom\\s+\\d+(?:\\.\\d+)?\\b.*\\bto\\s+\\d+(?:\\.\\d+)?\\b" +
            "|\\bevery\\s+\\d+(?:\\.\\d+)?\\b" +
            "|\\b\\d+(?:\\.\\d+)?\\s*(?:to|and|-)\\s*\\d+(?:\\.\\d+)?\\s*(?:mph|miles?\\s+per\\s+hour|%|percent\\b)",
        RegexOption.IGNORE_CASE,
    )

    private val ADJACENT_HOUR_MIN_SEPARATOR = Regex("^\\s*(?:,|and\\s+)?$", RegexOption.IGNORE_CASE)

    private val DURATION_MIN_REGEX = Regex(
        "\\b(\\d+(?:\\.\\d+)?)\\s*(?:-|\\s)?\\s*(?:minutes?|mins?|min)\\b",
        RegexOption.IGNORE_CASE,
    )

    private val DURATION_HOUR_REGEX = Regex(
        "\\b(\\d+(?:\\.\\d+)?)\\s*(?:-|\\s)?\\s*(?:hours?|hrs?|hr)\\b",
        RegexOption.IGNORE_CASE,
    )

    internal val SPEED_REGEX = Regex(
        "\\b(\\d+(?:\\.\\d+)?)\\s*(?:mph|miles?\\s+per\\s+hour)\\b",
        RegexOption.IGNORE_CASE,
    )

    /**
     * Unified incline matcher supporting both prefix ("incline 6", "incline 6%", "grade of 3 percent")
     * and suffix ("10%", "with 10%", "6 percent incline", "1.5% grade") without requiring a word
     * boundary after the non-word `%` character.
     */
    internal val INCLINE_REGEX = Regex(
        "\\b(?:incline|grade)\\s+(?:of\\s+|at\\s+|to\\s+)?(\\d+(?:\\.\\d+)?)(?:\\s*(?:%|percent\\b))?" +
            "|\\b(\\d+(?:\\.\\d+)?)\\s*(?:%|percent\\b)(?:\\s*(?:incline|grade)\\b)?",
        RegexOption.IGNORE_CASE,
    )

    private val TENS_WORDS = mapOf(
        "twenty" to 20,
        "thirty" to 30,
        "forty" to 40,
        "fifty" to 50,
        "sixty" to 60,
        "seventy" to 70,
        "eighty" to 80,
        "ninety" to 90,
    )

    private val ONES_WORDS = mapOf(
        "zero" to 0,
        "oh" to 0,
        "one" to 1,
        "two" to 2,
        "three" to 3,
        "four" to 4,
        "five" to 5,
        "six" to 6,
        "seven" to 7,
        "eight" to 8,
        "nine" to 9,
        "ten" to 10,
        "eleven" to 11,
        "twelve" to 12,
        "thirteen" to 13,
        "fourteen" to 14,
        "fifteen" to 15,
        "sixteen" to 16,
        "seventeen" to 17,
        "eighteen" to 18,
        "nineteen" to 19,
    )

    /**
     * Converts common spoken number phrases into digits so both Sherpa-ONNX transcripts and
     * Gemini tool arguments parse identically.
     */
    internal fun normalizeSpokenNumbers(raw: String): String {
        val text = raw.lowercase(Locale.ROOT)
            // Preserve leading decimals like ".5 mph" -> "0.5 mph" before tokenization/regexes.
            .replace(Regex("(?<!\\d)\\.(\\d+)"), "0.$1")
            .replace("-", " ")
            .replace(Regex("\\bhalf\\s+an?\\s+hour\\b"), "30 minutes")
            .replace(Regex("\\b(one|1)\\s+and\\s+a\\s+half\\s+hours?\\b"), "90 minutes")
            .replace(Regex("\\ban?\\s+hour\\b"), "1 hour")
            .replace(Regex("\\s+"), " ")
            .trim()

        // Spoken decimals: "three point five" -> "3.5", "zero point five" -> "0.5", "point five" -> "0.5"
        val tokens = text.split(" ").toMutableList()
        val out = ArrayList<String>(tokens.size)
        var i = 0
        while (i < tokens.size) {
            val tok = tokens[i]
            val wholeNum = parseWholeNumberAt(tokens, i)
            if (wholeNum != null) {
                val (numVal, consumed) = wholeNum
                val nextIdx = i + consumed
                if (nextIdx + 1 < tokens.size &&
                    tokens[nextIdx] == "point" &&
                    ONES_WORDS.containsKey(tokens[nextIdx + 1]) &&
                    ONES_WORDS[tokens[nextIdx + 1]]!! in 0..9
                ) {
                    val decDigit = ONES_WORDS[tokens[nextIdx + 1]]!!
                    out.add("$numVal.$decDigit")
                    i = nextIdx + 2
                    continue
                }
                if (nextIdx + 1 < tokens.size &&
                    tokens[nextIdx] == "point" &&
                    tokens[nextIdx + 1].matches(Regex("\\d"))
                ) {
                    out.add("$numVal.${tokens[nextIdx + 1]}")
                    i = nextIdx + 2
                    continue
                }
                out.add(numVal.toString())
                i = nextIdx
                continue
            }
            // Digit followed by "point five" -> "3.5"
            if (tok.matches(Regex("\\d+")) &&
                i + 2 < tokens.size &&
                tokens[i + 1] == "point"
            ) {
                val frac = ONES_WORDS[tokens[i + 2]]?.takeIf { it in 0..9 }?.toString()
                    ?: tokens[i + 2].takeIf { it.matches(Regex("\\d")) }
                if (frac != null) {
                    out.add("$tok.$frac")
                    i += 3
                    continue
                }
            }
            // Leading spoken decimal: "point five" -> "0.5"
            if (tok == "point" && i + 1 < tokens.size) {
                val frac = ONES_WORDS[tokens[i + 1]]?.takeIf { it in 0..9 }?.toString()
                    ?: tokens[i + 1].takeIf { it.matches(Regex("\\d")) }
                if (frac != null) {
                    out.add("0.$frac")
                    i += 2
                    continue
                }
            }
            out.add(tok)
            i++
        }
        return out.joinToString(" ")
    }

    private fun parseWholeNumberAt(tokens: List<String>, index: Int): Pair<Int, Int>? {
        val tok = tokens[index]
        val tens = TENS_WORDS[tok]
        if (tens != null) {
            val nextOnes = tokens.getOrNull(index + 1)?.let { ONES_WORDS[it] }
            return if (nextOnes != null && nextOnes in 1..9) {
                (tens + nextOnes) to 2
            } else {
                tens to 1
            }
        }
        val ones = ONES_WORDS[tok] ?: return null
        // Avoid rewriting standalone "a" / non-numeric words; "oh" only counts after "point"
        if (tok == "oh") return null
        return ones to 1
    }

    /**
     * Returns a safe, clamped [Program] if [description] is an unambiguous steady-state
     * workout request, or `null` if it should go to the generative AI workout builder.
     */
    fun tryBuild(description: String): Program? {
        if (description.isBlank()) return null
        if (NEGATIVE_NUMBER_REGEX.containsMatchIn(description)) return null
        if (COMPLEX_KEYWORDS.containsMatchIn(description)) return null
        if (RANGE_TRANSITION_REGEX.containsMatchIn(description)) return null

        val normalized = normalizeSpokenNumbers(description)
        if (COMPLEX_KEYWORDS.containsMatchIn(normalized)) return null
        if (RANGE_TRANSITION_REGEX.containsMatchIn(normalized)) return null

        val totalMinutes = extractDurationMinutes(normalized) ?: return null
        if (!totalMinutes.isFinite() || totalMinutes < MIN_DURATION_MIN || totalMinutes > MAX_DURATION_MIN) {
            return null
        }

        // Reject multi-stage requests specifying more than one speed (e.g. "8 mph ... 2 mph").
        val speedMatches = SPEED_REGEX.findAll(normalized).toList()
        if (speedMatches.size != 1) return null
        val rawSpeed = speedMatches[0].groupValues[1].toDoubleOrNull() ?: return null
        if (!rawSpeed.isFinite() || rawSpeed < MIN_SPEED_MPH || rawSpeed > MAX_SPEED_MPH) {
            return null
        }
        val speed = ((rawSpeed.coerceIn(MIN_SPEED_MPH, MAX_SPEED_MPH) * 10.0).roundToInt() / 10.0)

        // Reject multi-stage requests specifying more than one incline value.
        val inclineMatches = INCLINE_REGEX.findAll(normalized).toList()
        if (inclineMatches.size > 1) return null
        val rawIncline = if (inclineMatches.size == 1) {
            val m = inclineMatches[0]
            val parsed = (m.groupValues[1].ifEmpty { m.groupValues[2] }).toDoubleOrNull() ?: return null
            parsed
        } else {
            0.0
        }
        if (!rawIncline.isFinite() || rawIncline < MIN_INCLINE_PCT || rawIncline > MAX_INCLINE_PCT) {
            return null
        }
        val incline = ((rawIncline.coerceIn(MIN_INCLINE_PCT, MAX_INCLINE_PCT) * 2.0).roundToInt() / 2.0)

        val totalSec = (totalMinutes * 60.0).roundToInt().coerceIn(10, 7200)
        val intervals = if (totalSec <= 180) {
            listOf(
                Interval(
                    name = "Steady",
                    duration = totalSec.toDouble(),
                    speed = speed,
                    incline = incline,
                ),
            )
        } else {
            val warmSec = min(180, max(60, ((totalSec * 0.10 / 30.0).roundToInt() * 30)))
            val coolSec = warmSec
            val mainSec = max(10, totalSec - warmSec - coolSec)
            val warmSpeed = (((speed * 0.72).coerceIn(MIN_SPEED_MPH, speed)) * 10.0).roundToInt() / 10.0
            val coolSpeed = (((speed * 0.65).coerceIn(MIN_SPEED_MPH, speed)) * 10.0).roundToInt() / 10.0
            val warmIncline = (((incline * 0.5).coerceIn(0.0, incline)) * 2.0).roundToInt() / 2.0
            listOf(
                Interval(name = "Warm-up", duration = warmSec.toDouble(), speed = warmSpeed, incline = warmIncline),
                Interval(name = "Steady Main", duration = mainSec.toDouble(), speed = speed, incline = incline),
                Interval(name = "Cool-down", duration = coolSec.toDouble(), speed = coolSpeed, incline = 0.0),
            )
        }

        val minsLabel = totalMinutes.roundToInt()
        val incSuffix = if (incline > 0.0) " @ ${formatOneDecimal(incline)}%" else ""
        val title = "${minsLabel}m Steady ${formatOneDecimal(speed)} mph$incSuffix".take(40)
        return Program(name = title, intervals = intervals)
    }

    internal fun extractDurationMinutes(normalized: String): Double? {
        val minMatches = DURATION_MIN_REGEX.findAll(normalized).toList()
        val hourMatches = DURATION_HOUR_REGEX.findAll(normalized).toList()
        // Reject multi-stage durations like "20 min at 4 mph and 10 min at 6 mph".
        if (minMatches.size > 1 || hourMatches.size > 1) return null
        if (minMatches.isEmpty() && hourMatches.isEmpty()) return null
        if (hourMatches.size == 1 && minMatches.size == 1) {
            val hrMatch = hourMatches[0]
            val minMatch = minMatches[0]
            // Only combine hours + minutes when adjacent ("1 hour [and] 15 minutes"); reject
            // separate mentions like "5 minute run ... 1 hour workout".
            if (hrMatch.range.last >= minMatch.range.first) return null
            val between = normalized.substring(hrMatch.range.last + 1, minMatch.range.first)
            if (!ADJACENT_HOUR_MIN_SEPARATOR.matches(between)) return null
        }
        var total = 0.0
        hourMatches.firstOrNull()?.let { m ->
            val hrs = m.groupValues[1].toDoubleOrNull() ?: return null
            total += hrs * 60.0
        }
        minMatches.firstOrNull()?.let { m ->
            val mins = m.groupValues[1].toDoubleOrNull() ?: return null
            total += mins
        }
        return total
    }

    internal fun extractAllSpeedsMph(normalized: String): List<Double> =
        SPEED_REGEX.findAll(normalized)
            .mapNotNull { it.groupValues[1].toDoubleOrNull() }
            .filter { it.isFinite() }
            .map { (it * 10.0).roundToInt() / 10.0 }
            .toList()

    internal fun extractAllInclinesPct(normalized: String): List<Double> =
        INCLINE_REGEX.findAll(normalized)
            .mapNotNull { m -> (m.groupValues[1].ifEmpty { m.groupValues[2] }).toDoubleOrNull() }
            .filter { it.isFinite() }
            .map { (it * 2.0).roundToInt() / 2.0 }
            .toList()

    private fun formatOneDecimal(v: Double): String = String.format(Locale.US, "%.1f", v)
}
