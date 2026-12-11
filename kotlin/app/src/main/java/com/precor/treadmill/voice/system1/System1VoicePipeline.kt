package com.precor.treadmill.voice.system1

import android.content.res.AssetManager
import android.os.SystemClock
import android.util.Log
import com.precor.treadmill.voice.PreRollAudioBuffer
import com.precor.treadmill.voice.VoiceAudioFilter
import com.precor.treadmill.data.remote.StopFence
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import java.util.Locale
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

data class System1PipelineResult(
    val decision: System1Decision,
    val transcript: String,
    val postWakeWord: Boolean,
    val utterancePcmChunks: List<ByteArray>,
    val stopGeneration: Long = 0L,
    val endedAtMs: Long = 0L,
    val vadEndMs: Long = 0L,
    val truncatedByMaxLength: Boolean = false,
    val recoveredByOneShot: Boolean = false,
    val midUtteranceEscalation: Boolean = false,
)

/**
 * Pure-Kotlin state machine driving VAD -> STT -> System 1 Router on a single worker thread.
 *
 * Extracted as a testable engine so every operating mode (hands-free workout fail-closed,
 * post-wake fast path + full-utterance System 2 escalation, dismiss phrases, and local TTS
 * echo suppression) can be verified deterministically on the JVM without native JNI.
 */
