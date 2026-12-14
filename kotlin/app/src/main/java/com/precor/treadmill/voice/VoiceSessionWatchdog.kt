package com.precor.treadmill.voice

internal enum class WatchdogAction {
    NONE,
    AUTO_SLEEP,
    TIMEOUT_TOAST,
}

/**
 * Pure state machine guarding an active voice session against wedging in
 * CONNECTING, LISTENING, active tool execution, or stalled SPEAKING.
 */
internal class VoiceSessionWatchdog {
    companion object {
        const val CONNECT_TIMEOUT_MS = 10_000L
        const val IDLE_SILENCE_TIMEOUT_MS = 10_000L
        const val NO_RESPONSE_TIMEOUT_MS = 10_000L
        const val POST_TURN_IDLE_SILENCE_TIMEOUT_MS = 6_500L
        const val BACKGROUND_MEDIA_QUESTION_SILENCE_TIMEOUT_MS = 3_500L
        const val POST_TURN_MAX_UNANSWERED_MS = 15_000L
        const val MAX_LISTENING_WITHOUT_RESPONSE_MS = 30_000L
        const val TOOL_CALL_TIMEOUT_MS = 45_000L
        const val SPEAKING_STALL_TIMEOUT_MS = 20_000L
    }

    private var turnEpochMs: Long = 0L
    private var connectingSinceMs: Long = 0L
    private var listeningSinceMs: Long = 0L
    private var idleSilenceSinceMs: Long = 0L
    private var awaitingResponseSinceMs: Long = 0L
    private var observedSpeechEndMs: Long = 0L
    private var sawSpeechInTurn: Boolean = false
    private var completedAnyTurn: Boolean = false
    private var sawSilentIgnoredTurn: Boolean = false
    private var awaitingExplicitPromptOrToolReply: Boolean = false
    private var activeToolCalls: Int = 0
    private var toolCallSinceMs: Long = 0L
    private var lastSpeakingActivityMs: Long = 0L
    private var postTurnSilenceTimeoutOverrideMs: Long = 0L

    @Synchronized
    fun reset() {
        turnEpochMs = 0L
        connectingSinceMs = 0L
        listeningSinceMs = 0L
        idleSilenceSinceMs = 0L
        awaitingResponseSinceMs = 0L
        observedSpeechEndMs = 0L
        sawSpeechInTurn = false
        completedAnyTurn = false
        sawSilentIgnoredTurn = false
        awaitingExplicitPromptOrToolReply = false
        activeToolCalls = 0
        toolCallSinceMs = 0L
        lastSpeakingActivityMs = 0L
        postTurnSilenceTimeoutOverrideMs = 0L
    }

    @Synchronized
    fun onConnecting(nowMs: Long) {
        reset()
        turnEpochMs = nowMs
        connectingSinceMs = nowMs
    }

    @Synchronized
    fun onListeningReady(nowMs: Long) {
        connectingSinceMs = 0L
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        awaitingResponseSinceMs = 0L
        awaitingExplicitPromptOrToolReply = false
        sawSpeechInTurn = false
        lastSpeakingActivityMs = 0L
    }

    @Synchronized
    fun onPromptSent(nowMs: Long) {
        connectingSinceMs = 0L
        turnEpochMs = nowMs
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        awaitingResponseSinceMs = nowMs
        awaitingExplicitPromptOrToolReply = true
        sawSpeechInTurn = false
        postTurnSilenceTimeoutOverrideMs = 0L
    }

    /** Records server VAD `ACTIVITY_START` so genuine user speech extends the active listening window. */
    @Synchronized
    fun onUserSpeechStart(nowMs: Long) {
        connectingSinceMs = 0L
        sawSpeechInTurn = true
        idleSilenceSinceMs = nowMs
        awaitingResponseSinceMs = 0L
    }

    /**
     * Records a `turnComplete` with zero audio chunks (e.g. `proactive_audio` deciding background
     * TV/noise was not addressed to Treddy).
     *
     * Never resets `listeningSinceMs` (or post-turn `idleSilenceSinceMs`) so repeated ignored
     * background chatter cannot prevent the 6.5 s / 15 s auto-sleep, and marks the session so
     * opening-turn noise sleeps silently instead of flashing an error toast.
     */
    @Synchronized
    fun onSilentTurnIgnored(nowMs: Long) {
        connectingSinceMs = 0L
        turnEpochMs = nowMs
        awaitingResponseSinceMs = 0L
        awaitingExplicitPromptOrToolReply = false
        sawSpeechInTurn = false
        lastSpeakingActivityMs = 0L
        sawSilentIgnoredTurn = true
        if (!completedAnyTurn) {
            if (listeningSinceMs == 0L) {
                listeningSinceMs = nowMs
            }
            idleSilenceSinceMs = nowMs
        }
    }

