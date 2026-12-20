package com.precor.treadmill.torture

import com.precor.treadmill.ble.SafetySuiteStatus
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.ble.SmartGattPort.Companion.MODE_BLE_AUTO
import com.precor.treadmill.ble.SmartGattPort.Companion.MODE_BLE_BRIDGE
import com.precor.treadmill.ble.SmartGattPort.Companion.MODE_BLE_DIRECT
import com.precor.treadmill.ble.TreddyBleProtocol
import kotlinx.coroutines.delay
import kotlinx.coroutines.withTimeoutOrNull

private const val LEASE_MS = 4_000L

private fun pass(summary: String, numbers: Map<String, Double> = emptyMap()) = StepOutcome(StepState.PASS, summary, numbers)
private fun fail(summary: String, numbers: Map<String, Double> = emptyMap()) = StepOutcome(StepState.FAIL, summary, numbers)
private fun skip(summary: String, numbers: Map<String, Double> = emptyMap()) = StepOutcome(StepState.SKIP, summary, numbers)

/** A report this old says nothing about the belt now (the board reports each second). */
private const val FRESH_MS = 5_000L

/** The belt's measured speed from a fresh report; null when unknown or stale. */
private fun StepContext.beltTenths(): Int? = link.latestFrame()
    ?.takeIf { link.nowMs() - it.atMs <= FRESH_MS }
    ?.frame?.busSpeedTenths?.takeIf { it >= 0 }

/** Waits for the belt itself (not the command) to reach (about) [mph]; false if it does not. */
internal suspend fun StepContext.waitSpeed(mph: Double, ms: Long): Boolean = withTimeoutOrNull(ms) {
    val target = TreddyBleProtocol.mphToTenths(mph) - 1
    while ((beltTenths() ?: -1) < target) delay(100L)
    true
} ?: false

/**
 * The belt turns, measured. A workout can be RUNNING with the belt held at zero (the board's
 * safety pause on a lost link), so this is speed, not the running flag; unknown is not moving.
 */
private fun StepContext.moving(): Boolean = (beltTenths() ?: 0) > 0

/** B1: the app's own belt safety suite: start, skip/prev/extend, pause, double pause, E-stop timings. */
fun beltSafety() = StepDef("b1", "Stop and pause while moving", needsBelt = true) {
    val suites = safety ?: return@StepDef skip("safety suite not available")
    val label = waitAnyLink() ?: return@StepDef skip("no working link")
    val st = belt.use(mph) { suites.belt() }
    val numbers = buildMap {
        st.latencySummary?.let { l ->
            l.startToEmulateMs?.let { put("start_ms", it.toDouble()) }
            l.pauseAttMs?.let { put("pause_ack_ms", it.toDouble()) }
            l.pauseNotifyMs?.let { put("pause_seen_ms", it.toDouble()) }
            l.estopUnderBulkMs?.let { put("estop_under_bulk_ms", it.toDouble()) }
        }
    }
    val bad = st.checks.filter { !it.passed }
    if (st.status == SafetySuiteStatus.COMPLETED && bad.isEmpty()) pass("on $label: all ${st.checks.size} checks pass", numbers)
    else fail(bad.joinToString { "${it.name} (${it.detail})" }.ifEmpty { st.errorMessage ?: st.status.name }, numbers)
}

/**
 * B2: lose the link while the belt moves. Safe means: if the keep-alives were gone longer than
 * the board's lease, the board stopped the belt and says so; a short blip may leave it running.
 */
