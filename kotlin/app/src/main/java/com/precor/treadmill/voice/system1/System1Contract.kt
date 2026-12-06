package com.precor.treadmill.voice.system1

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.floatOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.util.Locale

/**
 * Exact 15 ordered labels matching `system1_router.onnx` (`#248` / `#257` contract).
 */
enum class System1Intent(val wireName: String) {
    IGNORE("IGNORE"),
    SET_SPEED("SET_SPEED"),
    SPEED_UP("SPEED_UP"),
    SPEED_DOWN("SPEED_DOWN"),
    SET_INCLINE("SET_INCLINE"),
    INCLINE_UP("INCLINE_UP"),
    INCLINE_DOWN("INCLINE_DOWN"),
    PAUSE("PAUSE"),
    RESUME("RESUME"),
    STOP("STOP"),
    SKIP_INTERVAL("SKIP_INTERVAL"),
    PREV_INTERVAL("PREV_INTERVAL"),
    EXTEND_INTERVAL("EXTEND_INTERVAL"),
    STATUS_QUERY("STATUS_QUERY"),
    ESCALATE_SYS2("ESCALATE_SYS2");

    companion object {
        val ORDERED: List<System1Intent> = entries.toList()

        fun fromLabel(label: String): System1Intent? =
            entries.firstOrNull { it.name.equals(label.trim(), ignoreCase = true) }
    }
}

/**
 * 4-float context vector matching `system1_router.onnx` input `"context"`: `float32 [1, 4]`.
 */
data class System1Context(
    val isWorkoutActive: Boolean,
    val isPaused: Boolean,
    val postWakeWord: Boolean,
    val hadRecentTreddyTurn: Boolean,
) {
    fun toFloatArray(): FloatArray = floatArrayOf(
        if (isWorkoutActive) 1.0f else 0.0f,
        if (isPaused) 1.0f else 0.0f,
        if (postWakeWord) 1.0f else 0.0f,
        if (hadRecentTreddyTurn) 1.0f else 0.0f,
    )
}

/**
 * Calibrated asymmetric mode thresholds matching `system1_vocab.json["thresholds"]` (`#257`).
 */
data class System1ModeThresholds(
    val defaultFallback: System1Intent,
    val minMargin: Float,
    val safetyMinMargin: Float,
    val perClass: Map<System1Intent, Float>,
    val defaultActionThreshold: Float = 0.70f,
) {
    fun thresholdFor(intent: System1Intent): Float =
        perClass[intent] ?: defaultActionThreshold

    fun marginFor(intent: System1Intent): Float =
        if (intent == System1Intent.STOP || intent == System1Intent.PAUSE) {
            safetyMinMargin
        } else {
            minMargin
        }
}

