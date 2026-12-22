package com.precor.treadmill.torture

import com.precor.treadmill.ble.TreddyBleProtocol
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull

class BeltRefused(message: String) : Exception(message)
class BeltNotStopped(message: String) : Exception(message)

/** The belt left the test's hands: the owner stopped it ([ownerStop]), or it went over the cap. The run ends. */
class BeltInterrupted(message: String, val ownerStop: Boolean) : Exception(message)

/**
 * The only way the torture test moves the belt. It refuses unless the owner said the belt is
 * clear in this run and has not stopped it since, a report the board sent after the request
 * shows the belt at rest, and the speed is under the cap. While the belt moves it watches for
 * the owner's Stop and for any speed over the cap. Whatever happens inside, it stops the belt
 * and waits for the board to say so.
 */
class BeltGuard(
    private val link: TortureLink,
    capMph: Double = HARD_CAP_MPH,
    private val freshMs: Long = 3_000L,
    private val escalateMs: Long = 2_000L,
    private val confirmMs: Long = 10_000L,
    private val watchMs: Long = 200L,
    /** While moving: no report from the board for this long ends the test. The board reports each second. */
    private val staleMs: Long = 20_000L,
    /** Last resort when no stop is confirmed: hold keep-alives this long so the board's lease stops the belt. */
    private val lapseMs: Long = 15_000L,
) {
    companion object {
        const val HARD_CAP_MPH = 2.0
        const val DEFAULT_MPH = 1.5
    }

    /** No configuration can raise it past [HARD_CAP_MPH]. */
    val capMph: Double = if (capMph.isFinite() && capMph > 0.0) minOf(capMph, HARD_CAP_MPH) else HARD_CAP_MPH

    private val confirmed = MutableStateFlow(false)
    @Volatile private var fenceAtConfirm = 0L
    private val _awaiting = MutableStateFlow(false)
    /** True while a run waits for the owner's "belt is clear" tap. */
    val awaitingConfirm: StateFlow<Boolean> = _awaiting.asStateFlow()

    /** The owner's on-screen tap. Nothing else calls this. */
    fun confirmClear() {
        fenceAtConfirm = link.stopGeneration()
        confirmed.value = true
    }

    fun isConfirmed(): Boolean = confirmed.value

    /** The owner stopped the belt (screen or voice) since tapping "belt is clear". */
    fun ownerStopped(): Boolean = confirmed.value && link.stopGeneration() != fenceAtConfirm

    /** Forget the tap: each run asks again. */
    fun reset() { confirmed.value = false }

    suspend fun awaitConfirm(timeoutMs: Long): Boolean {
        _awaiting.value = true
        try {
            return withTimeoutOrNull(timeoutMs) { confirmed.first { it } } != null
        } finally {
            _awaiting.value = false
        }
    }

    suspend fun <T> use(mph: Double, block: suspend () -> T): T {
        if (!confirmed.value) throw BeltRefused("the belt was not confirmed clear")
        if (ownerStopped()) throw BeltInterrupted("stopped by the owner", ownerStop = true)
        if (!mph.isFinite() || mph <= 0.0 || mph > capMph) throw BeltRefused("$mph mph is outside 0..$capMph")
        if (!link.connected.value) throw BeltRefused("no link to the board")
        val f = link.frameAfter(link.nowMs(), freshMs)
            ?: throw BeltRefused("no new report from the board in $freshMs ms")
        if (!f.frame.atRest()) throw BeltRefused("the belt is moving, its speed is unknown, or a workout runs")
        // The wait for a report can take seconds: a Stop pressed during it still wins.
        if (ownerStopped()) throw BeltInterrupted("stopped by the owner", ownerStop = true)
        try {
            return coroutineScope {
                val watch = launch { watch() }
                try { block() } finally { watch.cancel() }
            }
        } finally {
            val stopped = withContext(NonCancellable) { stopAndConfirm() }
            if (!stopped) throw BeltNotStopped("the board never reported the belt stopped")
        }
    }

    /** Call right before each motion command: a Stop that landed since the last check wins. */
    fun checkpoint() {
        if (ownerStopped()) throw BeltInterrupted("stopped by the owner", ownerStop = true)
    }

    private suspend fun watch() {
        val capTenths = TreddyBleProtocol.mphToTenths(capMph)
        var lastSeenAt = link.nowMs()
        while (true) {
            delay(watchMs)
            if (ownerStopped()) throw BeltInterrupted("stopped by the owner", ownerStop = true)
            val latest = link.latestFrame()
            if (latest != null) lastSeenAt = maxOf(lastSeenAt, latest.atMs)
            if (link.nowMs() - lastSeenAt > staleMs) {
                runCatching { link.emergencyStop() }
                throw BeltInterrupted("no report from the board for ${staleMs / 1000} s while moving", ownerStop = false)
            }
            val tenths = latest?.frame?.speedTenths() ?: continue
            if (tenths > capTenths) {
                runCatching { link.emergencyStop() }
                throw BeltInterrupted("belt at ${tenths / 10.0} mph, over the $capMph mph cap", ownerStop = false)
            }
        }
    }

    /**
     * Stop, and wait for a report sent after it that shows the board commanding zero; failing
     * that, E-stop again and again. Then wait for the belt itself to read zero.
     */
    suspend fun stopAndConfirm(): Boolean {
        if (confirmStop()) return true
        letLeaseLapse()
        return false
    }

    private suspend fun confirmStop(): Boolean {
        val deadline = link.nowMs() + escalateMs + confirmMs
        var emergency = false
        while (!sendAndSee(emergency, if (emergency) 1_000L else escalateMs)) {
            if (link.nowMs() >= deadline) return false
            emergency = true
        }
        while (link.frameAfter(link.nowMs(), 1_000L)?.frame?.atRest() != true) {
            if (link.nowMs() >= deadline) return false
            runCatching { link.emergencyStop() }
        }
        return true
    }

    /**
     * No stop could be confirmed. Stop renewing the board's lease, so the board stops the belt on
     * its own within its 4 s deadman whatever happened to our commands, and keep sending E-stop
     * until it reads at rest or [lapseMs] passes. The run still fails: a stop we could not confirm.
     */
    private suspend fun letLeaseLapse() {
        link.holdKeepAlives(true)
        try {
            withTimeoutOrNull(lapseMs) {
                while (link.frameAfter(link.nowMs(), 1_000L)?.frame?.atRest() != true) runCatching { link.emergencyStop() }
            }
        } finally {
            link.holdKeepAlives(false)
        }
    }

    /** Sends Stop (or E-stop); true once a report that left the board after delivery shows it commanding zero. */
    private suspend fun sendAndSee(emergency: Boolean, ms: Long): Boolean {
        val sent = runCatching { if (emergency) link.emergencyStop() else link.stop() }.isSuccess
        if (!sent) {
            delay(200L)
            return false
        }
        val deliveredAt = link.nowMs()
        return withTimeoutOrNull(ms) {
            while (link.latestFrame()?.takeIf { it.atMs > deliveredAt }?.frame?.commandedStop() != true) delay(50L)
            true
        } ?: false
    }
}
