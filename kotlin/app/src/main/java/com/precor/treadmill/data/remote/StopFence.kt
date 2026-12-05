package com.precor.treadmill.data.remote

import java.util.concurrent.atomic.AtomicLong

/**
 * Shared monotonic stop-fence counter wired across UI Stop (`TreadmillViewModel`),
 * Direct Coach (`DirectGeminiCoach`), and Voice (`VoiceViewModel` / `GeminiLiveClient` /
 * `FunctionBridge`) so any emergency stop immediately invalidates in-flight and queued
 * non-stop workout/motion actions regardless of which surface initiated them.
 */
class StopFence(
    val counter: AtomicLong = AtomicLong(0L),
) {
    fun current(): Long = counter.get()

    fun trip(): Long = counter.incrementAndGet()

    fun isStale(capturedGeneration: Long): Boolean = counter.get() != capturedGeneration
}
