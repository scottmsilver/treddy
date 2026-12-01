package com.precor.treadmill.ui.viewmodel

import com.precor.treadmill.data.remote.models.ProgramMessage
import com.precor.treadmill.data.remote.models.SessionMessage

/**
 * Edge-triggered outcome of processing a WebSocket [SessionMessage].
 *
 * [sessionEnded] is true ONLY on a live `active: true -> false` transition, so
 * initial idle snapshots and duplicate heartbeats/reconnects never fire stale
 * end-of-session toasts or bump the stop fence spuriously.
 */
internal data class SessionTransitionEvent(
    val sessionEnded: Boolean,
    val toastMessage: String?,
)

/**
 * Tracks live session/program state transitions to prevent stale server-side
 * end reasons or encouragement text from flashing on initial connect or replay.
 */
internal class SessionTransitionTracker {
    private var lastActive = false
    private var lastEncouragement: String? = null

    @Synchronized
    fun onSessionUpdate(msg: SessionMessage): SessionTransitionEvent {
        val endedNow = lastActive && !msg.active
        lastActive = msg.active
        if (!endedNow) {
            return SessionTransitionEvent(sessionEnded = false, toastMessage = null)
        }
        val toast = when (msg.endReason) {
            "disconnect" -> "Belt stopped — treadmill disconnected"
            "safety_cut" -> "Belt stopped — safety cutoff"
            else -> null
        }
        return SessionTransitionEvent(sessionEnded = true, toastMessage = toast)
    }

    /**
     * Surfaces encouragement text only while a program is actively running and
     * suppresses identical encouragement values replayed across reconnects.
     */
    @Synchronized
    fun onProgramUpdate(msg: ProgramMessage): String? {
        if (!msg.running) {
            lastEncouragement = null
            return null
        }
        val text = msg.encouragement?.takeIf { it.isNotBlank() }
        if (text == null) {
            lastEncouragement = null
            return null
        }
        if (text == lastEncouragement) return null
        lastEncouragement = text
        return text
    }

    @Synchronized
    fun reset() {
        lastActive = false
        lastEncouragement = null
    }
}