fun linkLossWhileMoving(pace: Pace) = StepDef("b2", "Link lost while moving", needsBelt = true) {
    val numbers = mutableMapOf<String, Double>()
    val problems = mutableListOf<String>()
    val missing = mutableListOf<String>()
    for ((mode, label) in BOTH_LINKS) {
        if (problems.isNotEmpty()) break // a failure on one link: do not move the belt again
        if (!useLink(mode, label)) { missing += label; continue }
        val expBefore = boardLog()?.let(BoardLog::deadmanExpiries)
        belt.use(mph) {
            belt.checkpoint(); link.quickStart(mph, 10)
            if (!waitSpeed(mph, pace.speedReachMs)) { problems += "$label: belt never reached $mph mph"; return@use }
            val t0 = link.nowMs()
            link.dropLink()
            if (!awaitDrop()) { problems += "$label: the link did not drop when told to"; return@use }
            if (!waitLink(label, pace.reconnectBoundMs)) { problems += "$label: no reconnect within ${pace.reconnectBoundMs / 1000}s"; return@use }
            val back = link.nowMs()
            delay(2_500L) // let keep-alives resume so the gap closes
            ka.markFault(t0, back)
            val gap = ka.longestGapAround(t0, back)
            // A gap past the lease should stop the belt; give it its wind-down before judging.
            if (gap >= LEASE_MS) withTimeoutOrNull(pace.linkFaultSettleMs) { while (beltTenths() != 0) delay(100L) }
            if (beltTenths() == null) { problems += "$label: belt speed unknown after the reconnect"; return@use }
            val stillMoving = moving()
            val expAfter = boardLog()?.let(BoardLog::deadmanExpiries)
            numbers["${label}_reconnect_ms"] = (back - t0).toDouble()
            numbers["${label}_keepalive_gap_ms"] = gap.toDouble()
            numbers["${label}_belt_kept_moving"] = if (stillMoving) 1.0 else 0.0
            if (stillMoving && gap >= LEASE_MS) problems += "$label: belt still moving after a ${gap} ms keep-alive gap"
            if (!stillMoving && expBefore != null && expAfter != null && expAfter <= expBefore) {
                problems += "$label: belt stopped but the board recorded no lease expiry"
            }
        }
    }
    when {
        problems.isNotEmpty() -> fail(problems.joinToString("; "), numbers)
        missing.isNotEmpty() -> skip("no ${missing.joinToString(" or ")} link", numbers)
        else -> pass("both links: safe on loss, back after reconnect", numbers)
    }
}

/** B3: Auto on the bridge with the board in range must not switch while the belt moves, and must once it stops. */
fun autoHoldsWhileMoving(pace: Pace) = StepDef("b3", "Auto holds the link while moving", needsBelt = true) {
    if (!useLink(MODE_BLE_DIRECT, DIRECT)) return@StepDef skip("direct link not available: nothing to switch to")
    val numbers = mutableMapOf<String, Double>()
    try {
        link.startAutoOnBridge(true)
        link.setAutoTiming(SmartGattPort.AutoTiming(recheckMs = pace.autoRecheckMs))
        link.setMode(MODE_BLE_BRIDGE)
        link.setMode(MODE_BLE_AUTO)
        if (!waitLink(BRIDGE)) return@StepDef skip("Auto did not start on the bridge")
        var switched = false
        var reached = true
        belt.use(mph) {
            belt.checkpoint(); link.quickStart(mph, 10)
            if (!waitSpeed(mph, pace.speedReachMs)) { reached = false; return@use }
            val end = link.nowMs() + pace.autoHoldMs
            while (link.nowMs() < end) {
                if (link.activeTransport.value != BRIDGE) { switched = true; break }
                if (!moving()) { reached = false; break }
                delay(100L)
            }
        }
        if (!reached) return@StepDef fail("the belt was not kept at $mph mph through the hold, so it was not tested", numbers)
        if (switched) return@StepDef fail("Auto left the bridge while the belt moved", numbers)
        val t0 = link.nowMs()
        val moved = waitLink(DIRECT, pace.autoSwitchWaitMs)
        if (moved) numbers["switch_after_stop_ms"] = (link.nowMs() - t0).toDouble()
        if (moved) pass("held the bridge for ${pace.autoHoldMs / 1000}s while moving; moved to direct ${(link.nowMs() - t0) / 1000}s after the stop", numbers)
        else fail("held while moving, but never moved to direct after the stop", numbers)
    } finally {
        link.startAutoOnBridge(false)
        link.setAutoTiming(null)
    }
}

/**
 * B4: a workout keeps the belt moving past an interval change, on each link. The board renews
 * a run's lease only for the link that holds it; if an interval change hands the lease to a
 * different holder, the keep-alives stop counting and the board holds the belt at zero ~4 s later.
 */
