package com.precor.treadmill.ble

/**
 * Watches the tablet's own keep-alive to the board and reports only what is worth keeping:
 * a write that was slow or failed, and a stretch with no accepted keep-alive. The board stops
 * the belt when the app goes quiet for a few seconds; these thresholds sit inside that window.
 * Pure (time is passed in), so it records nothing itself.
 */
internal class KeepAliveWatch(
    private val slowMs: Long = SLOW_MS,
    private val gapMs: Long = GAP_MS,
) {
    data class Event(val name: String, val details: Map<String, Any?>)

    private var lastOkAtMs: Long? = null
    private var failsInARow = 0

    /** One keep-alive write, sent at [sentAtMs] and answered (or failed with [error]) at [doneAtMs]. */
    fun onWrite(sentAtMs: Long, doneAtMs: Long, error: String?): List<Event> {
        val tookMs = doneAtMs - sentAtMs
        if (error != null) {
            failsInARow++
            return if (failsInARow == 1) listOf(Event("hb_fail", mapOf("ms" to tookMs, "err" to error.take(80)))) else emptyList()
        }
        val events = mutableListOf<Event>()
        if (tookMs >= slowMs) events += Event("hb_slow", mapOf("ms" to tookMs))
        val last = lastOkAtMs
        if (last != null && doneAtMs - last >= gapMs) {
            events += Event("hb_gap", mapOf("gap_ms" to doneAtMs - last, "fails" to failsInARow))
        }
        lastOkAtMs = doneAtMs
        failsInARow = 0
        return events
    }

    companion object {
        const val SLOW_MS = 1_000L
        const val GAP_MS = 2_000L
    }
}
