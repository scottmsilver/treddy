package com.precor.treadmill.ble

/**
 * Android lets an app start 5 BLE scans per 30 s and silently refuses the rest: the scan
 * "runs" and hears nothing. This keeps the app's own scans under that, so a scan that starts
 * is one that can find the board.
 */
class ScanBudget(private val maxStarts: Int, private val windowMs: Long) {
    companion object {
        /** Android counts every scan the app starts, so all of them share one budget. */
        val app = ScanBudget(maxStarts = 5, windowMs = 30_500L)
    }

    private val starts = ArrayDeque<Long>()

    /** A scan started without asking (device discovery): it still counts. */
    @Synchronized
    fun note(nowMs: Long) {
        starts.addLast(nowMs)
        starts.sortWith(naturalOrder())
    }

    /** Gives back a slot booked with [reserve] for [atMs] when that scan never started. */
    @Synchronized
    fun release(atMs: Long) {
        starts.remove(atMs)
    }

    /**
     * Books the earliest allowed start at or after [nowMs] and returns how long to wait for it,
     * or null, booking nothing, if that is more than [maxWaitMs].
     */
    @Synchronized
    fun reserve(nowMs: Long, maxWaitMs: Long): Long? {
        // Starts are kept in time order: bookings are never earlier than what is booked.
        while (starts.isNotEmpty() && starts.first() + windowMs <= nowMs) starts.removeFirst()
        val at = if (starts.size < maxStarts) nowMs else maxOf(nowMs, starts[starts.size - maxStarts] + windowMs)
        val wait = at - nowMs
        if (wait > maxWaitMs) return null
        starts.addLast(at)
        return wait
    }
}
