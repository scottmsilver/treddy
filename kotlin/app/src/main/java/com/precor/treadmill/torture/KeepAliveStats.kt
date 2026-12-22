package com.precor.treadmill.torture

import com.precor.treadmill.ble.KeepAliveSample
import com.precor.treadmill.ble.KeepAliveWatch

/**
 * Every keep-alive of a run. A gap is the time between two answered keep-alives that reaches
 * [gapMs]. One is expected if it overlaps a fault the test injected (or the [faultTailMs] after
 * it), or if the app changed link across it within the board's [leaseMs] (Auto moving while
 * idle). Any other is what the test is looking for.
 */
class KeepAliveStats(
    private val gapMs: Long = KeepAliveWatch.GAP_MS,
    private val faultTailMs: Long = 5_000L,
    private val leaseMs: Long = 4_000L,
) {
    private val lock = Any()
    private val latencies = ArrayList<Long>()
    private var failures = 0
    private var lastOk: KeepAliveSample? = null
    private val gaps = ArrayList<Gap>()
    private val faults = ArrayList<LongRange>()

    fun add(s: KeepAliveSample) = synchronized(lock) {
        if (s.error != null) {
            failures++
            return@synchronized
        }
        latencies += s.doneAtMs - s.sentAtMs
        lastOk?.let { prev ->
            val ms = s.doneAtMs - prev.doneAtMs
            if (ms >= gapMs) gaps += Gap(prev.doneAtMs, s.doneAtMs, ms, s.link, duringFault = false, fromLink = prev.link)
        }
        lastOk = s
    }

    fun markFault(fromMs: Long, toMs: Long) = synchronized(lock) { faults += fromMs..(toMs + faultTailMs) }

    /** Gaps so far that no injected fault explains. */
    fun unexplainedGaps(): Int = synchronized(lock) { gaps.count { !explained(it) } }

    /** The longest gap between answered keep-alives that overlaps [fromMs]..[toMs]; 0 if none. */
    fun longestGapAround(fromMs: Long, toMs: Long): Long = synchronized(lock) {
        gaps.filter { it.fromMs <= toMs && it.toMs >= fromMs }.maxOfOrNull { it.ms } ?: 0L
    }

    /**
     * How long keep-alives have gone unanswered as of [nowMs], once that reaches a gap; else 0.
     * A gap only closes on the next answer, so one that never ends shows up only here.
     */
    fun openGapMs(nowMs: Long): Long = synchronized(lock) {
        val since = lastOk?.doneAtMs ?: return@synchronized 0L
        (nowMs - since).takeIf { it >= gapMs } ?: 0L
    }

    /** When the last answered keep-alive arrived. */
    fun lastOkAtMs(): Long? = synchronized(lock) { lastOk?.doneAtMs }

    fun summary(): KeepAliveSummary = synchronized(lock) {
        val sorted = latencies.sorted()
        val marked = gaps.map { it.copy(duringFault = explained(it)) }
        KeepAliveSummary(
            count = latencies.size + failures,
            failures = failures,
            p50Ms = percentile(sorted, 0.50),
            p95Ms = percentile(sorted, 0.95),
            maxMs = sorted.lastOrNull() ?: 0,
            gaps = marked,
            gapsOutsideFaults = marked.count { !it.duringFault },
        )
    }

    private fun explained(g: Gap) =
        (g.fromLink != g.link && g.ms < leaseMs) ||
            faults.any { f -> g.fromMs <= f.last && g.toMs >= f.first }

    private fun percentile(sorted: List<Long>, p: Double): Long =
        if (sorted.isEmpty()) 0 else sorted[((sorted.size - 1) * p).toInt()]
}
