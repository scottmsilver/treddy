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

    private val owner = AtomicLong(0L)

    /**
     * A person stopped or paused the belt (screen, voice, coach). Bumping [counter] directly is
     * for the app's own invalidations (session ended, link lost), which are not owner stops.
     */
    fun trip(): Long {
        owner.incrementAndGet()
        return counter.incrementAndGet()
    }

    /**
     * A person brought the belt to zero without a Stop (speed set to 0, handed back to the
     * console). Counts as their stop but does not cancel commands in flight: the zero may be one.
     */
    fun noteOwnerStop() { owner.incrementAndGet() }

    /** How many times a person has stopped the belt: [trip] and [noteOwnerStop] move it. */
    fun ownerStops(): Long = owner.get()

    fun isStale(capturedGeneration: Long): Boolean = counter.get() != capturedGeneration
}