    /**
     * Records server VAD `ACTIVITY_END`. On an opening turn, arms the explicit 10 s
     * no-response timeout; after a turn has already completed cleanly, avoids flipping
     * `awaitingExplicitPromptOrToolReply = true` or resetting `listeningSinceMs` so a
     * post-turn noise burst still silently auto-sleeps instead of flashing a timeout toast.
     */
    @Synchronized
    fun onUserSpeechEnd(nowMs: Long) {
        connectingSinceMs = 0L
        turnEpochMs = nowMs
        idleSilenceSinceMs = nowMs
        awaitingResponseSinceMs = nowMs
        sawSpeechInTurn = false
        if (!completedAnyTurn) {
            listeningSinceMs = nowMs
            awaitingExplicitPromptOrToolReply = true
        }
    }

    @Synchronized
    fun onServerResponse(nowMs: Long) {
        connectingSinceMs = 0L
        turnEpochMs = nowMs
        awaitingResponseSinceMs = 0L
        awaitingExplicitPromptOrToolReply = false
        completedAnyTurn = true
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        sawSpeechInTurn = false
    }

    @Synchronized
    fun onToolCallStart(nowMs: Long) {
        if (activeToolCalls == 0) {
            toolCallSinceMs = nowMs
        }
        activeToolCalls++
        connectingSinceMs = 0L
        turnEpochMs = nowMs
        awaitingResponseSinceMs = 0L
        awaitingExplicitPromptOrToolReply = false
        idleSilenceSinceMs = nowMs
        sawSpeechInTurn = false
    }

    @Synchronized
    fun onToolCallEnd(nowMs: Long) {
        activeToolCalls = (activeToolCalls - 1).coerceAtLeast(0)
        if (activeToolCalls == 0) {
            toolCallSinceMs = 0L
            turnEpochMs = nowMs
            listeningSinceMs = nowMs
            idleSilenceSinceMs = nowMs
            awaitingResponseSinceMs = nowMs
            awaitingExplicitPromptOrToolReply = true
            sawSpeechInTurn = false
        }
    }

    @Synchronized
    fun onSpeakingActivity(nowMs: Long) {
        connectingSinceMs = 0L
        lastSpeakingActivityMs = nowMs
        turnEpochMs = nowMs
        awaitingResponseSinceMs = 0L
        awaitingExplicitPromptOrToolReply = false
        completedAnyTurn = true
        sawSpeechInTurn = false
    }

    @Synchronized
    fun onSpeakingEnded(
        nowMs: Long,
        postTurnSilenceTimeoutMs: Long = POST_TURN_IDLE_SILENCE_TIMEOUT_MS,
    ) {
        connectingSinceMs = 0L
        lastSpeakingActivityMs = 0L
        turnEpochMs = nowMs
        awaitingResponseSinceMs = 0L
        awaitingExplicitPromptOrToolReply = false
        completedAnyTurn = true
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        sawSpeechInTurn = false
        postTurnSilenceTimeoutOverrideMs = postTurnSilenceTimeoutMs
    }

