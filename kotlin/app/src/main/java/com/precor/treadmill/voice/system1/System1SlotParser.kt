package com.precor.treadmill.voice.system1

import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Parsed, safety-validated parameters for a System 1 local treadmill command.
 */
sealed interface System1SlotResult {
    data class Valid(val slot: System1ParsedSlot) : System1SlotResult
    data object MissingRequiredSlot : System1SlotResult
    data class OutOfSafeRange(val reason: String) : System1SlotResult
}

sealed interface System1ParsedSlot {
    data object None : System1ParsedSlot
    data class Speed(val mph: Double) : System1ParsedSlot
    data class SpeedDelta(val deltaMph: Double) : System1ParsedSlot
    data class Incline(val percent: Double) : System1ParsedSlot
    data class InclineDelta(val deltaPercent: Double) : System1ParsedSlot
    data class ExtendSeconds(val seconds: Int) : System1ParsedSlot
}

/**
 * Deterministic spoken-number, fraction, duration, and STT-homophone slot extractor
 * with strict treadmill safety bounds (`0.0–12.0 mph`, `0.0–15.0%` incline, `-3600..3600 s`).
 *
 * Out-of-range values are explicitly rejected ([System1SlotResult.OutOfSafeRange]) rather than
 * silently clamped to maximum speed or incline.
 */
object System1SlotParser {
    const val MIN_SPEED_MPH = 0.0
    const val MAX_SPEED_MPH = 12.0
    const val MIN_INCLINE_PCT = 0.0
    const val MAX_INCLINE_PCT = 15.0
    const val DEFAULT_SPEED_STEP_MPH = 0.5
    const val DEFAULT_INCLINE_STEP_PCT = 1.0
    const val DEFAULT_EXTEND_SECONDS = 60
    const val MAX_EXTEND_SECONDS = 3600

    private val LEADING_DECIMAL_REGEX = Regex("(?<!\\d)\\.(\\d)")
    private val UNARY_MINUS_NUMBER_REGEX = Regex("(?<!\\w)-(\\d)")

    /**
     * Pre-normalizes raw transcript syntax before token splitting so leading decimals (`.5` -> `0.5`)
     * and signed numerals (`-2` -> `minus 2`) are never silently stripped into `5.0` or `+2.0`.
     */
    internal fun preprocessForSlots(transcript: String): String {
        val withZeroLeading = LEADING_DECIMAL_REGEX.replace(transcript, "0.$1")
        return UNARY_MINUS_NUMBER_REGEX.replace(withZeroLeading, " minus $1")
    }