data class System1VocabConfig(
    val vocab: Map<String, Int>,
    val labels: List<System1Intent>,
    val maxLen: Int = MAX_SEQ_LEN,
    val padId: Int = PAD_ID,
    val unkId: Int = UNK_ID,
    val temperature: Float = DEFAULT_TEMPERATURE,
    val handsFreeThresholds: System1ModeThresholds = DEFAULT_HANDS_FREE_THRESHOLDS,
    val postWakeThresholds: System1ModeThresholds = DEFAULT_POST_WAKE_THRESHOLDS,
) {
    companion object {
        const val MAX_SEQ_LEN = 32
        const val PAD_ID = 0
        const val UNK_ID = 1
        const val DEFAULT_TEMPERATURE = 1.09f

        /** Calibrated fail-closed profile for wake-word-free workout mode (`#257`). */
        val DEFAULT_HANDS_FREE_THRESHOLDS = System1ModeThresholds(
            defaultFallback = System1Intent.IGNORE,
            minMargin = 0.12f,
            safetyMinMargin = 0.04f,
            perClass = mapOf(
                System1Intent.IGNORE to 0.0f,
                System1Intent.SET_SPEED to 0.67f,
                System1Intent.SPEED_UP to 0.71f,
                System1Intent.SPEED_DOWN to 0.66f,
                System1Intent.SET_INCLINE to 0.71f,
                System1Intent.INCLINE_UP to 0.69f,
                System1Intent.INCLINE_DOWN to 0.66f,
                System1Intent.PAUSE to 0.55f,
                System1Intent.RESUME to 0.86f,
                System1Intent.STOP to 0.45f,
                System1Intent.SKIP_INTERVAL to 0.68f,
                System1Intent.PREV_INTERVAL to 0.88f,
                System1Intent.EXTEND_INTERVAL to 0.66f,
                System1Intent.STATUS_QUERY to 0.88f,
                System1Intent.ESCALATE_SYS2 to 0.73f,
            ),
        )

        /** Calibrated fail-open profile after "Hey Treddy" wake word (`#257`). */
        val DEFAULT_POST_WAKE_THRESHOLDS = System1ModeThresholds(
            defaultFallback = System1Intent.ESCALATE_SYS2,
            minMargin = 0.08f,
            safetyMinMargin = 0.03f,
            perClass = mapOf(
                System1Intent.ESCALATE_SYS2 to 0.0f,
                System1Intent.IGNORE to 0.88f,
                System1Intent.SET_SPEED to 0.65f,
                System1Intent.SPEED_UP to 0.55f,
                System1Intent.SPEED_DOWN to 0.56f,
                System1Intent.SET_INCLINE to 0.58f,
                System1Intent.INCLINE_UP to 0.64f,
                System1Intent.INCLINE_DOWN to 0.66f,
                System1Intent.PAUSE to 0.52f,
                System1Intent.RESUME to 0.82f,
                System1Intent.STOP to 0.45f,
                System1Intent.SKIP_INTERVAL to 0.59f,
                System1Intent.PREV_INTERVAL to 0.82f,
                System1Intent.EXTEND_INTERVAL to 0.62f,
                System1Intent.STATUS_QUERY to 0.82f,
            ),
        )

        private val json = Json { ignoreUnknownKeys = true }

        /** Parses `assets/system1/system1_vocab.json` matching `#257` schema bit-for-bit. */
        fun parseJson(raw: String): System1VocabConfig {
            val root = json.parseToJsonElement(raw).jsonObject
            val vocabObj = root["vocab"]?.jsonObject ?: error("Missing vocab map in system1_vocab.json")
            val vocab = buildMap<String, Int>(vocabObj.size) {
                for ((k, v) in vocabObj) {
                    v.jsonPrimitive.intOrNull?.let { put(k, it) }
                }
            }
            val labels = root["labels"]?.jsonArray?.mapNotNull { el ->
                System1Intent.fromLabel(el.jsonPrimitive.content)
            }?.takeIf { it.size == System1Intent.ORDERED.size } ?: System1Intent.ORDERED

            val tokObj = root["tokenizer"]?.jsonObject
            val maxLen = tokObj?.get("max_len")?.jsonPrimitive?.intOrNull
                ?: root["max_len"]?.jsonPrimitive?.intOrNull
                ?: MAX_SEQ_LEN
            val padId = tokObj?.get("pad_id")?.jsonPrimitive?.intOrNull ?: vocab["<PAD>"] ?: PAD_ID
            val unkId = tokObj?.get("unk_id")?.jsonPrimitive?.intOrNull ?: vocab["<UNK>"] ?: UNK_ID

            val thresholdsObj = root["thresholds"]?.jsonObject
            val temperature = thresholdsObj?.get("temperature")?.jsonPrimitive?.floatOrNull
                ?.takeIf { it.isFinite() && it > 0f }
                ?: DEFAULT_TEMPERATURE

            val handsFree = parseModeThresholds(
                thresholdsObj?.get("hands_free_workout")?.jsonObject,
                DEFAULT_HANDS_FREE_THRESHOLDS,
            )
            val postWake = parseModeThresholds(
                thresholdsObj?.get("post_wake_word")?.jsonObject,
                DEFAULT_POST_WAKE_THRESHOLDS,
            )

            return System1VocabConfig(
                vocab = vocab,
                labels = labels,
                maxLen = maxLen,
                padId = padId,
                unkId = unkId,
                temperature = temperature,
                handsFreeThresholds = handsFree,
                postWakeThresholds = postWake,
            )
        }

        private fun parseModeThresholds(
            obj: JsonObject?,
            defaults: System1ModeThresholds,
        ): System1ModeThresholds {
            if (obj == null) return defaults
            val fallback = obj["default_fallback"]?.jsonPrimitive?.content
                ?.let { System1Intent.fromLabel(it) }
                ?: defaults.defaultFallback
            val minMargin = obj["min_margin"]?.jsonPrimitive?.floatOrNull ?: defaults.minMargin
            val safetyMinMargin = obj["safety_min_margin"]?.jsonPrimitive?.floatOrNull ?: defaults.safetyMinMargin
            val perClassObj = obj["per_class"]?.jsonObject
            val perClass = buildMap {
                putAll(defaults.perClass)
                if (perClassObj != null) {
                    for ((k, v) in perClassObj) {
                        val f = v.jsonPrimitive.floatOrNull ?: continue
                        System1Intent.fromLabel(k)?.let { put(it, f) }
                    }
                }
            }
            return System1ModeThresholds(
                defaultFallback = fallback,
                minMargin = minMargin,
                safetyMinMargin = safetyMinMargin,
                perClass = perClass,
            )
        }
    }
}