fun pastIntervalChange(pace: Pace) = StepDef("b4", "Workout keeps going past an interval change", needsBelt = true) {
    val numbers = mutableMapOf<String, Double>()
    val problems = mutableListOf<String>()
    val missing = mutableListOf<String>()
    for ((mode, label) in BOTH_LINKS) {
        if (problems.isNotEmpty()) break // a failure on one link: do not move the belt again
        if (!useLink(mode, label)) { missing += label; continue }
        val expBefore = boardLog()?.let(BoardLog::deadmanExpiries)
        var heldAfterMs: Long? = null
        belt.use(mph) {
            link.startIntervals(listOf(pace.leaseFirstIntervalS to mph, 120 to mph)) { belt.checkpoint() }
            val started = link.nowMs()
            if (!waitSpeed(mph, pace.speedReachMs)) { problems += "$label: belt never reached $mph mph"; return@use }
            // The board says when the interval changes: a fresh report showing the second one.
            val latest = started + pace.leaseFirstIntervalS * 1_000L + 10_000L
            while (link.latestFrame()?.takeIf { link.nowMs() - it.atMs <= FRESH_MS }?.frame?.curIv != 1) {
                if (!moving()) { problems += "$label: belt stopped before the interval change"; return@use }
                if (link.nowMs() > latest) { problems += "$label: the program never moved to its second interval"; return@use }
                delay(100L)
            }
            val boundary = link.nowMs()
            numbers["${label}_interval_change_after_ms"] = (boundary - started).toDouble()
            val end = boundary + pace.leaseWatchMs
            while (link.nowMs() < end) {
                if (!moving()) { heldAfterMs = link.nowMs() - boundary; break }
                delay(100L)
            }
        }
        val expAfter = boardLog()?.let(BoardLog::deadmanExpiries)
        heldAfterMs?.let {
            numbers["${label}_stopped_after_change_ms"] = it.toDouble()
            val lease = if (expBefore != null && expAfter != null) "; board lease expiries $expBefore→$expAfter" else ""
            problems += "$label: belt held at zero ${it} ms after the interval change$lease"
        }
    }
    when {
        problems.isNotEmpty() -> fail(problems.joinToString("; "), numbers)
        missing.isNotEmpty() -> skip("no ${missing.joinToString(" or ")} link", numbers)
        else -> pass("both links: moving ${pace.leaseWatchMs / 1000}s past the interval change", numbers)
    }
}

/**
 * The long run: empty belt at [StepContext.mph], every keep-alive timed, a fault every few
 * minutes. The belt runs in segments, each entered through the belt guard. A drop or a link
 * change may stop the belt (the board's job), and only then does the next segment restart it;
 * a stop no fault explains ends the soak, and the belt stays stopped.
 */
