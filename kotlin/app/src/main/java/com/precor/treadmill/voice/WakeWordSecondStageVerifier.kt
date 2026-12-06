package com.precor.treadmill.voice

import android.os.SystemClock
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.util.concurrent.atomic.AtomicBoolean

enum class Stage2Decision {
    BYPASS_HIGH_CONFIDENCE,
    ACCEPTED,
    REJECTED,
    FAIL_OPEN_UNAVAILABLE,
    FAIL_OPEN_TIMEOUT,
    FAIL_OPEN_ERROR,
}

data class Stage2Result(
    val accepted: Boolean,
    val decision: Stage2Decision,
    val elapsedMs: Long = 0L,
    val transcriptLength: Int = 0,
    val matchReason: String = "",
)

/**
 * Second-stage acoustic/STT wake-word verifier for borderline Stage 1 spikes (`score < 0.96f`).
 *
 * High-confidence `"Hey Treddy"` detections (`>= 0.96f`) bypass Stage 2 with 0 ms added latency.
 * Borderline detections snapshot the recent pre-roll buffer non-destructively and run a one-shot
 * `zipformer-en-20M` decode on a fresh temporary `OnlineStream` off the Main thread with a strict
 * timeout.
 *
 * Calibrated empirically against `sherpa-onnx-streaming-zipformer-en-20M-2023-02-17` on held-out
 * `"Hey Treddy"` positives (`eval_pos_clips.npz` 99.0% accept, `pos_snr10.npz` 95.0% accept) and
 * continuous `LibriSpeech` speech (100.0% non-empty speech rejection).
 *
 * Privacy/logging: callers log only numeric score, decision, reason, and transcript length — never
 * raw room speech transcripts.
 */
object WakeWordSecondStageVerifier {

    /** Detections at or above this score bypass Stage 2 immediately (0 ms delay). */
    const val BYPASS_SCORE_THRESHOLD = 0.96f

    /** Recent 128 ms PCM chunks to inspect (~1.54 s covering the wake utterance + lead context). */
    const val STAGE2_PRE_ROLL_CHUNKS = 12

    /** Hard ceiling for Stage 2 one-shot STT; exceeds -> fail-open so genuine wakes never hang. */
    const val STAGE2_TIMEOUT_MS = 350L

    /** Brief re-arm cooldown after a Stage 2 rejection so the same acoustic burst cannot re-trigger. */
    const val REJECT_COOLDOWN_MS = 600L

    /**
     * Empirically calibrated phonetic patterns emitted by `zipformer-en-20M` for OOV `"Hey Treddy"`
     * (e.g. `HEY TREADY`, `HAY TREADY`, `HE TREADY`, `HATREDDY`, `Y TREDDY`, `Y TRADDY`,
     * `Y TREATY`, `Y TEDDY`, `DY HATE READY`, `Y TREBBY`, `Y TRENN`, `Y TRELI`, `HE CHUDDY`,
     * `KATE REDDY`, `HERE TREADY`).
     *
     * Tightened to exclude ordinary English false matches (`treadmill`, `a idea`, `a red`,
     * `a tree`, `a trade`, `he read`, `he tried`, `he added`, `he edited`).
     */
    private val WAKE_PHRASE_REGEX = Regex(
        "\\b(" +
            "h[aei]t?r[eai]d(?:d?y|d|ie|i)?|" +
            "tr[eai]d(?:d?y|ie|i|ed)|tread(?:dy|y|ie|i)|tradd(?:y|ed)|" +
            "trady|treaty|tretty|trebby|trenn\\w*|tranny|trary|trel(?:i|ie|y)|chiddy|chuddy|" +
            "(?:hey|hay|he'?d|here|hat|hate|kate|y)\\s+" +
            "(?:t?r[eai]d(?:d?y|ie|i|ed)?|tread(?:dy|y|ie|i)?|tradd(?:y|ed)?|teddy|ready|reddy|freddy|eddy|tree|tray|dread\\w*)|" +
            "(?:he|a)\\s+(?:tred\\w*|tread(?:dy|y|ie|i)|tradd\\w*|treaty|tretty|teddy|ready|reddy|freddy|chuddy|chiddy)" +
            ")\\b",
        RegexOption.IGNORE_CASE,
    )