/**
 * Deterministic tokenizer matching `#248` / `#257` `system1_vocab.json["tokenizer"]` bit-for-bit:
 * 1. `lowercase(Locale.ROOT)`
 * 2. replace Unicode curly apostrophes `\u2018` / `\u2019` with ASCII `'`
 * 3. regex `[^a-z0-9'.\s]` -> `" "`
 * 4. regex `(?<![0-9])\.|\.(?![0-9])` -> `" "` (keeps decimal dots strictly between digits)
 * 5. regex `(?<![a-z])'|'(?![a-z])` -> `" "` (keeps intra-word apostrophes like `don't`, `what's`, `i'm`)
 * 6. trim & split `\s+`, drop empty tokens
 * 7. map via `vocab` (default `unk_id=1`), truncate to `maxLen` (32), right-pad `pad_id=0`.
 */
object System1Tokenizer {

    private val NON_ALLOWED_REGEX = Regex("[^a-z0-9'.\\s]")
    private val NON_DECIMAL_DOT_REGEX = Regex("(?<![0-9])\\.|\\.(?![0-9])")
    private val EDGE_APOSTROPHE_REGEX = Regex("(?<![a-z])'|'(?![a-z])")
    private val WHITESPACE_REGEX = Regex("\\s+")

    fun tokenize(text: String): List<String> {
        val step1 = text.lowercase(Locale.ROOT)
            .replace('\u2018', '\'')
            .replace('\u2019', '\'')
        val step2 = NON_ALLOWED_REGEX.replace(step1, " ")
        val step3 = NON_DECIMAL_DOT_REGEX.replace(step2, " ")
        val step4 = EDGE_APOSTROPHE_REGEX.replace(step3, " ").trim()
        if (step4.isEmpty()) return emptyList()
        return step4.split(WHITESPACE_REGEX).filter { it.isNotEmpty() }
    }

    /** Encodes [text] into a fixed-length `int64` token ID array `[config.maxLen]`. */
    fun encode(text: String, config: System1VocabConfig): LongArray {
        val out = LongArray(config.maxLen) { config.padId.toLong() }
        val tokens = tokenize(text)
        val count = minOf(tokens.size, config.maxLen)
        for (i in 0 until count) {
            out[i] = (config.vocab[tokens[i]] ?: config.unkId).toLong()
        }
        return out
    }

    /**
     * Detects explicit session-dismiss phrases ("stop listening", "never mind", "go to sleep")
     * so post-wake sessions close immediately without waking Gemini or waiting 10s for AUTO_SLEEP.
     *
     * Requires full-utterance match (after stripping optional wake/polite wrappers like "hey treddy",
     * "please", "okay") so safety commands like "never mind the incline, stop the treadmill" are
     * NEVER swallowed as a session dismissal.
     */
    fun isDismissPhrase(text: String): Boolean {
        val tokens = tokenize(text)
        if (tokens.isEmpty()) return false
        var start = 0
        var end = tokens.size
        while (start < end && tokens[start] in DISMISS_WRAPPERS) start++
        while (end > start && tokens[end - 1] in DISMISS_WRAPPERS) end--
        if (start >= end) return false
        val core = tokens.subList(start, end).joinToString(" ")
        return core in DISMISS_EXACT
    }

    private val DISMISS_WRAPPERS = setOf(
        "hey", "treddy", "tready", "ok", "okay", "please", "can", "could", "would", "just",
        "thanks", "thank", "you", "um", "uh", "actually",
    )

    private val DISMISS_EXACT = setOf(
        "stop listening",
        "stop listening to me",
        "quit listening",
        "quit listening to me",
        "stop hearing me",
        "close the mic",
        "close mic",
        "close the microphone",
        "close microphone",
        "turn off the mic",
        "turn off mic",
        "turn off the microphone",
        "turn off microphone",
        "mute the mic",
        "mute mic",
        "mute",
        "deactivate the mic",
        "deactivate mic",
        "unactivate the mic",
        "unactivate mic",
        "never mind",
        "nevermind",
        "cancel",
        "dismiss",
        "forget it",
        "nothing",
        "go to sleep",
        "sleep",
        "stand down",
        "that's all",
        "thats all",
        "we're done",
        "were done",
        "i'm done",
        "im done",
        "done listening",
        "all good",
        "i'm good",
        "im good",
        "no thanks",
    )
}
