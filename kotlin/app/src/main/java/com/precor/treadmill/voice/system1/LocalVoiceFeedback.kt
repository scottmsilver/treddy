package com.precor.treadmill.voice.system1

import android.content.Context
import android.media.AudioManager
import android.media.ToneGenerator
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.util.Log
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/**
 * Value-equality utterance tracker safe across Android Binder IPC callbacks.
 *
 * `TextToSpeech`'s `UtteranceProgressListener` delivers `utteranceId` as a fresh `String` instance
 * deserialized over Binder, so `AtomicReference.compareAndSet(utteranceId, null)` (which uses
 * reference identity `===`) would ALWAYS fail on a real device and leave `localTtsSpeaking` stuck
 * `true` forever. This helper compares by `String.equals()` and CAS-clears the stored reference.
 */
internal class UtteranceIdTracker {
    private val active = AtomicReference<String?>(null)

    fun setActive(utteranceId: String) {
        active.set(utteranceId)
    }

    fun isCurrent(utteranceId: String?): Boolean {
        if (utteranceId == null) return false
        val cur = active.get()
        return cur != null && cur == utteranceId
    }

    fun clearIfMatches(utteranceId: String?): Boolean {
        if (utteranceId == null) return false
        val cur = active.get()
        return cur != null && cur == utteranceId && active.compareAndSet(cur, null)
    }

    fun hasActive(): Boolean = active.get() != null

    fun clearAny(): Boolean = active.getAndSet(null) != null
}

/**
 * Crisp local audio confirmation (subtle earcon + concise Android TextToSpeech)
 * for System 1 local commands so direct treadmill actions complete in < 250 ms
 * without ever opening a Gemini Live session.
 *
 * Notifies [onSpeechPlaybackChanged] around every spoken utterance so wake-word
 * and Silero VAD pause and reset cleanly, preventing self-triggering on speaker echo.
 */
class LocalVoiceFeedback(
    context: Context,
    private val onSpeechPlaybackChanged: (speaking: Boolean) -> Unit = {},
) : AutoCloseable {

    companion object {
        private const val TAG = "LocalVoiceFeedback"
        internal const val EARCON_DURATION_MS = 70
        // ToneGenerator maps volume 0..100 logarithmically at 0.5 dB/step below 100
        // (45 = -27.5 dB -> 0.042 linear, effectively inaudible; 85 = -7.5 dB -> 0.42 linear).
        internal const val EARCON_VOLUME = 85
    }

    private val ready = AtomicBoolean(false)
    private val closed = AtomicBoolean(false)
    private val utteranceSeq = AtomicLong(0L)
    private val activeUtteranceId = UtteranceIdTracker()
    private var tts: TextToSpeech? = null
    private var toneGenerator: ToneGenerator? = null

    /** True while an active utterance is still tracked (guards against stale Binder onStart callbacks). */
    val isSpeakingNow: Boolean get() = !closed.get() && activeUtteranceId.hasActive()

    init {
        toneGenerator = runCatching {
            ToneGenerator(AudioManager.STREAM_MUSIC, EARCON_VOLUME)
        }.getOrNull()

        tts = runCatching {
            TextToSpeech(context.applicationContext) { status ->
                if (closed.get()) return@TextToSpeech
                if (status == TextToSpeech.SUCCESS) {
                    runCatching {
                        tts?.language = Locale.US
                        tts?.setSpeechRate(1.12f)
                        tts?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                            override fun onStart(utteranceId: String?) {
                                if (activeUtteranceId.isCurrent(utteranceId)) {
                                    onSpeechPlaybackChanged(true)
                                }
                            }

                            override fun onDone(utteranceId: String?) {
                                if (activeUtteranceId.clearIfMatches(utteranceId)) {
                                    onSpeechPlaybackChanged(false)
                                }
                            }

                            @Deprecated("Deprecated in Android API")
                            override fun onError(utteranceId: String?) {
                                if (activeUtteranceId.clearIfMatches(utteranceId)) {
                                    onSpeechPlaybackChanged(false)
                                }
                            }

                            override fun onError(utteranceId: String?, errorCode: Int) {
                                if (activeUtteranceId.clearIfMatches(utteranceId)) {
                                    onSpeechPlaybackChanged(false)
                                }
                            }

                            override fun onStop(utteranceId: String?, interrupted: Boolean) {
                                // Only clear playback if this utterance is still the active one;
                                // QUEUE_FLUSH preemption of an older utterance must NOT prematurely re-arm the mic.
                                if (activeUtteranceId.clearIfMatches(utteranceId)) {
                                    onSpeechPlaybackChanged(false)
                                }
                            }
                        })
                    }
                    ready.set(true)
                    Log.i(TAG, "Local TextToSpeech confirmation engine ready")
                } else {
                    Log.w(TAG, "Local TextToSpeech unavailable (status=$status); earcon-only mode")
                }
            }
        }.getOrNull()
    }

    /** Plays a brief, unobtrusive acknowledgement earcon (e.g. on wake or command acceptance). */
    fun playAckEarcon() {
        if (closed.get()) return
        runCatching {
            toneGenerator?.startTone(ToneGenerator.TONE_PROP_ACK, EARCON_DURATION_MS)
        }
    }

    /** Immediately cancels any in-flight local TTS playback (e.g. onPause or Live mic tap). */
    fun stopSpeaking() {
        val wasActive = activeUtteranceId.clearAny()
        runCatching { tts?.stop() }
        if (wasActive) {
            onSpeechPlaybackChanged(false)
        }
    }

    /**
     * Speaks a concise local confirmation (e.g. "4.5", "Incline 3", "Paused", "Stopped").
     *
     * @return `true` if TTS accepted the utterance and will emit `onSpeechPlaybackChanged(false)`
     *   when playback finishes; `false` if earcon-only fallback was used so the caller can re-arm
     *   wake listening immediately.
     */
    fun speakConfirmation(phrase: String): Boolean {
        if (closed.get() || phrase.isBlank()) return false
        playAckEarcon()
        val engine = tts
        if (ready.get() && engine != null) {
            val id = "sys1-${utteranceSeq.incrementAndGet()}"
            activeUtteranceId.setActive(id)
            onSpeechPlaybackChanged(true)
            val queued = runCatching {
                engine.speak(phrase, TextToSpeech.QUEUE_FLUSH, null, id)
            }.getOrDefault(TextToSpeech.ERROR)
            if (queued == TextToSpeech.SUCCESS) {
                return true
            }
            if (activeUtteranceId.clearIfMatches(id)) {
                onSpeechPlaybackChanged(false)
            }
        }
        return false
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        ready.set(false)
        if (activeUtteranceId.clearAny()) {
            onSpeechPlaybackChanged(false)
        }
        runCatching { tts?.stop() }
        runCatching { tts?.shutdown() }
        tts = null
        runCatching { toneGenerator?.release() }
        toneGenerator = null
    }
}