    @Synchronized
    fun evaluate(
        nowMs: Long,
        isConnecting: Boolean,
        isSpeakingOut: Boolean,
        micSpeaking: Boolean,
        micLastSpeechMs: Long,
        micSilenceStartMs: Long,
    ): WatchdogAction {
        if (isConnecting) {
            if (connectingSinceMs > 0L && nowMs - connectingSinceMs >= CONNECT_TIMEOUT_MS) {
                return WatchdogAction.TIMEOUT_TOAST
            }
            return WatchdogAction.NONE
        }

        if (activeToolCalls > 0) {
            if (toolCallSinceMs > 0L && nowMs - toolCallSinceMs >= TOOL_CALL_TIMEOUT_MS) {
                return WatchdogAction.TIMEOUT_TOAST
            }
            return WatchdogAction.NONE
        }

        if (isSpeakingOut) {
            if (lastSpeakingActivityMs == 0L) {
                lastSpeakingActivityMs = nowMs
            }
            // Keep post-turn listening/idle timers anchored at playback end so queued AudioPlayer
            // output is never cut off mid-sentence by the 6.5 s post-turn auto-sleep timer.
            listeningSinceMs = nowMs
            idleSilenceSinceMs = nowMs
            turnEpochMs = maxOf(turnEpochMs, nowMs)
            if (nowMs - lastSpeakingActivityMs >= SPEAKING_STALL_TIMEOUT_MS) {
                return WatchdogAction.TIMEOUT_TOAST
            }
            return WatchdogAction.NONE
        }

        if (listeningSinceMs == 0L) {
            listeningSinceMs = nowMs
            idleSilenceSinceMs = nowMs
        }

        val isPostTurnIdle = completedAnyTurn && !awaitingExplicitPromptOrToolReply
        if (isPostTurnIdle && nowMs - listeningSinceMs >= POST_TURN_MAX_UNANSWERED_MS) {
            return WatchdogAction.AUTO_SLEEP
        }

        if (micSpeaking) {
            sawSpeechInTurn = true
            idleSilenceSinceMs = nowMs
            awaitingResponseSinceMs = 0L
            // Even in a continuously loud room where micSpeaking stays true,
            // never stay wedged forever with zero server response. If a turn already
            // completed cleanly, sleep silently rather than flashing an error toast.
            if (nowMs - listeningSinceMs >= MAX_LISTENING_WITHOUT_RESPONSE_MS) {
                return if (isPostTurnIdle || (sawSilentIgnoredTurn && !awaitingExplicitPromptOrToolReply)) {
                    WatchdogAction.AUTO_SLEEP
                } else {
                    WatchdogAction.TIMEOUT_TOAST
                }
            }
            return WatchdogAction.NONE
        }

        // Detect a fresh SPEECH_END transition strictly within the current unanswered turn
        // (advancing turnEpochMs on server response / speaking end prevents stale timestamps
        // from an already-answered turn from triggering a bogus timeout 10s later).
        val speechEpochMs = if (turnEpochMs > 0L) turnEpochMs else listeningSinceMs
        if (micSilenceStartMs > 0L && micSilenceStartMs != observedSpeechEndMs && micSilenceStartMs >= speechEpochMs) {
            observedSpeechEndMs = micSilenceStartMs
            sawSpeechInTurn = false
            val deadlineBase = maxOf(micSilenceStartMs, listeningSinceMs)
            awaitingResponseSinceMs = deadlineBase
            idleSilenceSinceMs = deadlineBase
        } else if (sawSpeechInTurn) {
            // Speech ended between polls before micSilenceStartMs updated
            sawSpeechInTurn = false
            val endMs = if (micLastSpeechMs >= speechEpochMs) maxOf(micLastSpeechMs, listeningSinceMs) else nowMs
            if (awaitingResponseSinceMs == 0L) {
                awaitingResponseSinceMs = endMs
            }
            idleSilenceSinceMs = endMs
        }

        val postTurnSilenceLimitMs = if (postTurnSilenceTimeoutOverrideMs > 0L) {
            postTurnSilenceTimeoutOverrideMs
        } else {
            POST_TURN_IDLE_SILENCE_TIMEOUT_MS
        }
        val postTurnOrOpeningResponseTimeoutMs = if (isPostTurnIdle) {
            postTurnSilenceLimitMs
        } else {
            NO_RESPONSE_TIMEOUT_MS
        }
        if (awaitingResponseSinceMs > 0L) {
            if (nowMs - awaitingResponseSinceMs >= postTurnOrOpeningResponseTimeoutMs) {
                // Once the session has already completed at least one turn cleanly (e.g. after
                // stop_treadmill or an answered reply), a transient RMS spike from belt deceleration,
                // footsteps, or room noise that Gemini's VAD rightly ignored should silently AUTO_SLEEP
                // instead of flashing a scary "Voice timed out" toast. Keep TIMEOUT_TOAST strictly for
                // unanswered opening turns or explicit prompt/tool replies.
                return if (isPostTurnIdle) {
                    WatchdogAction.AUTO_SLEEP
                } else {
                    WatchdogAction.TIMEOUT_TOAST
                }
            }
            return WatchdogAction.NONE
        }

        val idleSilenceTimeoutMs = if (isPostTurnIdle) {
            postTurnSilenceLimitMs
        } else {
            IDLE_SILENCE_TIMEOUT_MS
        }
        if (idleSilenceSinceMs > 0L && nowMs - idleSilenceSinceMs >= idleSilenceTimeoutMs) {
            return WatchdogAction.AUTO_SLEEP
        }

        return WatchdogAction.NONE
    }
}
