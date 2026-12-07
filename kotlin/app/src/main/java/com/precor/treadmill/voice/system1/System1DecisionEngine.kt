package com.precor.treadmill.voice.system1

/**
 * Output from `System1Router` ONNX inference (temperature-scaled softmax probabilities).
 */
data class System1Prediction(
    val intent: System1Intent,
    val confidence: Float,
    val secondBestConfidence: Float = 0f,
    val probabilities: FloatArray = FloatArray(0),
) {
    val margin: Float get() = confidence - secondBestConfidence
}

/**
 * Final routing decision for a transcribed utterance.
 */
sealed interface System1Decision {
    /** Ignore room/TV chatter or non-command speech (fail-closed in hands-free workout mode). */
    data class Ignore(val reason: String) : System1Decision

    /** Immediately dismiss/close the active voice session ("stop listening", "never mind", or silent timeout). */
    data class DismissSession(val reason: String = "user_dismiss") : System1Decision

    /** Execute a direct treadmill action locally in < 250 ms without opening Gemini. */
    data class ExecuteLocal(
        val intent: System1Intent,
        val slot: System1ParsedSlot,
        val confidence: Float,
    ) : System1Decision

    /** Answer a live status query locally from TreadmillStatus/ProgramState without opening Gemini. */
    data class SpeakStatus(val confidence: Float) : System1Decision

    /** Refuse an out-of-range value locally with a brief spoken safety notice. */
    data class RefuseUnsafe(val reason: String) : System1Decision

    /** Escalate seamlessly to System 2 (Gemini Live) draining the full buffered PCM utterance. */
    data class EscalateToSystem2(val reason: String) : System1Decision
}

/**
 * Asymmetric decision policy implementing Treddy's two operating modes aligned 1:1 with
 * `system1_vocab.json["thresholds"]` (`#257`):
 *
 * - **`HANDS_FREE_WORKOUT` (`context.postWakeWord == false`):**
 *   Active ONLY while the belt/workout is running. Applies `per_class[c1]` AND top-2
 *   margin (`safety_min_margin` for `STOP`/`PAUSE`, `min_margin` for others); anything
 *   failing threshold/margin or missing a required slot fails closed to [System1Decision.Ignore].
 *
 * - **`POST_WAKE_WORD` (`context.postWakeWord == true`):**
 *   Triggered after `"Hey Treddy"`. Dismiss phrases close immediately; high-confidence
 *   direct commands with valid slots execute locally without opening Gemini; anything
 *   failing threshold/margin, missing a slot, or labeled `ESCALATE_SYS2` fails open to
 *   System 2 (`gemini-4-live`) with the full buffered PCM utterance.
 */
object System1DecisionEngine {

    /**
     * Defense-in-depth guard against negated treadmill commands (e.g. "don't stop the treadmill",
     * "do not speed up", "never pause") so belt actuation never fires on negated speech even if
     * a model output has high confidence.
     */
    private val NEGATED_COMMAND_REGEX = Regex(
        """\b(?:don'?t|do\s+not|never)\s+(?:please\s+)?(?:emergency\s+)?(?:stop|halt|kill|pause|hold|freeze|resume|restart|continue|start|speed|go|run|walk|slow|raise|lower|increase|decrease|bump|drop|change|set|adjust|turn|make|put|bring|take|push|pull|keep|hit|press|touch|skip|extend|shorten|cut|add)\b""",
        RegexOption.IGNORE_CASE,
    )

    /**
     * Defense-in-depth guard against advice/self-questions and WH-interrogatives
     * ("do I need to go faster", "should I slow down", "is this incline too steep",
     * "where is the emergency stop?") so conversational/informational questions NEVER actuate
     * the belt locally (applied only on motion/actuation intents after STATUS_QUERY, so
     * read-only status queries like "what's my speed" or "is my current speed four" still succeed).
     */
    private val ADVICE_QUESTION_REGEX = Regex(
        """^\s*(?:(?:hey\s+treddy|treddy|ok|okay|um|uh|so)\s+)*(?:do\s+i\s+(?:need|have|want)|should\s+i|could\s+i|would\s+i|am\s+i|is\s+(?:this|the|my)|do\s+you\s+think|where|what|when|why|how|which|who)\b""",
        RegexOption.IGNORE_CASE,
    )