    /**
     * Short clipped wake tails emitted when `"Hey"` was partially clipped on fast/noisy speech
     * (`DY`, `DDY`, `DIE`, `DI`, `TRED`, `TREE`, `TRAY`, or multi-word starting with `DDY `).
     * Single letters `D`/`Y` are only accepted as 1-2 char fragments, never as prefixes of
     * unrelated multi-word TV sentences (`"Y MADE A"`, `"D TO THE SCOUT"`).
     */
    private val WAKE_SHORT_TAIL_REGEX = Regex(
        "^(?:d?dy|die|di|tred|tree|tray)$|^ddy\\b",
        RegexOption.IGNORE_CASE,
    )

    /**
     * Evaluates a one-shot `zipformer-en-20M` transcript from the wake pre-roll buffer.
     *
     * Returns `(accepted, reason)`. Blank or <= 2-character noise-suppressed outputs fail open so
     * genuine treadmill-noise wakes (`+10 dB` SNR) are not dropped (post-wake silence timeout
     * safely dismisses back to IDLE without opening Gemini Live if no command follows).
     * Any multi-character non-wake room/TV transcript is rejected.
     */
    fun matchesWakePhrase(transcript: String): Pair<Boolean, String> {
        val trimmed = transcript.trim()
        if (trimmed.length <= 2) {
            return true to "blank_or_short_fail_open"
        }
        if (WAKE_PHRASE_REGEX.containsMatchIn(trimmed)) {
            return true to "wake_phonetic_match"
        }
        if (WAKE_SHORT_TAIL_REGEX.containsMatchIn(trimmed)) {
            return true to "wake_tail_match"
        }
        return false to "non_wake_speech"
    }

    suspend fun verify(
        score: Float,
        peekPreRoll: () -> List<ByteArray>,
        transcribe: ((List<ByteArray>, () -> Boolean) -> String)?,
        timeoutMs: Long = STAGE2_TIMEOUT_MS,
        dispatcher: CoroutineDispatcher = Dispatchers.Default,
        clockMs: () -> Long = { SystemClock.elapsedRealtime() },
    ): Stage2Result {
        if (score >= BYPASS_SCORE_THRESHOLD) {
            return Stage2Result(
                accepted = true,
                decision = Stage2Decision.BYPASS_HIGH_CONFIDENCE,
                elapsedMs = 0L,
                matchReason = "high_score_bypass",
            )
        }
        if (transcribe == null) {
            return Stage2Result(
                accepted = true,
                decision = Stage2Decision.FAIL_OPEN_UNAVAILABLE,
                elapsedMs = 0L,
                matchReason = "stt_unavailable",
            )
        }
        val chunks = try {
            peekPreRoll()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Throwable) {
            return Stage2Result(
                accepted = true,
                decision = Stage2Decision.FAIL_OPEN_ERROR,
                elapsedMs = 0L,
                matchReason = "preroll_error",
            )
        }
        if (chunks.isEmpty()) {
            return Stage2Result(
                accepted = true,
                decision = Stage2Decision.FAIL_OPEN_UNAVAILABLE,
                elapsedMs = 0L,
                matchReason = "empty_preroll",
            )
        }

        val startedAt = clockMs()
        val deadlineMs = startedAt + timeoutMs
        val timedOutFlag = AtomicBoolean(false)
        val abortedByCaller = AtomicBoolean(false)
        val transcript: String? = try {
            withTimeoutOrNull(timeoutMs) {
                withContext(dispatcher) {
                    val job = coroutineContext[Job]
                    transcribe(chunks) {
                        if (abortedByCaller.get() || job?.isActive == false) {
                            true
                        } else if (clockMs() >= deadlineMs) {
                            timedOutFlag.set(true)
                            true
                        } else {
                            false
                        }
                    }
                }
            }
        } catch (e: CancellationException) {
            abortedByCaller.set(true)
            throw e
        } catch (_: Throwable) {
            return Stage2Result(
                accepted = true,
                decision = Stage2Decision.FAIL_OPEN_ERROR,
                elapsedMs = (clockMs() - startedAt).coerceAtLeast(0L),
                matchReason = "stt_error",
            )
        }
        val elapsedMs = (clockMs() - startedAt).coerceAtLeast(0L)
        if (transcript == null || timedOutFlag.get()) {
            timedOutFlag.set(true)
            return Stage2Result(
                accepted = true,
                decision = Stage2Decision.FAIL_OPEN_TIMEOUT,
                elapsedMs = elapsedMs,
                matchReason = "timeout",
            )
        }

        val (accepted, reason) = matchesWakePhrase(transcript)
        return Stage2Result(
            accepted = accepted,
            decision = if (accepted) Stage2Decision.ACCEPTED else Stage2Decision.REJECTED,
            elapsedMs = elapsedMs,
            transcriptLength = transcript.trim().length,
            matchReason = reason,
        )
    }
}
