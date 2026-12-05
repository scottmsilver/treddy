package com.precor.treadmill.voice

internal enum class WatchdogAction {
    NONE,
    AUTO_SLEEP,
    TIMEOUT_TOAST,
}

/**
 * Pure state machine guarding an active voice session against wedging in
 * CONNECTING or LISTENING (e.g. silent dead upstream socket, unresponsive
 * model turn after SPEECH_END / text prompt, or idle post-reply silence).
 */
internal class VoiceSessionWatchdog {
    companion object {
        const val CONNECT_TIMEOUT_MS = 10_000L
        const val IDLE_SILENCE_TIMEOUT_MS = 10_000L
        const val NO_RESPONSE_TIMEOUT_MS = 10_000L
        const val MAX_LISTENING_WITHOUT_RESPONSE_MS = 30_000L
    }

    private var sessionStartMs: Long = 0L
    private var connectingSinceMs: Long = 0L
    private var listeningSinceMs: Long = 0L
    private var idleSilenceSinceMs: Long = 0L
    private var awaitingResponseSinceMs: Long = 0L
    private var observedSpeechEndMs: Long = 0L
    private var sawSpeechInTurn: Boolean = false

    @Synchronized
    fun reset() {
        sessionStartMs = 0L
        connectingSinceMs = 0L
        listeningSinceMs = 0L
        idleSilenceSinceMs = 0L
        awaitingResponseSinceMs = 0L
        observedSpeechEndMs = 0L
        sawSpeechInTurn = false
    }

    @Synchronized
    fun onConnecting(nowMs: Long) {
        reset()
        sessionStartMs = nowMs
        connectingSinceMs = nowMs
    }

    @Synchronized
    fun onListeningReady(nowMs: Long) {
        connectingSinceMs = 0L
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        awaitingResponseSinceMs = 0L
        sawSpeechInTurn = false
    }

    @Synchronized
    fun onPromptSent(nowMs: Long) {
        connectingSinceMs = 0L
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        awaitingResponseSinceMs = nowMs
        sawSpeechInTurn = false
    }

    @Synchronized
    fun onServerResponse(nowMs: Long) {
        connectingSinceMs = 0L
        awaitingResponseSinceMs = 0L
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        sawSpeechInTurn = false
    }

    @Synchronized
    fun onSpeakingEnded(nowMs: Long) {
        connectingSinceMs = 0L
        awaitingResponseSinceMs = 0L
        listeningSinceMs = nowMs
        idleSilenceSinceMs = nowMs
        sawSpeechInTurn = false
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

        if (isSpeakingOut) {
            return WatchdogAction.NONE
        }

        if (listeningSinceMs == 0L) {
            listeningSinceMs = nowMs
            idleSilenceSinceMs = nowMs
        }

        if (micSpeaking) {
            sawSpeechInTurn = true
            idleSilenceSinceMs = nowMs
            awaitingResponseSinceMs = 0L
            // Even in a continuously loud room where micSpeaking stays true,
            // never stay wedged forever with zero server response.
            if (nowMs - listeningSinceMs >= MAX_LISTENING_WITHOUT_RESPONSE_MS) {
                return WatchdogAction.TIMEOUT_TOAST
            }
            return WatchdogAction.NONE
        }

        // Detect a fresh SPEECH_END transition from AudioCapture (including speech that
        // finished while buffering during the ~600ms on-demand WebSocket handshake).
        val speechEpochMs = if (sessionStartMs > 0L) sessionStartMs else listeningSinceMs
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

        if (awaitingResponseSinceMs > 0L) {
            return if (nowMs - awaitingResponseSinceMs >= NO_RESPONSE_TIMEOUT_MS) {
                WatchdogAction.TIMEOUT_TOAST
            } else {
                WatchdogAction.NONE
            }
        }

        if (idleSilenceSinceMs > 0L && nowMs - idleSilenceSinceMs >= IDLE_SILENCE_TIMEOUT_MS) {
            return WatchdogAction.AUTO_SLEEP
        }

        return WatchdogAction.NONE
    }
}
