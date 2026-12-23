package com.precor.treadmill.voice.system1

import android.media.AudioManager
import android.media.ToneGenerator
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The local acknowledgement earcon for wake and System 1 commands, so direct treadmill actions
 * are confirmed without ever opening a Gemini Live session. Nothing is spoken.
 */
class LocalVoiceFeedback internal constructor(
    private val playEarconAction: () -> Unit,
    private val releaseEarconAction: () -> Unit,
) : AutoCloseable {

    companion object {
        internal const val EARCON_DURATION_MS = 70
        // ToneGenerator maps volume 0..100 logarithmically at 0.5 dB/step below 100
        // (45 = -27.5 dB -> 0.042 linear, effectively inaudible; 85 = -7.5 dB -> 0.42 linear).
        internal const val EARCON_VOLUME = 85
    }

    private constructor(toneGen: ToneGenerator?) : this(
        playEarconAction = {
            kotlin.runCatching { toneGen?.startTone(ToneGenerator.TONE_PROP_ACK, EARCON_DURATION_MS) }
        },
        releaseEarconAction = {
            kotlin.runCatching { toneGen?.release() }
        },
    )

    constructor() : this(
        kotlin.runCatching { ToneGenerator(AudioManager.STREAM_MUSIC, EARCON_VOLUME) }.getOrNull(),
    )

    private val closed = AtomicBoolean(false)

    /** Plays a brief, unobtrusive acknowledgement earcon (e.g. on wake or command acceptance). */
    fun playAckEarcon() {
        if (closed.get()) return
        playEarconAction()
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        releaseEarconAction()
    }
}
