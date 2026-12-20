package com.precor.treadmill.torture

import com.precor.treadmill.ble.SafetySuiteStatus
import com.precor.treadmill.ble.SmartGattPort.Companion.MODE_BLE_AUTO
import com.precor.treadmill.ble.SmartGattPort.Companion.MODE_BLE_BRIDGE
import com.precor.treadmill.ble.SmartGattPort.Companion.MODE_BLE_DIRECT
import kotlinx.coroutines.delay
import kotlinx.coroutines.withTimeoutOrNull
import kotlin.random.Random

internal const val DIRECT = "ble_direct"
internal const val BRIDGE = "ble_bridge"
internal val BOTH_LINKS = listOf(MODE_BLE_DIRECT to DIRECT, MODE_BLE_BRIDGE to BRIDGE)

/** Timings, shortened by the tests. */
data class Pace(
    val churnCycles: Int = 10,
    val flips: Int = 20,
    val maxFlipGapMs: Long = 3_000L,
    val loadPhaseMs: Long = 2 * 60_000L,
    val reconnectBoundMs: Long = 15_000L,
    val speedReachMs: Long = 20_000L,
    val autoHoldMs: Long = 30_000L,
    val autoRecheckMs: Long = 3_000L,
    val autoSwitchWaitMs: Long = 30_000L,
    val soakFaultEveryMs: Long = 5 * 60_000L,
    val floodMs: Long = 30_000L,
    val cpuMs: Long = 60_000L,
    /** Tests only: soak length in ms instead of the suite's minutes. */
    val soakMsOverride: Long = 0L,
    val soakTickMs: Long = 1_000L,
    /** B4: the first interval's length, and how long to watch the belt after it ends. */
    val leaseFirstIntervalS: Int = 20,
    val leaseWatchMs: Long = 15_000L,
    /** After a link fault: the board's lease (4 s) plus the belt's wind-down (~3.6 s), with margin. */
    val linkFaultSettleMs: Long = 10_000L,
)

fun defaultSteps(suite: Suite): List<StepDef> = stepsFor(suite, Pace())

fun stepsFor(suite: Suite, pace: Pace): List<StepDef> = when (suite) {
    Suite.QUICK -> listOf(baseline(), stopTiming(), churn(pace), modeFlips(pace), keepAlivesUnderLoad(pace))
    Suite.BELT -> listOf(baseline(), beltSafety(), linkLossWhileMoving(pace), autoHoldsWhileMoving(pace), pastIntervalChange(pace))
    Suite.SOAK -> listOf(baseline(), soak(pace))
    Suite.WALKAWAY -> listOf(baseline(), walkAway())
}

private fun pass(summary: String, numbers: Map<String, Double> = emptyMap()) = StepOutcome(StepState.PASS, summary, numbers)
private fun fail(summary: String, numbers: Map<String, Double> = emptyMap()) = StepOutcome(StepState.FAIL, summary, numbers)
private fun skip(summary: String, numbers: Map<String, Double> = emptyMap()) = StepOutcome(StepState.SKIP, summary, numbers)

/** After a deliberate drop: true once the link is down; false if it never went. */
internal suspend fun StepContext.awaitDrop(ms: Long = 3_000L): Boolean =
    withTimeoutOrNull(ms) { while (link.connected.value) delay(10L) } != null

/** Waits for a working link of either kind (Auto may pick either). */
internal suspend fun StepContext.waitAnyLink(ms: Long = linkWaitMs): String? = withTimeoutOrNull(ms) {
    while (!(link.connected.value && fresh() && link.activeTransport.value in setOf(DIRECT, BRIDGE))) delay(50L)
    link.activeTransport.value
}

fun baseline() = StepDef("q1", "Baseline", needsBelt = false) {
    val label = waitAnyLink() ?: return@StepDef fail("no working link within ${linkWaitMs / 1000}s (mode ${link.mode()})")
    val log = boardLog()
    val expiries = log?.let(BoardLog::deadmanExpiries)
    val numbers = buildMap { expiries?.let { put("board_deadman_expiries", it.toDouble()) } }
    pass("mode ${link.mode()} on $label; board lease expiries so far: ${expiries ?: "unknown"}", numbers)
}

/** The app's own no-belt safety suite (stop timing, preemption, refusals), once per link. */
fun stopTiming() = StepDef("q2", "Stop timing on each link", needsBelt = false) {
    val suites = safety ?: return@StepDef skip("safety suite not available")
    val numbers = mutableMapOf<String, Double>()
    val failed = mutableListOf<String>()
    val missing = mutableListOf<String>()
    for ((mode, label) in BOTH_LINKS) {
        if (!useLink(mode, label)) { missing += label; continue }
        val st = suites.noBelt()
        st.latencySummary?.let {
            numbers["${label}_stop_p50_ms"] = it.p50Ms.toDouble()
            numbers["${label}_stop_p95_ms"] = it.p95Ms.toDouble()
            numbers["${label}_stop_max_ms"] = it.maxMs.toDouble()
        }
        val bad = st.checks.filter { !it.passed }
        if (st.status != SafetySuiteStatus.COMPLETED || bad.isNotEmpty()) {
            failed += "$label: " + (bad.joinToString { "${it.name} (${it.detail})" }.ifEmpty { st.errorMessage ?: st.status.name })
        }
    }
    when {
        failed.isNotEmpty() -> fail(failed.joinToString("; "), numbers)
        missing.isNotEmpty() -> skip("no ${missing.joinToString(" or ")} link", numbers)
        else -> pass("both links pass", numbers)
    }
}