    fun parse(intent: System1Intent, transcript: String): System1SlotResult {
        val tokens = normalizeSttHomophones(System1Tokenizer.tokenize(preprocessForSlots(transcript)))
        return when (intent) {
            System1Intent.SET_SPEED -> {
                val value = extractNumber(tokens) ?: return System1SlotResult.MissingRequiredSlot
                if (value < MIN_SPEED_MPH || value > MAX_SPEED_MPH) {
                    return System1SlotResult.OutOfSafeRange("Speed $value is outside safe range (0 to 12 mph)")
                }
                val rounded = (value * 10.0).roundToInt() / 10.0
                System1SlotResult.Valid(System1ParsedSlot.Speed(rounded))
            }
            System1Intent.SPEED_UP -> {
                val explicit = extractNumber(tokens)
                val delta = explicit ?: DEFAULT_SPEED_STEP_MPH
                if (delta <= 0.0 || delta > 4.0) {
                    return System1SlotResult.OutOfSafeRange("Speed step $delta is outside safe step range")
                }
                val rounded = (delta * 10.0).roundToInt() / 10.0
                System1SlotResult.Valid(System1ParsedSlot.SpeedDelta(rounded))
            }
            System1Intent.SPEED_DOWN -> {
                val explicit = extractNumber(tokens)
                val delta = explicit ?: DEFAULT_SPEED_STEP_MPH
                if (delta <= 0.0 || delta > 4.0) {
                    return System1SlotResult.OutOfSafeRange("Speed step $delta is outside safe step range")
                }
                val rounded = (delta * 10.0).roundToInt() / 10.0
                System1SlotResult.Valid(System1ParsedSlot.SpeedDelta(-rounded))
            }
            System1Intent.SET_INCLINE -> {
                // If phrasing is "from X to Y" (e.g. "from ten percent to flat" vs "from 10 to level 5"),
                // evaluate the destination slice after "to" first so origin X never overrides "to flat".
                val destSlice = extractDestinationSlice(tokens)
                val value = if (destSlice != null) {
                    val destNum = extractFirstNumber(destSlice, 0)
                    when {
                        destNum != null -> destNum
                        "flat" in destSlice || "level" in destSlice -> 0.0
                        else -> extractNumber(tokens) ?: return System1SlotResult.MissingRequiredSlot
                    }
                } else {
                    val explicit = extractNumber(tokens)
                    if (explicit == null) {
                        if ("flat" in tokens || "level" in tokens) {
                            return System1SlotResult.Valid(System1ParsedSlot.Incline(0.0))
                        }
                        return System1SlotResult.MissingRequiredSlot
                    }
                    explicit
                }
                if (value < MIN_INCLINE_PCT || value > MAX_INCLINE_PCT) {
                    return System1SlotResult.OutOfSafeRange("Incline $value is outside safe range (0 to 15 percent)")
                }
                val snapped = (value * 2.0).roundToInt() / 2.0
                System1SlotResult.Valid(System1ParsedSlot.Incline(snapped))
            }
            System1Intent.INCLINE_UP -> {
                val explicit = extractNumber(tokens)
                val delta = explicit ?: DEFAULT_INCLINE_STEP_PCT
                if (delta <= 0.0 || delta > 6.0) {
                    return System1SlotResult.OutOfSafeRange("Incline step $delta is outside safe step range")
                }
                val snapped = (delta * 2.0).roundToInt() / 2.0
                System1SlotResult.Valid(System1ParsedSlot.InclineDelta(snapped))
            }
            System1Intent.INCLINE_DOWN -> {
                val explicit = extractNumber(tokens)
                val delta = explicit ?: DEFAULT_INCLINE_STEP_PCT
                if (delta <= 0.0 || delta > 6.0) {
                    return System1SlotResult.OutOfSafeRange("Incline step $delta is outside safe step range")
                }
                val snapped = (delta * 2.0).roundToInt() / 2.0
                System1SlotResult.Valid(System1ParsedSlot.InclineDelta(-snapped))
            }
            System1Intent.EXTEND_INTERVAL -> {
                val seconds = extractDurationSeconds(tokens)
                    ?: return System1SlotResult.MissingRequiredSlot
                if (seconds == 0 || abs(seconds) > MAX_EXTEND_SECONDS) {
                    return System1SlotResult.OutOfSafeRange("Duration adjustment ${seconds}s is outside safe range")
                }
                System1SlotResult.Valid(System1ParsedSlot.ExtendSeconds(seconds))
            }
            System1Intent.PAUSE,
            System1Intent.RESUME,
            System1Intent.STOP,
            System1Intent.SKIP_INTERVAL,
            System1Intent.PREV_INTERVAL,
            System1Intent.STATUS_QUERY -> System1SlotResult.Valid(System1ParsedSlot.None)
            System1Intent.IGNORE,
            System1Intent.ESCALATE_SYS2 -> System1SlotResult.Valid(System1ParsedSlot.None)
        }
    }

    /**
     * Normalizes common STT homophones only in numeric/treadmill context so ordinary words
     * like "go to" or "wait for" aren't corrupted unless adjacent to a numeric cue.
     */
    internal fun normalizeSttHomophones(tokens: List<String>): List<String> {
        val out = mutableListOf<String>()
        var i = 0
        while (i < tokens.size) {
            val tok = tokens[i]
            val prev = tokens.getOrNull(i - 1)
            val next = tokens.getOrNull(i + 1)

            // Multi-word STT fixes: "in climb" / "in line" -> "incline"
            if (tok == "in" && (next == "climb" || next == "line")) {
                out.add("incline")
                i += 2
                continue
            }

            val numericNeighbor = next in NUMERIC_FOLLOWERS || prev in NUMERIC_PRECEDERS
            val mapped = when (tok) {
                "tree" -> "three"
                "fore" -> "four"
                "for" -> if (numericNeighbor) "four" else tok
                "too" -> if (numericNeighbor) "two" else tok
                "to" -> {
                    // Never rewrite the preposition "to" in "set speed to point five" into "two"
                    val isPreposition = prev in TO_PREPOSITION_PRECEDERS
                    if (!isPreposition && next in DECIMAL_OR_UNIT_FOLLOWERS) "two" else tok
                }
                "won" -> if (numericNeighbor) "one" else tok
                "ate" -> if (numericNeighbor) "eight" else tok
                "dot" -> if (prev != null && next != null && (parseBaseNumber(prev) != null || prev.toDoubleOrNull() != null)) "point" else tok
                "paws" -> "pause"
                else -> tok
            }
            out.add(mapped)
            i++
        }
        return out
    }

