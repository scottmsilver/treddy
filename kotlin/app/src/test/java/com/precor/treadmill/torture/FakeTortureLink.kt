package com.precor.treadmill.torture

import com.precor.treadmill.ble.KeepAliveSample
import com.precor.treadmill.ble.SmartGattPort
import com.precor.treadmill.ble.TimedFrame
import com.precor.treadmill.ble.TreddyBleProtocol
import com.precor.treadmill.data.remote.models.LogResponse
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonPrimitive
import java.util.concurrent.CopyOnWriteArrayList

/** A board and links that behave like the real ones, fast. Every report is fresh. */
class FakeTortureLink(
    private val scope: CoroutineScope,
    var directUp: Boolean = true,
    var bridgeUp: Boolean = true,
    /** The board ignores Stop (but not E-stop) when false. */
    var honorsStop: Boolean = true,
    var reconnectMs: Long = 50L,
    var stopsOnDropMs: Long = 0L,
    /** The board stops the belt when the link drops (direct: peer gone). A bridge blip may not. */
    var stopsBeltOnDrop: Boolean = true,
    /** As the firmware does: a lost link safety-pauses the workout (RUNNING stays, speed 0). */
    var safetyPausesOnDrop: Boolean = false,
) : TortureLink {
    override val connected = MutableStateFlow(false)
    override val activeTransport = MutableStateFlow("idle")
    override val keepAlives: SharedFlow<KeepAliveSample> = MutableSharedFlow(extraBufferCapacity = 64)
    @Volatile var currentMode = "ble_auto"
    @Volatile var running = false
    @Volatile var speedTenths = 0
    @Volatile var expiries = 0
    @Volatile var lastAutoTiming: SmartGattPort.AutoTiming? = null
    @Volatile var autoOnBridge = false
    @Volatile var runsOutOfHistory = false
    val calls = CopyOnWriteArrayList<String>()
    /** The app's shared stop fence: the owner's Stop (screen or voice) bumps it. */
    @Volatile var fence = 0L
    /** Non-null: the board's reports stopped arriving at this time. */
    @Volatile var reportsStoppedAt: Long? = null
    /** The motor has not reported a speed (the board sends -1). */
    @Volatile var busSpeedUnknown = false
    @Volatile var lastRunPending = false
    /** E-stop writes that fail before one gets through. */
    @Volatile var failingEstops = 0
    @Volatile var ignoresEstop = false
    /** A link drop that does not take. */
    @Volatile var ignoresDrop = false
    /** The board loses the lease at an interval change and holds the belt at zero this long after. */
    @Volatile var leaseLostAtBoundaryMs: Long? = null
    /** The program never leaves its first interval. */
    @Volatile var stuckInFirstInterval = false
    /** The owner presses Stop while the program is still uploading. */
    @Volatile var ownerStopsDuringUpload = false
    @Volatile var curIv = 0
    /** Runs once, the next time a report is read (to land an event mid-check). */
    @Volatile var onFrameRead: (() -> Unit)? = null
    /** A mode change stops the belt but the board records no lease expiry (e.g. a console stop). */
    @Volatile var noExpiryOnFlip = false
    @Volatile var keepAlivesHeld = false
    @Volatile var keepAlivesEverHeld = false
    /** With keep-alives held the board's lease lapses and it stops the belt, unless this is set. */
    @Volatile var ignoresLeaseLapse = false

    /** The owner taps Stop on the Run screen. */
    fun ownerStop() { fence++; running = false; speedTenths = 0 }

    init { bring(currentMode) }

    private fun labelFor(mode: String): String? = when (mode) {
        "ble_direct" -> if (directUp) "ble_direct" else null
        "ble_bridge" -> if (bridgeUp) "ble_bridge" else null
        "ble_auto" -> if (autoOnBridge && bridgeUp) "ble_bridge" else if (directUp) "ble_direct" else if (bridgeUp) "ble_bridge" else null
        else -> null
    }

    private fun bring(mode: String) {
        val label = labelFor(mode)
        connected.value = false
        activeTransport.value = label ?: "ble_probing"
        if (label != null) scope.launch { delay(reconnectMs); if (currentMode == mode) connected.value = true }
    }

    override fun nowMs(): Long = System.nanoTime() / 1_000_000L

    override fun latestFrame(): TimedFrame? {
        onFrameRead?.let { onFrameRead = null; it() }
        if (!connected.value) return null
        val flags = TreddyBleProtocol.FLAG_TREAD_OK or TreddyBleProtocol.FLAG_CONSOLE_FRESH or (if (running) TreddyBleProtocol.FLAG_RUNNING else 0) or
            (if (lastRunPending) TreddyBleProtocol.FLAG_LAST_RUN_PENDING else 0)
        val f = TreddyBleProtocol.StateNotifyFrame(
            version = 1, mode = TreddyBleProtocol.MODE_EMULATE, flags = flags, stateSeq = 1,
            lastCmdSeqAck = 0, motorErr = 0, emuSpeedTenths = speedTenths, emuInclineHalfPct = 0,
            busSpeedTenths = if (busSpeedUnknown) -1 else speedTenths, busInclineHalfPct = 0, hrBpm = 0, curIv = curIv, ivElapsedSec = 0,
            totalElapsedSec = 0, totalDurSec = 0, sessElapsedSec = 0, distMm = 0,
            vertTenthsFt = 0, calories = 0, progCrc16 = 0,
        )
        return TimedFrame(f, reportsStoppedAt ?: nowMs())
    }

    override suspend fun mode() = currentMode
    override suspend fun setMode(mode: String) {
        calls += "mode:$mode"
        // Peer gone: the board stops. With safetyPausesOnDrop, as the real belt does: it winds down
        // for stopsOnDropMs after the board ends the lease, the workout still RUNNING.
        if (mode != currentMode && running) {
            if (safetyPausesOnDrop) scope.launch { delay(stopsOnDropMs); speedTenths = 0; expiries++ }
            else { running = false; speedTenths = 0; if (!noExpiryOnFlip) expiries++ }
        }
        currentMode = mode
        bring(mode)
    }
    override fun stopGeneration(): Long = fence
    override fun dropLink() {
        calls += "drop"
        if (ignoresDrop) return
        if (running && safetyPausesOnDrop) scope.launch { delay(stopsOnDropMs); speedTenths = 0; expiries++ }
        else if (running && stopsBeltOnDrop) scope.launch { delay(stopsOnDropMs); running = false; speedTenths = 0; expiries++ }
        bring(currentMode)
    }
    override suspend fun quickStart(mph: Double, minutes: Int) {
        calls += "start:$mph"
        curIv = 0
        running = true
        speedTenths = TreddyBleProtocol.mphToTenths(mph)
    }
    override suspend fun startIntervals(intervals: List<Pair<Int, Double>>, beforeStart: () -> Unit) {
        calls += "load:${intervals.size}"
        if (ownerStopsDuringUpload) ownerStop()
        beforeStart()
        calls += "intervals:${intervals.size}"
        curIv = 0
        running = true
        speedTenths = TreddyBleProtocol.mphToTenths(intervals.first().second)
        scope.launch {
            delay(intervals.first().first * 1_000L)
            if (!running || stuckInFirstInterval) return@launch
            curIv = 1
            speedTenths = TreddyBleProtocol.mphToTenths(intervals[1].second)
            leaseLostAtBoundaryMs?.let { delay(it); if (running) { speedTenths = 0; expiries++ } }
        }
    }
    override suspend fun stop() {
        calls += "stop"
        if (honorsStop) { running = false; speedTenths = 0 }
    }
    override suspend fun emergencyStop() {
        calls += "estop"
        if (failingEstops > 0) { failingEstops--; throw IllegalStateException("write failed") }
        if (!ignoresEstop) { running = false; speedTenths = 0 }
    }
    /** As the real links do: the board's log can only be read over a link that is up. */
    @Volatile var logNeedsLink = false
    override suspend fun fetchLog(lines: Int): LogResponse {
        if (logNeedsLink && !connected.value) throw java.io.IOException("not connected")
        return LogResponse(safety = mapOf("deadman_expiries" to JsonPrimitive(expiries)))
    }
    override fun setAutoTiming(timing: SmartGattPort.AutoTiming?) { lastAutoTiming = timing }
    override fun startAutoOnBridge(on: Boolean) { autoOnBridge = on }
    override fun holdKeepAlives(on: Boolean) {
        keepAlivesHeld = on
        if (!on) return
        keepAlivesEverHeld = true
        if (running && !ignoresLeaseLapse) scope.launch { delay(100L); if (keepAlivesHeld) { running = false; speedTenths = 0; expiries++ } }
    }
    @Volatile var historyEverSuppressed = false
    override fun keepRunsOutOfHistory(on: Boolean) { runsOutOfHistory = on; if (on) historyEverSuppressed = true }
}