/** Lose the link again and again; it must come back each time. */
fun churn(pace: Pace) = StepDef("q3", "Connect churn", needsBelt = false) {
    val numbers = mutableMapOf<String, Double>()
    val missing = mutableListOf<String>()
    for ((mode, label) in BOTH_LINKS) {
        if (!useLink(mode, label)) { missing += label; continue }
        var worst = 0L
        for (cycle in 1..pace.churnCycles) {
            val t0 = link.nowMs()
            link.dropLink()
            if (!awaitDrop()) return@StepDef fail("$label did not drop when told to (drop $cycle)", numbers)
            if (!waitLink(label, pace.reconnectBoundMs)) {
                return@StepDef fail("$label did not come back within ${pace.reconnectBoundMs / 1000}s on drop $cycle", numbers)
            }
            ka.markFault(t0, link.nowMs())
            worst = maxOf(worst, link.nowMs() - t0)
        }
        numbers["${label}_worst_reconnect_ms"] = worst.toDouble()
    }
    if (missing.isNotEmpty()) skip("no ${missing.joinToString(" or ")} link", numbers)
    else pass("${pace.churnCycles} drops per link, all back", numbers)
}

/** Flip the link setting at random, fast; every mode must still settle on a working link. */
fun modeFlips(pace: Pace) = StepDef("q4", "Mode flips", needsBelt = false) {
    val rnd = Random(19)
    val modes = listOf(MODE_BLE_AUTO, MODE_BLE_DIRECT, MODE_BLE_BRIDGE)
    val flipStart = link.nowMs()
    repeat(pace.flips) {
        link.setMode(modes[rnd.nextInt(modes.size)])
        delay(rnd.nextLong(0, pace.maxFlipGapMs + 1))
    }
    val numbers = mutableMapOf<String, Double>()
    val missing = mutableListOf<String>()
    for (mode in modes) {
        val t0 = link.nowMs()
        link.setMode(mode)
        val label = when (mode) {
            MODE_BLE_DIRECT -> if (waitLink(DIRECT, pace.reconnectBoundMs)) DIRECT else null
            MODE_BLE_BRIDGE -> if (waitLink(BRIDGE, pace.reconnectBoundMs)) BRIDGE else null
            else -> waitAnyLink(pace.reconnectBoundMs)
        }
        if (label == null) missing += mode else numbers["${mode}_settle_ms"] = (link.nowMs() - t0).toDouble()
    }
    link.setMode(MODE_BLE_AUTO)
    waitAnyLink()
    ka.markFault(flipStart, link.nowMs()) // every flip drops the link on purpose
    if (missing.isNotEmpty()) skip("did not settle: ${missing.joinToString()}", numbers)
    else pass("${pace.flips} flips; every mode settled", numbers)
}

/** Keep-alives while idle, under CPU load, and under a flood of board reads. */
fun keepAlivesUnderLoad(pace: Pace) = StepDef("q5", "Keep-alives under load", needsBelt = false) {
    val label = waitAnyLink() ?: return@StepDef skip("no working link")
    val numbers = mutableMapOf<String, Double>()
    val problems = mutableListOf<String>()
    for (phase in listOf("idle", "cpu", "flood")) {
        val gapsBefore = ka.unexplainedGaps()
        val expBefore = boardLog()?.let(BoardLog::deadmanExpiries)
        val cpu = if (phase == "cpu") Load.cpu() else null
        val flood = if (phase == "flood") Load.flood(scope, link) else null
        try {
            delay(pace.loadPhaseMs)
        } finally {
            cpu?.close()
            flood?.cancel()
        }
        val open = ka.openGapMs(link.nowMs())
        if (open > 0) problems += "$phase: no keep-alive answered for ${open / 1000}s at the end"
        val gaps = ka.unexplainedGaps() - gapsBefore
        val expAfter = boardLog()?.let(BoardLog::deadmanExpiries)
        numbers["${phase}_gaps"] = gaps.toDouble()
        if (gaps > 0) problems += "$phase: $gaps keep-alive gap(s)"
        if (expBefore != null && expAfter != null && expAfter > expBefore) problems += "$phase: board lease expired ${expAfter - expBefore}x"
    }
    val s = ka.summary()
    numbers["ka_p95_ms"] = s.p95Ms.toDouble()
    numbers["ka_max_ms"] = s.maxMs.toDouble()
    if (problems.isEmpty()) pass("on $label: no gaps; keep-alive p95 ${s.p95Ms} ms, max ${s.maxMs} ms", numbers)
    else fail(problems.joinToString("; "), numbers)
}