internal class System1UtteranceEngine(
    private val vadProcess: (ByteArray, Int) -> List<VadEvent>,
    private val vadReset: () -> Unit,
    private val stt: StreamingSttEngine,
    private val router: System1IntentClassifier?,
    private val postWakeNoSpeechTimeoutMs: Long = POST_WAKE_NO_SPEECH_TIMEOUT_MS,
    private val postWakeEarconBlankMs: Long = POST_WAKE_EARCON_BLANK_MS,
    private val stopGenerationProvider: () -> Long = { 0L },
    private val onImmediateStopDetected: () -> Unit = {},
    private val vadProcessWithMode: ((ByteArray, Int, Boolean) -> List<VadEvent>)? = null,
    private val onPrewarmSystem2: () -> Unit = {},
    private val isOneShotCancelled: () -> Boolean = { false },
    private val vadSilentFramesProvider: () -> Int = { 0 },
    private val quickControlSpotter: QuickControlSpotter? = null,
    private val eotClassifier: System1CompletenessClassifier? = null,
) {
    companion object {
        /**
         * Comfortable 5.0 s post-wake breathing/thinking window while the local LISTENING orb
         * is lit waiting for Silero VAD speech onset. On timeout with zero speech, dismisses back
         * to IDLE instead of escalating silence to Gemini Live.
         */
        const val POST_WAKE_NO_SPEECH_TIMEOUT_MS = 5_000L
        /**
         * Blanks Silero VAD for 260 ms right after wake ack earcon (covers 128 ms AudioCapture
         * chunk-end timestamp + 70 ms tone at volume 85 + speaker reverb tail) while still
         * buffering PCM into utterancePcm for System 2 escalation.
         */
        const val POST_WAKE_EARCON_BLANK_MS = 260L
        /** Speech elapsed threshold (ms) after which non-direct post-wake speech prewarms System 2. */
        const val PREWARM_SPEECH_DURATION_MS = 1_200L
        /** Moving-belt blank-STT post-wake speech threshold (ms) to prewarm System 2 early. */
        const val MOVING_BELT_BLANK_PREWARM_MS = 380L
        /** Quiet-room blank-STT post-wake speech threshold (ms) to prewarm System 2 early. */
        const val QUIET_BLANK_PREWARM_MS = 900L
        /** Universal dual-track prewarm onset (ms of active post-wake speech). */
        const val DUAL_TRACK_PREWARM_SPEECH_MS = 256L
        /** Minimum active post-wake speech elapsed (ms) before token-count mid-utterance promotion. */
        const val DUAL_TRACK_TOKEN_PROMOTE_MIN_MS = 900L
        /** Elapsed speech (ms) to promote non-direct or blank-STT post-wake speech mid-utterance. */
        const val DUAL_TRACK_SPEECH_PROMOTE_MS = 1_250L
        /** Elapsed speech (ms) to promote direct-prefix post-wake speech mid-utterance. */
        const val DUAL_TRACK_DIRECT_PREFIX_PROMOTE_MS = 1_550L
        /** Partial token threshold (at >= 900 ms) to promote non-direct post-wake speech mid-utterance. */
        const val DUAL_TRACK_PROMOTE_TOKENS = 5
        /** Partial token threshold (at >= 900 ms) to promote direct-prefix post-wake speech mid-utterance. */
        const val DUAL_TRACK_DIRECT_PROMOTE_TOKENS = 7
        /** Trailing-silence guard (3 x 32 ms = 96 ms): let SPEECH_END finish System 1 in <= 224 ms. */
        const val DUAL_TRACK_TRAILING_SILENCE_GUARD_FRAMES = 3
        /** Minimum speech duration (ms) before a direct-audio quick-control spotter prediction can fire. */
        const val QUICK_CONTROL_MIN_SPEECH_MS = 160L
        /** Max staleness (ms) of the latest quick-control spotter prediction before it expires. */
        const val QUICK_SPOTTER_MAX_AGE_MS = 240L
        /** Confidence floor above which two disagreeing quick-control labels mark an utterance ambiguous. */
        const val QUICK_SPOTTER_CONFLICT_MIN_CONFIDENCE = 0.50f
        /** 4 x 128 ms = 512 ms pre-roll so Zipformer-20M never clips opening syllables. */
        internal const val ONSET_PAD_CHUNKS = 4
        private const val MAX_UTTERANCE_CHUNKS = PreRollAudioBuffer.DEFAULT_MAX_CHUNKS

        private val QUICK_CONTROL_VETO_TOKENS = setOf(
            "dont", "don't", "not", "never",
            "listening", "talking", "music", "song", "movie", "video",
            "podcast", "podcasts", "tv", "television", "netflix", "youtube",
            "spotify", "radio", "audiobook", "show", "episode", "game", "chapter",
        )

        private val QUICK_CONTROL_VETO_FIRST_TOKENS = setOf(
            "do", "should", "could", "would", "what", "where", "why", "how",
            "is", "are",
        )

        private val QUICK_CONTROL_VETO_LEAD_PREFIXES = setOf(
            "hey", "treddy", "tready", "ok", "okay", "um", "uh", "so",
        )

        internal val DANGLING_TAIL_TOKENS = setOf(
            "to", "at", "by", "for", "with", "and", "or", "then", "point", "dot",
            "a", "an", "the", "of", "from", "minus", "plus", "please", "can", "could", "would",
        )

        /**
         * Partial-STT safety veto for direct-audio quick controls: rejects negated commands,
         * advice/interrogative questions, dismiss/media chatter, or explicit numeric targets
         * (e.g. `"speed up by two"` must wait for slot extraction instead of applying `+0.5`).
         */
        internal fun isQuickControlVetoedByPartial(partial: String): Boolean {
            if (partial.isBlank()) return false
            if (System1DecisionEngine.isNegatedCommand(partial) ||
                System1DecisionEngine.isAdviceQuestion(partial) ||
                System1DecisionEngine.isEmergencyQuestionOrNoun(partial) ||
                System1Tokenizer.isDismissPhrase(partial)
            ) {
                return true
            }
            val tokens = System1Tokenizer.tokenize(partial)
            if (tokens.any { it in QUICK_CONTROL_VETO_TOKENS }) return true
            var start = 0
            while (start < tokens.size && tokens[start] in QUICK_CONTROL_VETO_LEAD_PREFIXES) {
                start++
            }
            val first = tokens.getOrNull(start)
            val second = tokens.getOrNull(start + 1)
            if (first in QUICK_CONTROL_VETO_FIRST_TOKENS) return true
            if ((first == "can" || first == "may") && second == "i") return true
            val slotTokens = System1SlotParser.normalizeSttHomophones(
                System1Tokenizer.tokenize(System1SlotParser.preprocessForSlots(partial)),
            )
            if (System1SlotParser.extractNumber(slotTokens) != null) return true
            return false
        }

        /** Direct treadmill controls eligible for fast local execution while Gemini Live is LISTENING. */
        private val LIVE_FAST_CONTROL_INTENTS = setOf(
            System1Intent.SPEED_UP,
            System1Intent.SPEED_DOWN,
            System1Intent.SET_SPEED,
            System1Intent.INCLINE_UP,
            System1Intent.INCLINE_DOWN,
            System1Intent.SET_INCLINE,
            System1Intent.RESUME,
            System1Intent.SKIP_INTERVAL,
            System1Intent.PREV_INTERVAL,
        )

        /**
         * First-word prefixes that can still be direct System 1 treadmill commands (speed/incline/
         * stop/pause/resume/skip/extend/status/dismiss). Non-matching >= 2-word post-wake partials
         * immediately trigger speculative Gemini Live WS pre-connect while the user finishes speaking.
         */
        private val DIRECT_COMMAND_FIRST_WORDS = setOf(
            "stop", "halt", "emergency", "kill", "pause", "hold", "freeze", "resume", "continue",
            "unpause", "skip", "next", "previous", "prev", "back", "faster", "slower", "quicker",
            "speed", "pace", "mph", "incline", "grade", "elevation", "steeper", "flatter", "flat",
            "level", "extend", "add", "shorten", "status", "how", "what", "never", "cancel",
            "dismiss", "nevermind", "go", "set", "bump", "turn", "raise", "lower", "increase",
            "decrease", "drop", "cut", "up", "down", "more", "less", "walk", "jog", "run",
            "sprint", "take", "bring", "put", "kick", "dial", "slow", "pick", "step",
        )

        /** Clipped 1-2 character leading fragments that indicate STT missed the opening syllable. */
        private val CLIPPED_LEADING_FRAGMENTS = setOf(
            "ve", "ll", "er", "al", "re", "nt", "st", "ng", "ed", "ly", "es",
        )

        /**
         * Ambiguous odd `-teen` durations (`13`, `14`, `16`, `17`, `18`, `19` or
         * `thirteen`/`fourteen`/`sixteen`/`seventeen`/`eighteen`/`nineteen` before
         * `minute`/`minutes`/`min`/`mins`) that local STT frequently mishears from
         * `30`/`40`/`60`/`70`/`80`/`90`. Excludes `15`/`fifteen` (common real workout length).
         */
        private val AMBIGUOUS_ODD_TEEN_DURATION_REGEX = Regex(
            "\\b(?:1[346789]|thirteen|fourteen|sixteen|seventeen|eighteen|nineteen)\\s*-?\\s*(?:minutes?|mins?)\\b",
            RegexOption.IGNORE_CASE,
        )

        internal fun hasAmbiguousOddTeenDuration(transcript: String): Boolean =
            AMBIGUOUS_ODD_TEEN_DURATION_REGEX.containsMatchIn(transcript)

        /**
         * Returns true if [partial] could still be the opening of a direct System 1 command
         * (e.g. "speed 5", "make it faster", "incline 4", "how fast am I going").
         */
        internal fun isDirectSystem1Prefix(partial: String): Boolean {
            val tokens = System1Tokenizer.tokenize(partial)
            if (tokens.isEmpty()) return true
            val first = tokens[0]
            if (first in DIRECT_COMMAND_FIRST_WORDS) return true
            if (first == "make" && tokens.getOrNull(1) == "it") return true
            return false
        }

        /**
         * Decides whether to emit a lightweight speculative `PrewarmSystem2` WS connect signal
         * while the user is still speaking during a post-wake capture window.
         *
         * Option C (Dual-Track Race): prewarms immediately on clear non-direct >= 2-word partials
         * (`"how am"`, `"build me"`, etc.) and universally once active post-wake speech reaches
         * [DUAL_TRACK_PREWARM_SPEECH_MS] (256 ms), never prewarming in hands-free mode.
         */
        internal fun shouldTriggerPrewarm(
            partial: String,
            speechElapsedMs: Long,
            postWakeWord: Boolean,
            beltMoving: Boolean = false,
        ): Boolean {
            if (!postWakeWord) return false
            val tokens = System1Tokenizer.tokenize(partial)
            if (tokens.size >= 2 && ((tokens[0] == "how" && tokens[1] == "am") || !isDirectSystem1Prefix(partial))) {
                return true
            }
            return speechElapsedMs >= DUAL_TRACK_PREWARM_SPEECH_MS
        }

        /**
         * Decides whether an ongoing post-wake utterance has crossed the atomic System 1 local-command
         * envelope and should promote the sandboxed live-streaming System 2 socket mid-utterance.
         */
        internal fun shouldPromoteDualTrackMidUtterance(
            partial: String,
            speechElapsedMs: Long,
            postWakeWord: Boolean,
            vadSilentFrames: Int = 0,
        ): Boolean {
            if (!postWakeWord) return false
            if (vadSilentFrames >= DUAL_TRACK_TRAILING_SILENCE_GUARD_FRAMES) return false
            if (partial.isNotBlank() && (
                System1Tokenizer.isDismissPhrase(partial) ||
                    System1DecisionEngine.isEmergencyStopPhrase(partial) ||
                    isFastPathStopPartial(partial, postWakeWord = true, workoutActive = true)
                )
            ) {
                return false
            }
            val tokens = System1Tokenizer.tokenize(partial)
            if (tokens.isEmpty()) {
                return speechElapsedMs >= DUAL_TRACK_SPEECH_PROMOTE_MS
            }
            // Strip optional polite modal lead-in ("please", "can you", "could you", "would you")
            // before checking isDirectSystem1Prefix (treating "how am" as non-direct).
            var start = 0
            while (start < tokens.size) {
                when {
                    tokens[start] == "please" -> start += 1
                    start + 1 < tokens.size && tokens[start + 1] == "you" &&
                        (tokens[start] == "can" || tokens[start] == "could" || tokens[start] == "would") -> start += 2
                    else -> break
                }
            }
            val stripped = if (start < tokens.size) tokens.subList(start, tokens.size) else emptyList()
            val isHowAm = stripped.size >= 2 && stripped[0] == "how" && stripped[1] == "am"
            val directLike = stripped.isNotEmpty() && !isHowAm && isDirectSystem1Prefix(stripped.joinToString(" "))
            return if (directLike) {
                (speechElapsedMs >= DUAL_TRACK_TOKEN_PROMOTE_MIN_MS && stripped.size >= DUAL_TRACK_DIRECT_PROMOTE_TOKENS) ||
                    speechElapsedMs >= DUAL_TRACK_DIRECT_PREFIX_PROMOTE_MS
            } else {
                (speechElapsedMs >= DUAL_TRACK_TOKEN_PROMOTE_MIN_MS && stripped.size >= DUAL_TRACK_PROMOTE_TOKENS) ||
                    speechElapsedMs >= DUAL_TRACK_SPEECH_PROMOTE_MS
            }
        }

        /**
         * Returns true when an escalated System 1 transcript is clean and complete enough to send
         * directly over `realtimeInput.text` (~650-800 ms faster than PCM replay + server VAD).
         * Falls back to buffered PCM replay on timeout, STT errors, max-utterance hard cutoffs,
         * mid-utterance dual-track promotions, very short utterances, clipped leading fragments,
         * or ambiguous odd `-teen` durations.
         */
        internal fun shouldUseFastTextEscalation(
            transcript: String,
            reason: String,
            truncated: Boolean = false,
            midUtterance: Boolean = false,
        ): Boolean {
            if (truncated || midUtterance || reason == "dual_track_race") return false
            if (reason == "post_wake_silence_timeout" || reason == "sys1_error" || reason == "empty_transcript") return false
            val trimmed = transcript.trim()
            if (trimmed.length < 6) return false
            val tokens = System1Tokenizer.tokenize(trimmed)
            if (tokens.size < 2) return false
            val first = tokens[0]
            if (first.length == 1 && first != "i" && first != "a") return false
            if (first in CLIPPED_LEADING_FRAGMENTS) return false
            if (hasAmbiguousOddTeenDuration(trimmed)) return false
            return true
        }

        /**
         * Unmistakable multi-word/command phrases that can trigger immediate mid-speech STOP
         * (< 150 ms) without waiting for Silero VAD's 576 ms trailing-silence endpoint.
         *
         * Bare "stop" / "please stop" / "stop it" are intentionally EXCLUDED so sentences like
         * "stop listening", "stop talking", "stop the music", or "stop by the store" finish
         * naturally and pass through the calibrated System 1 chatter guard.
         */
        private val FAST_STOP_LEAD_PREFIX_TOKENS = setOf(
            "hey", "hay", "he",
            "treddy", "tready", "tread", "traddy", "treaty", "tretty",
            "teddy", "ready", "reddy", "ddy", "dy",
            "please", "ok", "okay",
        )

        private val UNMISTAKABLE_FAST_STOP_SUBSEQUENCES = listOf(
            listOf("emergency", "stop"),
            listOf("stop", "the", "treadmill"),
            listOf("stop", "treadmill"),
            listOf("stop", "the", "belt"),
            listOf("kill", "the", "belt"),
        )

        private fun containsContiguousSubsequence(tokens: List<String>, sub: List<String>): Boolean {
            if (sub.size > tokens.size) return false
            for (i in 0..(tokens.size - sub.size)) {
                var match = true
                for (j in sub.indices) {
                    if (tokens[i + j] != sub[j]) {
                        match = false
                        break
                    }
                }
                if (match) return true
            }
            return false
        }

        internal fun isExplicitEmergencyStopPartial(partial: String): Boolean {
            if (partial.isBlank() ||
                System1DecisionEngine.isNegatedCommand(partial) ||
                System1DecisionEngine.isAdviceQuestion(partial) ||
                System1DecisionEngine.isEmergencyQuestionOrNoun(partial)
            ) {
                return false
            }
            val tokens = System1Tokenizer.tokenize(partial)
            return containsContiguousSubsequence(tokens, listOf("emergency", "stop"))
        }

        /**
         * Detects an unmistakable streaming-partial STOP command so emergency belt stop (and
         * post-wake `"Hey Treddy, stop"` while moving) executes immediately without waiting for
         * VAD trailing silence, while keeping idle `"Hey Treddy, stop listening"`, questions, and
         * negated phrases safe.
         */
        internal fun isFastPathStopPartial(
            partial: String,
            postWakeWord: Boolean = false,
            workoutActive: Boolean = false,
        ): Boolean {
            if (partial.isBlank() ||
                System1DecisionEngine.isNegatedCommand(partial) ||
                System1DecisionEngine.isAdviceQuestion(partial) ||
                System1DecisionEngine.isEmergencyQuestionOrNoun(partial)
            ) {
                return false
            }
            val tokens = System1Tokenizer.tokenize(partial)
            if (tokens.isEmpty()) return false
            if (UNMISTAKABLE_FAST_STOP_SUBSEQUENCES.any { containsContiguousSubsequence(tokens, it) }) {
                return true
            }
            var start = 0
            while (start < tokens.size && tokens[start] in FAST_STOP_LEAD_PREFIX_TOKENS) {
                start++
            }
            val trimmed = if (start < tokens.size) tokens.subList(start, tokens.size) else emptyList()
            if (trimmed == listOf("halt")) {
                return true
            }
            if (postWakeWord && workoutActive && trimmed.isNotEmpty()) {
                var end = trimmed.size
                if (end >= 2 && trimmed[end - 2] == "right" && trimmed[end - 1] == "now") {
                    end -= 2
                } else if (trimmed[end - 1] == "now") {
                    end -= 1
                }
                if (trimmed.subList(0, end) == listOf("stop")) {
                    return true
                }
            }
            return false
        }
    }

    private val onsetPad = PreRollAudioBuffer(maxChunks = ONSET_PAD_CHUNKS)
    private val rawOnsetPad = PreRollAudioBuffer(maxChunks = ONSET_PAD_CHUNKS)
    private val utterancePcm = PreRollAudioBuffer(maxChunks = MAX_UTTERANCE_CHUNKS)
    private var capturingSpeech = false
    private var speechStartedMs = 0L
    private var prewarmEmitted = false
    private var postWakeActive = false
    private var postWakeStartedMs = 0L
    private var postWakeEarconBlankUntilMs = 0L
    private var earconWindowSttPrimed = false
    private var utteranceStopGeneration = 0L
    private var latestQuickSpotterPred: QuickControlPrediction? = null
    private var latestQuickSpotterMs = 0L
    private var seenSignificantSpotterLabel: QuickControlLabel? = null
    private var quickSpotterAmbiguous = false

    val isPostWakeActive: Boolean get() = postWakeActive
    val isCapturingSpeech: Boolean get() = capturingSpeech
    val postWakeDeadlineMs: Long get() = postWakeStartedMs + postWakeNoSpeechTimeoutMs

    fun reset() {
        vadReset()
        stt.reset()
        quickControlSpotter?.reset()
        onsetPad.clear()
        rawOnsetPad.clear()
        utterancePcm.clear()
        capturingSpeech = false
        speechStartedMs = 0L
        prewarmEmitted = false
        postWakeActive = false
        postWakeStartedMs = 0L
        postWakeEarconBlankUntilMs = 0L
        earconWindowSttPrimed = false
        utteranceStopGeneration = 0L
        latestQuickSpotterPred = null
        latestQuickSpotterMs = 0L
        seenSignificantSpotterLabel = null
        quickSpotterAmbiguous = false
    }

    private fun recordQuickSpotterPredictions(preds: List<QuickControlPrediction>, nowMs: Long) {
        if (quickSpotterAmbiguous) return
        for (pred in preds) {
            if (pred.label == QuickControlLabel.NONE) continue
            if (!pred.confidence.isFinite() || !pred.secondBestConfidence.isFinite()) continue
            val incomingSignificant = pred.confidence >= QUICK_SPOTTER_CONFLICT_MIN_CONFIDENCE
            if (incomingSignificant) {
                val seen = seenSignificantSpotterLabel
                if (seen == null) {
                    seenSignificantSpotterLabel = pred.label
                } else if (seen != pred.label) {
                    // Two meaningfully confident disagreeing labels in the same utterance -> abstain
                    // even if an earlier prediction expired or was overwritten by a lower-conf frame.
                    quickSpotterAmbiguous = true
                    latestQuickSpotterPred = null
                    latestQuickSpotterMs = 0L
                    return
                }
            }
            val existing = latestQuickSpotterPred
            if (existing != null && existing.label != pred.label) {
                if (incomingSignificant) {
                    latestQuickSpotterPred = pred
                    latestQuickSpotterMs = nowMs
                }
                continue
            }
            val isStale = existing == null || (nowMs - latestQuickSpotterMs > QUICK_SPOTTER_MAX_AGE_MS)
            if (isStale || pred.confidence >= existing.confidence) {
                latestQuickSpotterPred = pred
                latestQuickSpotterMs = nowMs
            }
        }
    }

    /**
     * Begins a post-wake local evaluation window, seeding the utterance audio buffer with
     * trailing same-breath pre-roll chunks so System 2 escalation preserves the full command
     * and priming streaming STT so same-breath `"Hey Treddy, stop"` / `"emergency stop"`
     * commands execute immediately during the earcon blank window.
     */
    fun beginPostWakeCapture(
        nowMs: Long,
        preRollChunks: List<ByteArray>,
        rawPreRollChunks: List<ByteArray> = preRollChunks,
    ) {
        reset()
        postWakeActive = true
        postWakeStartedMs = nowMs
        postWakeEarconBlankUntilMs = nowMs + postWakeEarconBlankMs
        utteranceStopGeneration = stopGenerationProvider()
        stt.beginUtterance()
        for (chunk in preRollChunks) {
            onsetPad.push(chunk, chunk.size, nowMs)
            utterancePcm.push(chunk, chunk.size, nowMs)
            stt.acceptPcm16(chunk, chunk.size)
        }
        for (rawChunk in rawPreRollChunks) {
            rawOnsetPad.push(rawChunk, rawChunk.size, nowMs)
        }
        earconWindowSttPrimed = true
    }

    /** Checks post-wake no-speech timeout even if no new PCM chunks have arrived. */
    fun checkPostWakeTimeout(nowMs: Long): System1PipelineResult? {
        if (!postWakeActive || capturingSpeech) return null
        if (nowMs - postWakeStartedMs < postWakeNoSpeechTimeoutMs) return null
        val stopGen = utteranceStopGeneration
        reset()
        // Zero speech onset during the 3.5 s post-wake window -> dismiss cleanly back to IDLE
        // without opening Gemini Live (eliminates unsolicited 40 s sessions after silent false wakes).
        return System1PipelineResult(
            decision = System1Decision.DismissSession("post_wake_silence_timeout"),
            transcript = "",
            postWakeWord = true,
            utterancePcmChunks = emptyList(),
            stopGeneration = stopGen,
            endedAtMs = nowMs,
        )
    }

    /**
     * Processes one raw 16 kHz mono PCM16 chunk and returns a [System1PipelineResult]
     * whenever an utterance endpoints (or post-wake silence timeout escalates to System 2,
     * or streaming-partial STOP fires immediately in < 150 ms).
     */
    fun onPcmChunk(
        pcmBytes: ByteArray,
        length: Int,
        nowMs: Long,
        workoutActive: Boolean,
        programPaused: Boolean,
        hadRecentTreddyTurn: Boolean,
        handsFreeEnabled: Boolean,
        activeLiveListening: Boolean = false,
        beltMoving: Boolean = false,
        rawPcmBytes: ByteArray = pcmBytes,
        rawLength: Int = length,
    ): System1PipelineResult? {
        val inPostWake = postWakeActive
        val hasFastControlDetector = (router?.isAvailable == true) || (quickControlSpotter?.isAvailable == true)
        val liveFastActive = !inPostWake && activeLiveListening && hasFastControlDetector
        val handsFreeActive = !inPostWake && !liveFastActive && handsFreeEnabled && workoutActive && hasFastControlDetector
        val emergencyStopOnly = !inPostWake && !liveFastActive && !handsFreeActive && beltMoving
        if (!inPostWake && !liveFastActive && !handsFreeActive && !emergencyStopOnly) {
            if (capturingSpeech) reset()
            return null
        }

        val chunkCopy = pcmBytes.copyOf(minOf(length, pcmBytes.size))
        val rawChunkCopy = if (rawPcmBytes === pcmBytes && rawLength == length) {
            chunkCopy
        } else {
            rawPcmBytes.copyOf(minOf(rawLength, rawPcmBytes.size))
        }
        if (inPostWake) {
            utterancePcm.push(chunkCopy, chunkCopy.size, nowMs)
            // Blank Silero VAD during the 260 ms wake ack earcon + speaker tail so the earcon
            // cannot falsely trigger VAD speech onset, while still buffering PCM and monitoring
            // streaming STT for same-breath "Hey Treddy, stop" / "emergency stop" partials.
            if (!capturingSpeech && nowMs < postWakeEarconBlankUntilMs) {
                onsetPad.push(chunkCopy, chunkCopy.size, nowMs)
                rawOnsetPad.push(rawChunkCopy, rawChunkCopy.size, nowMs)
                if (earconWindowSttPrimed) {
                    val earconPartial = stt.acceptPcm16(chunkCopy, chunkCopy.size)
                    if (isFastPathStopPartial(earconPartial, postWakeWord = true, workoutActive = workoutActive)) {
                        val transcript = stt.finishUtterance().trim().ifEmpty { earconPartial.trim() }
                        val buffered = utterancePcm.drainAll()
                        val stopGen = utteranceStopGeneration
                        onImmediateStopDetected()
                        reset()
                        return System1PipelineResult(
                            decision = System1Decision.ExecuteLocal(
                                intent = System1Intent.STOP,
                                slot = System1ParsedSlot.None,
                                confidence = 1.0f,
                            ),
                            transcript = transcript,
                            postWakeWord = true,
                            utterancePcmChunks = buffered,
                            stopGeneration = stopGen,
                            endedAtMs = nowMs,
                            vadEndMs = 0L,
                        )
                    }
                }
                return null
            }
            if (earconWindowSttPrimed && !capturingSpeech && nowMs >= postWakeEarconBlankUntilMs) {
                earconWindowSttPrimed = false
                val drained = runCatching { stt.finishUtterance().trim() }.getOrDefault("")
                if (isFastPathStopPartial(drained, postWakeWord = true, workoutActive = workoutActive)) {
                    val buffered = utterancePcm.drainAll()
                    val stopGen = utteranceStopGeneration
                    onImmediateStopDetected()
                    reset()
                    return System1PipelineResult(
                        decision = System1Decision.ExecuteLocal(
                            intent = System1Intent.STOP,
                            slot = System1ParsedSlot.None,
                            confidence = 1.0f,
                        ),
                        transcript = drained,
                        postWakeWord = true,
                        utterancePcmChunks = buffered,
                        stopGeneration = stopGen,
                        endedAtMs = nowMs,
                        vadEndMs = 0L,
                    )
                }
            }
        }

        val useFastEndpoint = inPostWake || liveFastActive
        val events = vadProcessWithMode?.invoke(chunkCopy, chunkCopy.size, useFastEndpoint)
            ?: vadProcess(chunkCopy, chunkCopy.size)
        var speechEnded = false
        var truncatedByMaxLength = false
        var earlyCompleteSilenceFrames = 0
        var preFinalizedTranscript: String? = null
        var chunkFedToStt = false
        var chunkFedToSpotter = false
        var chunkFedToUtterance = inPostWake
        var latestPartial = ""
        for (event in events) {
            when (event) {
                VadEvent.SILENCE -> Unit
                VadEvent.SPEECH_START -> {
                    if (!capturingSpeech) {
                        capturingSpeech = true
                        speechStartedMs = nowMs
                        prewarmEmitted = false
                        latestQuickSpotterPred = null
                        latestQuickSpotterMs = 0L
                        seenSignificantSpotterLabel = null
                        quickSpotterAmbiguous = false
                        utteranceStopGeneration = stopGenerationProvider()
                        stt.beginUtterance()
                        val padChunks = onsetPad.snapshotRecent(ONSET_PAD_CHUNKS)
                        for (pad in padChunks) {
                            stt.acceptPcm16(pad, pad.size)
                            if (!inPostWake) utterancePcm.push(pad, pad.size, nowMs)
                        }
                        if (!chunkFedToStt) {
                            latestPartial = stt.acceptPcm16(chunkCopy, chunkCopy.size)
                            chunkFedToStt = true
                        }
                        if (quickControlSpotter?.isAvailable == true && !emergencyStopOnly) {
                            quickControlSpotter.reset()
                            val rawPadChunks = rawOnsetPad.snapshotRecent(ONSET_PAD_CHUNKS)
                            for (rawPad in rawPadChunks) {
                                recordQuickSpotterPredictions(
                                    quickControlSpotter.processPcm16(rawPad, rawPad.size),
                                    nowMs,
                                )
                            }
                            if (!chunkFedToSpotter) {
                                recordQuickSpotterPredictions(
                                    quickControlSpotter.processPcm16(rawChunkCopy, rawChunkCopy.size),
                                    nowMs,
                                )
                                chunkFedToSpotter = true
                            }
                        }
                        if (!chunkFedToUtterance) {
                            utterancePcm.push(chunkCopy, chunkCopy.size, nowMs)
                            chunkFedToUtterance = true
                        }
                    }
                }
                VadEvent.SPEECH_CONTINUE -> {
                    if (capturingSpeech) {
                        if (!chunkFedToStt) {
                            latestPartial = stt.acceptPcm16(chunkCopy, chunkCopy.size)
                            chunkFedToStt = true
                        }
                        if (!chunkFedToSpotter && quickControlSpotter?.isAvailable == true && !emergencyStopOnly) {
                            recordQuickSpotterPredictions(
                                quickControlSpotter.processPcm16(rawChunkCopy, rawChunkCopy.size),
                                nowMs,
                            )
                            chunkFedToSpotter = true
                        }
                        if (!chunkFedToUtterance) {
                            utterancePcm.push(chunkCopy, chunkCopy.size, nowMs)
                            chunkFedToUtterance = true
                        }
                    }
                }
                VadEvent.SPEECH_END -> {
                    if (capturingSpeech) {
                        speechEnded = true
                        break
                    }
                }
                VadEvent.SPEECH_END_TRUNCATED -> {
                    if (capturingSpeech) {
                        speechEnded = true
                        truncatedByMaxLength = true
                        break
                    }
                }
            }
        }

        if (!capturingSpeech) {
            onsetPad.push(chunkCopy, chunkCopy.size, nowMs)
            rawOnsetPad.push(rawChunkCopy, rawChunkCopy.size, nowMs)
            return checkPostWakeTimeout(nowMs)
        }

        // Speculative System 2 prewarm: during post-wake speech, once partial STT shows a non-direct
        // multi-word utterance (or >= 1.2 s of ongoing speech), pre-open the Gemini Live WS in the
        // background so setupComplete finishes before end-of-speech!
        if (!speechEnded && inPostWake && !prewarmEmitted &&
            shouldTriggerPrewarm(
                partial = latestPartial,
                speechElapsedMs = nowMs - speechStartedMs,
                postWakeWord = true,
                beltMoving = beltMoving || workoutActive,
            )
        ) {
            prewarmEmitted = true
            onPrewarmSystem2()
        }

        // Early fast-path STOP: execute unmistakable "stop" / "emergency stop" partials immediately
        // (< 150 ms) without waiting for trailing silence. In emergencyStopOnly mode (moving belt
        // with wake-word-required), ONLY explicit "emergency stop" fires — never bare "stop".
        val fastStopMatched = if (emergencyStopOnly) {
            isExplicitEmergencyStopPartial(latestPartial)
        } else {
            isFastPathStopPartial(latestPartial, postWakeWord = inPostWake, workoutActive = workoutActive)
        }
        if (!speechEnded && fastStopMatched) {
            val transcript = stt.finishUtterance().trim().ifEmpty { latestPartial.trim() }
            val buffered = utterancePcm.drainAll()
            val stopGen = utteranceStopGeneration
            onImmediateStopDetected()
            reset()
            return System1PipelineResult(
                decision = System1Decision.ExecuteLocal(
                    intent = System1Intent.STOP,
                    slot = System1ParsedSlot.None,
                    confidence = 1.0f,
                ),
                transcript = transcript,
                postWakeWord = inPostWake,
                utterancePcmChunks = buffered,
                stopGeneration = stopGen,
                endedAtMs = nowMs,
                vadEndMs = 0L,
            )
        }

        // Direct-audio quick-controls spotter: fires atomic slot-free commands at 64 ms post-wake /
        // 96 ms hands-free trailing silence with partial-STT AND final-STT safety vetoes.
        if (!speechEnded && capturingSpeech && !emergencyStopOnly && quickControlSpotter?.isAvailable == true) {
            when (
                val quickCheck = tryMatchQuickControl(
                    spotter = quickControlSpotter,
                    nowMs = nowMs,
                    inPostWake = inPostWake,
                    liveFastActive = liveFastActive,
                    partial = latestPartial,
                )
            ) {
                is QuickControlCheckResult.Matched -> return quickCheck.result
                is QuickControlCheckResult.VetoedAfterFinalize -> {
                    // Final STT contradicted or added an explicit numeric slot -> fall through to
                    // normal System 1 decision routing using the finalized transcript!
                    speechEnded = true
                    preFinalizedTranscript = quickCheck.finalTranscript
                    earlyCompleteSilenceFrames = quickCheck.silentFrames
                }
                null -> Unit
            }
        }

        // Command-completeness early EOT: closes post-wake atomic System 1 commands at 192 ms
        // (6 x 32 ms) instead of 320 ms when the EOT classifier + router confirm a complete command.
        // Strictly gated on current non-blank latestPartial (never resurrects withdrawn STT).
        if (!speechEnded && capturingSpeech && inPostWake && eotClassifier?.isAvailable == true) {
            val silentFrames = vadSilentFramesProvider()
            val partialForEot = latestPartial.trim()
            if (silentFrames >= eotClassifier.fastPostWakeSilenceFrames && partialForEot.isNotBlank()) {
                val tokens = System1Tokenizer.tokenize(partialForEot)
                if (tokens.isNotEmpty() &&
                    tokens.last() !in DANGLING_TAIL_TOKENS &&
                    !hasAmbiguousOddTeenDuration(partialForEot)
                ) {
                    val eotCtx = System1Context(
                        isWorkoutActive = workoutActive,
                        isPaused = programPaused,
                        postWakeWord = true,
                        hadRecentTreddyTurn = hadRecentTreddyTurn,
                    )
                    if (eotClassifier.isCompleteAtomic(partialForEot, eotCtx)) {
                        val cfg = router?.config
                        val eotPrediction = if (router != null && router.isAvailable) {
                            router.classify(partialForEot, eotCtx)
                        } else {
                            null
                        }
                        val previewDecision = System1DecisionEngine.decide(
                            transcript = partialForEot,
                            prediction = eotPrediction,
                            context = eotCtx,
                            handsFreeThresholds = cfg?.handsFreeThresholds ?: System1VocabConfig.DEFAULT_HANDS_FREE_THRESHOLDS,
                            postWakeThresholds = cfg?.postWakeThresholds ?: System1VocabConfig.DEFAULT_POST_WAKE_THRESHOLDS,
                        )
                        if (previewDecision is System1Decision.ExecuteLocal ||
                            previewDecision is System1Decision.SpeakStatus ||
                            previewDecision is System1Decision.DismissSession
                        ) {
                            speechEnded = true
                            earlyCompleteSilenceFrames = silentFrames
                        }
                    }
                }
            }
        }

        if (!speechEnded && inPostWake &&
            shouldPromoteDualTrackMidUtterance(
                partial = latestPartial,
                speechElapsedMs = nowMs - speechStartedMs,
                postWakeWord = true,
                vadSilentFrames = vadSilentFramesProvider(),
            )
        ) {
            if (!prewarmEmitted) {
                prewarmEmitted = true
                onPrewarmSystem2()
            }
            val buffered = utterancePcm.drainAll()
            val stopGen = utteranceStopGeneration
            val partialTranscript = latestPartial.trim()
            reset()
            return System1PipelineResult(
                decision = System1Decision.EscalateToSystem2("dual_track_race"),
                transcript = partialTranscript,
                postWakeWord = true,
                utterancePcmChunks = buffered,
                stopGeneration = stopGen,
                endedAtMs = nowMs,
                vadEndMs = 0L,
                midUtteranceEscalation = true,
            )
        }

        if (!speechEnded) return null

        var transcript = preFinalizedTranscript ?: stt.finishUtterance().trim()
        val buffered = utterancePcm.drainAll()
        val stopGen = utteranceStopGeneration
        val vadTrailingMs = when {
            truncatedByMaxLength -> 0L
            earlyCompleteSilenceFrames > 0 -> earlyCompleteSilenceFrames * VadEndpointTracker.FRAME_DURATION_MS
            else -> (
                if (useFastEndpoint) VadEndpointTracker.POST_WAKE_SILENCE_END_FRAMES
                else VadEndpointTracker.HANDS_FREE_SILENCE_END_FRAMES
                ) * VadEndpointTracker.FRAME_DURATION_MS
        }
        val config = router?.config
        val handsFreeThresholds = config?.handsFreeThresholds ?: System1VocabConfig.DEFAULT_HANDS_FREE_THRESHOLDS
        val postWakeThresholds = config?.postWakeThresholds ?: System1VocabConfig.DEFAULT_POST_WAKE_THRESHOLDS

        fun evaluateDecision(text: String): System1Decision {
            return if (emergencyStopOnly) {
                if (System1DecisionEngine.isEmergencyStopPhrase(text)) {
                    System1Decision.ExecuteLocal(
                        intent = System1Intent.STOP,
                        slot = System1ParsedSlot.None,
                        confidence = 1.0f,
                    )
                } else {
                    System1Decision.Ignore("wake_word_required")
                }
            } else if (liveFastActive) {
                val liveCtx = System1Context(
                    isWorkoutActive = workoutActive,
                    isPaused = programPaused,
                    postWakeWord = true,
                    hadRecentTreddyTurn = true,
                )
                val livePrediction = if (text.isNotEmpty()) {
                    router?.classify(text, liveCtx)
                } else {
                    null
                }
                decideDuringActiveLive(
                    transcript = text,
                    prediction = livePrediction,
                    handsFreeThresholds = handsFreeThresholds,
                    postWakeThresholds = postWakeThresholds,
                )
            } else {
                val ctx = System1Context(
                    isWorkoutActive = workoutActive,
                    isPaused = programPaused,
                    postWakeWord = inPostWake,
                    hadRecentTreddyTurn = hadRecentTreddyTurn,
                )
                val prediction = if (text.isNotEmpty() && router != null && router.isAvailable) {
                    router.classify(text, ctx)
                } else {
                    null
                }
                System1DecisionEngine.decide(
                    transcript = text,
                    prediction = prediction,
                    context = ctx,
                    handsFreeThresholds = handsFreeThresholds,
                    postWakeThresholds = postWakeThresholds,
                )
            }
        }

        var rawDecision = evaluateDecision(transcript)
        var recoveredByOneShot = false
        val alreadyResolvedLocally = rawDecision is System1Decision.ExecuteLocal ||
            rawDecision is System1Decision.DismissSession ||
            rawDecision is System1Decision.SpeakStatus ||
            rawDecision is System1Decision.RefuseUnsafe ||
            (transcript.isNotEmpty() && (
                System1DecisionEngine.isEmergencyStopPhrase(transcript) ||
                    System1Tokenizer.isDismissPhrase(transcript)
                ))
        // Never delay valid short commands ("stop", "pause", "skip", "mute") with one-shot STT.
        // Only run cooperative one-shot recovery when streaming STT returned empty, OR a quiet
        // 1-2 word opener (active RMS < 0.03), OR an unresolved clipped post-wake fragment.
        val wordCount = if (transcript.isEmpty()) 0 else transcript.split(Regex("\\s+")).size
        val isQuietShortTranscript = inPostWake &&
            wordCount in 1..2 &&
            !System1DecisionEngine.isNegatedCommand(transcript) &&
            computeActiveSpeechRmsFromPcm16(buffered) < QUIET_SPEECH_RECOVERY_RMS
        val shouldAttemptOneShotRecovery = !emergencyStopOnly &&
            buffered.isNotEmpty() &&
            !alreadyResolvedLocally &&
            !isOneShotCancelled() &&
            (
                transcript.isEmpty() ||
                    isQuietShortTranscript ||
                    (inPostWake && buffered.size >= 4 && !shouldUseFastTextEscalation(transcript, "check", truncatedByMaxLength))
                )
        if (shouldAttemptOneShotRecovery) {
            val recovered = runCatching {
                stt.transcribeOneShot(buffered, isCancelled = isOneShotCancelled).trim()
            }.getOrDefault("")
            if (!isOneShotCancelled() && recovered.isNotEmpty() && (transcript.isEmpty() || recovered.length > transcript.length)) {
                transcript = recovered
                recoveredByOneShot = true
                rawDecision = evaluateDecision(transcript)
            }
        }
        val isSafetyStopOrPause = rawDecision is System1Decision.ExecuteLocal &&
            (rawDecision.intent == System1Intent.STOP || rawDecision.intent == System1Intent.PAUSE)
        val decision = if (truncatedByMaxLength && !isSafetyStopOrPause) {
            // Never execute local non-stop motion commands from a 6 s hard-cutoff partial utterance.
            when {
                inPostWake -> System1Decision.EscalateToSystem2("max_utterance_truncated")
                liveFastActive -> System1Decision.Ignore("live_session_handles")
                else -> System1Decision.Ignore("max_utterance_truncated")
            }
        } else {
            rawDecision
        }
        if (decision is System1Decision.ExecuteLocal &&
            (decision.intent == System1Intent.STOP || decision.intent == System1Intent.PAUSE)
        ) {
            // Trip shared StopFence immediately on the worker thread so any in-flight
            // non-stop speed/incline/program request (or 150 ms slider debounce) aborts cleanly.
            onImmediateStopDetected()
        }
        reset()
        return System1PipelineResult(
            decision = decision,
            transcript = transcript,
            postWakeWord = inPostWake,
            utterancePcmChunks = buffered,
            stopGeneration = stopGen,
            endedAtMs = nowMs,
            vadEndMs = vadTrailingMs,
            truncatedByMaxLength = truncatedByMaxLength,
            recoveredByOneShot = recoveredByOneShot,
        )
    }

    private sealed interface QuickControlCheckResult {
        data class Matched(val result: System1PipelineResult) : QuickControlCheckResult
        data class VetoedAfterFinalize(val finalTranscript: String, val silentFrames: Int) : QuickControlCheckResult
    }

    private fun tryMatchQuickControl(
        spotter: QuickControlSpotter,
        nowMs: Long,
        inPostWake: Boolean,
        liveFastActive: Boolean,
        partial: String,
    ): QuickControlCheckResult? {
        if (quickSpotterAmbiguous) return null
        val pred = latestQuickSpotterPred ?: return null
        if (pred.label == QuickControlLabel.NONE) return null
        val (intent, slot) = pred.label.toSystem1Action() ?: return null
        if (pred.label == QuickControlLabel.RESUME && !inPostWake && !liveFastActive) return null

        val cfg = spotter.config
        val mode = if (
            inPostWake ||
            (liveFastActive && (pred.label == QuickControlLabel.STOP || pred.label == QuickControlLabel.PAUSE))
        ) {
            cfg.postWake
        } else {
            cfg.handsFree
        }

        val speechElapsedMs = nowMs - speechStartedMs
        if (speechElapsedMs < QUICK_CONTROL_MIN_SPEECH_MS || speechElapsedMs > mode.maxSpeechMs) return null
        val silentFrames = vadSilentFramesProvider()
        if (silentFrames < mode.minSilenceFrames) return null
        val predAgeMs = nowMs - latestQuickSpotterMs
        if (predAgeMs < 0L || predAgeMs > QUICK_SPOTTER_MAX_AGE_MS) return null
        if (!pred.confidence.isFinite() || !pred.margin.isFinite()) return null
        if (pred.confidence < mode.thresholdFor(pred.label)) return null
        if (pred.margin < mode.marginFor(pred.label)) return null
        if (partial.isNotBlank() && (
            isQuickControlVetoedByPartial(partial) ||
                (pred.label != QuickControlLabel.STOP && System1DecisionEngine.isEmergencyStopPhrase(partial))
            )
        ) return null

        val finalTranscript = runCatching { stt.finishUtterance().trim() }.getOrDefault("")
        if (finalTranscript.isNotBlank() && (
            isQuickControlVetoedByPartial(finalTranscript) ||
                (pred.label != QuickControlLabel.STOP && System1DecisionEngine.isEmergencyStopPhrase(finalTranscript))
            )
        ) {
            return QuickControlCheckResult.VetoedAfterFinalize(
                finalTranscript = finalTranscript,
                silentFrames = silentFrames,
            )
        }
        val transcript = finalTranscript
            .ifEmpty { partial.trim() }
            .ifEmpty { pred.label.name.lowercase(Locale.ROOT) }
        val buffered = utterancePcm.drainAll()
        val stopGen = utteranceStopGeneration
        if (pred.label == QuickControlLabel.STOP || pred.label == QuickControlLabel.PAUSE) {
            onImmediateStopDetected()
        }
        reset()
        return QuickControlCheckResult.Matched(
            System1PipelineResult(
                decision = System1Decision.ExecuteLocal(
                    intent = intent,
                    slot = slot,
                    confidence = pred.confidence,
                ),
                transcript = transcript,
                postWakeWord = inPostWake,
                utterancePcmChunks = buffered,
                stopGeneration = stopGen,
                endedAtMs = nowMs,
                vadEndMs = silentFrames * VadEndpointTracker.FRAME_DURATION_MS,
            ),
        )
    }

    private fun decideDuringActiveLive(
        transcript: String,
        prediction: System1Prediction?,
        handsFreeThresholds: System1ModeThresholds,
        postWakeThresholds: System1ModeThresholds,
    ): System1Decision {
        val trimmed = transcript.trim()
        if (trimmed.isEmpty()) return System1Decision.Ignore("live_session_handles")
        if (System1Tokenizer.isDismissPhrase(trimmed)) {
            return System1Decision.DismissSession("live_user_dismiss")
        }
        if (System1DecisionEngine.isNegatedCommand(trimmed) || System1DecisionEngine.isAdviceQuestion(trimmed)) {
            return System1Decision.Ignore("live_session_handles")
        }
        if (System1DecisionEngine.isEmergencyStopPhrase(trimmed)) {
            return System1Decision.ExecuteLocal(
                intent = System1Intent.STOP,
                slot = System1ParsedSlot.None,
                confidence = prediction?.confidence?.takeIf { it.isFinite() } ?: 1.0f,
            )
        }
        if (prediction == null) return System1Decision.Ignore("live_session_handles")
        val conf = prediction.confidence
        val margin = prediction.margin
        if (!conf.isFinite() || !margin.isFinite()) {
            return System1Decision.Ignore("live_session_handles")
        }
        val intent = prediction.intent
        // Safety STOP/PAUSE uses postWakeThresholds so "stop", "can we stop", "please stop", "pause" fire in ~250 ms.
        if (intent == System1Intent.STOP || intent == System1Intent.PAUSE) {
            if (conf >= postWakeThresholds.thresholdFor(intent) && margin >= postWakeThresholds.marginFor(intent)) {
                return System1Decision.ExecuteLocal(
                    intent = intent,
                    slot = System1ParsedSlot.None,
                    confidence = conf,
                )
            }
            return System1Decision.Ignore("live_session_handles")
        }
        // Fast direct treadmill controls require strict handsFreeThresholds + valid slot.
        if (intent in LIVE_FAST_CONTROL_INTENTS &&
            conf >= handsFreeThresholds.thresholdFor(intent) &&
            margin >= handsFreeThresholds.marginFor(intent)
        ) {
            val slotRes = System1SlotParser.parse(intent, trimmed)
            if (slotRes is System1SlotResult.Valid) {
                return System1Decision.ExecuteLocal(
                    intent = intent,
                    slot = slotRes.slot,
                    confidence = conf,
                )
            }
        }
        return System1Decision.Ignore("live_session_handles")
    }
}