    /**
     * Safety override: explicit emergency stop phrasings ("please stop this is an emergency",
     * "please stop this is an emergency the button is broken", "emergency stop right now",
     * "stop it's an emergency") always trigger immediate STOP when not negated and not an
     * informational/interrogative question ("Where is the emergency stop button?",
     * "Should I use the emergency stop?").
     */
    private val EMERGENCY_STOP_REGEX = Regex(
        """\bemergency\s+stop\b|\bstop\b.*\bemergency\b|\bemergency\b.*\bstop\b""",
        RegexOption.IGNORE_CASE,
    )

    private val EMERGENCY_QUESTION_OR_NOUN_REGEX = Regex(
        """(?:^\s*(?:where|what|when|why|how|which|who|should\s+i|do\s+i|could\s+i|would\s+i|is\s+(?:there|this|that|the)|are\s+there|does)\b|\bemergency\s+stop\s+(?:button|switch|cord|key|clip|magnet|feature)\b)""",
        RegexOption.IGNORE_CASE,
    )

    internal fun isNegatedCommand(transcript: String): Boolean {
        val normalized = transcript
            .replace('\u2018', '\'')
            .replace('\u2019', '\'')
        return NEGATED_COMMAND_REGEX.containsMatchIn(normalized)
    }

    internal fun isAdviceQuestion(transcript: String): Boolean =
        ADVICE_QUESTION_REGEX.containsMatchIn(transcript)

    internal fun isEmergencyQuestionOrNoun(transcript: String): Boolean =
        EMERGENCY_QUESTION_OR_NOUN_REGEX.containsMatchIn(transcript)

    internal fun isEmergencyStopPhrase(transcript: String): Boolean =
        !isNegatedCommand(transcript) &&
            !isEmergencyQuestionOrNoun(transcript) &&
            EMERGENCY_STOP_REGEX.containsMatchIn(transcript)