    /**
     * Extracts the target spoken or numeric decimal/fraction value (e.g. `4.5`, `"four point five"`,
     * `"three and a half"`, `"half"`, `"a half"`, `"twenty five"`, `"minus two"`).
     *
     * When a range phrasing `"from X to Y"` appears (e.g. `"set the speed from eight mph to four mph"`),
     * prefers the destination target `Y` after `"to"` rather than the starting value `X`.
     */
    internal fun extractDestinationSlice(tokens: List<String>): List<String>? {
        val fromIdx = tokens.indexOf("from")
        if (fromIdx < 0) return null
        val relTo = tokens.drop(fromIdx + 1).indexOf("to")
        if (relTo < 0) return null
        val toIdx = fromIdx + 1 + relTo
        return if (toIdx + 1 < tokens.size) tokens.subList(toIdx + 1, tokens.size) else null
    }

    internal fun extractNumber(tokens: List<String>): Double? {
        val destSlice = extractDestinationSlice(tokens)
        if (destSlice != null) {
            extractFirstNumber(destSlice, startIndex = 0)?.let { return it }
        }
        return extractFirstNumber(tokens, startIndex = 0)
    }

    private fun extractFirstNumber(tokens: List<String>, startIndex: Int): Double? {
        var i = startIndex
        while (i < tokens.size) {
            val negative = tokens[i] == "minus" || tokens[i] == "negative"
            val startIdx = if (negative) i + 1 else i
            if (startIdx >= tokens.size) break

            val parsed = parseNumberAt(tokens, startIdx)
            if (parsed != null) {
                val (value, _) = parsed
                return if (negative) -value else value
            }
            i++
        }
        return null
    }

    /**
     * Extracts duration adjustment in seconds (supports `"two minutes"`, `"thirty seconds"`,
     * `"a minute and a half"`, `"cut 30 seconds"`, `"shorten by two minutes"`).
     */
    internal fun extractDurationSeconds(tokens: List<String>): Int? {
        val isNegative = tokens.any { it in SHORTEN_CUES }
        val sign = if (isNegative) -1 else 1

        // Check "<num/a> minute(s) [and a half]" and/or "<num> second(s)"
        var totalSeconds = 0.0
        var foundAny = false
        var i = 0
        while (i < tokens.size) {
            val tok = tokens[i]
            if (tok == "a" || tok == "an" || tok == "another") {
                val unit = tokens.getOrNull(i + 1)
                if (unit in MINUTE_UNITS) {
                    var mins = 1.0
                    var advance = 2
                    if (isAndAHalf(tokens, i + 2)) {
                        mins += 0.5
                        advance += 3
                    }
                    totalSeconds += mins * 60.0
                    foundAny = true
                    i += advance
                    continue
                }
            }
            val parsed = parseNumberAt(tokens, i)
            if (parsed != null) {
                val (num, nextIdx) = parsed
                val unit = tokens.getOrNull(nextIdx)
                when {
                    unit in MINUTE_UNITS -> {
                        var mins = num
                        var advanceIdx = nextIdx + 1
                        if (isAndAHalf(tokens, advanceIdx)) {
                            mins += 0.5
                            advanceIdx += 3
                        }
                        totalSeconds += mins * 60.0
                        foundAny = true
                        i = advanceIdx
                        continue
                    }
                    unit in SECOND_UNITS -> {
                        totalSeconds += num
                        foundAny = true
                        i = nextIdx + 1
                        continue
                    }
                    else -> {
                        // Bare number without explicit unit — treat <= 10 as minutes if "extend" else seconds
                        totalSeconds += if (num <= 10.0) num * 60.0 else num
                        foundAny = true
                        i = nextIdx
                        continue
                    }
                }
            }
            i++
        }
        if (!foundAny) return null
        return (totalSeconds * sign).roundToInt()
    }

    private fun isAndAHalf(tokens: List<String>, idx: Int): Boolean =
        tokens.getOrNull(idx) == "and" &&
            tokens.getOrNull(idx + 1) == "a" &&
            tokens.getOrNull(idx + 2) == "half"