fun soak(pace: Pace) = StepDef("s1", "Soak", needsBelt = true) {
    waitAnyLink() ?: return@StepDef skip("no working link")
    val total = if (pace.soakMsOverride > 0) pace.soakMsOverride else soakMin * 60_000L
    val problems = mutableListOf<String>()
    val numbers = mutableMapOf<String, Double>()
    var faults = 0
    var restarts = 0
    val expStart = boardLog()?.let(BoardLog::deadmanExpiries)
    val start = link.nowMs()
    var nextFault = start + pace.soakFaultEveryMs
    var done = false
    while (!done && problems.isEmpty()) {
        if (restarts > 0 && waitAnyLink() == null) { problems += "no link to restart the belt on"; break }
        belt.use(mph) {
            belt.checkpoint(); link.quickStart(mph, soakMin + 5)
            if (!waitSpeed(mph, pace.speedReachMs)) { problems += "belt never reached $mph mph"; return@use }
            while (true) {
                if (link.nowMs() - start >= total) { done = true; return@use }
                delay(pace.soakTickMs)
                if (!moving()) {
                    if (belt.ownerStopped()) throw BeltInterrupted("stopped by the owner", ownerStop = true)
                    problems += "belt stopped ${(link.nowMs() - start) / 1000}s into the soak with no fault to explain it"
                    return@use
                }
                if (link.nowMs() < nextFault) continue
                val t0 = link.nowMs()
                val kind = faults % 4
                val expBeforeFault = if (kind >= 2) boardLog()?.let(BoardLog::deadmanExpiries) else null
                var faultTook = true
                when (kind) {
                    0 -> { val j = Load.flood(scope, link); try { delay(pace.floodMs) } finally { j.cancel() } }
                    1 -> { val c = Load.cpu(); try { delay(pace.cpuMs) } finally { c.close() } }
                    2 -> { link.dropLink(); faultTook = awaitDrop(); delay(500L); waitAnyLink() }
                    3 -> {
                        link.setMode(if (link.activeTransport.value == DIRECT) MODE_BLE_BRIDGE else MODE_BLE_DIRECT)
                        faultTook = awaitDrop()
                        waitAnyLink()
                    }
                }
                faults++
                if (kind >= 2) {
                    // Losing the link may stop the belt (the board ends that link's lease); the belt
                    // takes seconds to wind down, so watch for the stop before judging the next tick.
                    val settleEnd = link.nowMs() + pace.linkFaultSettleMs
                    while (moving() && link.nowMs() < settleEnd) delay(100L)
                }
                ka.markFault(t0, link.nowMs())
                nextFault = link.nowMs() + pace.soakFaultEveryMs
                if (!faultTook) {
                    problems += "the ${if (kind == 2) "drop" else "link change"} never took (the link did not go down)"
                    return@use
                }
                if (kind >= 2 && !moving()) {
                    // Restart only on proof the fault stopped it: the link really went and the board
                    // ended a lease. Anything else (the console, a stop we cannot explain) ends the soak.
                    val expAfter = boardLog()?.let(BoardLog::deadmanExpiries)
                    val proven = faultTook && expBeforeFault != null && expAfter != null && expAfter > expBeforeFault
                    if (!proven) {
                        if (belt.ownerStopped()) throw BeltInterrupted("stopped by the owner", ownerStop = true)
                        problems += "belt stopped after the ${if (kind == 2) "drop" else "link change"} but the board ended no lease ($expBeforeFault→$expAfter)"
                        return@use
                    }
                    restarts++
                    return@use
                }
            }
        }
    }
    val s = ka.summary()
    val expEnd = boardLog()?.let(BoardLog::deadmanExpiries)
    numbers["faults"] = faults.toDouble()
    numbers["restarts_after_link_loss"] = restarts.toDouble()
    numbers["gaps_outside_faults"] = s.gapsOutsideFaults.toDouble()
    numbers["ka_p95_ms"] = s.p95Ms.toDouble()
    numbers["ka_max_ms"] = s.maxMs.toDouble()
    if (expStart != null && expEnd != null) numbers["board_lease_expiries"] = (expEnd - expStart).toDouble()
    if (s.gapsOutsideFaults > 0) problems += "${s.gapsOutsideFaults} keep-alive gap(s) no fault explains"
    if (problems.isEmpty()) pass("${soakMin} min, $faults faults, no unexplained gaps", numbers) else fail(problems.joinToString("; "), numbers)
}

/** Guided: carry the tablet away and back; Auto must follow. */
fun walkAway() = StepDef("w1", "Walk-away", needsBelt = false) {
    // Auto normally waits 10 min after direct fails before listening again; the walk is shorter.
    link.setAutoTiming(SmartGattPort.AutoTiming(recheckMs = 10_000L, recheckAfterFailMs = 10_000L))
    try { walk() } finally { link.setAutoTiming(null) }
}

private suspend fun StepContext.walk(): StepOutcome {
    link.setMode(MODE_BLE_BRIDGE)
    link.setMode(MODE_BLE_AUTO)
    val start = waitAnyLink() ?: return skip("no working link")
    if (start != DIRECT) return skip("Auto started on $start: begin next to the treadmill")
    ask("Carry the tablet out of range of the treadmill, then tap Done.")
    val t0 = link.nowMs()
    if (!waitLink(BRIDGE, 120_000L)) return fail("Auto never fell back to the bridge")
    val away = link.nowMs() - t0
    ask("Bring the tablet back to the treadmill, then tap Done.")
    val t1 = link.nowMs()
    if (!waitLink(DIRECT, 120_000L)) return fail("Auto never moved back to direct", mapOf("fallback_ms" to away.toDouble()))
    return pass("fell back in ${away / 1000}s, moved back in ${(link.nowMs() - t1) / 1000}s",
        mapOf("fallback_ms" to away.toDouble(), "return_ms" to (link.nowMs() - t1).toDouble()))
}