    fun decide(
        transcript: String,
        prediction: System1Prediction?,
        context: System1Context,
        handsFreeThresholds: System1ModeThresholds = System1VocabConfig.DEFAULT_HANDS_FREE_THRESHOLDS,
        postWakeThresholds: System1ModeThresholds = System1VocabConfig.DEFAULT_POST_WAKE_THRESHOLDS,
    ): System1Decision {
        val trimmed = transcript.trim()

        // 1. Explicit dismiss phrases always close a post-wake session cleanly (zero Gemini cost / 0s wait).
        if (context.postWakeWord && System1Tokenizer.isDismissPhrase(trimmed)) {
            return System1Decision.DismissSession("user_dismiss")
        }

        // 1b. Defense-in-depth: never directly actuate the belt on explicitly negated phrasing.
        if (isNegatedCommand(trimmed)) {
            return if (context.postWakeWord) {
                System1Decision.EscalateToSystem2("negated_command")
            } else {
                System1Decision.Ignore("negated_command")
            }
        }

        // 1c. Safety override: explicit emergency-stop phrasing executes STOP immediately when active.
        if ((context.postWakeWord || context.isWorkoutActive) && isEmergencyStopPhrase(trimmed)) {
            return System1Decision.ExecuteLocal(
                intent = System1Intent.STOP,
                slot = System1ParsedSlot.None,
                confidence = prediction?.confidence?.takeIf { it.isFinite() } ?: 1.0f,
            )
        }

        // 1d. Empty STT transcript: distinguish cleanly from router unavailability (post-wake
        //     still fails open via PCM replay; hands-free fails closed).
        if (trimmed.isEmpty()) {
            return if (context.postWakeWord) {
                System1Decision.EscalateToSystem2("empty_transcript")
            } else {
                System1Decision.Ignore("empty_transcript")
            }
        }

        // 2. If System 1 ONNX router isn't available yet:
        //    - Post-wake: fail-open straight to System 2.
        //    - Hands-free workout: fail-closed (never actuate without calibrated router).
        if (prediction == null) {
            return if (context.postWakeWord) {
                System1Decision.EscalateToSystem2("system1_unavailable")
            } else {
                System1Decision.Ignore("system1_unavailable_hands_free")
            }
        }

        // 3. Guard against running hands-free mode when workout is NOT active.
        if (!context.postWakeWord && !context.isWorkoutActive) {
            return System1Decision.Ignore("workout_inactive")
        }

        val thresholds = if (context.postWakeWord) postWakeThresholds else handsFreeThresholds
        val conf = prediction.confidence
        val margin = prediction.margin

        if (!conf.isFinite() || !margin.isFinite()) {
            return if (context.postWakeWord) {
                System1Decision.EscalateToSystem2("non_finite_confidence")
            } else {
                System1Decision.Ignore("non_finite_confidence")
            }
        }

        // Exact #257 calibrated routing rule:
        // Accept c1 if c1 == default_fallback OR (p1 >= per_class[c1] AND p1 - p2 >= req_margin),
        // else route to default_fallback (IGNORE in hands-free, ESCALATE_SYS2 in post-wake).
        val topIntent = prediction.intent
        val acceptedIntent = if (
            topIntent == thresholds.defaultFallback ||
            (conf >= thresholds.thresholdFor(topIntent) && margin >= thresholds.marginFor(topIntent))
        ) {
            topIntent
        } else {
            thresholds.defaultFallback
        }

        if (!context.postWakeWord && acceptedIntent == System1Intent.RESUME) {
            return System1Decision.Ignore("resume_requires_wake_word")
        }

        return when (acceptedIntent) {
            System1Intent.IGNORE -> {
                if (context.postWakeWord && trimmed.isNotEmpty() && topIntent != System1Intent.IGNORE) {
                    System1Decision.EscalateToSystem2("post_wake_fallback")
                } else {
                    System1Decision.Ignore("classified_ignore")
                }
            }

            System1Intent.ESCALATE_SYS2 -> {
                System1Decision.EscalateToSystem2(
                    if (topIntent == System1Intent.ESCALATE_SYS2) "classified_escalate" else "fallback_escalate_${topIntent.name}",
                )
            }

            System1Intent.STATUS_QUERY -> {
                System1Decision.SpeakStatus(conf)
            }

            else -> {
                // Defense-in-depth: advice/self-questions must never actuate the belt locally,
                // while read-only STATUS_QUERY above (e.g. "is my current speed four") still succeeds.
                if (isAdviceQuestion(trimmed)) {
                    return if (context.postWakeWord) {
                        System1Decision.EscalateToSystem2("advice_question")
                    } else {
                        System1Decision.Ignore("advice_question")
                    }
                }
                when (val slotRes = System1SlotParser.parse(acceptedIntent, trimmed)) {
                    is System1SlotResult.Valid -> {
                        System1Decision.ExecuteLocal(intent = acceptedIntent, slot = slotRes.slot, confidence = conf)
                    }
                    System1SlotResult.MissingRequiredSlot -> {
                        if (context.postWakeWord) {
                            System1Decision.EscalateToSystem2("missing_slot_${acceptedIntent.name}")
                        } else {
                            System1Decision.Ignore("missing_slot_hands_free_${acceptedIntent.name}")
                        }
                    }
                    is System1SlotResult.OutOfSafeRange -> {
                        // Safety refusal: never escalate an explicitly unsafe numeric value (e.g. "speed 25")
                        System1Decision.RefuseUnsafe(slotRes.reason)
                    }
                }
            }
        }
    }
}
