package com.precor.treadmill.data.remote

import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * Tracks in-flight and most-recent HTTP activity to the treadmill device so the active-run
 * connection warmer can keep the single pooled HTTPS socket warm (< 30 s idle reap on both
 * OkHttp and Esp32Tap) without sending redundant pings or colliding with active calls.
 */
class DeviceConnectionActivityTracker(
    private val clockMs: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    private val inFlight = AtomicInteger(0)
    private val lastTouchAtMs = AtomicLong(UNSET)

    fun onCallStart() {
        inFlight.incrementAndGet()
        lastTouchAtMs.set(clockMs())
    }

    fun onCallEnd() {
        lastTouchAtMs.set(clockMs())
        inFlight.updateAndGet { cur -> if (cur > 0) cur - 1 else 0 }
    }

    fun inFlightCount(): Int = inFlight.get()

    /**
     * True when no device HTTP request is currently in flight and either no request has run yet
     * or at least [minIdleMs] has elapsed since the last device HTTP activity.
     */
    fun shouldWarmNow(minIdleMs: Long = DEFAULT_WARM_IDLE_MS): Boolean {
        if (inFlight.get() > 0) return false
        val last = lastTouchAtMs.get()
        if (last == UNSET) return true
        val elapsed = clockMs() - last
        return elapsed < 0L || elapsed >= minIdleMs
    }

    fun reset() {
        lastTouchAtMs.set(UNSET)
    }

    companion object {
        private const val UNSET = Long.MIN_VALUE
        const val DEFAULT_WARM_IDLE_MS = 18_000L
    }
}