    /**
     * Parses a number starting at [idx], returning `(value, nextTokenIndex)` or `null`.
     */
    private fun parseNumberAt(tokens: List<String>, idx: Int): Pair<Double, Int>? {
        val tok = tokens[idx]

        // 1. Standalone fraction ("half" / "a half" / "quarter")
        if (tok == "half") return 0.5 to (idx + 1)
        if (tok == "a" && tokens.getOrNull(idx + 1) == "half") return 0.5 to (idx + 2)
        if (tok == "quarter") return 0.25 to (idx + 1)
        if (tok == "a" && tokens.getOrNull(idx + 1) == "quarter") return 0.25 to (idx + 2)

        // 1b. Bare leading decimal ("point five" -> 0.5, "point two five" -> 0.25)
        if (tok == "point") {
            val frac = parseFractionAfterPoint(tokens, idx)
            if (frac != null) return frac
            return null
        }

        // 2. Direct numeric literal ("4", "4.5", "0.5")
        val literal = tok.toDoubleOrNull()
        var base: Double? = literal
        var nextIdx = idx + 1

        // 3. Spoken word number ("four", "twenty five")
        if (base == null) {
            val wordVal = parseBaseNumber(tok) ?: return null
            base = wordVal.toDouble()
            // Compound tens + ones ("twenty five" -> 25)
            if (wordVal >= 20 && wordVal % 10 == 0) {
                val ones = tokens.getOrNull(nextIdx)?.let(::parseBaseNumber)
                if (ones != null && ones in 1..9) {
                    base += ones
                    nextIdx++
                }
            }
        }

        // 4. Optional decimal part ("point five", "point 5", "point two five")
        if (tokens.getOrNull(nextIdx) == "point") {
            val frac = parseFractionAfterPoint(tokens, nextIdx)
            if (frac != null) {
                return (base + frac.first) to frac.second
            }
        }

        // 5. Optional spoken fraction suffix ("and a half", "and a quarter", "and half")
        if (isAndAHalf(tokens, nextIdx)) {
            return (base + 0.5) to (nextIdx + 3)
        }
        if (tokens.getOrNull(nextIdx) == "and" && tokens.getOrNull(nextIdx + 1) == "half") {
            return (base + 0.5) to (nextIdx + 2)
        }
        if (tokens.getOrNull(nextIdx) == "and" && tokens.getOrNull(nextIdx + 1) == "a" && tokens.getOrNull(nextIdx + 2) == "quarter") {
            return (base + 0.25) to (nextIdx + 3)
        }

        return base to nextIdx
    }

    private fun parseFractionAfterPoint(tokens: List<String>, pointIdx: Int): Pair<Double, Int>? {
        val fracTok = tokens.getOrNull(pointIdx + 1) ?: return null
        val fracDigits = StringBuilder()
        var scan = pointIdx + 1
        while (scan < tokens.size && fracDigits.length < 2) {
            val cur = tokens[scan]
            val dInt = cur.toIntOrNull()
            if (dInt != null && dInt in 0..99 && fracDigits.isEmpty()) {
                fracDigits.append(cur)
                scan++
                break
            }
            val spokenDigit = parseSingleDigit(cur)
            if (spokenDigit != null) {
                fracDigits.append(spokenDigit)
                scan++
            } else {
                break
            }
        }
        if (fracDigits.isEmpty()) return null
        val fracVal = "0.$fracDigits".toDoubleOrNull() ?: return null
        return fracVal to scan
    }

    private fun parseSingleDigit(tok: String): Int? = when (tok) {
        "zero", "oh" -> 0
        "one" -> 1
        "two" -> 2
        "three" -> 3
        "four" -> 4
        "five" -> 5
        "six" -> 6
        "seven" -> 7
        "eight" -> 8
        "nine" -> 9
        else -> null
    }

    private fun parseBaseNumber(tok: String): Int? = when (tok) {
        "zero", "oh" -> 0
        "one" -> 1
        "two" -> 2
        "three" -> 3
        "four" -> 4
        "five" -> 5
        "six" -> 6
        "seven" -> 7
        "eight" -> 8
        "nine" -> 9
        "ten" -> 10
        "eleven" -> 11
        "twelve" -> 12
        "thirteen" -> 13
        "fourteen" -> 14
        "fifteen" -> 15
        "sixteen" -> 16
        "seventeen" -> 17
        "eighteen" -> 18
        "nineteen" -> 19
        "twenty" -> 20
        "thirty" -> 30
        "forty" -> 40
        "fifty" -> 50
        "sixty" -> 60
        else -> null
    }

    private val TO_PREPOSITION_PRECEDERS = setOf(
        "speed", "incline", "grade", "set", "go", "put", "up", "down", "drop",
        "raise", "lower", "bump", "change", "move", "adjust", "turn", "make",
        "back", "it", "increase", "decrease", "bring", "pace", "belt",
    )

    private val DECIMAL_OR_UNIT_FOLLOWERS = setOf(
        "point", "dot", "mph", "miles", "percent", "minute", "minutes", "second", "seconds", "and",
    )

    private val NUMERIC_FOLLOWERS = DECIMAL_OR_UNIT_FOLLOWERS + setOf("half", "quarter")

    private val NUMERIC_PRECEDERS = setOf(
        "to", "at", "by", "speed", "incline", "grade", "point", "add", "extend", "cut", "plus", "minus",
    )

    private val MINUTE_UNITS = setOf("minute", "minutes", "min", "mins")
    private val SECOND_UNITS = setOf("second", "seconds", "sec", "secs")
    private val SHORTEN_CUES = setOf("cut", "shorten", "shorter", "less", "remove", "minus", "subtract", "reduce")
}