/**
 * Threaded Android System 1 voice pipeline owning Silero VAD v5 + sherpa-onnx streaming STT +
 * System 1 ONNX router on a single dedicated background worker thread (`System1Voice`).
 *
 * All native sessions (`SileroVadDetector`, `SherpaOnnxStreamingStt`, `System1Router`) are
 * accessed and closed exclusively on the `System1Voice` thread (zero cross-thread close race).
 */
class System1VoicePipeline private constructor(
    private val vad: SileroVadDetector,
    private val stt: StreamingSttEngine,
    private val router: System1IntentClassifier?,
    private val quickControlSpotter: QuickControlSpotter?,
    private val eotClassifier: System1CompletenessClassifier?,
    private val stopFence: StopFence,
    private val hadRecentTreddyTurnProvider: () -> Boolean,
) : AutoCloseable {

    companion object {
        private const val TAG = "System1Pipeline"
        private const val MAX_QUEUED_CHUNKS = 32

        /**
         * Initializes Silero VAD + local streaming STT + optional System 1 ONNX router,
         * direct-audio quick-control spotter, and command-completeness EOT classifier.
         * Returns `null` cleanly if Silero VAD or local STT cannot load (app keeps working
         * seamlessly via direct wake -> Gemini Live).
         */
        fun tryCreate(
            assetManager: AssetManager,
            stopFence: StopFence = StopFence(),
            hadRecentTreddyTurnProvider: () -> Boolean = { false },
        ): System1VoicePipeline? {
            val vad = SileroVadDetector.tryCreate(assetManager) ?: return null
            val stt = SherpaOnnxStreamingStt.tryCreate(assetManager) ?: run {
                vad.close()
                return null
            }
            var router: System1IntentClassifier? = null
            var quickControlSpotter: QuickControlSpotter? = null
            var eotClassifier: System1CompletenessClassifier? = null
            return try {
                router = System1Router.tryCreate(assetManager)
                quickControlSpotter = OnnxQuickControlSpotter.tryCreate(assetManager)
                eotClassifier = System1EotClassifier.tryCreate(assetManager, router?.config)
                Log.i(
                    TAG,
                    "System 1 pipeline initialized (routerAvailable=${router != null}, quickSpotterAvailable=${quickControlSpotter != null}, eotAvailable=${eotClassifier != null})",
                )
                System1VoicePipeline(
                    vad = vad,
                    stt = stt,
                    router = router,
                    quickControlSpotter = quickControlSpotter,
                    eotClassifier = eotClassifier,
                    stopFence = stopFence,
                    hadRecentTreddyTurnProvider = hadRecentTreddyTurnProvider,
                )
            } catch (t: Throwable) {
                runCatching { eotClassifier?.close() }
                runCatching { quickControlSpotter?.close() }
                runCatching { router?.close() }
                runCatching { stt.close() }
                runCatching { vad.close() }
                Log.e(TAG, "Failed to initialize System 1 pipeline", t)
                null
            }
        }
    }

    data class RuntimeContext(
        val workoutActive: Boolean = false,
        val beltMoving: Boolean = false,
        val programPaused: Boolean = false,
        val hadRecentTreddyTurn: Boolean = false,
        val handsFreeEnabled: Boolean = false,
        val activeLiveListening: Boolean = false,
    )

    private sealed interface WorkerItem {
        val epoch: Long
        data class Pcm(override val epoch: Long, val bytes: ByteArray, val nowMs: Long) : WorkerItem
        data class BeginPostWake(override val epoch: Long, val preRoll: List<ByteArray>, val nowMs: Long) : WorkerItem
        data class Reset(override val epoch: Long) : WorkerItem
        data class Shutdown(override val epoch: Long) : WorkerItem
    }

    val isRouterAvailable: Boolean get() = router?.isAvailable == true

    /**
     * Thread-safe one-shot STT decode on a fresh temporary `OnlineStream` (used by Stage 2
     * wake-word verification without disturbing the live streaming utterance engine).
     */
    fun transcribeOneShot(
        chunks: List<ByteArray>,
        isCancelled: () -> Boolean = { false },
    ): String {
        if (closed.get() || isCancelled()) return ""
        return stt.transcribeOneShot(chunks, isCancelled)
    }

    private val queue = ArrayBlockingQueue<WorkerItem>(MAX_QUEUED_CHUNKS)
    private val queueLock = Any()
    private val epoch = AtomicLong(0L)
    @Volatile
    private var activeWorkEpoch = 0L
    private val active = AtomicBoolean(false)
    private val postWakeRequested = AtomicBoolean(false)
    private val closed = AtomicBoolean(false)
    private val runtimeContext = AtomicReference(RuntimeContext())

    private val _results = MutableSharedFlow<System1PipelineResult>(
        replay = 0,
        extraBufferCapacity = 8,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val results: SharedFlow<System1PipelineResult> = _results.asSharedFlow()

    private val _prewarmEvents = MutableSharedFlow<Unit>(
        replay = 0,
        extraBufferCapacity = 4,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val prewarmEvents: SharedFlow<Unit> = _prewarmEvents.asSharedFlow()

    private val workerVoiceFilter = VoiceAudioFilter()

    private val engine = System1UtteranceEngine(
        vadProcess = { bytes, len -> vad.processPcm16(bytes, len, postWakeWord = false) },
        vadProcessWithMode = { bytes, len, postWake -> vad.processPcm16(bytes, len, postWakeWord = postWake) },
        vadReset = { vad.reset() },
        stt = stt,
        router = router,
        stopGenerationProvider = { stopFence.current() },
        onImmediateStopDetected = { stopFence.trip() },
        onPrewarmSystem2 = { _prewarmEvents.tryEmit(Unit) },
        isOneShotCancelled = { closed.get() || !active.get() || epoch.get() != activeWorkEpoch },
        vadSilentFramesProvider = { vad.currentSilentFrames },
        quickControlSpotter = quickControlSpotter,
        eotClassifier = eotClassifier,
    )

    private val worker = Executors.newSingleThreadExecutor { r ->
        Thread(r, "System1Voice").apply { isDaemon = true }
    }

    init {
        worker.execute(::processLoop)
    }

    fun updateRuntimeContext(ctx: RuntimeContext) {
        val prev = runtimeContext.getAndSet(ctx)
        val wasHandsFree = prev.handsFreeEnabled && prev.workoutActive
        val isHandsFree = ctx.handsFreeEnabled && ctx.workoutActive
        val wasActiveLive = prev.activeLiveListening
        val isActiveLive = ctx.activeLiveListening
        val wasEmergencyOnly = prev.beltMoving && !wasHandsFree && !wasActiveLive
        val isEmergencyOnly = ctx.beltMoving && !isHandsFree && !isActiveLive
        if (((wasHandsFree && !isHandsFree) || (wasActiveLive && !isActiveLive) || (wasEmergencyOnly && !isEmergencyOnly)) &&
            !postWakeRequested.get()
        ) {
            // Immediately clear any in-progress partial utterance so stale speech cannot
            // survive a workout stop / hands-free disable / Live exit and fire later when re-enabled.
            reset()
        }
    }

    fun setActive(enabled: Boolean) {
        if (closed.get()) return
        active.set(enabled)
        if (!enabled) {
            reset()
        }
    }

    fun reset() {
        if (closed.get()) return
        postWakeRequested.set(false)
        synchronized(queueLock) {
            val next = epoch.incrementAndGet()
            queue.clear()
            queue.offer(WorkerItem.Reset(next))
        }
    }

    /** Starts a post-wake local evaluation window seeded with trailing pre-roll PCM chunks. */
    fun beginPostWakeCapture(preRollChunks: List<ByteArray>) {
        if (closed.get()) return
        active.set(true)
        postWakeRequested.set(true)
        synchronized(queueLock) {
            val next = epoch.incrementAndGet()
            queue.clear()
            queue.offer(WorkerItem.BeginPostWake(next, preRollChunks, SystemClock.elapsedRealtime()))
        }
    }

    /** Non-blocking raw PCM submission from AudioCapture's shared read thread. */
    fun submitPcm16(bytes: ByteArray, length: Int = bytes.size) {
        if (!active.get() || closed.get()) return
        val ctx = runtimeContext.get()
        // Fast-path skip when neither hands-free workout mode, active Live fast commands,
        // moving-belt emergency-stop monitoring, nor post-wake needs VAD
        val hasFastControlDetector = isRouterAvailable || quickControlSpotter?.isAvailable == true
        val handsFreeNeedsVad = hasFastControlDetector && ctx.handsFreeEnabled && ctx.workoutActive
        val activeLiveNeedsVad = hasFastControlDetector && ctx.activeLiveListening
        val emergencyStopNeedsVad = ctx.beltMoving
        if (!postWakeRequested.get() && !handsFreeNeedsVad && !activeLiveNeedsVad && !emergencyStopNeedsVad) return
        val len = minOf(length, bytes.size)
        if (len <= 0) return
        synchronized(queueLock) {
            val item = WorkerItem.Pcm(epoch.get(), bytes.copyOf(len), SystemClock.elapsedRealtime())
            if (!queue.offer(item)) {
                // Only evict oldest PCM chunk; NEVER evict BeginPostWake/Reset/Shutdown control items!
                if (queue.peek() is WorkerItem.Pcm) {
                    queue.poll()
                    queue.offer(item)
                }
            }
        }
    }

    private fun processLoop() {
        var lastEpoch = epoch.get()
        try {
            while (!closed.get() && !Thread.currentThread().isInterrupted) {
                // Block cleanly with zero idle polling when inactive; only use timed poll
                // while waiting for a post-wake utterance to start so timeout fires promptly.
                val item = try {
                    if (engine.isPostWakeActive && !engine.isCapturingSpeech) {
                        val remainingMs = (engine.postWakeDeadlineMs - SystemClock.elapsedRealtime()).coerceAtLeast(10L)
                        queue.poll(remainingMs, TimeUnit.MILLISECONDS)
                    } else {
                        queue.take()
                    }
                } catch (_: InterruptedException) {
                    break
                }

                if (item == null) {
                    if (!closed.get() && active.get() && epoch.get() == lastEpoch) {
                        val timedOut = engine.checkPostWakeTimeout(SystemClock.elapsedRealtime())
                        if (timedOut != null) {
                            postWakeRequested.set(false)
                            _results.tryEmit(timedOut)
                        }
                    }
                    continue
                }

                if (item is WorkerItem.Shutdown || closed.get()) break
                if (item.epoch < epoch.get()) continue

                when (item) {
                    is WorkerItem.Reset -> {
                        try {
                            workerVoiceFilter.reset()
                            engine.reset()
                        } catch (e: Exception) {
                            Log.e(TAG, "System 1 reset error", e)
                        }
                        lastEpoch = item.epoch
                    }
                    is WorkerItem.BeginPostWake -> {
                        try {
                            workerVoiceFilter.reset()
                            val filteredPreRoll = item.preRoll.map { chunk ->
                                workerVoiceFilter.filterCopy(chunk)
                            }
                            engine.beginPostWakeCapture(item.nowMs, filteredPreRoll, rawPreRollChunks = item.preRoll)
                        } catch (e: Exception) {
                            Log.e(TAG, "System 1 beginPostWakeCapture error", e)
                            runCatching { engine.reset() }
                            postWakeRequested.set(false)
                            _results.tryEmit(
                                System1PipelineResult(
                                    decision = System1Decision.EscalateToSystem2("sys1_begin_post_wake_error"),
                                    transcript = "",
                                    postWakeWord = true,
                                    utterancePcmChunks = item.preRoll,
                                    stopGeneration = stopFence.current(),
                                    endedAtMs = item.nowMs,
                                ),
                            )
                        }
                        lastEpoch = item.epoch
                    }
                    is WorkerItem.Pcm -> {
                        if (item.epoch != lastEpoch) {
                            workerVoiceFilter.reset()
                            engine.reset()
                            lastEpoch = item.epoch
                        }
                        activeWorkEpoch = item.epoch
                        if (!active.get()) continue
                        val ctx = runtimeContext.get()
                        val wasPostWake = engine.isPostWakeActive
                        val recentTurn = hadRecentTreddyTurnProvider()
                        val filteredChunk = workerVoiceFilter.filterCopy(item.bytes)
                        val result = try {
                            engine.onPcmChunk(
                                pcmBytes = filteredChunk,
                                length = filteredChunk.size,
                                nowMs = item.nowMs,
                                workoutActive = ctx.workoutActive,
                                programPaused = ctx.programPaused,
                                hadRecentTreddyTurn = recentTurn,
                                handsFreeEnabled = ctx.handsFreeEnabled,
                                activeLiveListening = ctx.activeLiveListening,
                                beltMoving = ctx.beltMoving,
                                rawPcmBytes = item.bytes,
                                rawLength = item.bytes.size,
                            )
                        } catch (e: Exception) {
                            Log.e(TAG, "System 1 utterance processing error", e)
                            engine.reset()
                            if (wasPostWake) {
                                System1PipelineResult(
                                    decision = System1Decision.EscalateToSystem2("sys1_error"),
                                    transcript = "",
                                    postWakeWord = true,
                                    utterancePcmChunks = emptyList(),
                                    stopGeneration = stopFence.current(),
                                    endedAtMs = item.nowMs,
                                )
                            } else {
                                null
                            }
                        }
                        if (!engine.isPostWakeActive && epoch.get() == lastEpoch) {
                            postWakeRequested.set(false)
                        }
                        if (result != null && active.get() && epoch.get() == lastEpoch) {
                            _results.tryEmit(result)
                        }
                    }
                    is WorkerItem.Shutdown -> break
                }
            }
        } finally {
            // Close all native VAD/STT/ONNX resources exclusively on the worker thread.
            runCatching { eotClassifier?.close() }
            runCatching { quickControlSpotter?.close() }
            runCatching { router?.close() }
            runCatching { stt.close() }
            runCatching { vad.close() }
            Log.i(TAG, "Closed System 1 voice pipeline resources")
        }
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        active.set(false)
        postWakeRequested.set(false)
        synchronized(queueLock) {
            val next = epoch.incrementAndGet()
            queue.clear()
            queue.offer(WorkerItem.Shutdown(next))
        }
        worker.shutdown()
        runCatching { worker.awaitTermination(500, TimeUnit.MILLISECONDS) }
    }
}
